"""An administrator's status and expiry on an account's keys bind every key it gets later.

``PATCH /admin/api-keys/{user_id}`` writes ``status`` and ``expires_at`` to
every unrevoked key of the account, as the account's (``update_key``). Each way
the account gets a key afterwards -- the console, API key authorization, an
application account, an administrator's ``POST /admin/api-keys``, and a
regenerated key -- must keep to them: no key while the keys are suspended, none
that outlives their expiry, and none at all once that expiry has passed. Every
key is tried on a key-authenticated route, through the real cache, as a caller
would use it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from serving.audit import AuditActor
from serving.config.settings import get_settings
from serving.exceptions import AccountKeysExpiredError, AccountKeysSuspendedError
from serving.reserved_models import ENV_APPLICATION_SECRETS, SECRET_HEADER
from serving.servers.auth import generate_api_key, hash_api_key, verify_api_key
from serving.utils.application_accounts import ENV_ACCOUNT_APPLICATIONS
from serving.utils.key_authorization import ENV_CALLBACKS
from serving.utils.key_exchange_rate_limit import reset_key_exchange_rate_limit_state
from tests.fixtures.auth_helpers import login_and_get_auth_headers, seed_test_user

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

ADMIN_TOKEN = "key-restrictions-admin-token-of-40-chars"
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
CALLBACK = "https://app.example.org/model-connections/callback"
VERIFIER = "key-restrictions-verifier-" + "v" * 40
APPLICATION = "agents.example.org"
#: Drawn per run: a fixed value here would read as a committed credential.
APPLICATION_SECRET = secrets.token_hex(32)
HANDLE = "h" * 43


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


#: What the consent page sends for a code when its user presses Allow.
CODE_REQUEST = {
    "callback_url": CALLBACK,
    "code_challenge": _challenge(VERIFIER),
    "code_challenge_method": "S256",
}


@dataclass
class Gateway:
    client: AsyncClient
    store: Any
    pool: Any


@pytest_asyncio.fixture
async def gateway(auth_app_services, clean_auth_tables, monkeypatch):
    """Sign-in, the user, project and admin APIs, both application flows and a key route."""
    from serving.servers.middleware.error import install_error_handlers
    from serving.servers.middleware.exception_handler import install_exception_handlers
    from serving.servers.routers import (
        admin,
        application_accounts,
        auth_routes,
        key_authorization,
        projects,
        user_routes,
    )

    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv(ENV_CALLBACKS, CALLBACK)
    monkeypatch.setenv(ENV_ACCOUNT_APPLICATIONS, APPLICATION)
    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{APPLICATION}={APPLICATION_SECRET}")
    get_settings.cache_clear()
    reset_key_exchange_rate_limit_state()

    app = FastAPI()
    app.state.services = auth_app_services
    install_error_handlers(app)
    install_exception_handlers(app)
    for module in (
        auth_routes,
        user_routes,
        projects,
        admin,
        key_authorization,
        application_accounts,
    ):
        app.include_router(module.router)

    @app.get("/whoami")
    async def whoami(user_ctx: dict = Depends(verify_api_key)) -> dict[str, Any]:
        return {"user_id": user_ctx["user_id"]}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield Gateway(client, auth_app_services.operational_store, auth_app_services.db_pools.pool)
    reset_key_exchange_rate_limit_state()
    get_settings.cache_clear()


@dataclass
class Account:
    """An account, the key it started with, and how it gets its next one."""

    user_id: str
    first_key: str
    #: ``(status, key)`` of one more key: the key is None when it was refused.
    issue: Callable[[], Awaitable[tuple[int, str | None]]]
    #: The owner's session, for an account that signs in.
    headers: dict[str, str] | None = None
    password: str | None = None


async def _signed_in(gw: Gateway, email: str) -> tuple[dict[str, Any], dict[str, str]]:
    user = await seed_test_user(gw.store, email=email)
    headers = await login_and_get_auth_headers(gw.client, email=email, password=user["password"])
    return user, headers


async def _started(user_id: str, issue: Any, headers: dict[str, str] | None = None) -> Account:
    status, key = await issue()
    assert status in (200, 201) and key is not None, status
    return Account(user_id, key, issue, headers)


async def _console_account(gw: Gateway) -> Account:
    user, headers = await _signed_in(gw, "restrict-console@signuptest.dev")

    async def issue() -> tuple[int, str | None]:
        response = await gw.client.post("/user/api-keys", headers=headers, json={"name": "next"})
        return response.status_code, response.json().get("api_key")

    account = await _started(user["id"], issue, headers)
    account.password = user["password"]
    return account


async def _authorized_account(gw: Gateway) -> Account:
    user, headers = await _signed_in(gw, "restrict-authorized@signuptest.dev")

    async def issue() -> tuple[int, str | None]:
        approved = await gw.client.post("/v1/auth/keys/code", headers=headers, json=CODE_REQUEST)
        if approved.status_code != 200:
            return approved.status_code, None
        code = parse_qs(urlsplit(approved.json()["redirect_url"]).query)["code"][0]
        exchanged = await gw.client.post(
            "/v1/auth/keys", json={"code": code, "code_verifier": VERIFIER}
        )
        return exchanged.status_code, exchanged.json().get("key")

    return await _started(user["id"], issue, headers)


async def _application_account(gw: Gateway) -> Account:
    async def issue() -> tuple[int, str | None]:
        response = await gw.client.post(
            "/v1/auth/application-accounts",
            headers={SECRET_HEADER: APPLICATION_SECRET},
            json={"application": APPLICATION, "handle": HANDLE},
        )
        return response.status_code, response.json().get("key")

    status, key = await issue()
    assert status == 200 and key is not None, status
    async with gw.pool.acquire() as conn:
        user_id = await conn.fetchval(
            "SELECT user_id FROM api_keys WHERE key_hash = $1", hash_api_key(key)
        )
    return Account(user_id, key, issue)


async def _administrator(gw: Gateway) -> tuple[dict[str, Any], dict[str, str]]:
    """An administrator signed in to the console, and their session."""
    admin, admin_headers = await _signed_in(gw, "restrict-admin@signuptest.dev")
    await gw.store.update_user_fields(admin["id"], role="admin")
    return admin, admin_headers


async def _minted_account(gw: Gateway) -> Account:
    """An account whose keys an administrator signed in to the console mints."""
    admin, admin_headers = await _administrator(gw)
    user = await seed_test_user(gw.store, email="restrict-minted@signuptest.dev")

    async def issue() -> tuple[int, str | None]:
        response = await gw.client.post(
            "/admin/api-keys",
            headers=admin_headers,
            json={"user_id": user["id"], "password": admin["password"]},
        )
        return response.status_code, response.json().get("api_key")

    return await _started(user["id"], issue)


_ACCOUNTS = {
    "console": _console_account,
    "authorization": _authorized_account,
    "application": _application_account,
    "admin": _minted_account,
}


def _message(response: Any) -> str:
    """The message of an error in the gateway's envelope."""
    body = response.json()
    assert "error" in body, (response.status_code, body)
    return body["error"]["message"]


async def _serves(gw: Gateway, key: str) -> bool:
    """Whether *key* authenticates a request."""
    response = await gw.client.get("/whoami", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code in (200, 401), response.text
    return response.status_code == 200


async def _restrict(gw: Gateway, user_id: str, **fields: Any) -> None:
    response = await gw.client.patch(f"/admin/api-keys/{user_id}", headers=ADMIN, json=fields)
    assert response.status_code == 200, response.text


async def _keys(gw: Gateway, user_id: str) -> list[tuple[str, str]]:
    async with gw.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key_hash, status FROM api_keys WHERE user_id = $1 ORDER BY id", user_id
        )
    return [(row["key_hash"], row["status"]) for row in rows]


async def _expiry(gw: Gateway, key: str) -> datetime | None:
    async with gw.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT expires_at FROM api_keys WHERE key_hash = $1", hash_api_key(key)
        )


async def _set(gw: Gateway, key: str, column: str, value: Any) -> None:
    """Write *column* of *key*'s row, as a key made before this release may hold it."""
    async with gw.pool.acquire() as conn:
        await conn.execute(
            f"UPDATE api_keys SET {column} = $2 WHERE key_hash = $1", hash_api_key(key), value
        )


def _passed() -> datetime:
    """An expiry that has passed."""
    return datetime.now(UTC) - timedelta(minutes=1)


async def _blocked_behind(pool: Any, pid: int) -> None:
    """Wait until a backend is blocked behind backend *pid*."""
    async with pool.acquire() as probe:
        for _ in range(1000):
            if await probe.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE $1 = ANY(pg_blocking_pids(pid)))",
                pid,
            ):
                return
            await asyncio.sleep(0.01)
    raise AssertionError(f"no backend became blocked behind backend {pid}")


@pytest.mark.parametrize("way", list(_ACCOUNTS))
async def test_no_way_of_getting_a_key_undoes_a_key_suspension(gateway: Gateway, way: str):
    """Suspended keys do not count against the key ceiling, so each new key undid it."""
    account = await _ACCOUNTS[way](gateway)
    await _restrict(gateway, account.user_id, status="suspended")
    assert not await _serves(gateway, account.first_key)
    before = await _keys(gateway, account.user_id)

    status, key = await account.issue()

    assert key is None
    assert status == (403 if way in ("authorization", "application") else 409)
    assert await _keys(gateway, account.user_id) == before


@pytest.mark.parametrize("way", ["console", "authorization", "application"])
async def test_every_key_an_account_gets_takes_its_key_expiry(gateway: Gateway, way: str):
    account = await _ACCOUNTS[way](gateway)
    deadline = datetime.now(UTC) + timedelta(days=1)
    await _restrict(gateway, account.user_id, expires_at=deadline.isoformat())

    status, key = await account.issue()

    assert status in (200, 201) and key is not None
    assert await _expiry(gateway, key) == deadline
    assert await _serves(gateway, key)


# An administrator mints a key only for an account without an active key, and
# one with suspended keys is refused for them, so an expiry that has passed
# reaches that route only on a key made after its check: see the race below.
@pytest.mark.parametrize("way", ["console", "authorization", "application"])
async def test_no_way_of_getting_a_key_gets_one_once_the_key_expiry_has_passed(
    gateway: Gateway, way: str
):
    """It would be expired from the start, listed as active while it answers 401."""
    account = await _ACCOUNTS[way](gateway)
    await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())
    assert not await _serves(gateway, account.first_key)
    before = await _keys(gateway, account.user_id)

    status, key = await account.issue()

    assert key is None
    assert status == (409 if way == "console" else 403)
    assert await _keys(gateway, account.user_id) == before


@pytest.mark.parametrize("hold", ["suspended", "expired"])
async def test_the_console_and_the_consent_page_are_told_what_holds_the_keys(
    gateway: Gateway, hold: str
):
    """Each refusal under its own message and type: the account itself is active."""
    account = await _console_account(gateway)
    if hold == "suspended":
        refusal: Any = AccountKeysSuspendedError
        await _restrict(gateway, account.user_id, status="suspended")
    else:
        refusal = AccountKeysExpiredError
        await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())

    created = await gateway.client.post("/user/api-keys", headers=account.headers)
    approved = await gateway.client.post(
        "/v1/auth/keys/code", headers=account.headers, json=CODE_REQUEST
    )

    assert (created.status_code, _message(created)) == (409, refusal.MESSAGE)
    assert approved.status_code == 403
    assert approved.json() == {"error": {"type": f"keys_{hold}", "message": refusal.MESSAGE}}


@pytest.mark.parametrize("ahead", [False, True], ids=["passed", "ahead"])
async def test_an_administrators_key_keeps_to_a_key_made_after_the_active_key_check(
    gateway: Gateway, ahead: bool
):
    """The route checks that the account holds no active key before the account lock.

    A key made in between is read under the lock, with its expiry: no key is
    minted once that expiry has passed, and the minted key takes it while it
    is ahead.
    """
    from serving.storage.postgres_operational import _lock_account_keys

    admin, headers = await _administrator(gateway)
    user = await seed_test_user(gateway.store, email="restrict-raced@signuptest.dev")
    deadline = datetime.now(UTC) + timedelta(days=1) if ahead else _passed()
    beside = generate_api_key()
    # The key appears in a transaction that holds the account lock, and commits
    # once the administrator's create is waiting for it.
    async with gateway.pool.acquire() as conn, conn.transaction():
        await _lock_account_keys(conn, user["id"])
        await conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, expires_at) "
            "VALUES ($1, $2, $3, $3, $4)",
            hash_api_key(beside),
            beside[:12],
            user["id"],
            deadline,
        )
        minted = asyncio.create_task(
            gateway.client.post(
                "/admin/api-keys",
                headers=headers,
                json={"user_id": user["id"], "password": admin["password"]},
            )
        )
        try:
            await _blocked_behind(gateway.pool, await conn.fetchval("SELECT pg_backend_pid()"))
        except BaseException:
            minted.cancel()
            raise
    response = await asyncio.wait_for(minted, timeout=10)

    if ahead:
        assert response.status_code == 201, response.text
        key = response.json()["api_key"]
        assert await _expiry(gateway, key) == deadline
        assert await _serves(gateway, key)
    else:
        assert (response.status_code, _message(response)) == (409, AccountKeysExpiredError.MESSAGE)
        assert await _keys(gateway, user["id"]) == [(hash_api_key(beside), "active")]


async def test_the_owner_cannot_lift_a_key_suspension_and_resuming_does(gateway: Gateway):
    account = await _console_account(gateway)
    headers = account.headers
    await _restrict(gateway, account.user_id, status="suspended")

    # A suspended key is not the owner's to revoke, and no new key replaces it.
    revoked = await gateway.client.delete(
        f"/user/api-keys/{account.first_key[:12]}", headers=headers
    )
    created = await gateway.client.post("/user/api-keys", headers=headers)
    regenerated = await gateway.client.post(
        f"/user/api-keys/{account.first_key[:12]}/regenerate", headers=headers
    )

    assert revoked.status_code == 409
    assert (created.status_code, _message(created)) == (409, AccountKeysSuspendedError.MESSAGE)
    # Its key is not active, so there is none to regenerate.
    assert regenerated.status_code == 404

    await _restrict(gateway, account.user_id, status="active")
    status, key = await account.issue()

    assert status == 201 and key is not None
    assert await _serves(gateway, key)
    assert await _serves(gateway, account.first_key)


@pytest.mark.parametrize("by", ["organization", "administrator"])
async def test_a_suspended_account_comes_back_with_its_keys_still_suspended(
    gateway: Gateway, by: str
):
    """An organization administrator must not lift what a platform administrator did."""
    user, headers = await _signed_in(gateway, f"restrict-return-{by}@signuptest.dev")
    created = await gateway.client.post("/user/api-keys", headers=headers, json={"name": "one"})
    assert created.status_code == 201, created.text
    await _restrict(gateway, user["id"], status="suspended")

    if by == "organization":
        actor = AuditActor.user("u-restrict-org-admin", "192.0.2.20")
        organization = f"o-restrict-{secrets.token_hex(4)}"
        await gateway.store.create_organization(
            organization_id=organization, name=organization, actor=actor
        )
        try:
            await gateway.pool.execute(
                "INSERT INTO org_memberships (organization_id, user_id) VALUES ($1, $2)",
                organization,
                user["id"],
            )
            for change in (
                gateway.store.remove_organization_member,
                gateway.store.restore_organization_member,
            ):
                assert await change(organization, user["id"], actor=actor) == "updated"
        finally:
            await gateway.pool.execute("DELETE FROM orgs WHERE id = $1", organization)
    else:
        for status in ("suspended", "active"):
            changed = await gateway.client.patch(
                f"/admin/users/{user['id']}", headers=ADMIN, json={"status": status}
            )
            assert changed.status_code == 200, changed.text

    headers = await login_and_get_auth_headers(
        gateway.client, email=user["email"], password=user["password"]
    )
    refused = await gateway.client.post("/user/api-keys", headers=headers, json={"name": "two"})
    assert refused.status_code == 409, refused.text
    assert _message(refused) == AccountKeysSuspendedError.MESSAGE


async def test_archiving_its_project_does_not_lift_a_key_suspension(gateway: Gateway):
    """Archiving revokes a project's keys. With every suspended key in one project, it undid it."""
    from serving.servers.routers.projects import _SUSPENDED_KEY_HELD

    account = await _console_account(gateway)
    headers = account.headers
    project = await gateway.client.post("/user/projects", headers=headers, json={"name": "Side"})
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    side = await gateway.client.post(
        "/user/api-keys", headers=headers, json={"project_id": project_id}
    )
    assert side.status_code == 201, side.text
    revoked = await gateway.client.delete(
        f"/user/api-keys/{account.first_key[:12]}", headers=headers
    )
    assert revoked.status_code == 200, revoked.text
    await _restrict(gateway, account.user_id, status="suspended")
    before = await _keys(gateway, account.user_id)

    archived = await gateway.client.post(f"/user/projects/{project_id}/archive", headers=headers)
    created = await gateway.client.post("/user/api-keys", headers=headers)

    assert (archived.status_code, created.status_code) == (409, 409)
    assert _message(archived) == _SUSPENDED_KEY_HELD
    assert _message(created) == AccountKeysSuspendedError.MESSAGE
    assert await _keys(gateway, account.user_id) == before
    assert not await _serves(gateway, side.json()["api_key"])

    await _restrict(gateway, account.user_id, status="active")
    archived = await gateway.client.post(f"/user/projects/{project_id}/archive", headers=headers)

    assert archived.status_code == 200, archived.text
    assert archived.json()["keys_revoked"] == 1


async def test_revoking_an_expired_key_leaves_the_expiry_with_the_others(gateway: Gateway):
    """An expired key is still active, so its owner may revoke and then remove it.

    The account's other keys carry the same expiry, so it still gets no new key.
    """
    account = await _console_account(gateway)
    _, other = await account.issue()
    assert other is not None
    await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())

    for step in ("revoked", "deleted"):
        response = await gateway.client.delete(
            f"/user/api-keys/{account.first_key[:12]}", headers=account.headers
        )
        assert (response.status_code, response.json()["status"]) == (200, step)
    created = await gateway.client.post("/user/api-keys", headers=account.headers)

    assert (created.status_code, _message(created)) == (409, AccountKeysExpiredError.MESSAGE)
    assert await _keys(gateway, account.user_id) == [(hash_api_key(other), "active")]
    assert not await _serves(gateway, other)


async def test_clearing_the_key_expiry_lifts_it(gateway: Gateway):
    account = await _console_account(gateway)
    await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())
    refused = await gateway.client.post("/user/api-keys", headers=account.headers)
    assert (refused.status_code, _message(refused)) == (409, AccountKeysExpiredError.MESSAGE)

    await _restrict(gateway, account.user_id, expires_at=None)
    status, key = await account.issue()

    assert status == 201 and key is not None
    assert await _expiry(gateway, key) is None
    assert await _serves(gateway, key)
    assert await _serves(gateway, account.first_key)


async def test_a_key_made_beside_suspended_ones_is_not_given_a_new_secret(gateway: Gateway):
    """Such a key, made before this release, is neither rotated nor replaced."""
    account = await _console_account(gateway)
    _, beside = await account.issue()
    assert beside is not None
    await _restrict(gateway, account.user_id, status="suspended")
    await _set(gateway, beside, "status", "active")
    before = await _keys(gateway, account.user_id)

    response = await gateway.client.post(
        f"/user/api-keys/{beside[:12]}/regenerate", headers=account.headers
    )

    assert (response.status_code, _message(response)) == (409, AccountKeysSuspendedError.MESSAGE)
    assert await _keys(gateway, account.user_id) == before


async def test_a_regenerated_key_takes_the_accounts_expiry(gateway: Gateway):
    """A key without the expiry, made before this release, does not keep its new secret past it."""
    account = await _console_account(gateway)
    _, beside = await account.issue()
    assert beside is not None
    deadline = datetime.now(UTC) + timedelta(days=1)
    await _restrict(gateway, account.user_id, expires_at=deadline.isoformat())
    await _set(gateway, beside, "expires_at", None)

    response = await gateway.client.post(
        f"/user/api-keys/{beside[:12]}/regenerate", headers=account.headers
    )

    assert response.status_code == 200, response.text
    regenerated = response.json()["api_key"]
    assert await _expiry(gateway, regenerated) == deadline
    assert await _serves(gateway, regenerated)


@pytest.mark.parametrize("beside", [False, True], ids=["its-own", "beside"])
async def test_no_key_is_given_a_new_secret_once_the_key_expiry_has_passed(
    gateway: Gateway, beside: bool
):
    """The new secret would be expired from the start, also on a key without the expiry."""
    account = await _console_account(gateway)
    key = account.first_key
    if beside:
        _, issued = await account.issue()
        assert issued is not None
        key = issued
    await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())
    if beside:
        await _set(gateway, key, "expires_at", None)
        assert await _serves(gateway, key)
    before = await _keys(gateway, account.user_id)

    response = await gateway.client.post(
        f"/user/api-keys/{key[:12]}/regenerate", headers=account.headers
    )

    assert (response.status_code, _message(response)) == (409, AccountKeysExpiredError.MESSAGE)
    assert await _keys(gateway, account.user_id) == before


@pytest.mark.parametrize("hold", ["suspended", "expired"])
async def test_regenerating_a_key_the_account_does_not_hold_is_not_found(
    gateway: Gateway, hold: str
):
    """Which key is meant is settled before the account's keys are read: 404 as for any account."""
    account = await _console_account(gateway)
    _, gone = await account.issue()
    assert gone is not None
    revoked = await gateway.client.delete(f"/user/api-keys/{gone[:12]}", headers=account.headers)
    assert revoked.status_code == 200, revoked.text
    if hold == "suspended":
        await _restrict(gateway, account.user_id, status="suspended")
    else:
        await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())
    before = await _keys(gateway, account.user_id)

    for prefix in (gone[:12], "hyi-nosuchke"):
        response = await gateway.client.post(
            f"/user/api-keys/{prefix}/regenerate", headers=account.headers
        )
        assert response.status_code == 404, (prefix, response.text)

    assert await _keys(gateway, account.user_id) == before


async def _service_account(gw: Gateway) -> tuple[str, str, dict[str, str], str]:
    """A service account an administrator made: its id and key, their session and password."""
    admin, headers = await _administrator(gw)
    created = await gw.client.post(
        "/admin/service-accounts",
        headers=headers,
        json={"name": "Nightly evaluation", "password": admin["password"]},
    )
    assert created.status_code == 201, created.text
    return created.json()["user_id"], created.json()["api_key"], headers, admin["password"]


async def test_rotating_a_service_account_key_it_does_not_hold_is_not_found(gateway: Gateway):
    """An administrator's rotation finds the key first, as the owner's regeneration does."""
    user_id, key, headers, password = await _service_account(gateway)
    await _restrict(gateway, user_id, status="suspended")
    before = await _keys(gateway, user_id)

    # Its only key is suspended, so it holds no active key at all.
    for prefix in ("hyi-nosuchke", key[:12]):
        response = await gateway.client.post(
            f"/admin/service-accounts/{user_id}/rotate-key",
            headers=headers,
            json={"key_prefix": prefix, "password": password},
        )
        assert response.status_code == 404, (prefix, response.text)

    assert await _keys(gateway, user_id) == before


async def test_no_service_account_key_is_given_a_new_secret_once_its_key_expiry_has_passed(
    gateway: Gateway,
):
    """An administrator's rotation answers as the owner's regeneration does."""
    user_id, key, headers, password = await _service_account(gateway)
    await _restrict(gateway, user_id, expires_at=_passed().isoformat())
    before = await _keys(gateway, user_id)
    path = f"/admin/service-accounts/{user_id}/rotate-key"

    missing = await gateway.client.post(
        path, headers=headers, json={"key_prefix": "hyi-nosuchke", "password": password}
    )
    named = await gateway.client.post(
        path, headers=headers, json={"key_prefix": key[:12], "password": password}
    )

    assert missing.status_code == 404, missing.text
    assert (named.status_code, _message(named)) == (409, AccountKeysExpiredError.MESSAGE)
    assert await _keys(gateway, user_id) == before


# --- the restriction is the account's, not its key rows' ---------------------
#
# Each way below revokes the account's keys without an administrator lifting
# what they put on them. The restriction used to live on those rows only, so the
# next key was free of it.


async def _revoke_every_key(gw: Gateway, account: Account) -> None:
    """The owner revokes each of the account's active keys in the console."""
    for prefix in await gw.pool.fetch(
        "SELECT key_prefix FROM api_keys WHERE user_id = $1 AND status = 'active'", account.user_id
    ):
        response = await gw.client.delete(
            f"/user/api-keys/{prefix['key_prefix']}", headers=account.headers
        )
        assert (response.status_code, response.json()["status"]) == (200, "revoked")


async def _archive_the_only_project_with_a_key(gw: Gateway, account: Account) -> None:
    project = await gw.client.post("/user/projects", headers=account.headers, json={"name": "Side"})
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    await gw.pool.execute(
        "UPDATE api_keys SET project_id = $2 WHERE user_id = $1", account.user_id, project_id
    )
    archived = await gw.client.post(f"/user/projects/{project_id}/archive", headers=account.headers)
    assert archived.status_code == 200, archived.text
    assert archived.json()["keys_revoked"] == 1


_ORG_ADMIN = AuditActor.user("u-restrict-org-admin", "192.0.2.20")


@asynccontextmanager
async def _organization_of(gw: Gateway, user_id: str) -> AsyncIterator[str]:
    """An organization with *user_id* as its member, gone afterwards."""
    organization_id = f"o-restrict-{secrets.token_hex(4)}"
    created = await gw.store.create_organization(
        organization_id=organization_id, name=organization_id, actor=_ORG_ADMIN
    )
    assert created == ("created", 0)
    try:
        # Not through a connection, whose members lose their passwords.
        await gw.pool.execute(
            "INSERT INTO org_memberships (organization_id, user_id) VALUES ($1, $2)",
            organization_id,
            user_id,
        )
        yield organization_id
    finally:
        await gw.pool.execute("DELETE FROM orgs WHERE id = $1", organization_id)


async def _organization_revokes_the_key(gw: Gateway, account: Account) -> None:
    key_id = await gw.pool.fetchval(
        "SELECT id FROM api_keys WHERE user_id = $1 AND status = 'active'", account.user_id
    )
    async with _organization_of(gw, account.user_id) as organization_id:
        outcome, _ = await gw.store.revoke_organization_member_key(
            organization_id, account.user_id, key_id, actor=_ORG_ADMIN
        )
    assert outcome == "updated"


async def _organization_removes_and_restores(gw: Gateway, account: Account) -> None:
    async with _organization_of(gw, account.user_id) as organization_id:
        for change in (
            gw.store.remove_organization_member,
            gw.store.restore_organization_member,
        ):
            assert await change(organization_id, account.user_id, actor=_ORG_ADMIN) == "updated"


async def _account_suspended_and_reactivated(gw: Gateway, account: Account) -> None:
    for status in ("suspended", "active"):
        response = await gw.client.patch(
            f"/admin/users/{account.user_id}", headers=ADMIN, json={"status": status}
        )
        assert response.status_code == 200, response.text


#: The ways to lose every key that leave an administrator's restriction standing.
_REVOCATIONS = {
    "owner": _revoke_every_key,
    "archive": _archive_the_only_project_with_a_key,
    "organization-key": _organization_revokes_the_key,
    "organization-removal": _organization_removes_and_restores,
    "account-suspension": _account_suspended_and_reactivated,
}


async def _next_key(gw: Gateway, account: Account) -> tuple[int, dict[str, Any]]:
    """Ask for one more key in the console, signed in anew: a removal ends the session."""
    email = await gw.pool.fetchval("SELECT email FROM users WHERE id = $1", account.user_id)
    headers = await login_and_get_auth_headers(gw.client, email=email, password=account.password)
    response = await gw.client.post("/user/api-keys", headers=headers, json={"name": "next"})
    return response.status_code, response.json()


@pytest.mark.parametrize("way", list(_REVOCATIONS))
async def test_revoking_every_key_leaves_an_expiry_still_ahead(gateway: Gateway, way: str):
    """The key made next expires when an administrator said the account's keys do."""
    account = await _console_account(gateway)
    deadline = datetime.now(UTC) + timedelta(days=1)
    await _restrict(gateway, account.user_id, expires_at=deadline.isoformat())

    await _REVOCATIONS[way](gateway, account)
    assert not await _serves(gateway, account.first_key)
    status, body = await _next_key(gateway, account)

    assert status == 201, body
    assert await _expiry(gateway, body["api_key"]) == deadline


@pytest.mark.parametrize("way", list(_REVOCATIONS))
async def test_revoking_every_key_does_not_lift_an_expiry_that_has_passed(
    gateway: Gateway, way: str
):
    account = await _console_account(gateway)
    await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())

    await _REVOCATIONS[way](gateway, account)
    before = await _keys(gateway, account.user_id)
    status, body = await _next_key(gateway, account)

    assert status == 409, body
    assert body["error"]["message"] == AccountKeysExpiredError.MESSAGE
    assert await _keys(gateway, account.user_id) == before


@pytest.mark.parametrize("lift", ["edit", "revoke", "hard-delete"])
@pytest.mark.parametrize("hold", ["suspended", "expired"])
async def test_an_administrator_releases_an_account_that_has_no_active_key(
    gateway: Gateway, hold: str, lift: str
):
    """An expiry has no key left to write to then: the record itself is what is lifted."""
    account = await _console_account(gateway)
    fields = {"status": "suspended"} if hold == "suspended" else {"expires_at": _passed()}
    await gateway.store.update_key(account.user_id, **fields)
    await _organization_removes_and_restores(gateway, account)
    path = f"/admin/api-keys/{account.user_id}"
    shown = (await gateway.client.get(path, headers=ADMIN)).json()
    assert shown["status"] == ("suspended" if hold == "suspended" else "revoked")
    assert shown["account_keys_suspended"] is (hold == "suspended")
    assert (shown["account_keys_expire_at"] is not None) is (hold == "expired")

    if lift == "edit":
        await _restrict(
            gateway,
            account.user_id,
            **({"status": "active"} if hold == "suspended" else {"expires_at": None}),
        )
    else:
        released = await gateway.client.delete(
            path, headers=ADMIN, params={"hard_delete": lift == "hard-delete"}
        )
        assert released.status_code == 200, released.text
    status, body = await _next_key(gateway, account)

    assert status == 201, body
    assert await _expiry(gateway, body["api_key"]) is None
    assert await _serves(gateway, body["api_key"])
    # Resuming brings a suspended key back; a revoked one stays revoked.
    resumed = hold == "suspended" and lift == "edit"
    assert await _serves(gateway, account.first_key) is resumed


async def test_lifting_one_restriction_leaves_the_other(gateway: Gateway):
    account = await _console_account(gateway)
    deadline = datetime.now(UTC) + timedelta(days=1)
    await _restrict(gateway, account.user_id, status="suspended", expires_at=deadline.isoformat())
    await _organization_removes_and_restores(gateway, account)

    await _restrict(gateway, account.user_id, status="active")
    status, body = await _next_key(gateway, account)

    assert status == 201, body
    assert await _expiry(gateway, body["api_key"]) == deadline


async def test_only_a_restriction_is_written_to_an_account_without_a_live_key(gateway: Gateway):
    """A field that belongs to a key is refused as before, and so is a new restriction."""
    account = await _console_account(gateway)
    path = f"/admin/api-keys/{account.user_id}"
    await _revoke_every_key(gateway, account)
    unrestricted = await gateway.client.patch(path, headers=ADMIN, json={"status": "active"})
    assert unrestricted.status_code == 409, unrestricted.text

    await gateway.store.update_key(account.user_id, expires_at=_passed())
    mixed = await gateway.client.patch(
        path, headers=ADMIN, json={"expires_at": None, "notes": "back"}
    )
    status, _ = await _next_key(gateway, account)

    assert (mixed.status_code, status) == (409, 409)


async def _old_admin_hard_delete(gw: Gateway, user_id: str) -> None:
    """The previous release deletes the keys and counters, unaware of account_key_terms."""
    async with gw.pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM api_keys WHERE user_id = $1", user_id)
        await conn.execute("DELETE FROM api_key_daily_cost WHERE user_id = $1", user_id)


@pytest.mark.parametrize("action", ["update_key", "revoke_key", "hard_delete_key"])
async def test_an_administrator_can_release_terms_after_an_old_hard_delete(
    gateway: Gateway, action: str
):
    account = await _console_account(gateway)
    uid = account.user_id
    await gateway.store.update_key(uid, quota_daily_cost_usd=5, quota_monthly_cost_usd=20)
    # The old release writes only the key: the migration's trigger records its expiry.
    await _set(gateway, account.first_key, "expires_at", _passed())
    await _old_admin_hard_delete(gateway, uid)
    path = f"/admin/api-keys/{uid}"
    assert (await gateway.client.get(path, headers=ADMIN)).status_code == 404
    assert await account.issue() == (409, None)

    if action == "update_key":
        released = await gateway.client.patch(path, headers=ADMIN, json={"expires_at": None})
    else:
        released = await gateway.client.delete(
            path, headers=ADMIN, params={"hard_delete": action == "hard_delete_key"}
        )
    assert released.status_code == 200, released.text
    assert await _keys(gateway, uid) == []
    # Neither an empty terms record (PATCH) nor an absent one (DELETE) is a target.
    missing = await gateway.client.patch(path, headers=ADMIN, json={"status": "suspended"})
    assert missing.status_code == 404, missing.text
    assert (await gateway.client.delete(path, headers=ADMIN)).status_code == 404
    actions = await gateway.pool.fetch(
        "SELECT action, actor_type FROM admin_audit_log WHERE target_user_id = $1 "
        "AND action IN ('update_key', 'revoke_key', 'hard_delete_key') AND success",
        uid,
    )
    assert [tuple(row) for row in actions] == [(action, "admin_token")]
    status, key = await account.issue()
    assert status == 201 and key is not None
    assert await _expiry(gateway, key) is None
    quota = await gateway.pool.fetchrow(
        "SELECT quota_daily_cost_usd, quota_monthly_cost_usd FROM api_keys WHERE user_id = $1", uid
    )
    assert tuple(quota) == (5, 20)


async def test_keyless_terms_require_an_administrator_and_refuse_quota_changes(gateway: Gateway):
    account = await _console_account(gateway)
    await _set(gateway, account.first_key, "expires_at", _passed())
    await _old_admin_hard_delete(gateway, account.user_id)
    path = f"/admin/api-keys/{account.user_id}"
    for headers, expected in (({}, 401), (account.headers, 403)):
        edit = await gateway.client.patch(path, headers=headers, json={"expires_at": None})
        remove = await gateway.client.delete(path, headers=headers, params={"hard_delete": True})
        assert (edit.status_code, remove.status_code) == (expected, expected)

    mixed = await gateway.client.patch(
        path, headers=ADMIN, json={"expires_at": None, "quota_daily_cost_usd": 1}
    )
    assert mixed.status_code == 409, mixed.text
    assert await account.issue() == (409, None)
    assert await _keys(gateway, account.user_id) == []


async def test_keyless_changes_keep_the_other_term_and_find_a_future_expiry(gateway: Gateway):
    account = await _console_account(gateway)
    uid = account.user_id
    await gateway.store.update_key(uid, status="suspended", expires_at=_passed())
    await _old_admin_hard_delete(gateway, uid)

    deadline = datetime.now(UTC) + timedelta(days=1)
    await _restrict(gateway, uid, expires_at=deadline.isoformat())
    assert await account.issue() == (409, None)
    await _restrict(gateway, uid, status="active")
    # The future expiry alone is still a target, even though it does not block issuance.
    later = deadline + timedelta(days=1)
    await _restrict(gateway, uid, expires_at=later.isoformat())
    status, key = await account.issue()
    assert status == 201 and key is not None
    assert await _expiry(gateway, key) == later


async def test_concurrent_releases_of_keyless_terms_have_only_one_target(gateway: Gateway):
    account = await _console_account(gateway)
    await _set(gateway, account.first_key, "expires_at", _passed())
    await _old_admin_hard_delete(gateway, account.user_id)
    path = f"/admin/api-keys/{account.user_id}"
    responses = await asyncio.gather(
        gateway.client.patch(path, headers=ADMIN, json={"expires_at": None}),
        gateway.client.delete(path, headers=ADMIN),
    )
    assert sorted(response.status_code for response in responses) == [200, 404]


@pytest.mark.parametrize("quota", [False, True], ids=["no-quota", "recorded-quota"])
async def test_the_last_revoked_key_of_a_restricted_account_is_not_removed(
    gateway: Gateway, quota: bool
):
    """Keep just the last row for the administrator's detail view, not the entire history."""
    account = await _console_account(gateway)
    _, other = await account.issue()
    assert other is not None
    if quota:
        await gateway.store.update_key(account.user_id, quota_daily_cost_usd=5)
    else:
        await gateway.pool.execute("DELETE FROM account_quotas WHERE user_id = $1", account.user_id)
    await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())
    path = f"/user/api-keys/{account.first_key[:12]}"
    await _revoke_every_key(gateway, account)

    redundant = await gateway.client.delete(f"/user/api-keys/{other[:12]}", headers=account.headers)
    assert redundant.status_code == 200, redundant.text
    assert redundant.json()["status"] == "deleted"
    kept = await gateway.client.delete(path, headers=account.headers)
    assert kept.status_code == 409, kept.text
    assert await _keys(gateway, account.user_id) == [(hash_api_key(account.first_key), "revoked")]
    assert await account.issue() == (409, None)
    await _restrict(gateway, account.user_id, expires_at=None)
    removed = await gateway.client.delete(path, headers=account.headers)

    assert (removed.status_code, removed.json()["status"]) == (200, "deleted")


async def test_another_revoked_key_does_not_replace_a_key_only_quota(gateway: Gateway):
    account = await _console_account(gateway)
    _, limited = await account.issue()
    assert limited is not None
    await gateway.pool.execute("DELETE FROM account_quotas WHERE user_id = $1", account.user_id)
    await _set(gateway, limited, "quota_monthly_cost_usd", 20)
    await _restrict(gateway, account.user_id, expires_at=_passed().isoformat())
    await _revoke_every_key(gateway, account)

    path = f"/user/api-keys/{limited[:12]}"
    assert (await gateway.client.delete(path, headers=account.headers)).status_code == 409
    await _restrict(gateway, account.user_id, expires_at=None)
    assert (await gateway.client.delete(path, headers=account.headers)).status_code == 409
    status, key = await account.issue()
    assert status == 201 and key is not None
    monthly = await gateway.pool.fetchval(
        "SELECT quota_monthly_cost_usd FROM api_keys WHERE key_hash = $1", hash_api_key(key)
    )
    assert monthly == 20
