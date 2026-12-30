"""Tests for admin API key management endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from serving.audit import AuditActor
from serving.exceptions import AccountKeysExpiredError, AccountKeysSuspendedError
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers import admin as admin_router
from serving.storage.base import AccountKeysNotFoundError, NoLiveKeyError
from serving.utils import password as password_utils
from serving.utils.login_rate_limit import reset_login_rate_limit_state

ADMIN_PASSWORD = "correct-admin-password"


@pytest.fixture
def mock_stores():
    """Create mock operational and log stores."""
    op_store = MagicMock()
    op_store.check_active_key_exists = AsyncMock(return_value=False)
    op_store.create_key = AsyncMock()
    op_store.list_keys = AsyncMock(return_value=(0, []))
    op_store.get_key_detail = AsyncMock()
    op_store.update_key = AsyncMock()
    op_store.revoke_key = AsyncMock()
    op_store.log_admin_action = AsyncMock()
    op_store.get_batch_usage = AsyncMock(return_value={})
    op_store.get_default_project = AsyncMock(return_value=None)
    op_store.get_project = AsyncMock(return_value=None)

    log_store = MagicMock()
    log_store.get_key_detail_usage = AsyncMock(return_value={})

    return op_store, log_store


@pytest.fixture
async def admin_client(monkeypatch, mock_stores):
    op_store, log_store = mock_stores
    app = FastAPI(title="Admin API Test")

    services = AppServices(
        router=MagicMock(),
        db_pools=MagicMock(),
        operational_store=op_store,
        log_store=log_store,
        routing_manager=None,
    )
    app.state.services = services  # type: ignore[attr-defined]
    app.include_router(admin_router.router)

    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test")

    mock_log_action = AsyncMock()
    monkeypatch.setattr("serving.servers.routers.admin.api_keys.log_admin_action", mock_log_action)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")

    try:
        yield client, op_store, log_store, mock_log_action
    finally:
        await client.aclose()


@pytest.fixture
def signed_in_admin(admin_client, monkeypatch):
    """The same app, with an administrator signed in to the console instead of ADMIN_TOKEN."""
    client, op_store, log_store, log_action = admin_client
    app = client._transport.app

    async def console_session(request: Request) -> str:
        request.state.admin_user_id = "u-admin"
        request.state.audit_actor = AuditActor.admin("u-admin", "127.0.0.1")
        return "admin@example.com"

    app.dependency_overrides[verify_admin_access] = console_session
    op_store.get_user_by_id = AsyncMock(
        return_value={"id": "u-admin", "email": "admin@example.com", "password_hash": "h"}
    )
    monkeypatch.setattr(
        password_utils, "verify_password", lambda plain, _hash: plain == ADMIN_PASSWORD
    )
    reset_login_rate_limit_state()
    yield client, op_store, log_store, log_action
    reset_login_rate_limit_state()


@pytest.mark.asyncio
async def test_create_api_key_success(signed_in_admin, monkeypatch):
    client, op_store, _log_store, log_action = signed_in_admin
    created_at = datetime(2025, 1, 1, tzinfo=UTC)
    op_store.check_active_key_exists.return_value = False
    op_store.create_key.return_value = {"id": 1, "created_at": created_at}

    monkeypatch.setattr(
        "serving.servers.routers.admin.api_keys.generate_api_key", lambda: "hyi-fixed-key"
    )
    monkeypatch.setattr(
        "serving.servers.routers.admin.api_keys.hash_api_key", lambda _: "hashed-key"
    )

    response = await client.post(
        "/admin/api-keys",
        headers={"Authorization": "Bearer test-admin"},
        json={"user_id": "alice", "quota_daily_cost_usd": 500, "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["api_key"] == "hyi-fixed-key"
    assert body["key_prefix"] == "hyi-fixed-key"[:12]
    op_store.create_key.assert_awaited_once()
    log_action.assert_awaited()


@pytest.mark.asyncio
async def test_create_api_key_conflict(signed_in_admin, monkeypatch):
    client, op_store, _log_store, log_action = signed_in_admin
    op_store.check_active_key_exists.return_value = True

    response = await client.post(
        "/admin/api-keys",
        headers={"Authorization": "Bearer test-admin"},
        json={"user_id": "alice", "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 409
    log_action.assert_awaited()
    call = log_action.await_args
    assert call.kwargs.get("success") is False


@pytest.mark.asyncio
async def test_no_key_is_minted_while_the_accounts_keys_are_suspended(signed_in_admin):
    """Suspended keys are not active ones; the store refuses the key under the account lock."""
    client, op_store, _log_store, _log_action = signed_in_admin
    op_store.create_key.side_effect = AccountKeysSuspendedError()

    response = await client.post(
        "/admin/api-keys",
        headers={"Authorization": "Bearer jwt"},
        json={"user_id": "alice", "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == AccountKeysSuspendedError.MESSAGE
    assert "api_key" not in response.json()


@pytest.mark.asyncio
async def test_no_key_is_minted_once_the_accounts_key_expiry_has_passed(signed_in_admin):
    """A key made since the active-key check carries it; the new key would be expired already."""
    client, op_store, _log_store, _log_action = signed_in_admin
    op_store.create_key.side_effect = AccountKeysExpiredError()

    response = await client.post(
        "/admin/api-keys",
        headers={"Authorization": "Bearer jwt"},
        json={"user_id": "alice", "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == AccountKeysExpiredError.MESSAGE
    assert "api_key" not in response.json()


@pytest.mark.asyncio
async def test_create_api_key_requires_token(admin_client):
    client, _op_store, _log_store, _log_action = admin_client
    response = await client.post("/admin/api-keys", json={"user_id": "alice"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_the_admin_token_cannot_mint_a_key_for_an_account(admin_client):
    """A plaintext key acts as its account long after the token that minted it is rotated."""
    client, op_store, _log_store, log_action = admin_client

    response = await client.post(
        "/admin/api-keys",
        headers={"Authorization": "Bearer test-admin"},
        json={"user_id": "alice", "password": "anything"},
    )

    assert response.status_code == 403
    assert "admin token cannot confirm" in response.json()["detail"]
    assert "api_key" not in response.json()
    op_store.create_key.assert_not_awaited()
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_key_for_another_account_needs_the_administrators_password(
    signed_in_admin, monkeypatch
):
    client, op_store, _log_store, _log_action = signed_in_admin
    op_store.create_key.return_value = {"id": 1, "created_at": datetime(2025, 1, 1, tzinfo=UTC)}

    for body in ({"user_id": "alice"}, {"user_id": "alice", "password": "wrong"}):
        refused = await client.post(
            "/admin/api-keys", headers={"Authorization": "Bearer jwt"}, json=body
        )
        assert refused.status_code == 400
        assert refused.json()["detail"] == "Current password is incorrect."
    op_store.create_key.assert_not_awaited()

    # A key for the administrator's own account is the administrator's to make.
    own = await client.post(
        "/admin/api-keys", headers={"Authorization": "Bearer jwt"}, json={"user_id": "u-admin"}
    )
    assert own.status_code == 201, own.text
    assert op_store.create_key.await_args.kwargs["user_id"] == "u-admin"
    # The password is never stored with the key.
    assert "password" not in repr(op_store.create_key.await_args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "limit", "offset"),
    [
        ("", 100, 0),
        (f"?limit={10**20}&offset={10**20}", 1000, 2**63 - 1),
        ("?limit=-1&offset=-1", 0, 0),
    ],
)
async def test_list_api_keys_clamps_its_page(admin_client, query, limit, offset):
    client, op_store, _log_store, _log_action = admin_client

    response = await client.get(
        f"/admin/api-keys{query}", headers={"Authorization": "Bearer test-admin"}
    )

    assert response.status_code == 200, response.text
    op_store.list_keys.assert_awaited_once_with(status=None, limit=limit, offset=offset)


@pytest.mark.asyncio
async def test_list_api_keys_batches_usage(admin_client):
    client, op_store, _log_store, _log_action = admin_client
    created_at = datetime(2025, 1, 1, tzinfo=UTC)

    op_store.list_keys.return_value = (
        1,
        [
            {
                "user_id": "alice",
                "user_name": "Alice",
                "key_prefix": "hyi-alice",
                "status": "active",
                "quota_daily_cost_usd": Decimal("500"),
                "quota_monthly_cost_usd": Decimal("10000"),
                "created_at": created_at,
                "last_used_at": None,
                "expires_at": None,
                "notes": None,
            }
        ],
    )
    op_store.get_batch_usage.side_effect = [
        {"alice": 12.34},  # today
        {"alice": 23.45},  # month
    ]

    response = await client.get(
        "/admin/api-keys",
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert len(data["keys"]) == 1
    assert float(data["keys"][0]["usage_today_usd"]) == pytest.approx(12.34)
    assert float(data["keys"][0]["usage_month_usd"]) == pytest.approx(23.45)


@pytest.mark.asyncio
async def test_get_api_key_detail_success(admin_client):
    client, op_store, log_store, _log_action = admin_client
    created_at = datetime(2025, 1, 1, tzinfo=UTC)

    op_store.get_key_detail.return_value = {
        "user_id": "alice",
        "user_name": "Alice",
        "key_prefix": "hyi-alice",
        "status": "active",
        "quota_daily_cost_usd": Decimal("100"),
        "quota_monthly_cost_usd": Decimal("500"),
        "created_at": created_at,
        "last_used_at": None,
        "expires_at": None,
        "notes": None,
        "metadata": None,
    }
    log_store.get_key_detail_usage.return_value = {
        "today": {"cost_usd": 20.0, "requests": 5},
        "this_month": {"cost_usd": 50.0, "requests": 12},
        "models_used": ["model-a"],
        "models_used_capped": True,
        "last_request_at": created_at,
    }

    response = await client.get(
        "/admin/api-keys/alice",
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["user_id"] == "alice"
    assert payload["usage"]["today"]["quota_remaining_usd"] == 80.0
    assert payload["usage"]["models_used"] == ["model-a"]
    assert payload["usage"]["models_used_capped"] is True
    # A USD ledger answers with exactly the fields it always had, nested ones
    # included: no native ``cost`` or ``quota_remaining``, no ``currency``.
    for window in ("today", "this_month"):
        assert set(payload["usage"][window]) == {"cost_usd", "requests", "quota_remaining_usd"}
    assert "currency" not in payload and "quota_daily_cost" not in payload


@pytest.mark.asyncio
async def test_get_api_key_detail_reports_a_zero_quota_as_exhausted(admin_client):
    """A quota of 0 refuses every request; it must not read as the $1000 default."""
    client, op_store, log_store, _log_action = admin_client
    op_store.get_key_detail.return_value = {
        "user_id": "alice",
        "user_name": "Alice",
        "key_prefix": "hyi-alice",
        "status": "active",
        "quota_daily_cost_usd": Decimal("0.0000"),
        "quota_monthly_cost_usd": Decimal("0.0000"),
        "created_at": datetime(2025, 1, 1, tzinfo=UTC),
        "last_used_at": None,
        "expires_at": None,
        "notes": None,
        "metadata": None,
    }
    log_store.get_key_detail_usage.return_value = {
        "today": {"cost_usd": 0.0, "requests": 0},
        "this_month": {"cost_usd": 0.0, "requests": 0},
        "models_used": [],
        "last_request_at": None,
    }

    response = await client.get(
        "/admin/api-keys/alice", headers={"Authorization": "Bearer test-admin"}
    )

    usage = response.json()["usage"]
    assert usage["today"]["quota_remaining_usd"] == 0.0
    assert usage["this_month"]["quota_remaining_usd"] == 0.0


@pytest.mark.asyncio
async def test_update_api_key_success(admin_client):
    client, op_store, _log_store, log_action = admin_client

    response = await client.patch(
        "/admin/api-keys/alice",
        headers={"Authorization": "Bearer test-admin"},
        json={"quota_daily_cost_usd": 200},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["updated_fields"] == ["quota_daily_cost_usd"]
    op_store.update_key.assert_awaited_once_with(
        "alice", require_existing=True, quota_daily_cost_usd=200
    )
    log_action.assert_awaited()


@pytest.mark.asyncio
async def test_update_api_key_refuses_a_revoked_key_instead_of_reporting_success(admin_client):
    """``update_key`` skips revoked rows, so a 200 here claimed a change never written."""
    client, op_store, _log_store, log_action = admin_client
    op_store.update_key.side_effect = NoLiveKeyError

    response = await client.patch(
        "/admin/api-keys/alice",
        headers={"Authorization": "Bearer test-admin"},
        json={"status": "active"},
    )

    assert response.status_code == 409
    op_store.update_key.assert_awaited_once_with("alice", require_existing=True, status="active")
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_api_key_still_updates_a_suspended_key(admin_client):
    client, op_store, _log_store, _log_action = admin_client

    response = await client.patch(
        "/admin/api-keys/alice",
        headers={"Authorization": "Bearer test-admin"},
        json={"status": "active"},
    )

    assert response.status_code == 200
    op_store.update_key.assert_awaited_once_with("alice", require_existing=True, status="active")


@pytest.mark.asyncio
async def test_update_api_key_no_fields(admin_client):
    client, _op_store, _log_store, _log_action = admin_client
    response = await client.patch(
        "/admin/api-keys/alice",
        headers={"Authorization": "Bearer test-admin"},
        json={},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_update_api_key_not_found(admin_client):
    client, op_store, _log_store, log_action = admin_client
    op_store.update_key.side_effect = AccountKeysNotFoundError

    response = await client.patch(
        "/admin/api-keys/missing",
        headers={"Authorization": "Bearer test-admin"},
        json={"quota_daily_cost_usd": 100},
    )
    assert response.status_code == 404
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoke_api_key_not_found(admin_client):
    client, op_store, _log_store, log_action = admin_client
    op_store.revoke_key.side_effect = AccountKeysNotFoundError

    response = await client.delete(
        "/admin/api-keys/missing", headers={"Authorization": "Bearer test-admin"}
    )

    assert response.status_code == 404
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoke_api_key_soft_delete(admin_client):
    client, op_store, _log_store, log_action = admin_client

    response = await client.delete(
        "/admin/api-keys/alice",
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    op_store.revoke_key.assert_awaited_once_with("alice", hard_delete=False, require_existing=True)
    log_action.assert_awaited()


@pytest.mark.asyncio
async def test_revoke_api_key_hard_delete(admin_client):
    client, op_store, _log_store, _log_action = admin_client

    response = await client.delete(
        "/admin/api-keys/alice",
        headers={"Authorization": "Bearer test-admin"},
        params={"hard_delete": "true"},
    )

    assert response.status_code == 200
    op_store.revoke_key.assert_awaited_once_with("alice", hard_delete=True, require_existing=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {"callback_host": "agent.example.org", "team": "ml"},
        {"created_by": "console"},
    ],
)
async def test_admin_metadata_cannot_name_the_application_that_created_a_key(
    signed_in_admin, metadata
):
    """A model reserved for an application is served to the keys it created (reserved_models).

    API key authorization writes ``created_by`` and ``callback_host`` into those
    keys. An administrator's metadata, on a new key or on every key of an
    account, may not.
    """
    client, op_store, _log_store, log_action = signed_in_admin
    op_store.check_active_key_exists.return_value = False
    headers = {"Authorization": "Bearer test-admin"}

    created = await client.post(
        "/admin/api-keys",
        headers=headers,
        json={"user_id": "alice", "metadata": metadata, "password": ADMIN_PASSWORD},
    )
    updated = await client.patch(
        "/admin/api-keys/alice", headers=headers, json={"metadata": metadata}
    )

    for response in (created, updated):
        assert response.status_code == 422
        assert "API key authorization sets them" in response.text
    op_store.create_key.assert_not_awaited()
    op_store.update_key.assert_not_awaited()
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_admin_metadata_is_still_written(admin_client):
    client, op_store, _log_store, _log_action = admin_client

    response = await client.patch(
        "/admin/api-keys/alice",
        headers={"Authorization": "Bearer test-admin"},
        json={"metadata": {"team": "ml"}},
    )

    assert response.status_code == 200
    op_store.update_key.assert_awaited_once_with(
        "alice", require_existing=True, metadata={"team": "ml"}
    )
