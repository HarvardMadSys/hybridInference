"""Tests for admin user management: search, audit log, and delete user endpoints."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, get_args, get_origin, get_type_hints
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.audit import AuditActor, AuditTarget
from serving.config import settings as settings_module
from serving.config.settings import VALID_ROLES
from serving.schemas_admin import RoleCounts
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin.users import list_users
from serving.utils import password as password_utils
from serving.utils.login_rate_limit import reset_login_rate_limit_state

# ---------------------------------------------------------------------------
# Helpers / Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_stores():
    """Create mock operational and log stores."""
    op_store = MagicMock()
    op_store.list_users = AsyncMock(return_value=(0, [], {}))
    op_store.list_user_activity_providers = AsyncMock(return_value=[])
    op_store.get_user_by_id = AsyncMock()
    op_store.approve_user = AsyncMock()
    op_store.approve_users = AsyncMock(return_value=[])
    op_store.reject_user = AsyncMock()
    op_store.delete_user = AsyncMock()
    op_store.resume_user = AsyncMock()
    op_store.begin_hard_delete_user = AsyncMock(return_value="claim-token")
    op_store.release_hard_delete_user_claim = AsyncMock()
    op_store.hard_delete_user = AsyncMock(return_value={})
    op_store.list_audit_log = AsyncMock(return_value=(0, []))
    op_store.list_audit_actions = AsyncMock(return_value=[])
    op_store.log_admin_action = AsyncMock()
    op_store.update_user_fields = AsyncMock()
    op_store.set_user_preference = AsyncMock(return_value=True)
    op_store.revoke_key = AsyncMock()
    op_store.revoke_user_sessions = AsyncMock(return_value=0)
    op_store.suspend_user = AsyncMock()
    op_store.clear_organization_member_removal = AsyncMock()
    op_store.get_active_key_by_account = AsyncMock(return_value=None)
    op_store.list_user_identities = AsyncMock(return_value=[])
    op_store.get_two_factor = AsyncMock(return_value=None)
    op_store.get_tags_for_users = AsyncMock(return_value={})
    op_store.get_user_tag_memberships = AsyncMock(return_value=[])

    log_store = MagicMock()
    log_store.get_batch_usage = AsyncMock(return_value={})
    log_store.hard_delete_user_data = AsyncMock(return_value={})
    log_store.account_has_erasure_fence = AsyncMock(return_value=False)

    return op_store, log_store


@pytest.fixture
async def admin_client(monkeypatch, mock_stores):
    op_store, log_store = mock_stores
    app = FastAPI(title="Admin Users Test")

    class _Adapter(BaseAdapter):
        async def chat_completion(self, messages, **params):
            return self.format_response(content="ok", model=self.config.id)

        async def stream_chat_completion(self, messages, **params):  # pragma: no cover
            if False:
                yield ""

    router = FixedRouter()
    for model_id in ("a-model", "z-model", "old-model"):
        router.register_route(
            model_id,
            [
                (
                    _Adapter(
                        ModelConfig(
                            id=model_id,
                            name=model_id,
                            provider="test",
                            base_url="http://test",
                            context_length=8192,
                            max_output_length=4096,
                            supported_params=["temperature"],
                            input_modalities=["text"],
                            output_modalities=["text"],
                            quantization="bf16",
                        )
                    ),
                    1.0,
                )
            ],
        )

    response_store = MagicMock()
    response_store.delete_user_responses = AsyncMock(return_value=0)
    batch_store = MagicMock()
    batch_store.delete_user_batches = AsyncMock(return_value=0)
    batch_store.clear_user_batch_pauses = AsyncMock(return_value=0)

    services = AppServices(
        router=router,
        db_logger=MagicMock(),
        operational_store=op_store,
        log_store=log_store,
        responses_store=response_store,
        batch_store=batch_store,
        routing_manager=None,
    )
    app.state.services = services  # type: ignore[attr-defined]
    app.include_router(admin_router.router)

    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test")

    mock_log_action = AsyncMock()
    monkeypatch.setattr("serving.servers.routers.admin.users.log_admin_action", mock_log_action)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setenv("ERASURE_FENCE_PROTOCOL_READY", "true")

    try:
        yield client, op_store, log_store, mock_log_action
    finally:
        await client.aclose()


AUTH = {"Authorization": "Bearer test-admin"}

_NOW = datetime(2025, 6, 15, tzinfo=UTC)


def _user_row(
    *,
    uid: str = "u1",
    email: str = "alice@example.com",
    status: str = "active",
    role: str = "free",
) -> dict[str, Any]:
    return {
        "id": uid,
        "email": email,
        "user_name": "Alice",
        "role": role,
        "status": status,
        "email_verified": True,
        "approval_note": None,
        "reviewed_at": None,
        "reviewed_by": None,
        "signup_reason": None,
        "admin_note": None,
        "created_at": _NOW,
        "last_login_at": None,
        "key_prefix": "hyi-abc",
        "key_status": "active",
        "usage_today": Decimal("0"),
        "usage_month": Decimal("0"),
        "usage_alltime": Decimal("0"),
    }


# ========================================================================
# Feature 1: User Search
# ========================================================================


@pytest.mark.asyncio
async def test_user_filter_providers_union_logged_and_routable(admin_client):
    """GET /admin/users/providers offers what the provider filter can match.

    A provider that only survives in api_logs — removed or renamed since —
    stays selectable, and a routed provider with no traffic yet is offered too.
    """
    client, op_store, _log_store, _log = admin_client
    op_store.list_user_activity_providers.return_value = ["retired-vendor", "test"]

    response = await client.get("/admin/users/providers", headers=AUTH)

    assert response.status_code == 200
    providers = {row["provider"]: row for row in response.json()["providers"]}
    assert providers["retired-vendor"] == {
        "provider": "retired-vendor",
        "display_name": "retired-vendor",
        "in_logs": True,
        "routable": False,
    }
    assert providers["test"]["in_logs"] is True
    assert providers["test"]["routable"] is True
    assert [row["provider"] for row in response.json()["providers"]] == sorted(providers)
    op_store.list_user_activity_providers.assert_awaited_once_with(days=30)


@pytest.mark.asyncio
async def test_user_filter_providers_requires_admin(admin_client):
    client, _op_store, _log_store, _log = admin_client
    response = await client.get("/admin/users/providers")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_list_users_search(admin_client):
    """GET /admin/users?search=alice returns matching users."""
    client, op_store, _log_store, _log = admin_client

    sc = {"all": 1, "pending_approval": 0, "active": 1, "suspended": 0, "rejected": 0, "deleted": 0}
    op_store.list_users.return_value = (1, [_user_row()], sc)

    response = await client.get("/admin/users?search=alice", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert len(data["users"]) == 1
    assert data["users"][0]["email"] == "alice@example.com"


@pytest.mark.asyncio
async def test_list_users_search_combined_with_status(admin_client):
    """GET /admin/users?status=active&search=alice combines both filters."""
    client, op_store, _log_store, _log = admin_client

    sc = {"all": 3, "pending_approval": 0, "active": 3, "suspended": 0, "rejected": 0, "deleted": 0}
    op_store.list_users.return_value = (0, [], sc)

    response = await client.get("/admin/users?status=active&search=nope", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 0
    assert len(data["users"]) == 0


@pytest.mark.asyncio
async def test_list_users_filters_by_role(admin_client):
    """GET /admin/users?role=admin lists that tier and still counts every tier."""
    client, op_store, _log_store, _log = admin_client

    sc = {
        "all": 4,
        "pending_approval": 0,
        "active": 4,
        "suspended": 0,
        "rejected": 0,
        "deleted": 0,
        "roles": {"free": 1, "pro": 2, "internal": 0, "admin": 1},
    }
    op_store.list_users.return_value = (1, [_user_row(role="admin")], sc)

    response = await client.get("/admin/users?role=admin", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["users"][0]["role"] == "admin"
    assert body["role_counts"] == {"free": 1, "pro": 2, "internal": 0, "admin": 1}
    assert op_store.list_users.await_args.kwargs["role"] == "admin"


@pytest.mark.asyncio
async def test_list_users_filters_service_accounts(admin_client):
    """GET /admin/users?service_account=true lists them and counts them unfiltered."""
    client, op_store, _log_store, _log = admin_client

    sc = {
        "all": 4,
        "pending_approval": 0,
        "active": 4,
        "suspended": 0,
        "rejected": 0,
        "deleted": 0,
        "roles": {"free": 1, "pro": 2, "internal": 0, "admin": 1},
        "service_accounts": 2,
    }
    row = {**_user_row(role="pro"), "is_service_account": True}
    op_store.list_users.return_value = (2, [row], sc)

    response = await client.get("/admin/users?service_account=true", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert body["service_account_count"] == 2
    assert body["users"][0]["is_service_account"] is True
    assert op_store.list_users.await_args.kwargs["service_account"] is True
    assert op_store.list_users.await_args.kwargs["role"] is None


@pytest.mark.asyncio
async def test_list_users_rejects_an_unknown_role(admin_client):
    client, op_store, _log_store, _log = admin_client

    response = await client.get("/admin/users?role=banana", headers=AUTH)

    assert response.status_code == 422
    op_store.list_users.assert_not_awaited()


def test_account_tier_lists_match_valid_roles():
    """RoleCounts and the list filter accept exactly the roles the gateway knows."""
    assert set(RoleCounts.model_fields) == set(VALID_ROLES)

    accepted: set[str] = set()
    for option in get_args(get_type_hints(list_users)["role"]):
        if get_origin(option) is Literal:
            accepted.update(get_args(option))
    assert accepted == set(VALID_ROLES)


@pytest.mark.asyncio
async def test_list_users_deleted_count(admin_client):
    """status_counts includes 'deleted' field."""
    client, op_store, _log_store, _log = admin_client

    sc = {"all": 2, "pending_approval": 0, "active": 1, "suspended": 0, "rejected": 0, "deleted": 1}
    op_store.list_users.return_value = (2, [_user_row()], sc)

    response = await client.get("/admin/users", headers=AUTH)

    assert response.status_code == 200
    counts = response.json()["status_counts"]
    assert counts["deleted"] == 1
    assert counts["active"] == 1


@pytest.fixture
def cny_ledger(monkeypatch):
    from serving import accounting

    policy = accounting.AccountingPolicy("CNY", Decimal("6.7180"), "2026-11-05", "synthetic")
    monkeypatch.setattr(accounting, "_policy", policy)
    return policy


@pytest.mark.asyncio
async def test_list_users_opens_without_a_threshold_under_a_stale_currency(
    admin_client, cny_ledger
):
    """A console loaded before the ledger moved to CNY still opens the list.

    It names the currency it was loaded under (USD) on every request. With no
    spend threshold nothing in the request depends on it, so the list is not
    refused.
    """
    client, op_store, _log_store, _log = admin_client
    op_store.list_users.return_value = (1, [_user_row()], {"all": 1, "active": 1})

    response = await client.get("/admin/users?currency=USD&status=active", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["total"] == 1
    kwargs = op_store.list_users.await_args.kwargs
    assert kwargs["min_cost_today"] is None
    assert kwargs["min_cost_month"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", ["min_cost_today", "min_cost_month"])
async def test_list_users_refuses_a_threshold_read_under_another_currency(
    admin_client, cny_ledger, threshold
):
    client, op_store, _log_store, _log = admin_client

    response = await client.get(f"/admin/users?currency=USD&{threshold}=5", headers=AUTH)

    assert response.status_code == 409
    op_store.list_users.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_users_reads_a_threshold_in_the_ledger_currency(admin_client, cny_ledger):
    client, op_store, _log_store, _log = admin_client

    response = await client.get("/admin/users?currency=CNY&min_cost_today=67.18", headers=AUTH)

    assert response.status_code == 200
    kwargs = op_store.list_users.await_args.kwargs
    assert kwargs["min_cost_today"] == Decimal("10")
    assert kwargs["min_cost_month"] is None


# ========================================================================
# Feature 2: Audit Log
# ========================================================================


def _audit_row(
    *,
    action: str = "approve_user",
    target: str = "u1",
    success: bool = True,
) -> dict[str, Any]:
    return {
        "id": 1,
        "timestamp": _NOW,
        "admin_ip": "admin@test",
        "action": action,
        "target_user_id": target,
        "details": '{"email": "alice@example.com"}',
        "success": success,
    }


@pytest.mark.asyncio
async def test_list_audit_log_success(admin_client):
    """GET /admin/audit-log returns entries."""
    client, op_store, _log_store, _log = admin_client
    op_store.list_audit_log.return_value = (
        2,
        [_audit_row(action="approve_user"), _audit_row(action="reject_user")],
    )

    response = await client.get("/admin/audit-log", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert len(data["entries"]) == 2
    assert data["entries"][0]["action"] == "approve_user"


@pytest.mark.asyncio
async def test_list_audit_log_returns_attribution_and_legacy_rows_as_stored(admin_client):
    """New rows carry actor, source and typed target; legacy rows read as not recorded.

    A legacy row keeps its raw ``admin_ip`` (here an email, as some writers
    stored) and a ``target_user_id`` that is not a user (a provider name, as
    the provider toggle stored): both come back exactly as written, with the
    attribution fields null, never re-typed from what the values look like.
    """
    client, op_store, _log_store, _log = admin_client
    attributed = {
        **_audit_row(action="models.concurrency.update", target="ignored"),
        "id": 2,
        "admin_ip": "198.51.100.4",
        "target_user_id": None,
        "actor_type": "admin",
        "actor_id": "u-admin",
        "source_ip": "198.51.100.4",
        "target_type": "model",
        "target_id": "glm-4.6",
    }
    legacy = {
        **_audit_row(action="providers.disabled.update", target="openrouter"),
        "id": 1,
        "admin_ip": "admin@test",
    }
    op_store.list_audit_log.return_value = (2, [attributed, legacy])

    response = await client.get("/admin/audit-log", headers=AUTH)

    assert response.status_code == 200
    new_entry, old_entry = response.json()["entries"]
    assert new_entry["actor_type"] == "admin"
    assert new_entry["actor_id"] == "u-admin"
    assert new_entry["source_ip"] == "198.51.100.4"
    assert (new_entry["target_type"], new_entry["target_id"]) == ("model", "glm-4.6")
    assert new_entry["target_user_id"] is None
    assert old_entry["admin_ip"] == "admin@test"
    assert old_entry["target_user_id"] == "openrouter"
    for field in ("actor_type", "actor_id", "source_ip", "target_type", "target_id"):
        assert old_entry[field] is None


@pytest.mark.asyncio
async def test_list_audit_log_filter_by_action(admin_client):
    """GET /admin/audit-log?action=approve_user filters correctly."""
    client, op_store, _log_store, _log = admin_client
    op_store.list_audit_log.return_value = (1, [_audit_row(action="approve_user")])

    response = await client.get("/admin/audit-log?action=approve_user", headers=AUTH)

    assert response.status_code == 200
    op_store.list_audit_log.assert_awaited_once()
    call_kwargs = op_store.list_audit_log.await_args.kwargs
    assert call_kwargs["action"] == "approve_user"


@pytest.mark.asyncio
async def test_list_audit_actions_returns_recorded_actions(admin_client):
    """GET /admin/audit-log/actions lists every recorded action, e.g. config.update."""
    client, op_store, _log_store, _log = admin_client
    op_store.list_audit_actions.return_value = ["approve_user", "config.update"]

    response = await client.get("/admin/audit-log/actions", headers=AUTH)

    assert response.status_code == 200
    assert response.json() == {"actions": ["approve_user", "config.update"]}
    op_store.list_audit_actions.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_list_audit_actions_requires_admin(admin_client):
    client, op_store, _log_store, _log = admin_client

    response = await client.get("/admin/audit-log/actions")

    assert response.status_code in (401, 403)
    op_store.list_audit_actions.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_audit_log_pagination(admin_client):
    """GET /admin/audit-log?limit=10&offset=20 passes pagination."""
    client, op_store, _log_store, _log = admin_client
    op_store.list_audit_log.return_value = (50, [])

    response = await client.get("/admin/audit-log?limit=10&offset=20", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 50
    call_kwargs = op_store.list_audit_log.await_args.kwargs
    assert call_kwargs["limit"] == 10
    assert call_kwargs["offset"] == 20


@pytest.mark.asyncio
async def test_list_audit_log_jsonb_string_parsing(admin_client):
    """Audit log handles JSONB returned as string (asyncpg edge case)."""
    client, op_store, _log_store, _log = admin_client
    row = _audit_row()
    row["details"] = '{"key": "value"}'  # JSON string, not dict
    op_store.list_audit_log.return_value = (1, [row])

    response = await client.get("/admin/audit-log", headers=AUTH)

    assert response.status_code == 200
    entry = response.json()["entries"][0]
    assert entry["details"] == {"key": "value"}


@pytest.mark.asyncio
async def test_list_audit_log_requires_auth(admin_client):
    """GET /admin/audit-log without auth returns 401."""
    client, _op_store, _log_store, _log = admin_client
    response = await client.get("/admin/audit-log")
    assert response.status_code == 401


# ========================================================================
# Feature 3: Delete User
# ========================================================================


@pytest.mark.asyncio
async def test_delete_user_success(admin_client):
    """POST /admin/users/{id}/delete soft-deletes and cleans up."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "active",
    }

    response = await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": "Account requested deletion"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "deleted"
    assert body["email"] == "alice@example.com"
    op_store.delete_user.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_user_self_guard_keeps_actor_attribution(admin_client):
    """The self-delete guard reads the request; the store write still names the actor.

    An ADMIN_TOKEN caller has no account, so the guard never matches it, and the
    soft delete's in-transaction audit row is attributed to the shared token.
    """
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "active",
    }

    response = await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": "Account requested deletion"},
    )

    assert response.status_code == 200, response.text
    actor = op_store.delete_user.await_args.kwargs["actor"]
    assert actor.type == "admin_token"
    assert actor.id is None


@pytest.mark.asyncio
async def test_delete_user_from_suspended(admin_client):
    """Suspended users can be deleted."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "bob@example.com",
        "status": "suspended",
    }

    response = await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": "Policy violation"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "deleted"


@pytest.mark.asyncio
async def test_delete_user_rejects_pending(admin_client):
    """Cannot delete a user with status 'pending_approval' — returns 409."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "carol@example.com",
        "status": "pending_approval",
    }

    response = await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": "test"},
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_delete_user_rejects_already_deleted(admin_client):
    """Cannot delete an already-deleted user — returns 409."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "dave@example.com",
        "status": "deleted",
    }

    response = await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": "test"},
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_delete_user_rejects_rejected(admin_client):
    """Cannot delete a user with status 'rejected' — returns 409."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "eve@example.com",
        "status": "rejected",
    }

    response = await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": "test"},
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_delete_user_not_found(admin_client):
    """Delete non-existent user returns 404."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = None

    response = await client.post(
        "/admin/users/missing/delete",
        headers=AUTH,
        json={"reason": "test"},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_delete_user_blank_reason_rejected(admin_client):
    """Whitespace-only reason is rejected with 422."""
    client, _op_store, _log_store, _log = admin_client

    response = await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": "   "},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_delete_user_empty_reason_rejected(admin_client):
    """Empty reason string is rejected with 422."""
    client, _op_store, _log_store, _log = admin_client

    response = await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": ""},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_delete_user_requires_auth(admin_client):
    """POST /admin/users/{id}/delete without auth returns 401."""
    client, _op_store, _log_store, _log = admin_client
    response = await client.post(
        "/admin/users/u1/delete",
        json={"reason": "test"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_delete_user_key_cleanup_covers_legacy_user_id(admin_client):
    """delete_user is called with the user's email for audit."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "active",
    }

    await client.post(
        "/admin/users/u1/delete",
        headers=AUTH,
        json={"reason": "cleanup"},
    )

    op_store.delete_user.assert_awaited_once()
    call_kwargs = op_store.delete_user.await_args.kwargs
    assert call_kwargs["email"] == "alice@example.com"


@pytest.mark.asyncio
async def test_delete_user_passes_the_admitted_actor_to_its_transaction(admin_client):
    """The transactional delete is attributed to whoever was admitted, not dropped.

    ``delete_user`` writes its audit row inside its own transaction, so the
    route hands it the actor; the shared token is recorded as itself, with no
    account id and the request's address, never as an email or a guessed user.
    """
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "active",
    }

    response = await client.post("/admin/users/u1/delete", headers=AUTH, json={"reason": "x"})

    assert response.status_code == 200
    call_kwargs = op_store.delete_user.await_args.kwargs
    actor = call_kwargs["actor"]
    assert isinstance(actor, AuditActor)
    assert actor.type == "admin_token"
    assert actor.id is None
    # The address comes from the actor; no separate, possibly different one.
    assert "admin_ip" not in call_kwargs


# ========================================================================
# PATCH /admin/users/{id} — delete bypass guard
# ========================================================================


@pytest.mark.asyncio
async def test_patch_user_rejects_deleted_status(admin_client):
    """PATCH /admin/users/{id} with status=deleted is rejected by schema."""
    client, _op_store, _log_store, _log = admin_client

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"status": "deleted"},
    )

    # Schema validation rejects 'deleted' (pattern only allows active|suspended)
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_patch_user_refuses_a_quota_for_a_keyless_user_before_writing(admin_client):
    """The quota lives on the key; refusing it must not leave the rest applied unaudited."""
    client, op_store, _log_store, mock_log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    op_store.get_active_key_by_account.return_value = None

    response = await client.patch(
        "/admin/users/u1", headers=AUTH, json={"role": "admin", "quota_daily_cost_usd": 5}
    )

    assert response.status_code == 409
    op_store.update_user_fields.assert_not_awaited()
    mock_log.assert_not_awaited()


@pytest.mark.asyncio
async def test_patch_user_refuses_a_quota_with_a_suspension_before_writing(admin_client):
    """Suspending revokes the key the quota would be written to."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    op_store.get_active_key_by_account.return_value = {"key_prefix": "hyi-abc"}
    op_store.suspend_user = AsyncMock()

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"status": "suspended", "quota_daily_cost_usd": 5},
    )

    assert response.status_code == 409
    op_store.suspend_user.assert_not_awaited()


ADMIN_PASSWORD = "correct-admin-password"


@pytest.fixture
def signed_in_admin(admin_client, monkeypatch):
    """The same app, with an administrator signed in to the console instead of ADMIN_TOKEN."""
    client, op_store, _log_store, log_action = admin_client
    app = client._transport.app

    async def console_session(request: Request) -> str:
        request.state.admin_user_id = "u-admin"
        request.state.audit_actor = AuditActor.admin("u-admin", "127.0.0.1")
        return "admin@example.com"

    app.dependency_overrides[verify_admin_access] = console_session
    accounts = {
        "u-admin": {"id": "u-admin", "email": "admin@example.com", "password_hash": "h"},
        "u1": _user_row(role="free"),
    }
    op_store.get_user_by_id = AsyncMock(side_effect=accounts.get)
    monkeypatch.setattr(
        password_utils, "verify_password", lambda plain, _hash: plain == ADMIN_PASSWORD
    )
    reset_login_rate_limit_state()
    yield client, op_store, log_action, accounts
    reset_login_rate_limit_state()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["pro", "internal", "admin"])
async def test_the_admin_token_cannot_raise_an_accounts_role(admin_client, role):
    """An account whose password the caller knows, raised, would outlast the token."""
    client, op_store, _log_store, mock_log = admin_client
    op_store.get_user_by_id.return_value = _user_row(role="free")

    response = await client.patch(
        "/admin/users/u1", headers=AUTH, json={"role": role, "password": "anything"}
    )

    assert response.status_code == 403
    assert "admin token cannot confirm" in response.json()["detail"]
    op_store.update_user_fields.assert_not_awaited()
    mock_log.assert_not_awaited()


@pytest.mark.asyncio
async def test_lowering_a_role_needs_no_password(admin_client):
    client, op_store, _log_store, _mock_log = admin_client
    op_store.get_user_by_id.return_value = _user_row(role="internal")

    response = await client.patch("/admin/users/u1", headers=AUTH, json={"role": "pro"})

    assert response.status_code == 200, response.text
    op_store.update_user_fields.assert_awaited_once_with("u1", role="pro")
    assert _mock_log.await_args.kwargs["details"]["previous_role"] == "internal"


@pytest.mark.asyncio
async def test_an_update_without_a_role_records_no_previous_role(admin_client):
    client, op_store, _log_store, mock_log = admin_client
    op_store.get_user_by_id.return_value = _user_row(role="internal")

    response = await client.patch("/admin/users/u1", headers=AUTH, json={"admin_note": "hi"})

    assert response.status_code == 200, response.text
    assert "previous_role" not in mock_log.await_args.kwargs["details"]


@pytest.mark.asyncio
async def test_raising_a_role_needs_the_administrators_password(signed_in_admin):
    client, op_store, mock_log, _accounts = signed_in_admin

    for body in ({"role": "admin"}, {"role": "admin", "password": "wrong"}):
        refused = await client.patch("/admin/users/u1", headers=AUTH, json=body)
        assert refused.status_code == 400
        assert refused.json()["detail"] == "Current password is incorrect."
    op_store.update_user_fields.assert_not_awaited()
    mock_log.assert_not_awaited()

    response = await client.patch(
        "/admin/users/u1", headers=AUTH, json={"role": "admin", "password": ADMIN_PASSWORD}
    )

    assert response.status_code == 200, response.text
    assert response.json()["updated_fields"] == ["role"]
    op_store.update_user_fields.assert_awaited_once_with("u1", role="admin")
    details = mock_log.await_args.kwargs["details"]
    assert details["values"] == {"role": "admin"}
    # The role before the write, so a grant can be told from a resent role.
    assert details["previous_role"] == "free"
    assert ADMIN_PASSWORD not in repr(mock_log.await_args_list)


@pytest.mark.asyncio
async def test_patch_user_sets_admin_note(admin_client):
    """PATCH /admin/users/{id} persists a free-text admin note."""
    client, op_store, _log_store, mock_log = admin_client
    op_store.get_user_by_id.return_value = _user_row()

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"admin_note": "  VIP customer — handle with care  "},
    )

    assert response.status_code == 200
    # Stored trimmed.
    op_store.update_user_fields.assert_awaited_once_with(
        "u1", admin_note="VIP customer — handle with care"
    )
    assert response.json()["updated_fields"] == ["admin_note"]
    audit_payload = mock_log.await_args.kwargs["details"]
    assert audit_payload["values"]["admin_note"] == "VIP customer — handle with care"


@pytest.mark.asyncio
async def test_patch_user_clears_admin_note_with_blank(admin_client):
    """A blank/whitespace admin_note clears the note (stored as NULL)."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"admin_note": "   "},
    )

    assert response.status_code == 200
    op_store.update_user_fields.assert_awaited_once_with("u1", admin_note=None)


@pytest.mark.asyncio
async def test_patch_user_rejects_overlong_admin_note(admin_client):
    """admin_note longer than the schema limit is rejected (422)."""
    client, _op_store, _log_store, _log = admin_client

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"admin_note": "x" * 2001},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_get_user_detail_returns_admin_note(admin_client):
    """GET /admin/users/{id}/detail surfaces the stored admin note."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {**_user_row(), "admin_note": "watch this user"}
    op_store.get_active_key_by_account.return_value = None
    log_store.get_user_detail_usage = AsyncMock(
        return_value={"avg_turns": None, "avg_user_turns": None}
    )

    response = await client.get("/admin/users/u1/detail", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["admin_note"] == "watch this user"
    assert response.json()["two_factor_enabled"] is False


@pytest.mark.asyncio
async def test_get_user_detail_says_whether_the_account_has_an_authenticator(admin_client):
    """A confirmed authenticator shows; a secret that was only shown does not."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    log_store.get_user_detail_usage = AsyncMock(return_value={})

    op_store.get_two_factor.return_value = {"confirmed_at": None}
    pending = await client.get("/admin/users/u1/detail", headers=AUTH)
    op_store.get_two_factor.return_value = {"confirmed_at": datetime.now(UTC)}
    confirmed = await client.get("/admin/users/u1/detail", headers=AUTH)

    assert pending.json()["two_factor_enabled"] is False
    assert confirmed.json()["two_factor_enabled"] is True


@pytest.mark.asyncio
async def test_patch_user_sets_suspension_message(admin_client):
    """PATCH /admin/users/{id} persists a trimmed user-facing suspension message."""
    client, op_store, _log_store, mock_log = admin_client
    op_store.get_user_by_id.return_value = _user_row()

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"suspension_message": "  Contact support to appeal.  "},
    )

    assert response.status_code == 200
    op_store.update_user_fields.assert_awaited_once_with(
        "u1", suspension_message="Contact support to appeal."
    )
    assert response.json()["updated_fields"] == ["suspension_message"]
    audit_payload = mock_log.await_args.kwargs["details"]
    assert audit_payload["values"]["suspension_message"] == "Contact support to appeal."


@pytest.mark.asyncio
async def test_patch_user_clears_suspension_message_with_blank(admin_client):
    """A blank/whitespace suspension_message clears it (stored as NULL)."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"suspension_message": "   "},
    )

    assert response.status_code == 200
    op_store.update_user_fields.assert_awaited_once_with("u1", suspension_message=None)


@pytest.mark.asyncio
async def test_patch_user_rejects_overlong_suspension_message(admin_client):
    """suspension_message longer than the schema limit is rejected (422)."""
    client, _op_store, _log_store, _log = admin_client

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"suspension_message": "x" * 2001},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_get_user_detail_returns_suspension_message(admin_client):
    """GET /admin/users/{id}/detail surfaces the stored suspension message."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        **_user_row(),
        "suspension_message": "Suspended for review.",
    }
    op_store.get_active_key_by_account.return_value = None
    log_store.get_user_detail_usage = AsyncMock(
        return_value={"avg_turns": None, "avg_user_turns": None}
    )

    response = await client.get("/admin/users/u1/detail", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["suspension_message"] == "Suspended for review."


@pytest.mark.asyncio
async def test_get_user_detail_returns_disabled_models(admin_client):
    """GET /admin/users/{id}/detail exposes normalized disabled_models."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        **_user_row(),
        "preferences": {"disabled_models": ["z-model", "a-model", "a-model", 123]},
    }
    op_store.get_active_key_by_account.return_value = None
    # Detail usage is read whenever the log store exists (even without an active
    # key), so the turn averages stay consistent with the bulk list endpoint.
    log_store.get_user_detail_usage = AsyncMock(
        return_value={"avg_turns": None, "avg_user_turns": None}
    )

    response = await client.get("/admin/users/u1/detail", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["disabled_models"] == ["a-model", "z-model"]


@pytest.mark.asyncio
async def test_get_user_detail_returns_ask_question_fraction(admin_client):
    """GET /admin/users/{id}/detail surfaces the all-time ask-question fraction."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    op_store.get_active_key_by_account.return_value = None
    log_store.get_user_detail_usage = AsyncMock(
        return_value={
            "avg_turns": None,
            "avg_user_turns": None,
            "ask_question_fraction": 0.5,
        }
    )

    response = await client.get("/admin/users/u1/detail", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["ask_question_fraction"] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_get_user_detail_gates_activity_stats(admin_client):
    """Activity stats (turn averages, ask-question share) are computed only when
    ``include_activity_stats=true`` so the default row-expand stays fast."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    op_store.get_active_key_by_account.return_value = None
    log_store.get_user_detail_usage = AsyncMock(
        return_value={
            "avg_turns": None,
            "avg_user_turns": None,
            "ask_question_fraction": None,
        }
    )

    # Default: the expensive full-history scan is skipped.
    response = await client.get("/admin/users/u1/detail", headers=AUTH)
    assert response.status_code == 200
    log_store.get_user_detail_usage.assert_awaited_once_with("u1", include_activity_stats=False)

    # Opt-in via query param forwards the flag to the store.
    log_store.get_user_detail_usage.reset_mock()
    response = await client.get("/admin/users/u1/detail?include_activity_stats=true", headers=AUTH)
    assert response.status_code == 200
    log_store.get_user_detail_usage.assert_awaited_once_with("u1", include_activity_stats=True)


@pytest.mark.asyncio
async def test_patch_user_updates_disabled_models(admin_client):
    """PATCH /admin/users/{id} stores normalized disabled_models in preferences."""
    client, op_store, _log_store, mock_log = admin_client
    op_store.get_user_by_id.return_value = {
        **_user_row(),
        "preferences": {"theme": "dark", "disabled_models": ["old-model"]},
    }
    op_store.get_user_preferences = AsyncMock(
        return_value={"theme": "dark", "disabled_models": ["old-model"]}
    )

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"disabled_models": ["z-model", "a-model", "a-model"]},
    )

    assert response.status_code == 200
    # Only the one key is written: the user's other preferences ("theme") are
    # not read back and rewritten, so a concurrent change to them survives.
    op_store.set_user_preference.assert_awaited_once_with(
        "u1", "disabled_models", ["a-model", "z-model"]
    )
    assert response.json()["updated_fields"] == ["disabled_models"]
    audit_payload = mock_log.await_args.kwargs["details"]
    assert audit_payload["values"]["disabled_models"] == ["a-model", "z-model"]


@pytest.mark.asyncio
async def test_patch_user_prunes_stale_disabled_models(admin_client):
    """PATCH /admin/users/{id} tolerates stale legacy ids already in preferences."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        **_user_row(),
        "preferences": {"disabled_models": ["old-retired-model"]},
    }
    op_store.get_user_preferences = AsyncMock(
        return_value={"disabled_models": ["old-retired-model"]}
    )

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"disabled_models": ["old-retired-model", "a-model"]},
    )

    assert response.status_code == 200
    op_store.set_user_preference.assert_awaited_once_with("u1", "disabled_models", ["a-model"])


@pytest.mark.asyncio
async def test_patch_user_drops_unknown_disabled_models(admin_client):
    """PATCH /admin/users/{id} silently drops unknown disabled model ids."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {**_user_row(), "preferences": {}}
    op_store.get_user_preferences = AsyncMock(return_value={})

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"disabled_models": ["definitely-unknown-model", "a-model"]},
    )

    assert response.status_code == 200
    op_store.set_user_preference.assert_awaited_once_with("u1", "disabled_models", ["a-model"])


# ========================================================================
# Feature 4: Sort by Usage
# ========================================================================


def _user_row_with_usage(
    *,
    uid: str = "u1",
    email: str = "alice@example.com",
    status: str = "active",
    role: str = "free",
    usage_today: Decimal = Decimal("0"),
    usage_month: Decimal = Decimal("0"),
    usage_alltime: Decimal = Decimal("0"),
    usage_alltime_requests: int = 0,
    usage_alltime_tokens: int = 0,
    key_prefix: str | None = "hyi-abc",
    last_login_at: datetime | None = None,
    signup_reason: str | None = None,
) -> dict[str, Any]:
    """User row with optional CTE usage columns."""
    return {
        "id": uid,
        "email": email,
        "user_name": "Alice",
        "role": role,
        "status": status,
        "email_verified": True,
        "approval_note": None,
        "reviewed_at": None,
        "reviewed_by": None,
        "signup_reason": signup_reason,
        "created_at": _NOW,
        "last_login_at": last_login_at,
        "key_prefix": key_prefix,
        "key_status": "active" if key_prefix else None,
        "usage_today": usage_today,
        "usage_month": usage_month,
        "usage_alltime": usage_alltime,
        "usage_alltime_requests": usage_alltime_requests,
        "usage_alltime_tokens": usage_alltime_tokens,
    }


_EMPTY_SC = {
    "all": 0,
    "pending_approval": 0,
    "active": 0,
    "suspended": 0,
    "rejected": 0,
    "deleted": 0,
}


@pytest.mark.asyncio
async def test_sort_by_default_no_cte(admin_client):
    """Default sort_by=created uses no CTEs — same path as before."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 1, "active": 1}
    op_store.list_users.return_value = (1, [_user_row()], sc)

    response = await client.get("/admin/users", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert len(data["users"]) == 1


@pytest.mark.asyncio
async def test_signup_reason_surfaced_in_list(admin_client):
    """The signup reason is returned so admins can review pending users."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 1, "pending_approval": 1}
    reason = "Building a course assistant for CS50."
    op_store.list_users.return_value = (
        1,
        [_user_row_with_usage(status="pending_approval", signup_reason=reason)],
        sc,
    )

    response = await client.get("/admin/users", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert data["users"][0]["signup_reason"] == reason


@pytest.mark.asyncio
async def test_sort_by_cost_today(admin_client):
    """sort_by=cost_today sorts by usage_today."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 2, "active": 2}
    rows = [
        _user_row_with_usage(uid="u1", email="big@e.com", usage_today=Decimal("50.00")),
        _user_row_with_usage(uid="u2", email="small@e.com", usage_today=Decimal("1.00")),
    ]
    op_store.list_users.return_value = (2, rows, sc)

    response = await client.get("/admin/users?sort_by=cost_today", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert len(data["users"]) == 2
    assert float(data["users"][0]["usage_today_usd"]) == 50.0
    assert float(data["users"][1]["usage_today_usd"]) == 1.0


@pytest.mark.asyncio
async def test_sort_by_cost_alltime(admin_client):
    """sort_by=cost_alltime uses all 3 usage dimensions."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 2, "active": 2}
    rows = [
        _user_row_with_usage(
            uid="u1",
            email="whale@e.com",
            usage_today=Decimal("10"),
            usage_month=Decimal("100"),
            usage_alltime=Decimal("5000"),
        ),
        _user_row_with_usage(
            uid="u2",
            email="small@e.com",
            usage_today=Decimal("1"),
            usage_month=Decimal("5"),
            usage_alltime=Decimal("20"),
        ),
    ]
    op_store.list_users.return_value = (2, rows, sc)

    response = await client.get("/admin/users?sort_by=cost_alltime", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert len(data["users"]) == 2
    assert float(data["users"][0]["usage_alltime_usd"]) == 5000.0
    assert float(data["users"][1]["usage_alltime_usd"]) == 20.0


@pytest.mark.asyncio
async def test_sort_by_requests(admin_client):
    """sort_by=requests surfaces and orders by all-time request count."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 2, "active": 2}
    rows = [
        _user_row_with_usage(uid="u1", email="busy@e.com", usage_alltime_requests=4200),
        _user_row_with_usage(uid="u2", email="quiet@e.com", usage_alltime_requests=7),
    ]
    op_store.list_users.return_value = (2, rows, sc)

    response = await client.get("/admin/users?sort_by=requests", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert op_store.list_users.call_args.kwargs["sort_by"] == "requests"
    assert data["users"][0]["usage_alltime_requests"] == 4200
    assert data["users"][1]["usage_alltime_requests"] == 7


@pytest.mark.asyncio
async def test_sort_by_tokens(admin_client):
    """sort_by=tokens surfaces and orders by all-time total tokens."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 2, "active": 2}
    rows = [
        _user_row_with_usage(uid="u1", email="whale@e.com", usage_alltime_tokens=9_000_000),
        _user_row_with_usage(uid="u2", email="minnow@e.com", usage_alltime_tokens=512),
    ]
    op_store.list_users.return_value = (2, rows, sc)

    response = await client.get("/admin/users?sort_by=tokens", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert op_store.list_users.call_args.kwargs["sort_by"] == "tokens"
    assert data["users"][0]["usage_alltime_tokens"] == 9_000_000
    assert data["users"][1]["usage_alltime_tokens"] == 512


@pytest.mark.asyncio
async def test_usage_totals_returned_by_default(admin_client):
    """usage_alltime_requests/tokens are returned even without sorting by them."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 1, "active": 1}
    row = _user_row_with_usage(usage_alltime_requests=12, usage_alltime_tokens=3456)
    row.update(
        usage_alltime_prompt_tokens=3000,
        usage_alltime_completion_tokens=456,
        usage_alltime_cache_read_tokens=2400,
    )
    op_store.list_users.return_value = (1, [row], sc)

    response = await client.get("/admin/users", headers=AUTH)

    assert response.status_code == 200
    user = response.json()["users"][0]
    assert user["usage_alltime_requests"] == 12
    assert user["usage_alltime_tokens"] == 3456
    assert user["usage_alltime_prompt_tokens"] == 3000
    assert user["usage_alltime_completion_tokens"] == 456
    assert user["usage_alltime_cache_read_tokens"] == 2400


@pytest.mark.asyncio
async def test_sort_by_last_login_no_cte(admin_client):
    """sort_by=last_login uses simple path (no CTEs)."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 1, "active": 1}
    op_store.list_users.return_value = (1, [_user_row()], sc)

    response = await client.get("/admin/users?sort_by=last_login", headers=AUTH)

    assert response.status_code == 200
    data = response.json()
    assert len(data["users"]) == 1


@pytest.mark.asyncio
async def test_sort_by_combined_with_filter_and_search(admin_client):
    """sort_by + status + search all work together."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 5, "active": 5}
    rows = [_user_row_with_usage(uid="u1", email="john@e.com", usage_month=Decimal("42"))]
    op_store.list_users.return_value = (1, rows, sc)

    response = await client.get(
        "/admin/users?status=active&search=john&sort_by=cost_month",
        headers=AUTH,
    )

    assert response.status_code == 200
    data = response.json()
    assert len(data["users"]) == 1
    assert float(data["users"][0]["usage_month_usd"]) == 42.0


@pytest.mark.asyncio
async def test_sort_by_invalid_value_returns_422(admin_client):
    """sort_by=invalid returns 422 validation error."""
    client, _op_store, _log_store, _log = admin_client

    response = await client.get("/admin/users?sort_by=invalid", headers=AUTH)

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_sort_tie_breaker_in_order_clause(admin_client):
    """All sort options return 200."""
    client, op_store, _log_store, _log = admin_client

    for sort_val in (
        "created",
        "cost_today",
        "cost_month",
        "cost_alltime",
        "last_login",
        "requests",
        "tokens",
    ):
        op_store.list_users.return_value = (0, [], _EMPTY_SC)
        response = await client.get(f"/admin/users?sort_by={sort_val}", headers=AUTH)
        assert response.status_code == 200, f"Failed for sort_by={sort_val}"


@pytest.mark.asyncio
async def test_alltime_usage_returned_without_cost_sort(admin_client):
    """usage_alltime_usd is returned even when not sorting by cost_alltime."""
    client, op_store, _log_store, _log = admin_client

    sc = {**_EMPTY_SC, "all": 1, "active": 1}
    op_store.list_users.return_value = (
        1,
        [_user_row_with_usage(usage_alltime=Decimal("12.34"))],
        sc,
    )

    response = await client.get("/admin/users", headers=AUTH)

    assert response.status_code == 200
    user = response.json()["users"][0]
    assert float(user["usage_alltime_usd"]) == 12.34


# ========================================================================
# Feature 5: Resume User
# ========================================================================


@pytest.mark.asyncio
async def test_resume_user_success(admin_client):
    """POST /admin/users/{id}/resume flips deleted -> active."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }

    response = await client.post(
        "/admin/users/u1/resume",
        headers=AUTH,
        json={"reason": "false alarm"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "active"
    assert body["email"] == "alice@example.com"
    # Resume goes through op_store.resume_user(), which includes the
    # fence check internally.
    op_store.resume_user.assert_awaited_once()
    call_kwargs = op_store.resume_user.await_args.kwargs
    assert call_kwargs["email"] == "alice@example.com"
    assert call_kwargs["reason"] == "false alarm"
    assert "admin_id" in call_kwargs
    assert isinstance(call_kwargs["admin_id"], str)
    assert call_kwargs["actor"].type == "admin_token"
    assert call_kwargs["actor"].id is None
    assert "admin_ip" not in call_kwargs


@pytest.mark.asyncio
async def test_resume_user_not_deleted(admin_client):
    """Cannot resume a user that is not soft-deleted — 409."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "active",
    }

    response = await client.post(
        "/admin/users/u1/resume",
        headers=AUTH,
        json={"reason": "test"},
    )

    assert response.status_code == 409
    op_store.resume_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_user_not_found(admin_client):
    """Resume non-existent user returns 404."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = None

    response = await client.post(
        "/admin/users/missing/resume",
        headers=AUTH,
        json={"reason": "test"},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_resume_user_requires_auth(admin_client):
    """POST /admin/users/{id}/resume without auth returns 401."""
    client, _op_store, _log_store, _log = admin_client
    response = await client.post("/admin/users/u1/resume", json={"reason": "test"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_resume_user_reason_optional(admin_client):
    """resume_user accepts an empty body — reason is optional."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }

    response = await client.post("/admin/users/u1/resume", headers=AUTH, json={})

    assert response.status_code == 200
    # Resume goes through op_store.resume_user().
    op_store.resume_user.assert_awaited_once()


# ========================================================================
# Feature 6: Hard Delete User
# ========================================================================


@pytest.mark.asyncio
async def test_resume_user_blocked_when_fenced(admin_client):
    """Resuming a hard-deleted (fenced) account returns 409."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    _log_store.account_has_erasure_fence.return_value = True

    response = await client.post(
        "/admin/users/u1/resume",
        headers=AUTH,
        json={"reason": "test"},
    )

    assert response.status_code == 409
    assert "permanently" in response.json()["detail"].lower()
    op_store.resume_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_user_requires_soft_delete(admin_client):
    """Hard delete on an active user returns 409."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "active",
    }

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"confirm": True, "reason": "test"},
    )

    assert response.status_code == 409
    op_store.hard_delete_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_user_rejects_suspended(admin_client):
    """Hard delete on suspended user returns 409 — must soft-delete first."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "bob@example.com",
        "status": "suspended",
    }

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"confirm": True},
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_hard_delete_user_requires_confirm(admin_client):
    """confirm=False returns 400."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"confirm": False, "reason": "test"},
    )

    assert response.status_code == 400
    op_store.hard_delete_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_user_missing_confirm(admin_client):
    """Missing confirm field returns 422 (schema validation)."""
    client, _op_store, _log_store, _log = admin_client

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"reason": "test"},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_hard_delete_user_not_found(admin_client):
    """Hard delete non-existent user returns 404."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = None

    response = await client.post(
        "/admin/users/missing/hard-delete",
        headers=AUTH,
        json={"confirm": True},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_hard_delete_user_requires_auth(admin_client):
    """POST /admin/users/{id}/hard-delete without auth returns 401."""
    client, _op_store, _log_store, _log = admin_client
    response = await client.post("/admin/users/u1/hard-delete", json={"confirm": True})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_hard_delete_user_wipes_data(admin_client):
    """soft-deleted user can be hard-deleted; store + log_store are both invoked."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    op_store.hard_delete_user.return_value = {
        "users": 1,
        "api_keys": 2,
        "auth_sessions": 3,
        "email_verification_tokens": 0,
        "password_reset_tokens": 0,
        "user_daily_cost": 0,
        "admin_audit_log": 5,
    }
    log_store.hard_delete_user_data.return_value = {
        "api_logs": 5,
        "email_broadcast_recipients": 0,
    }

    # Track call order: log_store wipe must come BEFORE op_store wipe so a
    # partial failure leaves the user resumable.
    manager = MagicMock()
    manager.attach_mock(op_store.begin_hard_delete_user, "op_store_begin_hard_delete")
    manager.attach_mock(log_store.hard_delete_user_data, "log_store_hard_delete_data")
    manager.attach_mock(op_store.hard_delete_user, "op_store_hard_delete")

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"confirm": True, "reason": "user requested"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["email"] == "alice@example.com"
    assert "permanently deleted" in body["message"].lower()

    # Operational store wipe was called with the right args
    op_store.hard_delete_user.assert_awaited_once()
    call_kwargs = op_store.hard_delete_user.await_args.kwargs
    assert call_kwargs["claim_token"] == "claim-token"
    assert call_kwargs["email"] == "alice@example.com"
    assert call_kwargs["reason"] == "user requested"
    # admin_id is the verified admin's display identifier (JWT email or
    # ADMIN_TOKEN marker), kept in the details; who acted is the actor.
    assert "admin_id" in call_kwargs
    assert isinstance(call_kwargs["admin_id"], str)
    assert call_kwargs["actor"].type == "admin_token"
    assert call_kwargs["actor"].id is None
    assert "admin_ip" not in call_kwargs

    # LogStore wipe was issued with the user_id
    log_store.hard_delete_user_data.assert_awaited_once_with("u1")

    # Stored Responses API rows for the user are purged too.
    response_store = client._transport.app.state.services.responses_store
    response_store.delete_user_responses.assert_awaited_once_with("u1")

    # So are the user's batches, with their stored requests and results.
    batch_store = client._transport.app.state.services.batch_store
    batch_store.delete_user_batches.assert_awaited_once_with("u1")

    op_store.begin_hard_delete_user.assert_awaited_once_with("u1")

    # The operational claim precedes LogStore purge and final deletion.
    call_names = [c[0] for c in manager.mock_calls]
    claim_idx = call_names.index("op_store_begin_hard_delete")
    log_idx = call_names.index("log_store_hard_delete_data")
    op_store_idx = call_names.index("op_store_hard_delete")
    assert claim_idx < log_idx < op_store_idx, (
        f"log_store_hard_delete_data must run before op_store_hard_delete, got {call_names}"
    )


@pytest.mark.asyncio
async def test_hard_delete_purges_what_a_running_stream_writes_after_the_fence(admin_client):
    """Responses rows and cost counters go after the tombstone that keeps them out.

    A stream that outlives the hard delete saves its turn and records its cost
    when it ends; both writes check the tombstone, so each store must be purged
    after the fence is established, never before.
    """
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    op_store.hard_delete_user.return_value = {"users": 1}
    log_store.hard_delete_user_data.return_value = {"api_logs": 0}
    response_store = client._transport.app.state.services.responses_store
    manager = MagicMock()
    manager.attach_mock(log_store.hard_delete_user_data, "fence_and_api_logs")
    manager.attach_mock(response_store.delete_user_responses, "responses")
    manager.attach_mock(op_store.hard_delete_user, "account_and_cost_counters")

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"confirm": True, "reason": "user requested"},
    )

    assert response.status_code == 200
    assert [c[0] for c in manager.mock_calls] == [
        "fence_and_api_logs",
        "responses",
        "account_and_cost_counters",
    ]


@pytest.mark.asyncio
async def test_hard_delete_aborts_when_resume_wins_race(admin_client):
    """Hard-delete aborts when a concurrent resume wins the race.

    The operational claim detects a concurrent resume before the LogStore
    purge and returns 409 without touching either downstream store.
    """
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    from serving.exceptions import HardDeleteStateChanged

    op_store.begin_hard_delete_user.side_effect = HardDeleteStateChanged("reactivated")

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"confirm": True, "reason": "test"},
    )

    # Endpoint returns 409 (conflict) because state changed.
    assert response.status_code == 409
    assert "changed" in response.json()["detail"].lower()

    op_store.begin_hard_delete_user.assert_awaited_once_with("u1")
    log_store.hard_delete_user_data.assert_not_awaited()

    # But response_store, batch_store and op_store were NOT touched.
    response_store = client._transport.app.state.services.responses_store
    response_store.delete_user_responses.assert_not_awaited()
    batch_store = client._transport.app.state.services.batch_store
    batch_store.delete_user_batches.assert_not_awaited()
    op_store.hard_delete_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_purges_batches_before_the_account_rows(admin_client):
    """Batches go after the log purge and before the operational wipe.

    A failed batch purge leaves the user soft-deleted with the fence in place,
    so the admin's retry purges what is left.
    """
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    batch_store = client._transport.app.state.services.batch_store
    manager = MagicMock()
    manager.attach_mock(log_store.hard_delete_user_data, "log_store_hard_delete_data")
    manager.attach_mock(batch_store.delete_user_batches, "batch_store_delete_user_batches")
    manager.attach_mock(op_store.hard_delete_user, "op_store_hard_delete")

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"confirm": True},
    )

    assert response.status_code == 200
    call_names = [c[0] for c in manager.mock_calls]
    assert call_names == [
        "log_store_hard_delete_data",
        "batch_store_delete_user_batches",
        "op_store_hard_delete",
    ]


@pytest.mark.asyncio
async def test_hard_delete_stops_when_the_batch_purge_fails(admin_client):
    """The account rows stay, so the hard-delete can be retried."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    batch_store = client._transport.app.state.services.batch_store
    batch_store.delete_user_batches.side_effect = RuntimeError("batch store unavailable")

    with pytest.raises(RuntimeError, match="batch store unavailable"):
        await client.post(
            "/admin/users/u1/hard-delete",
            headers=AUTH,
            json={"confirm": True},
        )

    op_store.hard_delete_user.assert_not_awaited()
    # The log purge already established the fence, so the claim is kept.
    op_store.release_hard_delete_user_claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_works_without_a_batch_store(admin_client):
    """A deployment without a database-backed batch store has nothing to purge."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    client._transport.app.state.services.batch_store = None

    response = await client.post(
        "/admin/users/u1/hard-delete",
        headers=AUTH,
        json={"confirm": True},
    )

    assert response.status_code == 200
    op_store.hard_delete_user.assert_awaited_once()


@pytest.mark.asyncio
async def test_hard_delete_releases_claim_when_log_purge_fails(admin_client):
    """A failed pre-fence purge must not strand the operational claim."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    log_store.hard_delete_user_data.side_effect = RuntimeError("log store unavailable")
    log_store.account_has_erasure_fence.return_value = False

    with pytest.raises(RuntimeError, match="log store unavailable"):
        await client.post(
            "/admin/users/u1/hard-delete",
            headers=AUTH,
            json={"confirm": True},
        )

    op_store.begin_hard_delete_user.assert_awaited_once_with("u1")
    log_store.hard_delete_user_data.assert_awaited_once_with("u1")
    log_store.account_has_erasure_fence.assert_awaited_once_with("u1")
    op_store.release_hard_delete_user_claim.assert_awaited_once_with("u1", "claim-token")
    op_store.hard_delete_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_keeps_claim_when_fence_exists_after_failure(admin_client):
    """An ambiguous post-fence failure must retain the safety claim."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = {
        "id": "u1",
        "email": "alice@example.com",
        "status": "deleted",
    }
    log_store.hard_delete_user_data.side_effect = RuntimeError("ambiguous commit")
    log_store.account_has_erasure_fence.return_value = True

    with pytest.raises(RuntimeError, match="ambiguous commit"):
        await client.post(
            "/admin/users/u1/hard-delete",
            headers=AUTH,
            json={"confirm": True},
        )

    op_store.release_hard_delete_user_claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_user_cost_history_route(admin_client):
    """GET /admin/users/{id}/cost-history returns daily points."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_cost_history = AsyncMock(
        return_value=[
            {"day": "2025-06-14", "cost_usd": Decimal("1.50"), "requests": 3},
            {"day": "2025-06-15", "cost_usd": Decimal("2.00"), "requests": 5},
        ]
    )

    resp = await client.get("/admin/users/u1/cost-history?days=7", headers=AUTH)

    assert resp.status_code == 200
    body = resp.json()
    assert body["user_id"] == "u1"
    assert body["days"] == 7
    assert len(body["points"]) == 2
    assert body["points"][0]["day"] == "2025-06-14"
    op_store.get_user_cost_history.assert_awaited_once_with("u1", days=7)


@pytest.mark.asyncio
async def test_get_user_cost_history_default_days(admin_client):
    """Default days=7 if not specified."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_cost_history = AsyncMock(return_value=[])
    resp = await client.get("/admin/users/u1/cost-history", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["days"] == 7


@pytest.mark.asyncio
async def test_get_user_cost_history_validates_days(admin_client):
    """days outside 1..90 returns 422."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_cost_history = AsyncMock(return_value=[])
    resp = await client.get("/admin/users/u1/cost-history?days=0", headers=AUTH)
    assert resp.status_code == 422
    resp = await client.get("/admin/users/u1/cost-history?days=91", headers=AUTH)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_get_bulk_cost_history_route(admin_client):
    """GET /admin/users/cost-history?user_ids=a,b returns one block per user."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_bulk_user_cost_history = AsyncMock(
        return_value={
            "u1": [{"day": "2025-06-15", "cost_usd": Decimal("1.0"), "requests": 1}],
            "u2": [],
        }
    )

    resp = await client.get("/admin/users/cost-history?user_ids=u1,u2&days=7", headers=AUTH)

    assert resp.status_code == 200
    body = resp.json()
    assert set(body["histories"].keys()) == {"u1", "u2"}
    assert body["days"] == 7


@pytest.mark.asyncio
async def test_get_bulk_cost_history_empty_ids(admin_client):
    """Empty user_ids returns empty histories without hitting the store."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_bulk_user_cost_history = AsyncMock(return_value={})
    resp = await client.get("/admin/users/cost-history?user_ids=", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["histories"] == {}
    op_store.get_bulk_user_cost_history.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_bulk_cost_history_too_many_ids(admin_client):
    """More than 200 user_ids returns 422."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_bulk_user_cost_history = AsyncMock(return_value={})
    ids = ",".join(f"u{i}" for i in range(201))
    resp = await client.get(f"/admin/users/cost-history?user_ids={ids}", headers=AUTH)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_get_bulk_ask_question_fractions_route(admin_client):
    """GET /admin/users/ask-question-fractions returns one entry per user."""
    client, _op_store, log_store, _log = admin_client
    log_store.get_bulk_user_ask_question_fractions = AsyncMock(
        return_value={
            "u1": {"ask_question_fraction": 0.25, "n_requests": 8, "n_ask_requests": 2},
            "u2": {"ask_question_fraction": None, "n_requests": 0, "n_ask_requests": 0},
        }
    )

    resp = await client.get("/admin/users/ask-question-fractions?user_ids=u1,u2", headers=AUTH)

    assert resp.status_code == 200
    body = resp.json()
    assert set(body["fractions"].keys()) == {"u1", "u2"}
    assert body["fractions"]["u1"]["ask_question_fraction"] == pytest.approx(0.25)
    assert body["fractions"]["u1"]["n_ask_requests"] == 2
    assert body["fractions"]["u2"]["ask_question_fraction"] is None


@pytest.mark.asyncio
async def test_get_bulk_ask_question_fractions_empty_ids(admin_client):
    """Empty user_ids returns empty fractions without hitting the store."""
    client, _op_store, log_store, _log = admin_client
    log_store.get_bulk_user_ask_question_fractions = AsyncMock(return_value={})
    resp = await client.get("/admin/users/ask-question-fractions?user_ids=", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json()["fractions"] == {}
    log_store.get_bulk_user_ask_question_fractions.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_bulk_ask_question_fractions_too_many_ids(admin_client):
    """More than 200 user_ids returns 422."""
    client, _op_store, log_store, _log = admin_client
    log_store.get_bulk_user_ask_question_fractions = AsyncMock(return_value={})
    ids = ",".join(f"u{i}" for i in range(201))
    resp = await client.get(f"/admin/users/ask-question-fractions?user_ids={ids}", headers=AUTH)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_get_users_summary_route(admin_client):
    """GET /admin/users/summary returns the four cards."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_users_summary = AsyncMock(
        return_value={
            "pending": {"count": 3, "top": []},
            "top_spenders_today": {"count": 10, "top": []},
            "anomalies": {"count": 1, "top": []},
            "near_quota": {"count": 2, "top": []},
        }
    )

    resp = await client.get("/admin/users/summary", headers=AUTH)

    assert resp.status_code == 200
    body = resp.json()
    assert body["pending"]["count"] == 3
    assert body["anomalies"]["count"] == 1
    assert body["top_spenders_today"]["count"] == 10
    assert body["near_quota"]["count"] == 2


@pytest.mark.asyncio
async def test_list_users_passes_new_filters_through(admin_client):
    """GET /admin/users?<new filters> forwards them to op_store.list_users."""
    client, op_store, _log_store, _log = admin_client
    op_store.list_users = AsyncMock(return_value=(0, [], {}))
    op_store.list_user_activity_providers = AsyncMock(return_value=[])

    resp = await client.get(
        "/admin/users?min_cost_today=5&quota_state=near&provider=anthropic&active_within_hours=24",
        headers=AUTH,
    )
    assert resp.status_code == 200

    op_store.list_users.assert_awaited_once()
    kwargs = op_store.list_users.await_args.kwargs
    assert kwargs["min_cost_today"] == Decimal("5")
    assert kwargs["quota_state"] == "near"
    assert kwargs["provider"] == "anthropic"
    assert kwargs["active_within_hours"] == 24


@pytest.mark.asyncio
async def test_list_users_min_cost_month_passes_through(admin_client):
    """min_cost_month forwarded as Decimal."""
    client, op_store, _log_store, _log = admin_client
    op_store.list_users = AsyncMock(return_value=(0, [], {}))
    op_store.list_user_activity_providers = AsyncMock(return_value=[])
    resp = await client.get("/admin/users?min_cost_month=10.5", headers=AUTH)
    assert resp.status_code == 200
    kwargs = op_store.list_users.await_args.kwargs
    assert kwargs["min_cost_month"] == Decimal("10.5")


@pytest.mark.asyncio
async def test_list_users_quota_state_invalid_returns_422(admin_client):
    """Unknown quota_state returns 422."""
    client, op_store, _log_store, _log = admin_client
    op_store.list_users = AsyncMock(return_value=(0, [], {}))
    op_store.list_user_activity_providers = AsyncMock(return_value=[])
    resp = await client.get("/admin/users?quota_state=bogus", headers=AUTH)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_list_users_anomaly_param_passes_through(admin_client):
    """GET /admin/users?anomaly=true forwards anomaly=True to op_store.list_users."""
    client, op_store, _log_store, _log = admin_client
    op_store.list_users = AsyncMock(return_value=(0, [], {}))
    op_store.list_user_activity_providers = AsyncMock(return_value=[])

    resp = await client.get("/admin/users?anomaly=true", headers=AUTH)
    assert resp.status_code == 200

    op_store.list_users.assert_awaited_once()
    kwargs = op_store.list_users.await_args.kwargs
    assert kwargs["anomaly"] is True


@pytest.mark.asyncio
async def test_get_users_summary_with_top_users(admin_client):
    """Summary card 'top' SummaryUserItem fields are serialized correctly."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_users_summary = AsyncMock(
        return_value={
            "pending": {"count": 0, "top": []},
            "top_spenders_today": {
                "count": 1,
                "top": [
                    {
                        "id": "u1",
                        "email": "alice@x.com",
                        "user_name": "Alice",
                        "role": "free",
                        "today_cost_usd": Decimal("12.50"),
                        "avg_prior_7d_usd": Decimal("1.00"),
                        "quota_daily_usd": None,
                        "multiplier": None,
                    }
                ],
            },
            "anomalies": {
                "count": 1,
                "top": [
                    {
                        "id": "u1",
                        "email": "alice@x.com",
                        "user_name": "Alice",
                        "role": "free",
                        "today_cost_usd": Decimal("12.50"),
                        "avg_prior_7d_usd": Decimal("1.00"),
                        "quota_daily_usd": None,
                        "multiplier": 12.5,
                    }
                ],
            },
            "near_quota": {"count": 0, "top": []},
        }
    )

    resp = await client.get("/admin/users/summary", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    top = body["top_spenders_today"]["top"][0]
    assert top["id"] == "u1"
    assert top["email"] == "alice@x.com"
    anomaly = body["anomalies"]["top"][0]
    assert anomaly["multiplier"] == 12.5


@pytest.mark.asyncio
async def test_lightweight_users_preserves_null_totals(admin_client):
    client, op_store, _, _ = admin_client
    row = _user_row()
    row.update(usage_alltime_requests=None, usage_alltime_tokens=None)
    op_store.list_users.return_value = (1, [row], _EMPTY_SC)
    response = await client.get("/admin/users?include_usage_totals=false", headers=AUTH)
    assert response.status_code == 200
    user = response.json()["users"][0]
    assert user["usage_alltime_requests"] is None
    assert user["usage_alltime_tokens"] is None
    # The token sums are left to the bulk totals as well.
    assert user["usage_alltime_prompt_tokens"] is None
    assert user["usage_alltime_completion_tokens"] is None
    assert user["usage_alltime_cache_read_tokens"] is None
    assert op_store.list_users.call_args.kwargs["include_usage_totals"] is False


@pytest.mark.asyncio
async def test_bulk_usage_totals_requires_admin_and_bounds_request(admin_client):
    client, op_store, _, _ = admin_client
    totals = {
        "requests": 3,
        "tokens": 5,
        "prompt_tokens": 4,
        "completion_tokens": 1,
        "cache_read_tokens": 2,
    }
    op_store.get_bulk_user_usage_totals = AsyncMock(return_value={"u1": totals})
    response = await client.get("/admin/users/usage-totals?user_ids=u1", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["totals"]["u1"] == totals
    response = await client.get("/admin/users/usage-totals?user_ids=u1")
    assert response.status_code in (401, 403)
    response = await client.get(
        "/admin/users/usage-totals",
        params={"user_ids": ",".join(str(i) for i in range(201))},
        headers=AUTH,
    )
    assert response.status_code == 422
    response = await client.get("/admin/users/usage-totals", headers=AUTH)
    assert response.json() == {"totals": {}}
    op_store.get_bulk_user_usage_totals.assert_awaited_once_with(["u1"])


@pytest.mark.asyncio
async def test_bulk_usage_totals_say_when_the_token_sums_are_not_available(admin_client):
    """While the rollup stores many days again, the token sums are null, not 0."""
    client, op_store, _, _ = admin_client
    unavailable = {"prompt_tokens": None, "completion_tokens": None, "cache_read_tokens": None}
    op_store.get_bulk_user_usage_totals = AsyncMock(
        return_value={"u1": {"requests": 3, "tokens": 5, **unavailable}}
    )
    response = await client.get("/admin/users/usage-totals?user_ids=u1", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["totals"]["u1"] == {"requests": 3, "tokens": 5, **unavailable}


# ========================================================================
# Pending signups, account status and quota: the routes' own decisions
# (end to end against PostgreSQL: test_admin_user_lifecycle_postgres.py)
# ========================================================================


@pytest.fixture
def sent_emails(monkeypatch):
    """Record the approval/rejection mails instead of sending them."""
    sent: list[tuple[str, ...]] = []
    monkeypatch.setattr("serving.utils.email.is_email_enabled", lambda: True)
    monkeypatch.setattr(
        "serving.utils.email.send_approval_email", lambda to: sent.append(("approve", to))
    )
    monkeypatch.setattr(
        "serving.utils.email.send_rejection_email",
        lambda to, reason: sent.append(("reject", to, reason)),
    )
    return sent


@pytest.mark.asyncio
async def test_reject_a_pending_user_records_and_tells_them_why(admin_client, sent_emails):
    client, op_store, _log_store, log_action = admin_client
    op_store.get_user_by_id.return_value = _user_row(status="pending_approval")

    resp = await client.post(
        "/admin/users/u1/reject", headers=AUTH, json={"reason": "outside the pilot"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "rejected"
    op_store.reject_user.assert_awaited_once()
    assert op_store.reject_user.await_args.kwargs["reason"] == "outside the pilot"
    assert log_action.await_args.kwargs["action"] == "reject_user"
    assert log_action.await_args.kwargs["target"] == AuditTarget.user("u1")
    assert sent_emails == [("reject", "alice@example.com", "outside the pilot")]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
@pytest.mark.parametrize("status", ["active", "suspended", "rejected", "deleted"])
async def test_only_a_pending_user_can_be_decided(admin_client, sent_emails, decision, status):
    client, op_store, _log_store, log_action = admin_client
    op_store.get_user_by_id.return_value = _user_row(status=status)

    resp = await client.post(
        f"/admin/users/u1/{decision}", headers=AUTH, json={"reason": "r", "note": "n"}
    )

    assert resp.status_code == 409
    assert status in resp.json()["detail"]
    op_store.approve_user.assert_not_awaited()
    op_store.reject_user.assert_not_awaited()
    log_action.assert_not_awaited()
    assert sent_emails == []


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_deciding_an_unknown_user_is_404(admin_client, decision):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = None

    resp = await client.post(f"/admin/users/ghost/{decision}", headers=AUTH, json={"reason": "r"})

    assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["", "x" * 501])
async def test_a_rejection_needs_a_reason_the_user_can_read(admin_client, reason):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row(status="pending_approval")

    resp = await client.post("/admin/users/u1/reject", headers=AUTH, json={"reason": reason})

    assert resp.status_code == 422
    op_store.reject_user.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "target", "allowed"),
    [
        ("active", "suspended", True),
        ("suspended", "active", True),
        ("pending_approval", "active", False),  # approve/reject decide a signup
        ("rejected", "active", False),
        ("deleted", "active", False),  # resume decides a deletion
        ("active", "active", False),
    ],
)
async def test_status_moves_only_between_active_and_suspended(
    admin_client, current, target, allowed
):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row(status=current)

    resp = await client.patch("/admin/users/u1", headers=AUTH, json={"status": target})

    assert resp.status_code == (200 if allowed else 409), resp.text
    # Only a suspension takes the key, and every signed-in session, away -- with
    # the status, in the store's one transaction rather than three writes.
    if allowed and target == "suspended":
        op_store.suspend_user.assert_awaited_once_with("u1")
        op_store.update_user_fields.assert_not_awaited()
    elif allowed:
        op_store.update_user_fields.assert_awaited_once_with("u1", status=target)
        op_store.suspend_user.assert_not_awaited()
    else:
        op_store.update_user_fields.assert_not_awaited()
        op_store.suspend_user.assert_not_awaited()
    op_store.revoke_key.assert_not_awaited()
    op_store.revoke_user_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_suspension_carries_its_other_fields_into_the_same_write(admin_client):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row(status="active")

    response = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={"status": "suspended", "suspension_message": "  abuse  ", "admin_note": "ticket 9"},
    )

    assert response.status_code == 200
    op_store.suspend_user.assert_awaited_once_with(
        "u1", suspension_message="abuse", admin_note="ticket 9"
    )
    op_store.update_user_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_empty_patch_is_refused(admin_client):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()

    resp = await client.patch("/admin/users/u1", headers=AUTH, json={})

    assert resp.status_code == 422
    op_store.update_user_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_quota_needs_a_live_key_and_is_written_to_it(admin_client):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    op_store.update_key = AsyncMock()

    op_store.get_active_key_by_account.return_value = None
    resp = await client.patch("/admin/users/u1", headers=AUTH, json={"quota_daily_cost_usd": "5"})
    assert resp.status_code == 409
    op_store.update_key.assert_not_awaited()

    op_store.get_active_key_by_account.return_value = {"id": 1}
    resp = await client.patch(
        "/admin/users/u1",
        headers=AUTH,
        json={
            "quota_daily_cost_usd": "5",
            "quota_monthly_cost_usd": "50",
            "max_concurrent_requests": 3,
        },
    )
    assert resp.status_code == 200, resp.text
    op_store.update_key.assert_awaited_once_with(
        "u1", quota_daily_cost_usd=Decimal("5"), quota_monthly_cost_usd=Decimal("50")
    )
    op_store.update_user_fields.assert_awaited_with("u1", max_concurrent_requests=3)
    assert set(resp.json()["updated_fields"]) == {
        "quota_daily_cost_usd",
        "quota_monthly_cost_usd",
        "max_concurrent_requests",
    }


@pytest.mark.asyncio
async def test_a_changed_quota_lifts_the_quota_pauses_of_the_users_batches(admin_client):
    """Raising a spent quota lets the user's paused batches run now, not at midnight UTC."""
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    op_store.update_key = AsyncMock()
    batch_store = client._transport.app.state.services.batch_store

    op_store.get_active_key_by_account.return_value = None
    resp = await client.patch("/admin/users/u1", headers=AUTH, json={"quota_daily_cost_usd": "5"})
    assert resp.status_code == 409
    # Nothing was changed, so nothing is lifted.
    batch_store.clear_user_batch_pauses.assert_not_awaited()

    op_store.get_active_key_by_account.return_value = {"id": 1}
    batch_store.clear_user_batch_pauses.return_value = 2
    resp = await client.patch("/admin/users/u1", headers=AUTH, json={"quota_daily_cost_usd": "5"})
    assert resp.status_code == 200, resp.text
    lifted = [call.args for call in batch_store.clear_user_batch_pauses.await_args_list]
    assert lifted == [(["u1"], "quota"), (["u1"], "monthly_quota")]


@pytest.mark.asyncio
async def test_a_failed_pause_lift_does_not_fail_the_stored_change(admin_client):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    op_store.update_key = AsyncMock()
    op_store.get_active_key_by_account.return_value = {"id": 1}
    batch_store = client._transport.app.state.services.batch_store
    batch_store.clear_user_batch_pauses.side_effect = RuntimeError("database went away")

    resp = await client.patch("/admin/users/u1", headers=AUTH, json={"quota_daily_cost_usd": "5"})

    assert resp.status_code == 200, resp.text
    op_store.update_key.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_note_alone_lifts_no_batch_pause(admin_client):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    batch_store = client._transport.app.state.services.batch_store

    resp = await client.patch("/admin/users/u1", headers=AUTH, json={"admin_note": "hello"})

    assert resp.status_code == 200, resp.text
    batch_store.clear_user_batch_pauses.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_waits_for_the_fence_rollout(admin_client, monkeypatch):
    client, op_store, _log_store, _log = admin_client
    monkeypatch.setenv("ERASURE_FENCE_PROTOCOL_READY", "false")
    op_store.get_user_by_id.return_value = _user_row(status="deleted")

    resp = await client.post("/admin/users/u1/hard-delete", headers=AUTH, json={"confirm": True})

    assert resp.status_code == 503
    op_store.begin_hard_delete_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_keeps_the_claim_when_the_fence_cannot_be_checked(admin_client):
    """Fail closed: not knowing whether the account is erased means keep it locked."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row(status="deleted")
    log_store.hard_delete_user_data.side_effect = RuntimeError("purge failed")
    log_store.account_has_erasure_fence.side_effect = RuntimeError("database gone")

    with pytest.raises(RuntimeError, match="purge failed"):
        await client.post("/admin/users/u1/hard-delete", headers=AUTH, json={"confirm": True})

    op_store.release_hard_delete_user_claim.assert_not_awaited()
    op_store.hard_delete_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_hard_delete_reports_the_first_failure_when_the_release_also_fails(admin_client):
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row(status="deleted")
    log_store.hard_delete_user_data.side_effect = RuntimeError("purge failed")
    log_store.account_has_erasure_fence.return_value = False
    op_store.release_hard_delete_user_claim.side_effect = RuntimeError("release failed")

    with pytest.raises(RuntimeError, match="purge failed"):
        await client.post("/admin/users/u1/hard-delete", headers=AUTH, json={"confirm": True})

    op_store.release_hard_delete_user_claim.assert_awaited_once_with("u1", "claim-token")


# ========================================================================
# Automation scores and turn averages
# ========================================================================


def _score_record(uid: str = "u1", *, days: int = 30, score: float = 0.9) -> dict[str, Any]:
    return {
        "user_id": uid,
        "days": days,
        "score": score,
        "confidence": 0.8,
        "band": "likely_automated",
        "insufficient_data": False,
        "n_req": 120,
        "agent_share": 0.1,
        "signals": {
            "hour_spread": {"sub": 0.95, "weight": 0.4, "available": True},
            "ua": {"sub": None, "weight": 0.2, "available": False},
        },
        "detail": {"hours_active": 24},
    }


@pytest.mark.asyncio
async def test_bulk_automation_scores_are_returned_per_user(admin_client):
    client, _op_store, log_store, _log = admin_client
    log_store.get_bulk_user_automation_scores = AsyncMock(
        return_value={"u1": _score_record("u1", days=7), "u2": _score_record("u2", days=7)}
    )

    resp = await client.get(
        "/admin/users/automation-scores?user_ids= u1 ,u2,,&days=7", headers=AUTH
    )

    assert resp.status_code == 200
    log_store.get_bulk_user_automation_scores.assert_awaited_once_with(["u1", "u2"], days=7)
    body = resp.json()
    assert body["days"] == 7
    assert set(body["scores"]) == {"u1", "u2"}
    assert body["scores"]["u1"]["signals"]["hour_spread"] == {
        "sub": 0.95,
        "weight": 0.4,
        "available": True,
    }
    assert body["scores"]["u1"]["signals"]["ua"]["sub"] is None
    assert body["scores"]["u1"]["detail"] == {"hours_active": 24}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "store_method"),
    [
        ("/admin/users/automation-scores", "get_bulk_user_automation_scores"),
        ("/admin/users/turn-averages", "get_bulk_user_turn_averages"),
    ],
)
async def test_bulk_user_analytics_bound_the_id_list(admin_client, path, store_method):
    """An empty list costs no query; more than 200 ids is refused before one."""
    client, _op_store, log_store, _log = admin_client
    setattr(log_store, store_method, AsyncMock(return_value={}))

    empty = await client.get(f"{path}?user_ids=,%20,", headers=AUTH)
    too_many = await client.get(
        f"{path}?user_ids={','.join(f'u{i}' for i in range(201))}", headers=AUTH
    )
    at_limit = await client.get(
        f"{path}?user_ids={','.join(f'u{i}' for i in range(200))}", headers=AUTH
    )

    assert empty.status_code == 200
    assert too_many.status_code == 422
    assert too_many.json()["detail"] == "Maximum 200 user_ids per request"
    assert at_limit.status_code == 200
    assert getattr(log_store, store_method).await_count == 1  # only the 200-id call


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, 91])
@pytest.mark.parametrize(
    "path",
    ["/admin/users/automation-scores?user_ids=u1", "/admin/users/u1/automation-score?x=1"],
)
async def test_automation_score_window_is_one_to_ninety_days(admin_client, path, days):
    client, _op_store, log_store, _log = admin_client
    log_store.get_bulk_user_automation_scores = AsyncMock(return_value={})
    log_store.get_user_automation_score = AsyncMock(return_value=None)

    resp = await client.get(f"{path}&days={days}", headers=AUTH)

    assert resp.status_code == 422
    assert resp.json()["detail"] == "days must be between 1 and 90"
    log_store.get_bulk_user_automation_scores.assert_not_awaited()
    log_store.get_user_automation_score.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_user_with_no_traffic_gets_a_neutral_score_not_a_404(admin_client):
    client, _op_store, log_store, _log = admin_client
    log_store.get_user_automation_score = AsyncMock(return_value=None)

    resp = await client.get("/admin/users/u9/automation-score?days=14", headers=AUTH)

    assert resp.status_code == 200
    log_store.get_user_automation_score.assert_awaited_once_with("u9", days=14)
    assert resp.json() == {
        "user_id": "u9",
        "days": 14,
        "score": 0.5,
        "confidence": 0.0,
        "band": "mixed_or_uncertain",
        "insufficient_data": True,
        "n_req": 0,
        "agent_share": 0.0,
        "signals": {},
        "detail": {},
    }


@pytest.mark.asyncio
async def test_a_user_automation_score_is_returned_with_its_signals(admin_client):
    client, _op_store, log_store, _log = admin_client
    log_store.get_user_automation_score = AsyncMock(return_value=_score_record("u1"))

    resp = await client.get("/admin/users/u1/automation-score", headers=AUTH)

    assert resp.status_code == 200
    log_store.get_user_automation_score.assert_awaited_once_with("u1", days=30)
    assert resp.json()["score"] == pytest.approx(0.9)
    assert resp.json()["signals"]["ua"]["available"] is False


def _duplicate_scan(**overrides: Any) -> dict[str, Any]:
    report: dict[str, Any] = {
        "days": 14,
        "since": datetime(2026, 11, 6, 12, tzinfo=UTC),
        "accounts_scanned": 40,
        "shared_addresses": 2,
        "shared_browsers": 0,
        "total_groups": 1,
        "groups": [
            {
                "score": 6,
                "user_ids": ["u1", "u2"],
                "signals": ["signup_burst", "signup_ip"],
                "members": [
                    {
                        "user_id": "u1",
                        "email": "a@example.org",
                        "role": "free",
                        "status": "active",
                        "created_at": datetime(2026, 11, 20, 10, tzinfo=UTC),
                        "requests": 12,
                    },
                    {"user_id": "u2", "email": "b@example.org", "status": "pending_approval"},
                ],
                "links": [
                    {
                        "user_ids": ["u1", "u2"],
                        "weight": 6,
                        "evidence": [
                            {
                                "kind": "signup_burst",
                                "weight": 3,
                                "addresses": ["198.51.100.7"],
                                "detail": "Registered 4 minutes apart from 198.51.100.7",
                            },
                            {
                                "kind": "signup_ip",
                                "weight": 3,
                                "addresses": ["198.51.100.7"],
                                "detail": "Both registered from 198.51.100.7",
                            },
                        ],
                    }
                ],
            }
        ],
        "oversized": [{"user_ids": [f"x{i}" for i in range(12)]}],
    }
    report.update(overrides)
    return report


@pytest.mark.asyncio
async def test_duplicate_account_scan_returns_the_groups_with_their_evidence(admin_client):
    client, _op_store, log_store, _log = admin_client
    log_store.scan_duplicate_accounts = AsyncMock(return_value=_duplicate_scan())

    resp = await client.get("/admin/users/duplicate-accounts", headers=AUTH)

    assert resp.status_code == 200
    log_store.scan_duplicate_accounts.assert_awaited_once_with(days=14, min_score=5, limit=100)
    body = resp.json()
    assert body["accounts_scanned"] == 40
    assert body["shared_addresses"] == 2
    [group] = body["groups"]
    assert group["user_ids"] == ["u1", "u2"]
    assert group["members"][1] == {
        "user_id": "u2",
        "email": "b@example.org",
        "login_name": None,
        "phone": None,
        "user_name": None,
        "role": "free",
        "status": "pending_approval",
        "created_at": None,
        "requests": 0,
    }
    assert group["links"][0]["evidence"][0]["addresses"] == ["198.51.100.7"]
    assert len(body["oversized"][0]["user_ids"]) == 12


@pytest.mark.asyncio
async def test_duplicate_account_scan_passes_its_bounds_to_the_store(admin_client):
    client, _op_store, log_store, _log = admin_client
    log_store.scan_duplicate_accounts = AsyncMock(return_value=_duplicate_scan(days=90))

    resp = await client.get(
        "/admin/users/duplicate-accounts?days=90&min_score=12&limit=500", headers=AUTH
    )

    assert resp.status_code == 200
    log_store.scan_duplicate_accounts.assert_awaited_once_with(days=90, min_score=12, limit=500)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "detail"),
    [
        ("days=0", "days must be between 1 and 90"),
        ("days=91", "days must be between 1 and 90"),
        ("min_score=0", "min_score must be between 1 and 100"),
        ("min_score=101", "min_score must be between 1 and 100"),
        ("limit=0", "limit must be between 1 and 500"),
        ("limit=501", "limit must be between 1 and 500"),
    ],
)
async def test_duplicate_account_scan_refuses_out_of_range_bounds(admin_client, query, detail):
    client, _op_store, log_store, _log = admin_client
    log_store.scan_duplicate_accounts = AsyncMock(return_value=_duplicate_scan())

    resp = await client.get(f"/admin/users/duplicate-accounts?{query}", headers=AUTH)

    assert resp.status_code == 422
    assert resp.json()["detail"] == detail
    log_store.scan_duplicate_accounts.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(), asyncpg.QueryCanceledError("canceled")])
async def test_a_duplicate_account_scan_that_runs_out_of_time_says_so(admin_client, error):
    client, _op_store, log_store, _log = admin_client
    log_store.scan_duplicate_accounts = AsyncMock(side_effect=error)

    resp = await client.get("/admin/users/duplicate-accounts?days=90", headers=AUTH)

    assert resp.status_code == 504
    assert resp.json()["detail"] == "The scan did not finish in time. Try a shorter window."


@pytest.mark.asyncio
async def test_duplicate_account_scan_is_admin_only(admin_client):
    client, _op_store, log_store, _log = admin_client
    log_store.scan_duplicate_accounts = AsyncMock(return_value=_duplicate_scan())

    anonymous = await client.get("/admin/users/duplicate-accounts")
    wrong = await client.get(
        "/admin/users/duplicate-accounts", headers={"Authorization": "Bearer not-the-admin"}
    )

    assert anonymous.status_code == 401
    assert wrong.status_code in (401, 403)
    log_store.scan_duplicate_accounts.assert_not_awaited()


@pytest.mark.asyncio
async def test_bulk_turn_averages_are_returned_per_user(admin_client):
    client, _op_store, log_store, _log = admin_client
    log_store.get_bulk_user_turn_averages = AsyncMock(
        return_value={"u1": {"avg_turns": 6.5, "avg_user_turns": 3.0}, "u2": {}}
    )

    resp = await client.get("/admin/users/turn-averages?user_ids=u1,u2", headers=AUTH)

    assert resp.status_code == 200
    log_store.get_bulk_user_turn_averages.assert_awaited_once_with(["u1", "u2"])
    assert resp.json()["averages"] == {
        "u1": {"avg_turns": 6.5, "avg_user_turns": 3.0},
        "u2": {"avg_turns": None, "avg_user_turns": None},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/admin/users/automation-scores?user_ids=u1",
        "/admin/users/u1/automation-score",
        "/admin/users/turn-averages?user_ids=u1",
    ],
)
async def test_user_analytics_are_admin_only(admin_client, path):
    client, _op_store, log_store, _log = admin_client
    log_store.get_bulk_user_automation_scores = AsyncMock(return_value={})
    log_store.get_user_automation_score = AsyncMock(return_value=None)
    log_store.get_bulk_user_turn_averages = AsyncMock(return_value={})

    anonymous = await client.get(path)
    wrong = await client.get(path, headers={"Authorization": "Bearer not-the-admin"})

    assert anonymous.status_code == 401
    assert wrong.status_code in (401, 403)
    log_store.get_bulk_user_automation_scores.assert_not_awaited()
    log_store.get_user_automation_score.assert_not_awaited()
    log_store.get_bulk_user_turn_averages.assert_not_awaited()


# ========================================================================
# User detail usage, approval email, audit details, resume race
# ========================================================================


@pytest.mark.asyncio
async def test_user_detail_shows_usage_only_while_the_user_holds_a_key(admin_client):
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    log_store.get_user_detail_usage = AsyncMock(
        return_value={
            "usage_today_usd": 1.25,
            "usage_today_requests": 4,
            "usage_month_usd": 9.5,
            "usage_month_requests": 40,
            "models_used": ["a-model"],
            "last_request_at": "2025-06-15T00:00:00+00:00",
            "avg_turns": 5.0,
        }
    )

    op_store.get_active_key_by_account.return_value = {
        "key_prefix": "hyi-abc",
        "quota_daily_cost_usd": Decimal("2"),
        "quota_monthly_cost_usd": None,
    }
    with_key = (await client.get("/admin/users/u1/detail", headers=AUTH)).json()

    op_store.get_active_key_by_account.return_value = None
    without_key = (await client.get("/admin/users/u1/detail", headers=AUTH)).json()

    assert with_key["has_key"] is True
    assert with_key["key_prefix"] == "hyi-abc"
    assert (with_key["quota_daily_usd"], with_key["quota_monthly_usd"]) == (2.0, None)
    assert with_key["usage_today_usd"] == pytest.approx(1.25)
    assert with_key["usage_month_requests"] == 40
    assert with_key["models_used"] == ["a-model"]
    assert with_key["last_request_at"] is not None

    assert without_key["has_key"] is False
    assert without_key["usage_month_usd"] == 0
    assert without_key["usage_today_requests"] == 0
    assert without_key["models_used"] == []
    assert without_key["last_request_at"] is None
    # Turn averages come from api_logs by user_id, so they stay visible.
    assert without_key["avg_turns"] == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_user_detail_shows_a_zero_quota_as_zero(admin_client):
    """0 is a limit (no spend allowed), and every request is refused under it."""
    client, op_store, log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row()
    log_store.get_user_detail_usage = AsyncMock(return_value={})
    op_store.get_active_key_by_account.return_value = {
        "key_prefix": "hyi-abc",
        "quota_daily_cost_usd": Decimal("0.0000"),
        "quota_monthly_cost_usd": Decimal("0.0000"),
    }

    detail = (await client.get("/admin/users/u1/detail", headers=AUTH)).json()

    assert (detail["quota_daily_usd"], detail["quota_monthly_usd"]) == (0.0, 0.0)


@pytest.mark.asyncio
async def test_user_detail_for_an_unknown_user_is_a_404(admin_client):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = None

    resp = await client.get("/admin/users/ghost/detail", headers=AUTH)

    assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "email", "sent"),
    [
        (True, "alice@example.com", ["alice@example.com"]),
        (False, "alice@example.com", []),
        (True, None, []),  # a phone-only account has nowhere to send it
    ],
    ids=["sent", "email-off", "no-address"],
)
async def test_approval_emails_the_user_when_it_can(
    admin_client, monkeypatch, enabled, email, sent
):
    client, op_store, _log_store, _log = admin_client
    row = _user_row(status="pending_approval", email=email)
    row["phone"] = "+15550100" if email is None else None
    op_store.get_user_by_id.return_value = row
    delivered: list[str] = []
    monkeypatch.setattr("serving.utils.email.is_email_enabled", lambda: enabled)
    monkeypatch.setattr("serving.utils.email.send_approval_email", delivered.append)

    resp = await client.post("/admin/users/u1/approve", json={}, headers=AUTH)

    assert resp.status_code == 200
    assert delivered == sent


@pytest.mark.asyncio
async def test_audit_details_that_are_not_json_are_kept_raw(admin_client):
    client, op_store, _log_store, _log = admin_client
    row = _audit_row()
    row["details"] = "legacy free text"
    op_store.list_audit_log.return_value = (1, [row])

    resp = await client.get("/admin/audit-log", headers=AUTH)

    assert resp.status_code == 200
    assert resp.json()["entries"][0]["details"] == {"raw": "legacy free text"}


@pytest.mark.asyncio
async def test_resume_loses_to_a_hard_delete_in_progress(admin_client):
    from serving.exceptions import HardDeleteStateChanged

    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row(status="deleted")
    op_store.resume_user.side_effect = HardDeleteStateChanged("claimed")

    resp = await client.post("/admin/users/u1/resume", json={}, headers=AUTH)

    assert resp.status_code == 409
    assert "hard-delete in progress" in resp.json()["detail"]


# ========================================================================
# Approval and rejection notices
# ========================================================================

_DECISIONS = [
    pytest.param(
        "approve", "send_approval_email", None, ("bob@example.com",), "active", id="approve"
    ),
    pytest.param(
        "reject",
        "send_rejection_email",
        {"reason": "Outside the pilot"},
        ("bob@example.com", "Outside the pilot"),
        "rejected",
        id="reject",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "sender", "body", "sent_with", "status"), _DECISIONS)
async def test_decision_notice_is_sent_off_the_event_loop(
    admin_client, monkeypatch, action, sender, body, sent_with, status
):
    """The notice is blocking I/O (SMTP, or a provider's HTTP API).

    Sent inline, it froze the one event loop every request shares for as long
    as the mail server took to answer, up to its timeout.
    """
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row(
        uid="u2", email="bob@example.com", status="pending_approval"
    )
    loop_thread = threading.get_ident()
    sent: list[tuple[tuple[Any, ...], int]] = []

    def send(*args: Any) -> bool:
        sent.append((args, threading.get_ident()))
        return True

    monkeypatch.setattr("serving.utils.email.is_email_enabled", lambda: True)
    monkeypatch.setattr(f"serving.utils.email.{sender}", send)

    resp = await client.post(f"/admin/users/u2/{action}", json=body, headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == status
    assert [args for args, _thread in sent] == [sent_with]
    assert sent[0][1] != loop_thread


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "sender", "body", "sent_with", "status"), _DECISIONS)
async def test_a_notice_that_fails_to_send_leaves_the_decision_standing(
    admin_client, monkeypatch, action, sender, body, sent_with, status
):
    """As before: the decision is recorded and answered whatever the mail does."""
    client, op_store, _log_store, log_action = admin_client
    op_store.get_user_by_id.return_value = _user_row(
        uid="u2", email="bob@example.com", status="pending_approval"
    )
    attempts: list[tuple[Any, ...]] = []

    def send(*args: Any) -> bool:
        attempts.append(args)
        return False  # what send_email reports when the server refuses

    monkeypatch.setattr("serving.utils.email.is_email_enabled", lambda: True)
    monkeypatch.setattr(f"serving.utils.email.{sender}", send)

    resp = await client.post(f"/admin/users/u2/{action}", json=body, headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == status
    assert attempts == [sent_with]
    getattr(op_store, f"{action}_user").assert_awaited_once()
    log_action.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "sender", "body", "sent_with", "status"), _DECISIONS)
async def test_no_notice_is_queued_without_a_mail_provider(
    admin_client, monkeypatch, action, sender, body, sent_with, status
):
    client, op_store, _log_store, _log = admin_client
    op_store.get_user_by_id.return_value = _user_row(
        uid="u2", email="bob@example.com", status="pending_approval"
    )
    attempts: list[tuple[Any, ...]] = []
    monkeypatch.setattr("serving.utils.email.is_email_enabled", lambda: False)
    monkeypatch.setattr(f"serving.utils.email.{sender}", lambda *args: attempts.append(args))

    resp = await client.post(f"/admin/users/u2/{action}", json=body, headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert attempts == []


# ========================================================================
# Batch approval
# ========================================================================


def _approved_row(uid: str, *, phone_only: bool = False) -> dict[str, Any]:
    """A row ``approve_users`` returns for an account it approved."""
    return {
        "id": uid,
        "email": None if phone_only else f"{uid}@example.com",
        "phone": "+15550100" if phone_only else None,
        "login_name": None,
        "role": "free",
    }


@pytest.mark.asyncio
async def test_batch_approve_approves_the_pending_and_reports_the_rest(admin_client):
    client, op_store, _log_store, log_action = admin_client
    # The store answers in its own order; the response keeps the request's.
    op_store.approve_users.return_value = [_approved_row("u2"), _approved_row("u1")]
    current = {"u3": _user_row(uid="u3", status="active"), "u4": None}
    op_store.get_user_by_id.side_effect = lambda uid: current[uid]

    resp = await client.post(
        "/admin/users/batch-approve",
        json={"user_ids": ["u1", "u3", "u2", "u4"]},
        headers=AUTH,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["approved"] == [
        {"user_id": "u1", "email": "u1@example.com", "phone": None},
        {"user_id": "u2", "email": "u2@example.com", "phone": None},
    ]
    assert body["skipped"] == [
        {"user_id": "u3", "reason": "not_pending", "status": "active"},
        {"user_id": "u4", "reason": "not_found", "status": None},
    ]
    assert body["message"] == "Approved 2 users. 2 not approved: no longer pending or not found."
    call = op_store.approve_users.await_args
    assert call.args == (["u1", "u3", "u2", "u4"],)
    assert call.kwargs["admin_id"]
    assert call.kwargs["note"] is None
    # Each approval is audited as a single one is, under its own user.
    audits = [c.kwargs for c in log_action.await_args_list]
    assert [a["action"] for a in audits] == ["approve_user", "approve_user"]
    assert [a["target"] for a in audits] == [AuditTarget.user("u1"), AuditTarget.user("u2")]
    assert audits[0]["details"] == {
        "email": "u1@example.com",
        "note": None,
        "batch_size": 2,
        "role": "free",
    }


@pytest.fixture
def listed_in_admin_emails(monkeypatch):
    """``ADMIN_EMAILS`` names *address*: its account becomes an administrator at its next sign-in."""

    def listed(address: str) -> None:
        monkeypatch.setattr(settings_module.settings, "admin_emails", address)

    listed("")
    return listed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "listed"),
    [("pro", False), ("internal", False), ("admin", False), ("free", True)],
    ids=["pro", "internal", "admin", "admin-email"],
)
async def test_batch_approve_leaves_an_account_with_a_role_to_be_approved_on_its_own(
    admin_client, listed_in_admin_emails, role, listed
):
    """Approving an account gives it its role, which asks for confirmation, and a batch does not."""
    client, op_store, _log_store, log_action = admin_client
    if listed:
        listed_in_admin_emails("Alice@Example.com")
    # The store's own update leaves the account pending.
    op_store.approve_users.return_value = [_approved_row("u1")]
    pending = _user_row(uid="u2", status="pending_approval", role=role)
    op_store.get_user_by_id.side_effect = lambda uid: {"u2": pending}[uid]

    resp = await client.post(
        "/admin/users/batch-approve", json={"user_ids": ["u1", "u2"]}, headers=AUTH
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [u["user_id"] for u in body["approved"]] == ["u1"]
    assert body["skipped"] == [
        {"user_id": "u2", "reason": "needs_confirmation", "status": "pending_approval"}
    ]
    assert body["message"] == (
        "Approved 1 user. 1 not approved: an account approved with a role above free is "
        "approved on its own, which asks you to confirm."
    )
    [audit] = [c.kwargs for c in log_action.await_args_list]
    assert audit["target"] == AuditTarget.user("u1")


@pytest.mark.asyncio
async def test_batch_approve_counts_a_repeated_id_once(admin_client):
    client, op_store, _log_store, log_action = admin_client
    op_store.approve_users.return_value = [_approved_row("u1")]

    resp = await client.post(
        "/admin/users/batch-approve", json={"user_ids": ["u1", " u1 ", "u1"]}, headers=AUTH
    )

    assert resp.status_code == 200, resp.text
    assert op_store.approve_users.await_args.args == (["u1"],)
    assert [u["user_id"] for u in resp.json()["approved"]] == ["u1"]
    assert resp.json()["message"] == "Approved 1 user."
    log_action.assert_awaited_once()


@pytest.mark.asyncio
async def test_batch_approve_records_the_note(admin_client):
    client, op_store, _log_store, log_action = admin_client
    op_store.approve_users.return_value = [_approved_row("u1")]

    resp = await client.post(
        "/admin/users/batch-approve",
        json={"user_ids": ["u1"], "note": "Spring cohort"},
        headers=AUTH,
    )

    assert resp.status_code == 200, resp.text
    assert op_store.approve_users.await_args.kwargs["note"] == "Spring cohort"
    assert log_action.await_args.kwargs["details"]["note"] == "Spring cohort"


@pytest.mark.asyncio
async def test_batch_approve_with_nobody_still_pending_changes_nothing(admin_client):
    client, op_store, _log_store, log_action = admin_client
    op_store.approve_users.return_value = []
    op_store.get_user_by_id.return_value = _user_row(uid="u1", status="rejected")

    resp = await client.post("/admin/users/batch-approve", json={"user_ids": ["u1"]}, headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json()["approved"] == []
    assert resp.json()["skipped"] == [
        {"user_id": "u1", "reason": "not_pending", "status": "rejected"}
    ]
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_approve_takes_a_full_page_of_users(admin_client):
    """The Users tab's largest page (500 rows) fits in one request."""
    client, op_store, _log_store, _log = admin_client
    ids = [f"u{i}" for i in range(500)]
    op_store.approve_users.return_value = [_approved_row(uid) for uid in ids]

    resp = await client.post("/admin/users/batch-approve", json={"user_ids": ids}, headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert len(resp.json()["approved"]) == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_ids",
    [[], [""], ["u1", "  "], [f"u{i}" for i in range(501)]],
    ids=["empty", "blank", "blank-among-others", "over-the-limit"],
)
async def test_batch_approve_refuses_a_bad_list_and_writes_nothing(admin_client, user_ids):
    client, op_store, _log_store, log_action = admin_client

    resp = await client.post(
        "/admin/users/batch-approve", json={"user_ids": user_ids}, headers=AUTH
    )

    assert resp.status_code == 422
    op_store.approve_users.assert_not_awaited()
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_approve_requires_admin(admin_client):
    client, op_store, _log_store, _log = admin_client

    resp = await client.post("/admin/users/batch-approve", json={"user_ids": ["u1"]})

    assert resp.status_code in (401, 403)
    op_store.approve_users.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False], ids=["email-on", "email-off"])
async def test_batch_approve_emails_each_approved_user_off_the_event_loop(
    admin_client, monkeypatch, enabled
):
    client, op_store, _log_store, _log = admin_client
    op_store.approve_users.return_value = [
        _approved_row("u1"),
        _approved_row("u2", phone_only=True),  # nowhere to send it
        _approved_row("u3"),
    ]
    loop_thread = threading.get_ident()
    sent: list[tuple[str, int]] = []

    def send(to: str) -> bool:
        sent.append((to, threading.get_ident()))
        return True

    monkeypatch.setattr("serving.utils.email.is_email_enabled", lambda: enabled)
    monkeypatch.setattr("serving.utils.email.send_approval_email", send)

    resp = await client.post(
        "/admin/users/batch-approve", json={"user_ids": ["u1", "u2", "u3"]}, headers=AUTH
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["approved"][1] == {"user_id": "u2", "email": None, "phone": "+15550100"}
    if enabled:
        assert [to for to, _thread in sent] == ["u1@example.com", "u3@example.com"]
        assert all(thread != loop_thread for _to, thread in sent)
    else:
        assert sent == []


# ========================================================================
# Taking an administrator away, and giving an account back
# ========================================================================

#: Each action that takes an administrator's access away or gives an account
#: back, as (method, path, body, the account's status, the store write it makes).
AGAINST_AN_ADMINISTRATOR = [
    pytest.param(
        "patch", "/admin/users/u1", {"role": "pro"}, "active", "update_user_fields", id="demote"
    ),
    pytest.param(
        "patch",
        "/admin/users/u1",
        {"status": "suspended", "suspension_message": "Locked while we look"},
        "active",
        "suspend_user",
        id="suspend",
    ),
    pytest.param(
        "patch",
        "/admin/users/u1",
        {"status": "active"},
        "suspended",
        "update_user_fields",
        id="reactivate",
    ),
    pytest.param(
        "patch",
        "/admin/users/u1",
        {"status": "active", "admin_note": "back from leave"},
        "suspended",
        "update_user_fields",
        id="reactivate-with-a-note",
    ),
    pytest.param(
        "post", "/admin/users/u1/delete", {"reason": "left"}, "active", "delete_user", id="delete"
    ),
    pytest.param(
        "post",
        "/admin/users/u1/hard-delete",
        {"confirm": True},
        "deleted",
        "begin_hard_delete_user",
        id="hard-delete",
    ),
    pytest.param("post", "/admin/users/u1/resume", {}, "deleted", "resume_user", id="resume"),
    pytest.param(
        "post", "/admin/users/u1/approve", {}, "pending_approval", "approve_user", id="approve"
    ),
    pytest.param(
        "post",
        "/admin/users/u1/reject",
        {"reason": "not on the team"},
        "pending_approval",
        "reject_user",
        id="reject",
    ),
]

_GIVING_BACK = {"reactivate", "reactivate-with-a-note", "resume", "approve"}

#: Those of them that make an account active again, with the role it holds.
GIVING_AN_ACCOUNT_BACK = [case for case in AGAINST_AN_ADMINISTRATOR if case.id in _GIVING_BACK]

#: Those of them that take an account's access away.
TAKING_ACCESS_AWAY = [case for case in AGAINST_AN_ADMINISTRATOR if case.id not in _GIVING_BACK]

#: An account that comes back with a role above free, but not as an
#: administrator by its own role: (its role, whether ADMIN_EMAILS names it).
WITH_A_ROLE = [
    pytest.param("pro", False, id="pro"),
    pytest.param("internal", False, id="internal"),
    pytest.param("free", True, id="admin-email"),
]

_CASE = ("method", "path", "body", "status", "write")


@pytest.fixture
def asks_to_confirm(signed_in_admin):
    """The signed-in administrator, on an app that answers as the gateway does.

    The gateway's handlers turn ``AdminConfirmationRequiredError`` into the 403
    ``ADMIN_CONFIRMATION_REQUIRED`` the console answers by asking.
    """
    client, op_store, log_action, accounts = signed_in_admin
    install_exception_handlers(client._transport.app)
    return client, op_store, log_action, accounts


@pytest.fixture
def administrators_need_an_authenticator(monkeypatch):
    """The deployment gives administrator access only to a verified session.

    ``ADMIN_TWO_FACTOR_REQUIRED``, as the routes read it.
    """
    monkeypatch.setattr(
        "serving.servers.routers.admin.users.admin_two_factor_required", lambda: True
    )


def _given_back(role: str, listed: bool) -> str:
    """How the gateway names what giving the account back gives it."""
    return "as an administrator (ADMIN_EMAILS)" if listed else f"with the {role} role"


@pytest.mark.asyncio
@pytest.mark.parametrize(_CASE, AGAINST_AN_ADMINISTRATOR)
async def test_the_admin_token_cannot_act_against_an_administrator(
    admin_client, method, path, body, status, write
):
    """Who administers the deployment is not the admin token's to change."""
    client, op_store, log_store, log_action = admin_client
    op_store.get_user_by_id.return_value = _user_row(status=status, role="admin")

    for sent in (body, {**body, "password": "anything"}):
        response = await client.request(method, path, headers=AUTH, json=sent)

        assert response.status_code == 403, response.text
        assert "admin token cannot confirm" in response.json()["detail"]
    getattr(op_store, write).assert_not_awaited()
    log_store.hard_delete_user_data.assert_not_awaited()
    log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["pro", "internal"])
@pytest.mark.parametrize(_CASE, TAKING_ACCESS_AWAY)
async def test_the_admin_token_still_takes_access_from_an_account_that_is_not_an_administrator(
    admin_client, method, path, body, status, write, role
):
    """So that it can contain an account at once."""
    client, op_store, _log_store, _log_action = admin_client
    op_store.get_user_by_id.return_value = _user_row(status=status, role=role)

    response = await client.request(method, path, headers=AUTH, json=body)

    assert response.status_code == 200, response.text
    getattr(op_store, write).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "listed"), WITH_A_ROLE)
@pytest.mark.parametrize(_CASE, GIVING_AN_ACCOUNT_BACK)
async def test_the_admin_token_cannot_give_an_account_its_role_back(
    admin_client, listed_in_admin_emails, method, path, body, status, write, role, listed
):
    """An account active again with its role is that role given, which the token cannot give.

    As in :func:`test_the_admin_token_cannot_raise_an_accounts_role`: an
    account whose password the caller knows, made active with its role, would
    outlast the token. An address in ``ADMIN_EMAILS`` is made an administrator
    at its next sign-in.
    """
    client, op_store, _log_store, log_action = admin_client
    if listed:
        listed_in_admin_emails("someone@example.com, Alice@Example.com")
    op_store.get_user_by_id.return_value = _user_row(status=status, role=role)

    for sent in (body, {**body, "password": "anything"}):
        response = await client.request(method, path, headers=AUTH, json=sent)

        assert response.status_code == 403, response.text
        assert _given_back(role, listed) in response.json()["detail"]
        assert "admin token cannot confirm" in response.json()["detail"]
    getattr(op_store, write).assert_not_awaited()
    log_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(_CASE, GIVING_AN_ACCOUNT_BACK)
async def test_the_admin_token_still_gives_a_free_account_back(
    admin_client, listed_in_admin_emails, method, path, body, status, write
):
    client, op_store, _log_store, _log_action = admin_client
    listed_in_admin_emails("someone@example.com")
    op_store.get_user_by_id.return_value = _user_row(status=status, role="free")

    response = await client.request(method, path, headers=AUTH, json=body)

    assert response.status_code == 200, response.text
    getattr(op_store, write).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(_CASE, AGAINST_AN_ADMINISTRATOR)
async def test_an_action_against_an_administrator_asks_the_signed_in_administrator_to_confirm(
    asks_to_confirm, method, path, body, status, write
):
    client, op_store, log_action, accounts = asks_to_confirm
    accounts["u1"] = _user_row(status=status, role="admin")
    written = getattr(op_store, write)

    asked = await client.request(method, path, headers=AUTH, json=body)
    wrong = await client.request(method, path, headers=AUTH, json={**body, "password": "guess"})

    # Asking spends no sign-in attempt; a wrong password is refused as at sign-in.
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert "alice@example.com needs your confirmation" in asked.json()["message"]
    assert wrong.status_code == 400
    assert wrong.json()["detail"] == "Current password is incorrect."
    written.assert_not_awaited()
    log_action.assert_not_awaited()

    confirmed = await client.request(
        method, path, headers=AUTH, json={**body, "password": ADMIN_PASSWORD}
    )

    assert confirmed.status_code == 200, confirmed.text
    written.assert_awaited_once()
    assert ADMIN_PASSWORD not in repr(written.await_args_list)
    assert ADMIN_PASSWORD not in repr(log_action.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "listed"), WITH_A_ROLE)
@pytest.mark.parametrize(_CASE, GIVING_AN_ACCOUNT_BACK)
async def test_giving_an_account_its_role_back_asks_the_signed_in_administrator_to_confirm(
    asks_to_confirm, listed_in_admin_emails, method, path, body, status, write, role, listed
):
    client, op_store, log_action, accounts = asks_to_confirm
    if listed:
        listed_in_admin_emails("alice@example.com")
    accounts["u1"] = _user_row(status=status, role=role)
    written = getattr(op_store, write)

    asked = await client.request(method, path, headers=AUTH, json=body)
    wrong = await client.request(method, path, headers=AUTH, json={**body, "password": "guess"})

    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert (
        f"alice@example.com {_given_back(role, listed)} needs your confirmation"
        in asked.json()["message"]
    )
    assert wrong.status_code == 400
    written.assert_not_awaited()
    log_action.assert_not_awaited()

    confirmed = await client.request(
        method, path, headers=AUTH, json={**body, "password": ADMIN_PASSWORD}
    )

    assert confirmed.status_code == 200, confirmed.text
    written.assert_awaited_once()
    assert ADMIN_PASSWORD not in repr(log_action.await_args_list)


@pytest.mark.asyncio
async def test_an_administrator_is_still_refused_against_their_own_account_first(asks_to_confirm):
    """The self-protection answers before any confirmation is asked for."""
    client, op_store, _log_action, accounts = asks_to_confirm
    accounts["u-admin"].update(status="active", role="admin")

    for body in ({"role": "pro", "password": ADMIN_PASSWORD}, {"status": "suspended"}):
        response = await client.patch("/admin/users/u-admin", headers=AUTH, json=body)

        assert response.status_code == 409, response.text
    op_store.update_user_fields.assert_not_awaited()
    op_store.suspend_user.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(_CASE, GIVING_AN_ACCOUNT_BACK)
async def test_an_administrator_comes_back_only_with_an_authenticator_where_one_is_needed(
    asks_to_confirm, administrators_need_an_authenticator, method, path, body, status, write
):
    """As the role is given only to an account with one: else it waits for whoever adds one."""
    client, op_store, _log_action, accounts = asks_to_confirm
    accounts["u1"] = _user_row(status=status, role="admin")
    confirmed = {**body, "password": ADMIN_PASSWORD}

    refused = await client.request(method, path, headers=AUTH, json=confirmed)

    assert refused.status_code == 409, refused.text
    assert "has the admin role but no authenticator app" in refused.json()["detail"]
    getattr(op_store, write).assert_not_awaited()

    op_store.get_two_factor = AsyncMock(
        side_effect=lambda uid: {"confirmed_at": _NOW} if uid == "u1" else None
    )
    restored = await client.request(method, path, headers=AUTH, json=confirmed)

    assert restored.status_code == 200, restored.text
    getattr(op_store, write).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "listed"), WITH_A_ROLE)
@pytest.mark.parametrize(_CASE, GIVING_AN_ACCOUNT_BACK)
async def test_only_an_administrator_needs_an_authenticator_to_come_back(
    asks_to_confirm,
    administrators_need_an_authenticator,
    listed_in_admin_emails,
    method,
    path,
    body,
    status,
    write,
    role,
    listed,
):
    """The authenticator rule is the admin role's: any other comes back once confirmed."""
    client, op_store, _log_action, accounts = asks_to_confirm
    if listed:
        listed_in_admin_emails("alice@example.com")
    accounts["u1"] = _user_row(status=status, role=role)

    response = await client.request(
        method, path, headers=AUTH, json={**body, "password": ADMIN_PASSWORD}
    )

    assert response.status_code == 200, response.text
    getattr(op_store, write).assert_awaited_once()


@pytest.mark.asyncio
async def test_the_role_an_account_is_reactivated_with_decides_whether_it_is_confirmed(
    admin_client,
):
    """Reactivated with a role above free needs confirmation; reactivated as free does not."""
    client, op_store, _log_store, log_action = admin_client
    op_store.get_user_by_id.return_value = _user_row(status="suspended", role="internal")

    kept = await client.patch(
        "/admin/users/u1", headers=AUTH, json={"status": "active", "role": "pro"}
    )

    assert kept.status_code == 403, kept.text
    assert "Reactivating alice@example.com with the pro role" in kept.json()["detail"]
    op_store.update_user_fields.assert_not_awaited()

    lowered = await client.patch(
        "/admin/users/u1", headers=AUTH, json={"status": "active", "role": "free"}
    )

    assert lowered.status_code == 200, lowered.text
    op_store.update_user_fields.assert_awaited_once_with("u1", role="free", status="active")
    details = log_action.await_args.kwargs["details"]
    # What it came back with, as the administrator-activity alerts read it.
    assert (details["role"], details["previous_role"]) == ("free", "internal")


@pytest.mark.asyncio
async def test_a_suspension_records_the_role_the_account_had(admin_client):
    """The administrator-activity alerts tell an administrator's suspension by it."""
    client, op_store, _log_store, log_action = admin_client
    op_store.get_user_by_id.return_value = _user_row(status="active", role="internal")

    response = await client.patch("/admin/users/u1", headers=AUTH, json={"status": "suspended"})

    assert response.status_code == 200, response.text
    details = log_action.await_args.kwargs["details"]
    assert details["role"] == "internal"
    assert "previous_role" not in details


@pytest.mark.asyncio
async def test_a_confirmed_return_records_the_role_the_account_came_back_with(asks_to_confirm):
    """The administrator-activity alerts report a privileged account's return by it."""
    client, _op_store, log_action, accounts = asks_to_confirm
    confirmed = {"password": ADMIN_PASSWORD}

    accounts["u1"] = _user_row(status="suspended", role="internal")
    response = await client.patch(
        "/admin/users/u1", headers=AUTH, json={"status": "active", **confirmed}
    )

    assert response.status_code == 200, response.text
    details = log_action.await_args.kwargs["details"]
    assert details["role"] == "internal"
    assert "previous_role" not in details

    accounts["u1"] = _user_row(status="pending_approval", role="internal")
    response = await client.post("/admin/users/u1/approve", headers=AUTH, json=confirmed)

    assert response.status_code == 200, response.text
    assert log_action.await_args.kwargs["details"] == {
        "email": "alice@example.com",
        "note": None,
        "role": "internal",
    }
