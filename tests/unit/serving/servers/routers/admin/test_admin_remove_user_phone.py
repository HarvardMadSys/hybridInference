"""An administrator removes another account's mobile number, once confirmed.

``POST /admin/users/{user_id}/phone/remove`` (``remove_user_phone``) takes away
a number that signs an account in with a code alone: one its owner lost, or one
bound from a session that was not theirs. It removes even the account's last
way in, asks the signed-in administrator to confirm as the other changes to how
an account signs in do, and is refused for the admin token.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.config.settings import get_settings
from serving.servers.deps import AppServices
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import admin as admin_router
from tests.fixtures.console_admin import ADMIN_USER_ID, PASSWORD, sign_in_console_admin

TARGET = "u-target"
PHONE = "+8613800138000"
ADMIN_TOKEN = "admin-token-for-the-phone-removal-tests-0123"


def target_row(**overrides):
    return {
        "id": TARGET,
        "email": None,
        "login_name": None,
        "phone": PHONE,
        "phone_verified": True,
        "password_hash": None,
        "role": "free",
        "status": "active",
    } | overrides


def _app(monkeypatch) -> tuple[FastAPI, MagicMock, AsyncMock]:
    app = FastAPI()
    install_exception_handlers(app)
    op_store = MagicMock()
    app.state.services = AppServices(
        router=MagicMock(),
        operational_store=op_store,
        db_logger=MagicMock(),
        log_store=MagicMock(),
    )
    app.include_router(admin_router.router)
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    audit = AsyncMock()
    monkeypatch.setattr("serving.servers.routers.admin.users.log_admin_action", audit)
    op_store.unbind_user_phone = AsyncMock(return_value="unbound")
    return app, op_store, audit


def _accounts(op_store: MagicMock, admin: dict, target: dict) -> None:
    rows = {ADMIN_USER_ID: admin, TARGET: target}
    op_store.get_user_by_id = AsyncMock(side_effect=lambda user_id: rows.get(user_id))


@pytest.fixture
async def console(monkeypatch):
    """An administrator signed in to the console, who confirms with a password."""
    app, op_store, audit = _app(monkeypatch)
    sign_in_console_admin(app, op_store, monkeypatch)
    _accounts(op_store, op_store.get_user_by_id.return_value, target_row())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, op_store, audit


def _remove(user_id: str = TARGET) -> str:
    return f"/admin/users/{user_id}/phone/remove"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, {}, {"password": "not the password"}])
async def test_without_confirmation_nothing_is_removed(console, body):
    client, op_store, audit = console

    response = await client.post(_remove(), json=body)

    assert response.status_code == 400
    op_store.unbind_user_phone.assert_not_awaited()
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_confirmed_removal_takes_the_number_even_when_it_was_the_last_way_in(console):
    client, op_store, audit = console

    response = await client.post(_remove(), json={"password": PASSWORD})

    assert response.status_code == 200
    # A phone-only account is named by the number it had.
    assert response.json() == {
        "user_id": TARGET,
        "message": f"Phone number removed from {PHONE}.",
    }
    op_store.unbind_user_phone.assert_awaited_once_with(TARGET, PHONE, keep_last_sign_in=False)
    record = audit.await_args.kwargs
    assert record["action"] == "unbind_phone"
    # Its sessions stay, and the row, their only trace, says so.
    assert record["details"] == {"phone": PHONE, "sessions_revoked": 0}
    assert record["target"].id == TARGET
    assert record["actor"].id == ADMIN_USER_ID


@pytest.mark.asyncio
async def test_your_own_number_is_removed_from_settings(console):
    client, op_store, _audit = console

    response = await client.post(_remove(ADMIN_USER_ID), json={"password": PASSWORD})

    assert response.status_code == 409
    op_store.unbind_user_phone.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_account_without_a_number_has_nothing_to_remove(console):
    client, op_store, _audit = console
    op_store.get_user_by_id.side_effect = lambda user_id: (
        target_row(phone=None, phone_verified=False) if user_id == TARGET else None
    )

    response = await client.post(_remove(), json={"password": PASSWORD})

    assert response.status_code == 404
    op_store.unbind_user_phone.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_number_removed_meanwhile_is_not_reported_removed(console):
    client, op_store, audit = console
    op_store.unbind_user_phone.return_value = "not_found"

    response = await client.post(_remove(), json={"password": PASSWORD})

    assert response.status_code == 404
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_admin_token_cannot_remove_a_number(monkeypatch):
    app, op_store, audit = _app(monkeypatch)
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    # Tried as a JWT first, which needs a signing secret to fail cleanly.
    monkeypatch.setenv("JWT_SECRET_KEY", "unit-test-jwt-secret-of-adequate-length")
    get_settings.cache_clear()
    op_store.get_user_by_id = AsyncMock(return_value=target_row())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            _remove(), json={}, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
        )

    assert response.status_code == 403
    op_store.unbind_user_phone.assert_not_awaited()
    audit.assert_not_awaited()
