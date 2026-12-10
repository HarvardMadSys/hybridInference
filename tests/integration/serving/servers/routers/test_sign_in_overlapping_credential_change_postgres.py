"""A sign-in or password change that overlaps a password reset does not outlive it (Postgres).

A reset link, a password change and the operator's reset command each end
every session the account holds and leave the new password in force. A
password sign-in checks the password against the user row it read when it
began: one whose check passed before such a change committed, and whose
session would be stored after it, is refused as a wrong password. If the
change also came before its ``ADMIN_EMAILS`` write, it does not make a listed
account an administrator either. A password change that checked the old
password before a reset must not undo the reset.

Each case holds one request right after its password work returns (the only
patch), runs the credential change to completion, then lets the request go on.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from serving.auth import reset_password as reset_command
from serving.auth.mail_links import hash_link_token
from serving.config import settings as settings_module
from serving.config.settings import get_settings
from serving.storage.base import ADMIN_EMAILS_PROMOTION
from serving.utils import password as password_utils

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

NEW_PASSWORD = "BrandNewPass!987"
ATTACKER_PASSWORD = "AttackerPass!654"


class _Hold:
    """Hold the first call of ``password_utils.<name>`` for *plain*, after it returns."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str, plain: str) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        real = getattr(password_utils, name)
        armed = [True]

        async def held(value: str, *args: Any, **kwargs: Any) -> Any:
            result = await real(value, *args, **kwargs)
            if armed[0] and value == plain:
                armed[0] = False
                self.reached.set()
                await self.release.wait()
            return result

        monkeypatch.setattr(password_utils, name, held)

    async def wait(self) -> None:
        await asyncio.wait_for(self.reached.wait(), 15)


def _client(app: Any) -> AsyncClient:
    """A browser of its own: its own cookie jar."""
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _live_sessions(pool: Any, user_id: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM auth_sessions WHERE user_id = $1 "
            "AND revoked IS NOT TRUE AND expires_at > NOW()",
            user_id,
        )


async def _successes(pool: Any, user_id: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM login_events WHERE user_id = $1 AND outcome = 'success'",
            user_id,
        )


async def _link(op_store: Any, user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    await op_store.create_reset_token(
        token_hash=hash_link_token(token),
        user_id=user_id,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return token


async def _sign_in_held_across(
    monkeypatch: pytest.MonkeyPatch, app: Any, user: dict[str, Any], change: Any
) -> tuple[Any, Any]:
    """Sign in with *user*'s password, run *change* after the password check, then finish.

    Returns the sign-in's response and the answer to a refresh with its cookie.
    """
    hold = _Hold(monkeypatch, "verify_password_async", user["password"])
    credentials = {"email": user["email"], "password": user["password"]}
    async with _client(app) as other_browser:
        sign_in = asyncio.create_task(other_browser.post("/auth/login", json=credentials))
        await hold.wait()
        try:
            await change()
        finally:
            hold.release.set()
        signed_in = await sign_in
        refreshed = await other_browser.post("/auth/refresh")
    return signed_in, refreshed


async def test_a_sign_in_overlapping_a_reset_link_is_refused(
    monkeypatch, auth_backend, auth_test_app, auth_app_client, test_user
):
    op_store, _, db_logger, _ = auth_backend
    link = await _link(op_store, test_user["id"])

    async def reset() -> None:
        response = await auth_app_client.post(
            "/auth/reset-password", json={"token": link, "new_password": NEW_PASSWORD}
        )
        assert response.status_code == 200, response.text
        assert await _live_sessions(db_logger.pool, test_user["id"]) == 0

    signed_in, refreshed = await _sign_in_held_across(monkeypatch, auth_test_app, test_user, reset)

    assert signed_in.status_code == 401, signed_in.text
    # Answered as a wrong password, and recorded as one.
    assert signed_in.json()["detail"] == "Invalid email or password"
    assert "set-cookie" not in signed_in.headers
    assert refreshed.status_code == 401
    assert await _live_sessions(db_logger.pool, test_user["id"]) == 0
    assert await _successes(db_logger.pool, test_user["id"]) == 0


async def _role(pool: Any, user_id: str) -> str:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT role FROM users WHERE id = $1", user_id)


async def _promotions(pool: Any, user_id: str) -> list[str]:
    """What made *user_id* an administrator for ADMIN_EMAILS, oldest first."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT details FROM admin_audit_log WHERE action = $1 AND target_user_id = $2 "
            "ORDER BY id",
            ADMIN_EMAILS_PROMOTION,
            user_id,
        )
    return [json.loads(row["details"])["trigger"] for row in rows]


async def test_a_sign_in_overlapping_a_reset_link_raises_no_account_in_admin_emails(
    monkeypatch, auth_backend, auth_test_app, auth_app_client, test_user
):
    """ADMIN_EMAILS raises an account at sign-in only while it has the password checked.

    The refused sign-in leaves the account at free, with no promotion
    recorded; the owner's own sign-in, with the new password, raises it.
    """
    op_store, _, db_logger, _ = auth_backend
    for settings in {id(s): s for s in (get_settings(), settings_module.settings)}.values():
        monkeypatch.setattr(settings, "admin_emails", test_user["email"].upper())
        monkeypatch.setattr(settings, "admin_two_factor_required", False)
    link = await _link(op_store, test_user["id"])

    async def reset() -> None:
        response = await auth_app_client.post(
            "/auth/reset-password", json={"token": link, "new_password": NEW_PASSWORD}
        )
        assert response.status_code == 200, response.text

    signed_in, refreshed = await _sign_in_held_across(monkeypatch, auth_test_app, test_user, reset)

    assert signed_in.status_code == 401, signed_in.text
    assert signed_in.json()["detail"] == "Invalid email or password"
    assert refreshed.status_code == 401
    assert await _role(db_logger.pool, test_user["id"]) == "free"
    assert await _promotions(db_logger.pool, test_user["id"]) == []

    owner = await auth_app_client.post(
        "/auth/login", json={"email": test_user["email"], "password": NEW_PASSWORD}
    )
    assert owner.status_code == 200, owner.text
    assert owner.json()["user"]["role"] == "admin"
    assert await _promotions(db_logger.pool, test_user["id"]) == ["sign_in"]


async def test_a_sign_in_overlapping_a_password_change_is_refused(
    monkeypatch, auth_backend, auth_test_app, auth_app_client, test_user
):
    _, _, db_logger, _ = auth_backend
    owner = await auth_app_client.post(
        "/auth/login", json={"email": test_user["email"], "password": test_user["password"]}
    )
    owner_token = owner.json()["access_token"]

    async def change() -> None:
        response = await auth_app_client.post(
            "/user/change-password",
            json={"old_password": test_user["password"], "new_password": NEW_PASSWORD},
            headers=_bearer(owner_token),
        )
        assert response.status_code == 200, response.text

    signed_in, refreshed = await _sign_in_held_across(monkeypatch, auth_test_app, test_user, change)

    assert signed_in.status_code == 401, signed_in.text
    assert refreshed.status_code == 401
    # The owner's own session alone, as the change promised.
    assert await _live_sessions(db_logger.pool, test_user["id"]) == 1
    assert (await auth_app_client.get("/user/me", headers=_bearer(owner_token))).status_code == 200


async def test_a_sign_in_overlapping_the_reset_command_is_refused(
    monkeypatch, auth_backend, auth_test_app, test_user
):
    _, _, db_logger, _ = auth_backend

    async def reset() -> None:
        store = reset_command.AccountStore(db_logger.pool)
        await reset_command.reset_password(store, test_user["email"], NEW_PASSWORD)

    signed_in, refreshed = await _sign_in_held_across(monkeypatch, auth_test_app, test_user, reset)

    assert signed_in.status_code == 401, signed_in.text
    assert refreshed.status_code == 401
    assert await _live_sessions(db_logger.pool, test_user["id"]) == 0


async def test_a_sign_in_overlapping_an_unrelated_write_still_signs_in(
    monkeypatch, auth_backend, auth_test_app, test_user
):
    """The re-check is the password's alone: another write to the account refuses nothing."""
    op_store, _, db_logger, _ = auth_backend

    async def rename() -> None:
        await op_store.update_user_fields(test_user["id"], user_name="Renamed Meanwhile")
        await op_store.update_user_last_login(test_user["id"])

    signed_in, refreshed = await _sign_in_held_across(monkeypatch, auth_test_app, test_user, rename)

    assert signed_in.status_code == 200, signed_in.text
    assert refreshed.status_code == 200
    assert await _live_sessions(db_logger.pool, test_user["id"]) == 1
    assert await _successes(db_logger.pool, test_user["id"]) == 1


async def test_a_password_change_overlapping_a_reset_link_does_not_undo_it(
    monkeypatch, auth_backend, auth_test_app, auth_app_client, test_user
):
    """Whoever holds a session and the old password cannot overwrite the reset's password."""
    op_store, _, db_logger, _ = auth_backend
    link = await _link(op_store, test_user["id"])
    async with _client(auth_test_app) as other_browser:
        signed_in = await other_browser.post(
            "/auth/login", json={"email": test_user["email"], "password": test_user["password"]}
        )
        token = signed_in.json()["access_token"]
        # Past the check of the old password, hashing the new one.
        hold = _Hold(monkeypatch, "hash_password_async", ATTACKER_PASSWORD)
        change = asyncio.create_task(
            other_browser.post(
                "/user/change-password",
                json={"old_password": test_user["password"], "new_password": ATTACKER_PASSWORD},
                headers=_bearer(token),
            )
        )
        await hold.wait()
        try:
            reset = await auth_app_client.post(
                "/auth/reset-password", json={"token": link, "new_password": NEW_PASSWORD}
            )
            assert reset.status_code == 200, reset.text
        finally:
            hold.release.set()
        changed = await change

    async with db_logger.pool.acquire() as conn:
        password_hash = await conn.fetchval(
            "SELECT password_hash FROM users WHERE id = $1", test_user["id"]
        )
    assert password_utils.verify_password(NEW_PASSWORD, password_hash)
    assert not password_utils.verify_password(ATTACKER_PASSWORD, password_hash)
    # Answered as a wrong current password: it no longer is the account's.
    assert changed.status_code == 400, changed.text
    assert changed.json()["detail"] == "Current password is incorrect."
    assert await _live_sessions(db_logger.pool, test_user["id"]) == 0
