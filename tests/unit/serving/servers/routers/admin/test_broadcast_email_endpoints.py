"""Integration tests for /admin/broadcast-email/* endpoints.

These mirror the pattern used by test_admin_api.py: a FastAPI app is built
with the admin router mounted, the DB pool is mocked at the connection level,
and admin auth is satisfied via the ADMIN_TOKEN env var.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.audit import AuditTarget
from serving.servers.deps import AppServices
from serving.servers.routers import admin as admin_router
from serving.storage.base import OperationalStore


@pytest.fixture
async def admin_client(monkeypatch, mock_db_pools):
    connection = mock_db_pools.pool.acquire.return_value.__aenter__.return_value
    store = MagicMock(spec=OperationalStore)
    app = FastAPI(title="Broadcast Email Test")

    services = AppServices(
        router=MagicMock(),
        db_pools=mock_db_pools,
        operational_store=store,
        routing_manager=None,
    )
    app.state.services = services  # type: ignore[attr-defined]
    app.include_router(admin_router.router)

    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test")

    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")

    try:
        yield client, connection, store.log_admin_action
    finally:
        await client.aclose()


def _auth_header() -> dict[str, str]:
    return {"Authorization": "Bearer test-admin"}


# ── Auth ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body"),
    [
        pytest.param(
            "/admin/broadcast-email/preview",
            {"target_roles": ["free"], "target_statuses": ["active"]},
            id="preview",
        ),
        pytest.param(
            "/admin/broadcast-email",
            {
                "subject": "x",
                "body_html": "<p>x</p>",
                "body_text": "x",
                "target_roles": ["free"],
                "target_statuses": ["active"],
            },
            id="create",
        ),
        pytest.param("/admin/broadcast-email/b/retry-failed", {}, id="retry-failed"),
    ],
)
async def test_broadcast_routes_require_admin_token(admin_client, path, body):
    client, _conn, _log = admin_client
    resp = await client.post(path, json=body)
    assert resp.status_code == 401


# ── Validation ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        # Empty target_roles or target_statuses would match nothing.
        pytest.param({"target_roles": [], "target_statuses": ["active"]}, id="no-target-roles"),
        pytest.param({"target_roles": ["free"], "target_statuses": []}, id="no-target-statuses"),
        # The ValueError from render_broadcast_template maps to 422.
        pytest.param(
            {
                "template_key": "does-not-exist",
                "target_roles": ["free"],
                "target_statuses": ["active"],
            },
            id="unknown-template",
        ),
        # The schema's ge=0.
        pytest.param(
            {
                "subject": "Hi",
                "body_html": "<p>Hi</p>",
                "body_text": "Hi",
                "target_roles": ["free"],
                "target_statuses": ["active"],
                "min_spend_today_usd": -1,
            },
            id="negative-spend-filter",
        ),
    ],
)
async def test_preview_rejects_an_invalid_request(admin_client, body):
    client, _conn, _log = admin_client

    resp = await client.post("/admin/broadcast-email/preview", headers=_auth_header(), json=body)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_empty_subject_returns_422(admin_client):
    """Custom content with empty subject/body_html must be rejected."""
    client, _conn, _log = admin_client

    resp = await client.post(
        "/admin/broadcast-email",
        headers=_auth_header(),
        json={
            "subject": "",
            "body_html": "",
            "body_text": "",
            "target_roles": ["free"],
            "target_statuses": ["active"],
        },
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/admin/broadcast-email", "/admin/broadcast-email/test"])
@pytest.mark.parametrize("template_vars", [{"date": "May 1"}, {"date": "May 1", "duration": " "}])
async def test_a_template_missing_a_value_is_not_sent(
    admin_client, monkeypatch, path, template_vars
):
    """Recipients would read the placeholder itself, or a gap; a preview still shows it."""
    client, conn, _log = admin_client
    conn.fetchrow.return_value = {"cnt": 1}
    schedule = MagicMock()
    monkeypatch.setattr("serving.servers.routers.admin.broadcast.schedule_broadcast", schedule)
    body = {
        "template_key": "maintenance",
        "template_vars": template_vars,
        "target_roles": ["free"],
        "target_statuses": ["active"],
    }

    refused = await client.post(path, headers=_auth_header(), json=body)
    preview = await client.post("/admin/broadcast-email/preview", headers=_auth_header(), json=body)

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"] == "Template 'maintenance' needs a value for: duration"
    schedule.assert_not_called()
    assert preview.status_code == 200, preview.text


# ── Happy paths ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_applies_spend_filter(admin_client):
    """min_spend_today_usd narrows the COUNT query with a user_daily_cost gate."""
    client, conn, _log = admin_client
    conn.fetchrow.return_value = {"cnt": 3}

    resp = await client.post(
        "/admin/broadcast-email/preview",
        headers=_auth_header(),
        json={
            "subject": "Hi",
            "body_html": "<p>Hi</p>",
            "body_text": "Hi",
            "target_roles": ["free"],
            "target_statuses": ["active"],
            "min_spend_today_usd": 5,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["recipient_count"] == 3

    sql, *params = conn.fetchrow.await_args.args
    assert "user_daily_cost" in sql
    # roles ($1), statuses ($2), threshold ($3) passed positionally.
    assert params == [["free"], ["active"], Decimal("5")]


@pytest.mark.asyncio
async def test_create_snapshots_recipients_with_spend_filter(admin_client, monkeypatch):
    """The recipient snapshot query carries the spend gate and its bound param."""
    client, conn, log_action = admin_client
    conn.fetch.return_value = [{"id": "u1", "email": "a@example.com"}]

    monkeypatch.setattr(
        "serving.servers.routers.admin.broadcast.schedule_broadcast", lambda *a, **k: None
    )

    resp = await client.post(
        "/admin/broadcast-email",
        headers=_auth_header(),
        json={
            "subject": "Hi all",
            "body_html": "<p>Hello</p>",
            "body_text": "Hello",
            "target_roles": ["free"],
            "target_statuses": ["active"],
            "min_spend_today_usd": 2.5,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["recipient_count"] == 1
    log_action.assert_awaited_once()
    assert log_action.await_args.kwargs["action"] == "broadcast_email_create"
    assert log_action.await_args.kwargs["target"] == AuditTarget("broadcast", resp.json()["id"])

    snapshot_calls = [c for c in conn.fetch.await_args_list if "FROM users" in str(c.args[0])]
    assert snapshot_calls, "expected the recipient snapshot query"
    sql, *params = snapshot_calls[0].args
    assert "user_daily_cost" in sql
    assert params == [["free"], ["active"], Decimal("2.5")]


@pytest.mark.asyncio
async def test_create_marks_failed_when_scheduler_raises(admin_client, monkeypatch):
    """If schedule_broadcast() raises, the broadcast row must be flipped to
    'failed' and the response must be 503 (not stuck in 'scheduled')."""
    client, conn, _log = admin_client
    conn.fetch.return_value = []  # zero recipients is fine for this test

    def _boom(_bid, _run_at):
        raise RuntimeError("Scheduler not started")

    monkeypatch.setattr("serving.servers.routers.admin.broadcast.schedule_broadcast", _boom)

    resp = await client.post(
        "/admin/broadcast-email",
        headers=_auth_header(),
        json={
            "subject": "Hi",
            "body_html": "<p>Hi</p>",
            "body_text": "Hi",
            "target_roles": ["free"],
            "target_statuses": ["active"],
        },
    )
    assert resp.status_code == 503

    failed_marks = [
        c for c in conn.execute.await_args_list if "status = 'failed'" in str(c.args[0])
    ]
    assert failed_marks, "broadcast row should be flipped to 'failed' on scheduler error"


@pytest.mark.asyncio
async def test_list_clamps_limit_and_offset(admin_client):
    client, conn, _log = admin_client
    conn.fetchrow.return_value = {"cnt": 0}
    conn.fetch.return_value = []

    resp = await client.get(
        "/admin/broadcast-email?limit=99999&offset=-50",
        headers=_auth_header(),
    )
    assert resp.status_code == 200

    # The data fetch (not the COUNT) must use the clamped values.
    fetch_calls = [c for c in conn.fetch.await_args_list if "FROM email_broadcasts" in c.args[0]]
    assert fetch_calls, "expected the broadcast list query"
    args = fetch_calls[0].args
    assert args[1] == 200, f"limit should be clamped to 200, got {args[1]}"
    assert args[2] == 0, f"offset should be clamped to >=0, got {args[2]}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("found", "answer"), [({"status": "sent"}, 409), ({"status": "cancelled"}, 409), (None, 404)]
)
async def test_cancel_refuses_a_broadcast_that_has_ended(admin_client, monkeypatch, found, answer):
    """No row is changed: it ended first, or it does not exist."""
    client, conn, log_action = admin_client
    conn.fetchrow.side_effect = [None, found]
    conn.fetchval.return_value = None

    monkeypatch.setattr(
        "serving.servers.routers.admin.broadcast.cancel_broadcast_job", lambda *_job: None
    )

    resp = await client.delete(
        "/admin/broadcast-email/some-id",
        headers=_auth_header(),
    )
    assert resp.status_code == answer
    log_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_marks_cancelled_and_calls_scheduler(admin_client, monkeypatch):
    client, conn, log_action = admin_client
    conn.fetchrow.return_value = {"id": "some-id"}

    cancel_calls: list[str] = []
    monkeypatch.setattr(
        "serving.servers.routers.admin.broadcast.cancel_broadcast_job",
        lambda bid, _attempt: cancel_calls.append(bid),
    )

    resp = await client.delete(
        "/admin/broadcast-email/some-id",
        headers=_auth_header(),
    )
    assert resp.status_code == 200
    assert cancel_calls == ["some-id"]

    [update] = conn.fetchrow.await_args_list
    assert "status = 'cancelled'" in update.args[0]
    # Only a broadcast that has not ended.
    assert "AND status IN ('scheduled', 'sending')" in update.args[0]
    log_action.assert_awaited_once()
    assert log_action.await_args.kwargs["action"] == "broadcast_email_cancel"
    assert log_action.await_args.kwargs["target"] == AuditTarget("broadcast", "some-id")


@pytest.mark.asyncio
async def test_detail_returns_404_when_unknown(admin_client):
    client, conn, _log = admin_client
    conn.fetchrow.return_value = None

    resp = await client.get(
        "/admin/broadcast-email/missing-id",
        headers=_auth_header(),
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_detail_returns_broadcast_with_recipients(admin_client):
    client, conn, _log = admin_client
    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    conn.fetchrow.return_value = {
        "id": "bc1",
        "subject": "Hello",
        "status": "sent",
        "recipient_count": 2,
        "sent_count": 1,
        "failed_count": 1,
        "pending_count": 0,
        "scheduled_at": None,
        "sent_at": created_at,
        "created_by": "admin@example.com",
        "created_at": created_at,
    }
    conn.fetchval.return_value = 1
    recipients = [
        {
            "user_id": "u1",
            "email": "a@example.com",
            "status": "sent",
            "error": None,
            "sent_at": created_at,
        },
        {
            "user_id": "u2",
            "email": "b@example.com",
            "status": "failed",
            "error": "RuntimeError: nope",
            "sent_at": None,
        },
    ]
    conn.fetch.side_effect = [recipients, [{"error": "RuntimeError: nope", "count": 1}]]

    resp = await client.get(
        "/admin/broadcast-email/bc1",
        headers=_auth_header(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["broadcast"]["id"] == "bc1"
    assert body["total_recipients"] == 2
    assert len(body["recipients"]) == 2
    failed = next(r for r in body["recipients"] if r["user_id"] == "u2")
    assert failed["error"] == "RuntimeError: nope"
    assert body["failure_reasons"] == [{"error": "RuntimeError: nope", "count": 1}]
    assert body["retryable_count"] == 1


@pytest.mark.asyncio
async def test_detail_refuses_an_unknown_recipient_status(admin_client):
    client, _conn, _log = admin_client

    resp = await client.get("/admin/broadcast-email/bc1?status=bounced", headers=_auth_header())
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_retry_of_an_unknown_broadcast_is_404_and_not_audited(admin_client):
    client, conn, log_action = admin_client
    conn.fetchrow.return_value = None

    resp = await client.post(
        "/admin/broadcast-email/missing-id/retry-failed", headers=_auth_header(), json={}
    )
    assert resp.status_code == 404
    log_action.assert_not_awaited()
