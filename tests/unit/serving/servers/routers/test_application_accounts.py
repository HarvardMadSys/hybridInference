"""Application accounts: an application's server gets a key on an account it had made."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import UTC, datetime
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from serving.auth.mail_links import hash_opening_token
from serving.config.settings import get_settings
from serving.exceptions import (
    AccountKeysExpiredError,
    APIKeyLimitReachedError,
    ApplicationAccountLimitReachedError,
    KeyOwnerSuspendedError,
)
from serving.reserved_models import ENV_APPLICATION_SECRETS, SECRET_HEADER
from serving.servers.deps import get_operational_store
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import (
    application_accounts as router_module,
    key_authorization,
    user_routes,
)
from serving.utils import identity_keys, identity_tokens, key_exchange_rate_limit
from serving.utils.application_accounts import (
    DEFAULT_ACCOUNTS_PER_HOUR,
    ENV_ACCOUNT_APPLICATIONS,
    ENV_ACCOUNTS_PER_HOUR,
    accounts_per_hour,
    handle_hash,
    new_login_name,
    valid_handle,
    validate_account_applications_setting,
)
from serving.utils.key_authorization import ENV_CALLBACKS
from serving.utils.request_ip import ClientIpInfo

APP = "agents.example.org"
#: Drawn per run: a fixed value here would read as a committed credential.
SECRET = secrets.token_hex(32)
OTHER_APP = "other.example.org"
OTHER_SECRET = secrets.token_hex(32)
HANDLE = "h" * 43
OTHER_HANDLE = "k" * 43

#: The login names the gateway accepts (``idx_users_login_name`` and sign-up's rule).
LOGIN_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    """One application may have accounts made; another has a secret but may not."""
    monkeypatch.setenv(ENV_ACCOUNT_APPLICATIONS, f" {APP} , ,")
    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{APP}={SECRET},{OTHER_APP}={OTHER_SECRET}")
    monkeypatch.delenv(ENV_ACCOUNTS_PER_HOUR, raising=False)
    key_exchange_rate_limit.reset_key_exchange_rate_limit_state()
    yield
    key_exchange_rate_limit.reset_key_exchange_rate_limit_state()


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handle",
    ["a" * 32, "Z" * 128, "abc-DEF_123" * 4],
)
def test_a_handle_is_32_to_128_url_safe_characters(handle: str) -> None:
    assert valid_handle(handle)


@pytest.mark.parametrize(
    "handle",
    [
        None,
        "a" * 31,
        "a" * 129,
        "a" * 40 + "=",
        "a" * 40 + "\n",
        "é" * 40,
        12345678901234567890123456789012345,
    ],
)
def test_anything_else_is_not_a_handle(handle: object) -> None:
    assert not valid_handle(handle)


def test_only_the_handles_sha256_is_kept() -> None:
    assert handle_hash(HANDLE) == hashlib.sha256(HANDLE.encode()).hexdigest()
    assert HANDLE not in handle_hash(HANDLE)


def test_a_made_login_name_is_one_sign_up_would_accept_and_never_repeats() -> None:
    names = {new_login_name() for _ in range(200)}
    assert len(names) == 200
    for name in names:
        assert name.startswith("app-")
        assert LOGIN_NAME.fullmatch(name), name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, DEFAULT_ACCOUNTS_PER_HOUR),
        ("many", DEFAULT_ACCOUNTS_PER_HOUR),
        (" 5 ", 5),
        ("0", 0),
        ("-3", 0),
    ],
)
def test_the_hourly_limit_reads_its_setting(monkeypatch, raw, expected) -> None:
    if raw is None:
        monkeypatch.delenv(ENV_ACCOUNTS_PER_HOUR, raising=False)
    else:
        monkeypatch.setenv(ENV_ACCOUNTS_PER_HOUR, raw)
    assert accounts_per_hour() == expected


def test_the_setting_takes_applications_as_their_secrets_name_them() -> None:
    validate_account_applications_setting("")
    validate_account_applications_setting(f"{APP}, Other.Example.Org ,localhost:3000")


@pytest.mark.parametrize(
    "raw",
    [
        f"https://{APP}",
        f"{APP}/callback",
        "agents example.org",
        f"{APP}, user@{APP}",
    ],
)
def test_the_setting_refuses_an_entry_that_could_never_match(raw: str) -> None:
    with pytest.raises(ValueError, match="entry"):
        validate_account_applications_setting(raw)


# ---------------------------------------------------------------------------
# The endpoint
# ---------------------------------------------------------------------------


class FakeStore:
    """Bindings, accounts and keys, with the hourly limit and the key ceiling."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.bindings: dict[tuple[str, str], str] = {}
        self.made: list[str] = []
        self.keys: list[dict[str, Any]] = []
        self.suspended_organizations: dict[str, dict[str, Any]] = {}
        self.fresh_reads: list[bool] = []
        self.audit_rows: list[dict[str, Any]] = []
        self.reset_links: dict[str, str] = {}
        self.unlinked: list[tuple[str, str]] = []

    async def application_account_user(self, *, application: str, handle_hash: str) -> str | None:
        return self.bindings.get((application, handle_hash))

    async def create_application_account(
        self,
        *,
        application: str,
        handle_hash: str,
        user_id: str,
        login_name: str,
        user_name: str,
        per_hour: int,
    ) -> tuple[str, bool]:
        bound = self.bindings.get((application, handle_hash))
        if bound is not None:
            return bound, False
        if self.made.count(application) >= per_hour:
            raise ApplicationAccountLimitReachedError(per_hour)
        self.users[user_id] = {
            "id": user_id,
            "email": None,
            "email_verified": False,
            "login_name": login_name,
            "user_name": user_name,
            "role": "free",
            "status": "active",
            "signup_consent": "none",
        }
        self.bindings[(application, handle_hash)] = user_id
        self.made.append(application)
        return user_id, True

    async def unopened_application_account(
        self, *, application: str, handle_hash: str
    ) -> str | None:
        user_id = self.bindings.get((application, handle_hash))
        return user_id if user_id and not self.users[user_id].get("email") else None

    async def create_reset_token(self, *, token_hash: str, user_id: str, expires_at: Any) -> None:
        self.reset_links[token_hash] = user_id

    async def unlink_application_account(self, *, application: str, handle_hash: str) -> None:
        self.unlinked.append((application, handle_hash))

    async def link_application_account(
        self, *, application: str, handle_hash: str, user_id: str
    ) -> str | None:
        previous = self.bindings.get((application, handle_hash))
        self.bindings = {
            key: bound
            for key, bound in self.bindings.items()
            if key[0] != application or bound != user_id
        }
        self.bindings[(application, handle_hash)] = user_id
        return previous

    async def revoke_older_application_keys(
        self, *, user_id: str, application: str, newer_than: int, oldest: int = 0
    ) -> int:
        revoked = 0
        for key in self.keys:
            metadata = json.loads(key["metadata"] or "{}")
            if (
                key["user_id"] == user_id
                and key["status"] == "active"
                and oldest <= key["id"] < newer_than
                and metadata.get("created_by") == "api_key_authorization"
                and metadata.get("callback_host") == application
            ):
                key["status"] = "revoked"
                revoked += 1
        return revoked

    async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        return self.users.get(user_id)

    async def get_suspended_organization(
        self, user_id: str, *, fresh: bool = False
    ) -> dict[str, Any] | None:
        self.fresh_reads.append(fresh)
        return self.suspended_organizations.get(user_id)

    async def get_default_project(self, user_id: str) -> dict[str, Any] | None:
        return {"id": f"proj-{user_id}", "name": "Default"} if user_id in self.users else None

    async def get_project(self, user_id: str, project_id: str) -> dict[str, Any] | None:
        return None

    def active(self, user_id: str) -> list[dict[str, Any]]:
        return [k for k in self.keys if k["user_id"] == user_id and k["status"] == "active"]

    async def create_key(self, **kwargs: Any) -> dict[str, Any]:
        if len(self.active(kwargs["user_id"])) >= kwargs["max_active_keys"]:
            raise APIKeyLimitReachedError(kwargs["max_active_keys"])
        row = {**kwargs, "id": len(self.keys) + 1, "status": "active"}
        self.keys.append(row)
        return {"id": row["id"], "created_at": datetime.now(UTC)}

    async def log_admin_action(self, **kwargs: Any) -> None:
        self.audit_rows.append(kwargs)


#: An account that signed up here, which no handle may ever reach.
MEMBER = {
    "id": "user_member",
    "email": "owner@example.org",
    "email_verified": True,
    "login_name": "owner",
    "role": "pro",
    "status": "active",
}


@pytest.fixture
def store() -> FakeStore:
    fake = FakeStore()
    fake.users[MEMBER["id"]] = dict(MEMBER)
    return fake


@pytest.fixture
def client(monkeypatch, store: FakeStore) -> TestClient:
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    get_settings.cache_clear()
    app = FastAPI()
    app.include_router(router_module.router)
    install_error_handlers(app)
    app.dependency_overrides[get_operational_store] = lambda: store
    yield TestClient(app)
    get_settings.cache_clear()


def _ask(
    client: TestClient,
    *,
    application: Any = APP,
    handle: Any = HANDLE,
    secret: str | None = SECRET,
    body: dict[str, Any] | None = None,
) -> Any:
    headers = {SECRET_HEADER: secret} if secret is not None else {}
    payload = body if body is not None else {"application": application, "handle": handle}
    return client.post("/v1/auth/application-accounts", json=payload, headers=headers)


def _bound(store: FakeStore, handle: str = HANDLE, application: str = APP) -> str:
    return store.bindings[(application, handle_hash(handle))]


def test_a_new_handle_gets_an_account_and_a_key_on_it(client, store) -> None:
    response = _ask(client)

    assert response.status_code == 200, response.text
    assert set(response.json()) == {"key"}
    key = response.json()["key"]
    assert key.startswith("hyi-")
    assert response.headers["cache-control"] == "no-store"

    user_id = _bound(store)
    account = store.users[user_id]
    # Nobody signs in to it: no email, password or phone; a login name keeps
    # its keys working, as a service account's do.
    assert account["email"] is None
    assert account["login_name"].startswith("app-")
    assert account["user_name"] == APP
    assert account["status"] == "active"

    (created,) = store.keys
    # The same kind of key as one from the consent page, so it reaches the
    # models reserved for the application.
    assert created["user_id"] == created["account_id"] == user_id
    assert created["project_id"] == f"proj-{user_id}"
    assert created["inherit_account_quota"] is True
    assert created["max_active_keys"] == user_routes.MAX_ACTIVE_API_KEYS_PER_ACCOUNT
    assert created["key_prefix"] == key[:12]
    assert created["name"] == APP
    assert created["notes"] == f"Created for an account {APP} made"
    assert json.loads(created["metadata"]) == {
        "created_by": "api_key_authorization",
        "callback_host": APP,
    }

    (row,) = store.audit_rows
    assert row["action"] == "create_key"
    assert row["details"] == {
        "actor": "application_account",
        "key_prefix": created["key_prefix"],
        "callback_host": APP,
        "account_made": True,
        "keys_revoked": 0,
    }
    assert key not in json.dumps(row["details"])
    assert HANDLE not in json.dumps(row, default=str)


def test_the_same_handle_comes_back_to_its_account_holding_only_the_newest_key(
    client, store
) -> None:
    first = _ask(client).json()["key"]
    second = _ask(client).json()["key"]

    assert first != second
    user_id = _bound(store)
    assert len(store.users) == 2, "one account made, beside the member's"
    assert [k["key_prefix"] for k in store.active(user_id)] == [second[:12]]
    assert [k["status"] for k in store.keys] == ["revoked", "active"]
    assert store.audit_rows[1]["details"]["account_made"] is False
    assert store.audit_rows[1]["details"]["keys_revoked"] == 1


def test_each_handle_is_its_own_account_and_never_an_existing_one(client, store) -> None:
    assert _ask(client).status_code == 200
    assert _ask(client, handle=OTHER_HANDLE).status_code == 200

    first, second = _bound(store), _bound(store, OTHER_HANDLE)
    assert len({first, second, MEMBER["id"]}) == 3
    # The member who signed up here is never reached, whatever matches them.
    assert store.active(MEMBER["id"]) == []
    for handle in (MEMBER["email"], MEMBER["login_name"], MEMBER["id"]):
        assert not valid_handle(handle)


def test_the_handle_itself_is_never_stored(client, store) -> None:
    assert _ask(client).status_code == 200
    kept = json.dumps(
        {"bindings": list(store.bindings), "users": store.users, "keys": store.keys},
        default=str,
    )
    assert HANDLE not in kept
    assert handle_hash(HANDLE) in kept


def test_the_application_is_named_case_insensitively(client, store) -> None:
    assert _ask(client, application="  Agents.Example.ORG ").status_code == 200
    assert _bound(store)


@pytest.mark.parametrize(
    "case",
    [
        {"secret": None},
        {"secret": SECRET[:-1]},
        {"secret": OTHER_SECRET},
        # An application with a secret that may not have accounts made.
        {"application": OTHER_APP, "secret": OTHER_SECRET},
        {"application": "unknown.example.org"},
        {"body": {"handle": HANDLE}},
    ],
)
def test_an_application_not_allowed_or_a_wrong_secret_gets_one_answer(client, store, case) -> None:
    response = _ask(client, **case)

    assert response.status_code == 401
    assert response.json() == {
        "error": "invalid_client",
        "error_description": "The application is not allowed here, or its secret is wrong.",
    }
    assert response.headers["cache-control"] == "no-store"
    assert store.bindings == {}
    assert store.keys == []


@pytest.mark.parametrize("handle", [None, "a" * 31])
def test_a_malformed_handle_is_refused_after_the_secret(client, store, monkeypatch, handle) -> None:
    monkeypatch.setattr(key_exchange_rate_limit, "FAILURES_PER_HOUR", 1)
    _from(monkeypatch, "203.0.113.7")
    response = _ask(client, handle=handle)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert store.bindings == {}
    # A malformed handle from the application itself is not a guess at a
    # secret, so it is not counted against the address.
    assert _ask(client).status_code == 200


def test_a_missing_handle_is_an_oauth_invalid_request(client) -> None:
    response = _ask(client, body={"application": APP})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_with_no_application_listed_nothing_is_offered(client, store, monkeypatch) -> None:
    monkeypatch.setenv(ENV_ACCOUNT_APPLICATIONS, " , ")
    response = _ask(client)
    assert response.status_code == 404
    assert response.json()["error"] == "not_configured"
    assert store.bindings == {}


def test_without_a_database_nothing_is_offered(client) -> None:
    client.app.dependency_overrides[get_operational_store] = lambda: None
    response = _ask(client)
    assert response.status_code == 404
    assert response.json()["error"] == "not_configured"


def test_an_account_that_may_not_create_keys_gets_none(client, store) -> None:
    assert _ask(client).status_code == 200
    store.users[_bound(store)]["status"] = "suspended"

    response = _ask(client)

    assert response.status_code == 403
    assert response.json()["error"] == "access_denied"
    assert len(store.keys) == 1, "no new key"
    # Still the same account: a suspended handle never gets a fresh one.
    assert len(store.users) == 2


def test_a_member_of_a_suspended_organization_gets_no_key(client, store) -> None:
    assert _ask(client).status_code == 200
    store.suspended_organizations[_bound(store)] = {
        "organization_id": "o-campus",
        "organization_name": "Campus",
    }
    response = _ask(client)
    assert response.status_code == 403
    assert response.json()["error"] == "access_denied"
    # Read without the cache: another process's answer can be a minute old.
    assert store.fresh_reads == [True, True]


def test_an_account_suspended_while_its_key_waits_for_the_lock_gets_none(client, store) -> None:
    async def create_key(**kwargs: Any) -> dict[str, Any]:
        raise KeyOwnerSuspendedError

    store.create_key = create_key
    response = _ask(client)
    assert response.status_code == 403
    assert response.json()["error"] == "access_denied"


def test_an_account_whose_keys_have_expired_gets_none_and_keeps_its_key(client, store) -> None:
    """The new key would be expired from the start; the one it would replace stays as it is."""
    assert _ask(client).status_code == 200
    before = [dict(key) for key in store.keys]

    async def create_key(**kwargs: Any) -> dict[str, Any]:
        raise AccountKeysExpiredError

    store.create_key = create_key
    response = _ask(client)

    assert response.status_code == 403
    assert response.json()["error"] == "access_denied"
    assert store.keys == before


def test_a_key_made_while_the_owner_disconnects_the_application_does_not_stay(
    client, store, monkeypatch
) -> None:
    _ask(client)
    owner = _bound(store)
    create_key = store.create_key

    async def disconnected_meanwhile(**kwargs: Any) -> dict[str, Any]:
        # Linked to another handle, which got its key first.
        store.bindings = {(APP, handle_hash(OTHER_HANDLE)): owner}
        for key in store.active(owner):
            key["status"] = "revoked"
        await create_key(**{**kwargs, "name": "the other handle's"})
        return await create_key(**kwargs)

    monkeypatch.setattr(store, "create_key", disconnected_meanwhile)
    response = _ask(client)

    assert response.status_code == 409
    assert response.json()["error"] == "account_changed"
    assert [key["name"] for key in store.active(owner)] == ["the other handle's"]
    assert store.audit_rows[-1]["details"]["account_changed"] is True


def test_the_key_ceiling_applies(client, store, monkeypatch) -> None:
    monkeypatch.setattr(user_routes, "MAX_ACTIVE_API_KEYS_PER_ACCOUNT", 1)
    assert _ask(client).status_code == 200
    # Another key on the account, made some other way, fills the ceiling.
    store.keys[0]["metadata"] = None

    response = _ask(client)

    assert response.status_code == 409
    assert response.json()["error"] == "key_limit_reached"
    assert len(store.keys) == 1


def test_an_application_makes_at_most_its_hourly_accounts(client, store, monkeypatch) -> None:
    monkeypatch.setenv(ENV_ACCOUNTS_PER_HOUR, "1")
    assert _ask(client).status_code == 200

    refused = _ask(client, handle=OTHER_HANDLE)

    assert refused.status_code == 429
    assert refused.json()["error"] == "account_limit_reached"
    assert refused.headers["retry-after"] == "3600"
    assert (APP, handle_hash(OTHER_HANDLE)) not in store.bindings
    # An account it made still gets keys past the limit.
    assert _ask(client).status_code == 200


def test_a_limit_of_zero_makes_no_account(client, store, monkeypatch) -> None:
    monkeypatch.setenv(ENV_ACCOUNTS_PER_HOUR, "0")
    assert _ask(client).json()["error"] == "account_limit_reached"
    assert store.users == {MEMBER["id"]: MEMBER}


# --- rate limit ---------------------------------------------------------------


def _from(monkeypatch, address: str, *, resolved: bool = True) -> None:
    info = ClientIpInfo(
        client_ip=address if resolved else "unknown",
        peer_ip=address,
        source="peer",
        trusted_proxy_headers=False,
        resolved=resolved,
    )
    monkeypatch.setattr(router_module, "get_client_ip_info", lambda request: info)


def test_wrong_secrets_are_limited_per_address(client, store, monkeypatch) -> None:
    monkeypatch.setattr(key_exchange_rate_limit, "FAILURES_PER_HOUR", 3)
    _from(monkeypatch, "203.0.113.7")
    for _ in range(3):
        assert _ask(client, secret="guess" * 8).status_code == 401

    limited = _ask(client)
    assert limited.status_code == 429
    assert limited.json()["error"] == "rate_limited"
    assert limited.headers["retry-after"] == "3600"
    assert store.bindings == {}

    # Refused before anything was looked at: the application works from elsewhere.
    _from(monkeypatch, "198.51.100.9")
    assert _ask(client).status_code == 200


def test_failed_key_exchanges_do_not_refuse_the_application(client, monkeypatch) -> None:
    """Its users' failed exchanges come from the same address, and are counted apart."""
    monkeypatch.setattr(key_exchange_rate_limit, "FAILURES_PER_HOUR", 1)
    monkeypatch.setenv(ENV_CALLBACKS, f"https://{APP}/callback")
    client.app.include_router(key_authorization.router)
    _from(monkeypatch, "203.0.113.7")
    monkeypatch.setattr(key_authorization, "get_client_ip_info", router_module.get_client_ip_info)
    for status_code in (400, 429):
        assert client.post("/v1/auth/keys", json={}).status_code == status_code

    assert _ask(client).status_code == 200


def test_successful_requests_are_not_counted(client, monkeypatch) -> None:
    monkeypatch.setattr(key_exchange_rate_limit, "FAILURES_PER_HOUR", 1)
    _from(monkeypatch, "203.0.113.7")
    for _ in range(3):
        assert _ask(client).status_code == 200


# ---------------------------------------------------------------------------
# Linking an account its owner already has
# ---------------------------------------------------------------------------


@pytest.fixture
def signs_in(monkeypatch) -> None:
    """The application also signs people in here, as the client ``cloud-agent``."""
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    identity_keys.reset_cache()
    monkeypatch.setenv(identity_keys.ENV_PRIVATE_KEY, pem.decode())
    monkeypatch.setenv(identity_tokens.ENV_ISSUER, "https://gateway.example.org")
    monkeypatch.setenv(identity_tokens.ENV_ALLOWED_REDIRECTS, f"https://{APP}/sign-in/provider")
    yield
    identity_keys.reset_cache()


def _token(
    user_id: str = MEMBER["id"], scope: str | None = "api_key", application: str = APP
) -> str:
    return identity_tokens.mint_identity_token(
        user_id=user_id, scope=scope, redirect_uri=f"https://{application}/sign-in/provider"
    )


def _link(
    client: TestClient, token: str | None, *, handle: str = HANDLE, secret: str = SECRET
) -> Any:
    return client.post(
        "/v1/auth/application-accounts/link",
        json={"application": APP, "handle": handle, "identity_token": token},
        headers={SECRET_HEADER: secret},
    )


def test_a_key_answer_names_the_account_where_the_application_signs_in(
    client, store, signs_in
) -> None:
    token = _ask(client).json()["identity_token"]
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["sub"] == _bound(store)
    assert claims["aud"] == identity_tokens.CLOUD_AGENT_CLIENT_ID
    # Naming the account allows nothing: it cannot be used to link it.
    assert "scope" not in claims
    assert _link(client, token, handle=OTHER_HANDLE).status_code == 400


def test_a_linked_handle_gets_its_keys_on_the_owners_account(client, store, signs_in) -> None:
    _ask(client)
    made = _bound(store)

    response = _link(client, _token())

    assert response.status_code == 200, response.text
    assert response.json() == {"linked": True}
    assert response.headers["cache-control"] == "no-store"
    assert _bound(store) == MEMBER["id"]
    assert store.audit_rows[-1]["action"] == "link_application_account"
    assert store.audit_rows[-1]["details"]["replaced_account"] == made
    key = _ask(client).json()["key"]
    assert [row["key_prefix"] for row in store.active(MEMBER["id"])] == [key[:12]]
    # What the application had before keeps working until it is replaced there.
    assert len(store.active(made)) == 1


def test_only_a_request_that_says_so_forgets_the_linked_account(client, store, signs_in) -> None:
    _ask(client)
    assert store.unlinked == []
    body = {"application": APP, "handle": HANDLE, "unlink": True}
    headers = {SECRET_HEADER: SECRET}
    assert client.post("/v1/auth/application-accounts", json=body, headers=headers).is_success
    assert store.unlinked == [(APP, handle_hash(HANDLE))]


def test_a_link_needs_the_owners_permission_and_the_applications_secret(
    client, store, signs_in
) -> None:
    # Another application's callback may be listed for the same identity client.
    others = _token(application="other.example.org")
    for token in (None, "", "not-a-token", _token(scope=None), others):
        refused = _link(client, token)
        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_grant"
    assert _link(client, _token(), secret=OTHER_SECRET).status_code == 401
    assert store.bindings == {}


def test_an_account_that_may_have_no_key_is_not_linked(client, store, signs_in) -> None:
    store.users[MEMBER["id"]]["email_verified"] = False
    assert _link(client, _token()).status_code == 403
    assert _link(client, _token("user_gone")).status_code == 403
    assert store.bindings == {}


def test_nothing_is_linked_where_the_application_signs_nobody_in(client, store) -> None:
    refused = _link(client, "any")
    assert refused.status_code == 400
    assert store.bindings == {}


# ---------------------------------------------------------------------------
# Opening an account made here
# ---------------------------------------------------------------------------


def _open(client: TestClient, *, secret: str = SECRET) -> Any:
    return client.post(
        "/v1/auth/application-accounts/open",
        json={"application": APP, "handle": HANDLE},
        headers={SECRET_HEADER: secret},
    )


def test_a_made_account_is_opened_through_a_one_time_address(client, store, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "frontend_url", "https://console.example.org/")
    _ask(client)

    response = _open(client)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    address, token = response.json()["url"].split("?token=")
    assert address == "https://console.example.org/open-account"
    assert store.reset_links == {hash_opening_token(token): _bound(store)}
    assert _open(client, secret=OTHER_SECRET).status_code == 401


def test_only_an_account_nobody_signs_in_to_is_opened(client, store, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "frontend_url", "https://console.example.org")
    assert _open(client).json()["error"] == "no_account"
    _ask(client)
    store.users[_bound(store)]["email"] = "me@example.org"
    assert _open(client).json()["error"] == "already_open"
    assert store.reset_links == {}
