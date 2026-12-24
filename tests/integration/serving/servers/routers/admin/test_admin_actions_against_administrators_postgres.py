"""Taking an administrator away, or giving an account its role back, needs an administrator.

``tests/unit/serving/servers/routers/admin/test_admin_users.py`` checks each
route's branches with the store mocked. Here the stores, the sign-in and the
audit log are real (PostgreSQL), so what is asserted is what an attacker with
the admin token, or with a stolen console session, would get: the token
cannot demote, suspend, delete, reject, reactivate, resume or approve an
administrator, nor reactivate, resume or approve an account with any other
role above free or an address in ADMIN_EMAILS; a console session can, once its
administrator confirms; a batch approval leaves such an account pending; the
audit rows record the role, as the administrator-activity alerts read it;
erasing an account keeps who made it an administrator, an administrator or
ADMIN_EMAILS; and nobody lowers an account in ADMIN_EMAILS to free, which
ADMIN_EMAILS would undo at its next token.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.admin.admin_activity_monitor import dangerous_description
from serving.config import settings as settings_module
from serving.config.settings import get_settings
from serving.servers.deps import AppServices
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import admin as admin_router, auth_routes
from serving.storage.base import ADMIN_EMAILS_PROMOTION
from serving.storage.postgres_log import PostgresLogStore
from serving.utils import login_rate_limit
from serving.utils.jwt import verify_access_token
from tests.fixtures import postgres
from tests.fixtures.auth_helpers import seed_test_user

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

TOKEN = "admin-token-for-the-administrator-guard-tests"
TOKEN_AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest_asyncio.fixture
async def gateway(auth_backend, clean_auth_tables, monkeypatch):
    """Sign-in and the admin routes over the real stores."""
    operational_store, _log_store, db_pools, _ = auth_backend
    # A hard delete writes the erasure fence, keyed with the suite's fence secret.
    log_store = PostgresLogStore(db_pools.pool, fence_secret=postgres.FENCE_SECRET)
    await log_store.initialize()
    monkeypatch.setenv("ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv("ERASURE_FENCE_PROTOCOL_READY", "true")
    get_settings.cache_clear()
    # A confirmation counts against the sign-in limits as a sign-in does, and
    # these tests confirm more often in a minute than a person would.
    for name in (
        "login_rate_limit_per_15min",
        "login_account_rate_limit_per_15min",
        "login_rate_limit_per_hour_per_ip",
    ):
        monkeypatch.setattr(login_rate_limit.settings, name, 50)
    login_rate_limit.reset_login_rate_limit_state()

    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=MagicMock(routes={}, embedding_routes={}),
        db_pools=db_pools,
        operational_store=operational_store,
        log_store=log_store,
        routing_manager=None,
    )
    install_exception_handlers(app)
    app.include_router(auth_routes.router)
    app.include_router(admin_router.router)

    @asynccontextmanager
    async def browser():
        # A cookie jar of its own for each sign-in.
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c

    async with browser() as client:
        yield client, browser, operational_store, db_pools.pool
    login_rate_limit.reset_login_rate_limit_state()


async def _account(store: Any, *, role: str | None = None, status: str = "active") -> dict:
    account = await seed_test_user(store, email=f"guard-{uuid4().hex}@example.com", status=status)
    if role is not None:
        await store.update_user_fields(account["id"], role=role)
    return account


async def _sign_in(browser: Any, account: dict[str, Any]) -> dict[str, str]:
    async with browser() as c:
        response = await c.post(
            "/auth/login", json={"email": account["email"], "password": account["password"]}
        )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _row(pool: Any, user_id: str) -> dict[str, Any] | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT role, status FROM users WHERE id = $1", user_id)
    return dict(row) if row else None


async def _audit(pool: Any, user_id: str) -> list[tuple[str, dict[str, Any] | None]]:
    """The audit rows about *user_id*, oldest first, as (action, details)."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT action, details FROM admin_audit_log WHERE target_user_id = $1 ORDER BY id",
            user_id,
        )
    return [
        (row["action"], json.loads(row["details"]) if row["details"] is not None else None)
        for row in rows
    ]


async def _audited_actions(pool: Any, user_id: str) -> set[str]:
    return {action for action, _details in await _audit(pool, user_id)}


async def test_the_admin_token_cannot_take_an_administrator_away_or_give_one_back(gateway):
    client, _browser, store, pool = gateway
    active = await _account(store, role="admin")
    suspended = await _account(store, role="admin", status="suspended")
    deleted = await _account(store, role="admin", status="deleted")
    pending = await _account(store, role="admin", status="pending_approval")

    for method, account, path, body in (
        ("PATCH", active, "", {"role": "pro"}),
        ("PATCH", active, "", {"status": "suspended"}),
        ("POST", active, "/delete", {"reason": "left"}),
        ("PATCH", suspended, "", {"status": "active", "admin_note": "back"}),
        ("POST", deleted, "/resume", {}),
        ("POST", deleted, "/hard-delete", {"confirm": True}),
        ("POST", pending, "/approve", {}),
        ("POST", pending, "/reject", {"reason": "not on the team"}),
    ):
        for sent in (body, {**body, "password": "anything"}):
            response = await client.request(
                method, f"/admin/users/{account['id']}{path}", headers=TOKEN_AUTH, json=sent
            )
            assert response.status_code == 403, (path, sent, response.text)
            assert "admin token cannot confirm" in response.json()["detail"]

    assert await _row(pool, active["id"]) == {"role": "admin", "status": "active"}
    assert await _row(pool, suspended["id"]) == {"role": "admin", "status": "suspended"}
    assert await _row(pool, deleted["id"]) == {"role": "admin", "status": "deleted"}
    assert await _row(pool, pending["id"]) == {"role": "admin", "status": "pending_approval"}
    for account in (active, suspended, deleted, pending):
        assert await _audited_actions(pool, account["id"]) == {"confirmation.refused"}


async def test_the_admin_token_cannot_give_an_account_its_role_back(gateway, monkeypatch):
    """Not an internal or pro account, nor an address in ADMIN_EMAILS; a free one, still."""
    client, browser, store, pool = gateway
    deleted = await _account(store, role="internal", status="deleted")
    suspended = await _account(store, role="pro", status="suspended")
    pending = await _account(store, role="internal", status="pending_approval")
    listed = await _account(store, status="suspended")
    monkeypatch.setattr(settings_module.settings, "admin_emails", listed["email"])

    for method, account, path, body in (
        ("POST", deleted, "/resume", {}),
        ("PATCH", suspended, "", {"status": "active", "admin_note": "back"}),
        ("POST", pending, "/approve", {}),
        ("PATCH", listed, "", {"status": "active"}),
    ):
        for sent in (body, {**body, "password": "anything"}):
            response = await client.request(
                method, f"/admin/users/{account['id']}{path}", headers=TOKEN_AUTH, json=sent
            )
            assert response.status_code == 403, (path, sent, response.text)
            assert "admin token cannot confirm" in response.json()["detail"]

    assert await _row(pool, deleted["id"]) == {"role": "internal", "status": "deleted"}
    assert await _row(pool, suspended["id"]) == {"role": "pro", "status": "suspended"}
    assert await _row(pool, pending["id"]) == {"role": "internal", "status": "pending_approval"}
    assert await _row(pool, listed["id"]) == {"role": "free", "status": "suspended"}
    for account in (deleted, suspended, pending, listed):
        assert await _audited_actions(pool, account["id"]) == {"confirmation.refused"}
    # The owner of the deleted account it tried to resume is still refused at sign-in.
    async with browser() as c:
        refused = await c.post(
            "/auth/login", json={"email": deleted["email"], "password": deleted["password"]}
        )
    assert refused.status_code != 200, refused.text

    # A free account the token still makes active again, at once.
    free = await _account(store, status="suspended")
    response = await client.patch(
        f"/admin/users/{free['id']}", headers=TOKEN_AUTH, json={"status": "active"}
    )
    assert response.status_code == 200, response.text
    assert await _row(pool, free["id"]) == {"role": "free", "status": "active"}


async def test_a_signed_in_administrator_confirms_giving_an_account_its_role_back(gateway):
    client, browser, store, pool = gateway
    actor = await _account(store, role="admin")
    console = await _sign_in(browser, actor)
    deleted = await _account(store, role="internal", status="deleted")
    target = f"/admin/users/{deleted['id']}/resume"

    asked = await client.post(target, headers=console, json={})
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "with the internal role needs your confirmation" in asked.json()["message"]
    assert await _row(pool, deleted["id"]) == {"role": "internal", "status": "deleted"}

    done = await client.post(target, headers=console, json={"password": actor["password"]})
    assert done.status_code == 200, done.text
    assert await _row(pool, deleted["id"]) == {"role": "internal", "status": "active"}
    # Reported, as the administrator-activity alerts read the row.
    assert [dangerous_description(*row) for row in await _audit(pool, deleted["id"])] == [
        "resumed a deleted account with the internal role"
    ]
    await _sign_in(browser, deleted)


async def test_a_batch_approval_leaves_pending_each_account_it_would_give_a_role(
    gateway, monkeypatch
):
    client, _browser, store, pool = gateway
    with_a_role = [
        await _account(store, role=role, status="pending_approval")
        for role in ("admin", "internal", "pro")
    ]
    listed = await _account(store, status="pending_approval")
    monkeypatch.setattr(settings_module.settings, "admin_emails", listed["email"].upper())
    member = await _account(store, status="pending_approval")
    held = [*with_a_role, listed]

    response = await client.post(
        "/admin/users/batch-approve",
        headers=TOKEN_AUTH,
        json={"user_ids": [account["id"] for account in (*held, member)]},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert [user["user_id"] for user in body["approved"]] == [member["id"]]
    assert body["skipped"] == [
        {"user_id": account["id"], "reason": "needs_confirmation", "status": "pending_approval"}
        for account in held
    ]
    for account, role in zip(held, ("admin", "internal", "pro", "free"), strict=True):
        assert await _row(pool, account["id"]) == {"role": role, "status": "pending_approval"}
    assert await _row(pool, member["id"]) == {"role": "free", "status": "active"}


async def test_a_signed_in_administrator_confirms_each_action_against_another(gateway):
    client, browser, store, pool = gateway
    actor = await _account(store, role="admin")
    console = await _sign_in(browser, actor)
    colleague = await _account(store)
    target = f"/admin/users/{colleague['id']}"
    granted = await client.patch(
        target, headers=console, json={"role": "admin", "password": actor["password"]}
    )
    assert granted.status_code == 200, granted.text

    for method, path, body, status in (
        ("PATCH", target, {"status": "suspended"}, "suspended"),
        ("PATCH", target, {"status": "active"}, "active"),
        ("POST", f"{target}/delete", {"reason": "left"}, "deleted"),
        ("POST", f"{target}/resume", {}, "active"),
        ("POST", f"{target}/delete", {"reason": "left again"}, "deleted"),
    ):
        asked = await client.request(method, path, headers=console, json=body)
        assert asked.status_code == 403, (path, body, asked.text)
        assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"

        done = await client.request(
            method, path, headers=console, json={**body, "password": actor["password"]}
        )
        assert done.status_code == 200, (path, body, done.text)
        assert await _row(pool, colleague["id"]) == {"role": "admin", "status": status}

    # Each row records the role, which the administrator-activity alerts report.
    assert [dangerous_description(*row) for row in await _audit(pool, colleague["id"])] == [
        "gave an account the admin role",
        "suspended an administrator account",
        "reactivated an account with the admin role",
        "deleted an account",
        "resumed a deleted account with the admin role",
        "deleted an account",
    ]

    hard_delete = {"confirm": True}
    asked = await client.post(f"{target}/hard-delete", headers=console, json=hard_delete)
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    erased = await client.post(
        f"{target}/hard-delete",
        headers=console,
        json={**hard_delete, "password": actor["password"]},
    )
    assert erased.status_code == 200, erased.text
    assert await _row(pool, colleague["id"]) is None

    # A rejected account is never approved: rejecting a pending administrator
    # takes that access away for good.
    pending = await _account(store, role="admin", status="pending_approval")
    rejection = {"reason": "not on the team"}
    reject = f"/admin/users/{pending['id']}/reject"
    asked = await client.post(reject, headers=console, json=rejection)
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    rejected = await client.post(
        reject, headers=console, json={**rejection, "password": actor["password"]}
    )
    assert rejected.status_code == 200, rejected.text
    assert await _row(pool, pending["id"]) == {"role": "admin", "status": "rejected"}

    # An administrator still cannot take the role from their own account.
    own = await client.patch(
        f"/admin/users/{actor['id']}",
        headers=console,
        json={"role": "free", "password": actor["password"]},
    )
    assert own.status_code == 409, own.text
    assert await _row(pool, actor["id"]) == {"role": "admin", "status": "active"}


async def test_erasing_an_account_keeps_who_gave_it_the_admin_role_and_who_took_it(gateway):
    client, browser, store, pool = gateway
    actor = await _account(store, role="admin")
    console = await _sign_in(browser, actor)
    confirmed = {"password": actor["password"]}
    colleague = await _account(store)
    target = f"/admin/users/{colleague['id']}"

    refused = await client.patch(target, headers=console, json={"role": "admin", "password": "no"})
    assert refused.status_code == 400, refused.text
    assert await _audit(pool, colleague["id"]) == [
        (
            "confirmation.refused",
            {"action": f"Giving {colleague['email']} the admin role", "status": 400},
        )
    ]
    for body in (
        {"role": "admin", "admin_note": "on call this week"},
        {"role": "pro", "admin_note": "moved teams"},
    ):
        response = await client.patch(target, headers=console, json={**body, **confirmed})
        assert response.status_code == 200, response.text
    # No longer an administrator: deleting the account asks nothing.
    for path, body in (("/delete", {"reason": "left"}), ("/hard-delete", {"confirm": True})):
        response = await client.post(f"{target}{path}", headers=console, json=body)
        assert response.status_code == 200, (path, response.text)

    kept = await _audit(pool, colleague["id"])

    # The rest went with the account: its deletion, the refused confirmation that
    # named it, and what the role rows said besides the role (the notes about it).
    assert kept[:-1] == [
        (
            "update_user",
            {"updated_fields": ["role"], "values": {"role": "admin"}, "previous_role": "free"},
        ),
        (
            "update_user",
            {"updated_fields": ["role"], "values": {"role": "pro"}, "previous_role": "admin"},
        ),
    ]
    assert kept[-1][0] == "hard_delete_user"
    assert [dangerous_description(*row) for row in kept[:-1]] == [
        "gave an account the admin role",
        "took the admin role from an account",
    ]


async def _rows(pool: Any, user_id: str) -> list[dict[str, Any]]:
    """Every column of the audit rows about *user_id*, oldest first."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM admin_audit_log WHERE target_user_id = $1 ORDER BY id", user_id
        )
    return [dict(row) for row in rows]


@pytest.mark.parametrize("demoted", [True, False], ids=["demoted-first", "still-an-administrator"])
async def test_erasing_an_account_keeps_that_admin_emails_gave_it_the_admin_role(
    gateway, monkeypatch, demoted
):
    """The grant stays, with what raised the account and without its address.

    The account became an administrator at its sign-in, because its address is
    in ADMIN_EMAILS: the system's row is the only record of how it got the
    role, and the administrator-activity alerts report it, however soon the
    account is erased.
    """
    client, browser, store, pool = gateway
    actor = await _account(store, role="admin")
    console = await _sign_in(browser, actor)
    confirmed = {"password": actor["password"]}
    listed = await _account(store)
    monkeypatch.setattr(settings_module.settings, "admin_emails", listed["email"])
    await _sign_in(browser, listed)
    assert await _row(pool, listed["id"]) == {"role": "admin", "status": "active"}
    target = f"/admin/users/{listed['id']}"

    steps = [("PATCH", "", {"role": "pro", **confirmed})] if demoted else []
    # An administrator's deletion is confirmed; once demoted, it asks nothing.
    still = {} if demoted else confirmed
    steps += [
        ("POST", "/delete", {"reason": "left", **still}),
        ("POST", "/hard-delete", {"confirm": True, **still}),
    ]
    for method, path, body in steps:
        response = await client.request(method, f"{target}{path}", headers=console, json=body)
        assert response.status_code == 200, (path, response.text)
    assert await _row(pool, listed["id"]) is None

    kept = await _audit(pool, listed["id"])

    role_changes = [(ADMIN_EMAILS_PROMOTION, {"trigger": "sign_in"})]
    if demoted:
        role_changes.append(
            (
                "update_user",
                {"updated_fields": ["role"], "values": {"role": "pro"}, "previous_role": "admin"},
            )
        )
    assert kept[:-1] == role_changes
    assert kept[-1][0] == "hard_delete_user"
    # Reported as the administrator-activity alerts read the rows.
    assert [dangerous_description(*row) for row in kept[:-1]] == [
        "gave an account the admin role",
        *(["took the admin role from an account"] if demoted else []),
    ]
    # No column of a kept row holds the address. (The hard delete's own row
    # names the account it erased.)
    *before, _erasure = await _rows(pool, listed["id"])
    assert len(before) == len(role_changes)
    for row in before:
        assert listed["email"].lower() not in json.dumps(row, default=str).lower(), row
    promotion = before[0]
    assert (promotion["actor_type"], promotion["actor_id"], promotion["source_ip"]) == (
        "system",
        None,
        None,
    )
    assert (promotion["target_type"], promotion["target_id"]) == ("user", listed["id"])


def _list_in_admin_emails(monkeypatch: pytest.MonkeyPatch, addresses: str) -> None:
    """Make *addresses* the ADMIN_EMAILS setting, wherever it is read.

    Administrators need no authenticator here, so a listed account at free
    is raised at its next sign-in or token.
    """
    for settings in {id(s): s for s in (get_settings(), settings_module.settings)}.values():
        monkeypatch.setattr(settings, "admin_emails", addresses)
        monkeypatch.setattr(settings, "admin_two_factor_required", False)


async def _token_role(signed_in_browser: Any) -> str:
    """The role in the token a refresh issues to *signed_in_browser*'s account."""
    refreshed = await signed_in_browser.post("/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    return verify_access_token(refreshed.json()["access_token"])["role"]


async def test_nobody_lowers_an_administrator_in_admin_emails_to_free(gateway, monkeypatch):
    """ADMIN_EMAILS would make it an administrator again at its next token.

    So the change is refused before anything is asked or checked, with or
    without the confirmation and by the admin token too, and nothing is
    written: the account keeps its role and its sessions, as it would have
    a moment later anyway. A suspension contains it at once.
    """
    client, browser, store, pool = gateway
    responder = await _account(store, role="admin")
    console = await _sign_in(browser, responder)
    listed = await _account(store)
    _list_in_admin_emails(monkeypatch, f"someone@example.com, {listed['email'].upper()}")
    target = f"/admin/users/{listed['id']}"
    promoted = [(ADMIN_EMAILS_PROMOTION, {"email": listed["email"], "trigger": "sign_in"})]

    async with browser() as listed_browser:
        signed_in = await listed_browser.post(
            "/auth/login", json={"email": listed["email"], "password": listed["password"]}
        )
        assert signed_in.status_code == 200, signed_in.text
        assert signed_in.json()["user"]["role"] == "admin"

        for headers, sent in (
            (console, {"role": "free"}),
            (console, {"role": "free", "password": responder["password"]}),
            (console, {"role": "free", "password": "not the password"}),
            (console, {"role": "free", "status": "suspended", "password": responder["password"]}),
            (TOKEN_AUTH, {"role": "free"}),
            (TOKEN_AUTH, {"role": "free", "password": "anything"}),
        ):
            refused = await client.patch(target, headers=headers, json=sent)
            assert refused.status_code == 409, (sent, refused.text)
            detail = refused.json()["detail"]
            assert detail.startswith(
                f"{listed['email']} is in ADMIN_EMAILS, which would give the account the "
                "admin role back once it qualifies."
            ), detail
            assert "wait about ten seconds for that to apply before changing the role" in detail
            assert "suspend it, which revokes its sessions" in detail

        assert await _row(pool, listed["id"]) == {"role": "admin", "status": "active"}
        assert await _audit(pool, listed["id"]) == promoted
        assert await _token_role(listed_browser) == "admin"

        suspended = await client.patch(
            target, headers=console, json={"status": "suspended", "password": responder["password"]}
        )
        assert suspended.status_code == 200, suspended.text
        assert (await listed_browser.post("/auth/refresh")).status_code == 401

    # Nor does it come back at free, and the refusal suggests no suspension: it has one.
    refused = await client.patch(
        target,
        headers=console,
        json={"role": "free", "status": "active", "password": responder["password"]},
    )
    assert refused.status_code == 409, refused.text
    assert "suspend" not in refused.json()["detail"], refused.text
    assert await _row(pool, listed["id"]) == {"role": "admin", "status": "suspended"}
    assert [dangerous_description(*row) for row in await _audit(pool, listed["id"])] == [
        "gave an account the admin role",
        "suspended an administrator account",
    ]


async def test_an_account_in_admin_emails_keeps_any_other_role_and_free_once_unlisted(
    gateway, monkeypatch
):
    """ADMIN_EMAILS raises only an account at free, so any other role stays.

    An administrator lowered to pro stays pro across its refresh and its next
    sign-in, and the admin token cannot lower it to free either, which would
    make it an administrator again. Once its address is out of the setting,
    free stays too.
    """
    client, browser, store, pool = gateway
    responder = await _account(store, role="admin")
    console = await _sign_in(browser, responder)
    listed = await _account(store)
    _list_in_admin_emails(monkeypatch, listed["email"])
    target = f"/admin/users/{listed['id']}"

    async with browser() as listed_browser:
        signed_in = await listed_browser.post(
            "/auth/login", json={"email": listed["email"], "password": listed["password"]}
        )
        assert signed_in.status_code == 200, signed_in.text
        assert signed_in.json()["user"]["role"] == "admin"

        lowered = await client.patch(
            target, headers=console, json={"role": "pro", "password": responder["password"]}
        )
        assert lowered.status_code == 200, lowered.text
        assert await _token_role(listed_browser) == "pro"

        refused = await client.patch(target, headers=TOKEN_AUTH, json={"role": "free"})
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith(
            f"{listed['email']} is in ADMIN_EMAILS, which would give the account the "
            "admin role once it qualifies."
        )
        assert await _token_role(listed_browser) == "pro"
        await _sign_in(browser, listed)
        assert await _row(pool, listed["id"]) == {"role": "pro", "status": "active"}

        _list_in_admin_emails(monkeypatch, "someone@example.com")
        freed = await client.patch(target, headers=TOKEN_AUTH, json={"role": "free"})
        assert freed.status_code == 200, freed.text
        assert await _token_role(listed_browser) == "free"
    await _sign_in(browser, listed)
    assert await _row(pool, listed["id"]) == {"role": "free", "status": "active"}
    # One promotion, at the first sign-in, and the two changes an administrator made.
    assert await _audit(pool, listed["id"]) == [
        (ADMIN_EMAILS_PROMOTION, {"email": listed["email"], "trigger": "sign_in"}),
        (
            "update_user",
            {"updated_fields": ["role"], "values": {"role": "pro"}, "previous_role": "admin"},
        ),
        (
            "update_user",
            {"updated_fields": ["role"], "values": {"role": "free"}, "previous_role": "pro"},
        ),
    ]
