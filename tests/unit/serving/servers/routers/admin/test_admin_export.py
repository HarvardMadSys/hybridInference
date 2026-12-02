"""Tests for GET /admin/export/requests streaming JSONL endpoint."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from tests.fixtures.audit import ADMIN_ACTOR


def _make_mock_row(
    *,
    request_id: str = "req-abc",
    user_id: str = "user-1",
    user_name: str = "alice",
    user_email: str = "alice@example.com",
    model_id: str = "gpt-4o",
    provider: str = "openai",
    timestamp: datetime | None = None,
    status_code: int = 200,
    latency_ms: int = 1200,
    ttft_ms: int = 300,
    prompt_tokens: int = 50,
    completion_tokens: int = 100,
    reasoning_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    total_tokens: int = 150,
    cost_usd: Decimal = Decimal("0.00120000"),
    error: str | None = None,
    prompt: str = "Hello",
    response: str = "World",
    tools: Any = None,
    metadata: Any = None,
    request_payload: Any = None,
) -> dict:
    return {
        "request_id": request_id,
        "user_id": user_id,
        "user_name": user_name,
        "user_email": user_email,
        "model_id": model_id,
        "provider": provider,
        "timestamp": timestamp or datetime(2024, 6, 1, 12, 0, 0, tzinfo=UTC),
        "status_code": status_code,
        "latency_ms": latency_ms,
        "ttft_ms": ttft_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_tokens": total_tokens,
        "cost_usd": cost_usd,
        "error": error,
        "prompt": prompt,
        "response": response,
        "tools": tools,
        "metadata": metadata,
        "request_payload": request_payload,
    }


def _request() -> Request:
    """The request a test hands the route when it calls it without the app."""
    return Request({"type": "http", "method": "GET", "path": "/admin/export/requests"})


def _filters(**overrides: Any):
    """The filters a test hands the route when it calls it without the app: all of 2024."""
    from serving.servers.routers.admin.export import ExportFilters

    return ExportFilters(
        start_time=datetime(2024, 1, 1, tzinfo=UTC),
        end_time=datetime(2024, 12, 31, tzinfo=UTC),
        **overrides,
    )


def _make_mock_db(rows_per_batch: list[list[dict]]):
    """Return a mock db_logger whose pool yields rows_per_batch in successive fetches."""
    mock_db = MagicMock()
    mock_pool = MagicMock()
    mock_db.pool = mock_pool

    fetch_results = iter(rows_per_batch)

    mock_conn = AsyncMock()
    mock_conn.fetch = AsyncMock(side_effect=lambda *a, **kw: next(fetch_results, []))

    acquire_ctx = MagicMock()
    acquire_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
    acquire_ctx.__aexit__ = AsyncMock(return_value=None)
    mock_pool.acquire = MagicMock(return_value=acquire_ctx)
    mock_db.log_admin_action = AsyncMock()

    return mock_db


def test_export_streams_jsonl():
    """Endpoint returns JSONL with one record per row, no prompt/response by default."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    row = _make_mock_row()
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    assert "application/x-ndjson" in resp.headers["content-type"]
    assert "attachment" in resp.headers["content-disposition"]

    lines = [line for line in resp.text.strip().split("\n") if line]
    assert len(lines) == 1

    record = json.loads(lines[0])
    assert record["request_id"] == "req-abc"
    assert record["model_id"] == "gpt-4o"
    assert record["provider"] == "openai"
    assert record["ttft_ms"] == 300
    assert record["latency_ms"] == 1200
    assert record["prompt_tokens"] == 50
    assert record["completion_tokens"] == 100
    assert "reasoning_tokens" in record  # field present (may be None)
    assert record["total_tokens"] == 150
    assert isinstance(record["cost_usd"], str)
    assert record["cost_usd"] == "0.00120000"
    assert record["status_code"] == 200
    assert record["error"] is None
    assert "prompt" not in record
    assert "response" not in record


def test_export_includes_content_when_requested():
    """With include_content=true, prompt and response appear in each record."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    tools = [{"name": "lookup", "input_schema": {"type": "object"}}]
    metadata = {"surface": "anthropic_messages"}
    request_payload = {
        "model": "claude-test",
        "max_tokens": 8,
        "messages": [{"role": "user", "content": "Say hi"}],
        "tools": tools,
    }
    row = _make_mock_row(
        prompt="Say hi",
        response="Hi there",
        tools=json.dumps(tools),
        metadata=json.dumps(metadata),
        request_payload=json.dumps(request_payload),
    )
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&include_content=true",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    lines = [line for line in resp.text.strip().split("\n") if line]
    record = json.loads(lines[0])
    assert record["prompt"] == "Say hi"
    assert record["response"] == "Hi there"
    assert record["tools"] == tools
    assert record["metadata"] == metadata
    assert record["request_payload"] == request_payload


def test_export_streams_multiple_batches():
    """Generator continues fetching after a full batch and stops on a partial batch."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    # batch_size in the route is 500; a full batch must equal that size to keep paging.
    full_batch = [_make_mock_row(request_id=f"req-{i}") for i in range(500)]
    partial_batch = [_make_mock_row(request_id=f"req-{i}") for i in range(500, 502)]
    db = _make_mock_db([full_batch, partial_batch])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    lines = [line for line in resp.text.strip().split("\n") if line]
    assert len(lines) == 502


def test_export_missing_start_time_returns_422():
    """start_time is required; missing it returns HTTP 422."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = MagicMock
    try:
        client = TestClient(app)
        resp = client.get("/admin/export/requests")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 422


def test_export_no_db_returns_500():
    """Returns 500 when db_logger has no pool."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    no_db = MagicMock()
    no_db.pool = None
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: no_db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z",
        )
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 500


def test_export_applies_user_id_filter():
    """user_id filter is passed through to the SQL query."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    row = _make_mock_row(user_id="user-1")
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&user_id=user-1",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    lines = [line for line in resp.text.strip().split("\n") if line]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["user_id"] == "user-1"
    # Verify mock was actually called (filter was applied)
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    call_args = mock_conn.fetch.call_args
    assert call_args is not None
    query = call_args[0][0]
    # Substring match across user id/name/email, mirroring /admin/recent-requests
    # so the export matches what the admin filtered in the Requests tab.
    assert "l.user_id ILIKE '%' || $3 || '%' ESCAPE '\\'" in query
    assert "u.user_name ILIKE '%' || $3 || '%' ESCAPE '\\'" in query
    assert "u.email ILIKE '%' || $3 || '%' ESCAPE '\\'" in query
    assert "u.login_name ILIKE '%' || $3 || '%' ESCAPE '\\'" in query


def test_export_applies_session_id_filter():
    """The export mirrors the tab's session filter, exactly and on the column.

    Without this an admin who scoped the list to one conversation and hit
    Export downloaded every session, in a file that looks like the filtered
    view.
    """
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    row = _make_mock_row(user_id="user-1")
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&session_id=7c6b5a49-3827",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    call_args = mock_conn.fetch.call_args
    assert call_args is not None
    query = call_args[0][0]
    # Exact match on the indexed column — the same predicate the list view uses.
    assert "l.session_id = $3" in query
    assert "session_id ILIKE" not in query
    assert call_args[0][3] == "7c6b5a49-3827"
    # And the audit entry says which conversation was taken: two session-scoped
    # exports with otherwise identical filters must not be indistinguishable in
    # the log that exists to record what was accessed.
    db.log_admin_action.assert_awaited_once()
    assert db.log_admin_action.await_args.kwargs["details"]["session_id"] == "7c6b5a49-3827"
    # The row names the admitted actor; the user filter is a search string,
    # not a user target.
    audit_kwargs = db.log_admin_action.await_args.kwargs
    assert audit_kwargs["actor"] is ADMIN_ACTOR
    assert audit_kwargs.get("target") is None
    assert audit_kwargs.get("target_user_id") is None


def test_export_applies_model_id_filter():
    """model_id filter is passed through to the SQL query."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    row = _make_mock_row(model_id="gpt-4o")
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&model_id=gpt-4o",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    lines = [line for line in resp.text.strip().split("\n") if line]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["model_id"] == "gpt-4o"
    # Verify mock was actually called (filter was applied)
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    call_args = mock_conn.fetch.call_args
    assert call_args is not None
    query = call_args[0][0]
    assert "l.model_id ILIKE '%' || $3 || '%' ESCAPE '\\'" in query


def test_export_applies_errors_only_filter():
    """errors_only filter adds an error/status predicate to the SQL query."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    row = _make_mock_row(error="boom", status_code=500)
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&errors_only=true",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    lines = [line for line in resp.text.strip().split("\n") if line]
    assert len(lines) == 1
    # Verify mock was actually called (filter was applied)
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    call_args = mock_conn.fetch.call_args
    assert call_args is not None
    query = call_args[0][0]
    assert "l.error IS NOT NULL" in query


def test_export_outcome_isolates_client_disconnects_and_is_audited():
    """outcome=client_disconnect exports the 499s alone, and says so in the audit log.

    The export mirrors the Requests tab's filters, so an admin who has narrowed
    the table to client disconnects must download those rows — not the whole
    error stream the older ``errors_only`` predicate would have matched.
    """
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    row = _make_mock_row(error="Client disconnected before the stream completed", status_code=499)
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&outcome=client_disconnect",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    query = mock_conn.fetch.call_args[0][0]
    assert "l.status_code = 499 AND l.metadata->>'terminal_state' = 'client_disconnect'" in query
    assert "l.error IS NOT NULL" not in query

    db.log_admin_action.assert_awaited_once()
    assert db.log_admin_action.await_args.kwargs["details"]["outcome"] == "client_disconnect"


@pytest.mark.parametrize("research_consent", [True, False])
def test_a_research_export_takes_only_requests_sent_after_consent(research_consent):
    """research_consent=true leaves out every account without consent, and what it sent before.

    The predicate is on the users row the export already joins, so a request
    with no account, and one from an account that never consented, is left
    out. Accounts are then named by id alone: no name or email is read. The
    audit row says which kind of export it was.
    """
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    db = _make_mock_db([[_make_mock_row()], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            f"&research_consent={'true' if research_consent else 'false'}",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    query = mock_conn.fetch.call_args[0][0]
    predicate = "u.research_consent_at IS NOT NULL AND l.timestamp >= u.research_consent_at"
    assert (predicate in query) is research_consent
    assert "LEFT JOIN users u ON u.id = l.user_id" in query
    assert ("NULL::text AS user_name, NULL::text AS user_email" in query) is research_consent
    assert ("u.user_name, u.email AS user_email" in query) is not research_consent
    details = db.log_admin_action.await_args.kwargs["details"]
    assert details["research_consent"] is research_consent


def test_export_outcome_can_hold_back_disconnects():
    """errors_excluding_disconnects keeps the error predicate but drops the 499s."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    row = _make_mock_row(error="boom", status_code=500)
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&outcome=errors_excluding_disconnects",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    query = mock_conn.fetch.call_args[0][0]
    assert "l.error IS NOT NULL" in query
    # The disconnect test is the conjunction of status and terminal state, held
    # back with IS NOT TRUE so a NULL-status failure stays in the export.
    assert "l.metadata->>'terminal_state' = 'client_disconnect') IS NOT TRUE" in query


def test_export_rejects_unknown_outcome():
    """A mistyped outcome must not silently stream the unfiltered range."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    db = _make_mock_db([[], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&outcome=disconnects",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 422
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    mock_conn.fetch.assert_not_called()


def test_export_request_type_filters_and_is_audited():
    """request_type adds the embedding predicate and is recorded in the audit log."""
    from serving.servers.app import app
    from serving.servers.deps import get_admin_audit_actor, get_db_logger

    row = _make_mock_row()
    db = _make_mock_db([[row], []])
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.dependency_overrides[get_db_logger] = lambda: db
    try:
        client = TestClient(app)
        resp = client.get(
            "/admin/export/requests"
            "?start_time=2024-01-01T00:00:00Z&end_time=2024-12-31T23:59:59Z"
            "&request_type=embedding",
        )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    # SQL predicate applied.
    mock_conn = db.pool.acquire.return_value.__aenter__.return_value
    query = mock_conn.fetch.call_args[0][0]
    assert "(l.metadata->>'request_type') = 'embedding'" in query
    # Audit-log details record the filter for compliance.
    db.log_admin_action.assert_awaited_once()
    details = db.log_admin_action.await_args.kwargs["details"]
    assert details["request_type"] == "embedding"


def test_export_is_audited_before_any_row_is_streamed():
    """An export whose download is dropped must not go unrecorded.

    The audit row was written in the body generator's ``finally``, which a client
    disconnect cancels together with the rest of the stream: content already
    downloaded left no trace in the audit log that exists to record it.
    """
    import asyncio

    from serving.servers.routers.admin import export as export_routes

    db = _make_mock_db([[_make_mock_row()], []])

    response = asyncio.run(
        export_routes.admin_export_requests(
            request=_request(),
            filters=_filters(include_content=True),
            actor=ADMIN_ACTOR,
            db_logger=db,
        )
    )

    # Not one byte of the body read yet.
    assert response.body_iterator is not None
    db.log_admin_action.assert_awaited_once()
    audit_kwargs = db.log_admin_action.await_args.kwargs
    assert audit_kwargs["details"]["include_content"] is True
    # Written at request time, it still names the admitted actor and no target.
    assert audit_kwargs["actor"] is ADMIN_ACTOR
    assert audit_kwargs.get("target") is None
    assert audit_kwargs.get("admin_ip") is None


def _tracking_db(rows_per_batch: list[list[dict]]):
    """A mock db_logger whose pool records how many connections are out at a time."""
    mock_db = MagicMock()
    mock_db.log_admin_action = AsyncMock()
    fetch_results = iter(rows_per_batch)
    state = {"held": 0, "acquired": 0}

    mock_conn = AsyncMock()
    mock_conn.fetch = AsyncMock(side_effect=lambda *a, **kw: next(fetch_results, []))

    class _Acquire:
        async def __aenter__(self):
            state["held"] += 1
            state["acquired"] += 1
            return mock_conn

        async def __aexit__(self, *exc):
            state["held"] -= 1
            return False

    mock_db.pool = MagicMock()
    mock_db.pool.acquire = MagicMock(side_effect=lambda *a, **kw: _Acquire())
    return mock_db, state


async def _export(db):
    from serving.servers.routers.admin import export as export_routes

    return await export_routes.admin_export_requests(
        request=_request(),
        filters=_filters(),
        actor=ADMIN_ACTOR,
        db_logger=db,
    )


def test_export_holds_no_connection_while_the_client_reads():
    """A connection is taken for each page's query and given back before the page is sent.

    The export used to hold one pooled connection for the whole download, so a
    slow client kept it out of the pool for as long as it took to read.
    """
    import asyncio

    full_batch = [_make_mock_row(request_id=f"req-{i}") for i in range(500)]
    partial_batch = [_make_mock_row(request_id=f"req-{i}") for i in range(500, 502)]
    db, state = _tracking_db([full_batch, partial_batch])

    async def held_while_sending() -> list[int]:
        response = await _export(db)
        return [state["held"] async for _chunk in response.body_iterator]

    assert asyncio.run(held_while_sending()) == [0, 0]
    assert state["acquired"] == 2  # one per page
    assert state["held"] == 0


def test_export_sends_a_page_per_chunk_with_the_same_lines():
    """Rows are batched per page; the bytes are what one line per row always was."""
    import asyncio

    full_batch = [_make_mock_row(request_id=f"req-{i}") for i in range(500)]
    partial_batch = [_make_mock_row(request_id=f"req-{i}") for i in range(500, 502)]
    db, _ = _tracking_db([full_batch, partial_batch])

    async def chunks_of_export() -> list[str]:
        response = await _export(db)
        return [chunk async for chunk in response.body_iterator]

    chunks = asyncio.run(chunks_of_export())

    assert len(chunks) == 2
    assert [chunk.count("\n") for chunk in chunks] == [500, 2]
    lines = "".join(chunks).split("\n")
    assert lines[-1] == ""
    assert [json.loads(line)["request_id"] for line in lines[:-1]] == [
        f"req-{i}" for i in range(502)
    ]


# --- the export never builds a page on the event loop (review M2) -----------


def _old_line(row: dict, include_content: bool) -> str:
    """The line the export wrote before it was written in pieces."""
    from serving.servers.routers.admin.export import _decode_jsonish

    record: dict[str, Any] = {
        "request_id": row["request_id"],
        "timestamp": row["timestamp"].isoformat(),
        "user_id": row["user_id"],
        "user_name": row["user_name"],
        "user_email": row["user_email"],
        "model_id": row["model_id"],
        "provider": row["provider"],
        "ttft_ms": row["ttft_ms"],
        "latency_ms": row["latency_ms"],
        "prompt_tokens": row["prompt_tokens"],
        "completion_tokens": row["completion_tokens"],
        "reasoning_tokens": row["reasoning_tokens"],
        "cache_read_tokens": row["cache_read_tokens"],
        "cache_write_tokens": row["cache_write_tokens"],
        "total_tokens": row["total_tokens"],
        "cost_usd": (str(row["cost_usd"]) if row["cost_usd"] is not None else None),
        "status_code": row["status_code"],
        "error": row["error"],
        "batch_job_id": row.get("batch_job_id"),
    }
    if include_content:
        record["prompt"] = row["prompt"]
        record["response"] = row["response"]
        record["tools"] = _decode_jsonish(row["tools"])
        record["metadata"] = _decode_jsonish(row["metadata"])
        record["request_payload"] = _decode_jsonish(row["request_payload"])
    return json.dumps(record) + "\n"


def test_a_line_written_in_pieces_is_the_line_written_whole():
    from serving.servers.routers.admin import export

    slice_chars = export._FIELD_SLICE_CHARS
    # Quotes, backslashes, control characters, an astral emoji and accents,
    # with a slice boundary falling between a surrogate pair's halves in the
    # escaped form and inside a run of multi-byte characters.
    tricky = 'say "hi"\\\\ \x00\x1f\t\n café \U0001f600 \ud800'
    long_text = ("a" * (slice_chars - 1)) + "\U0001f600" + ("é" * slice_chars) + '"end"'
    rows = [
        _make_mock_row(),
        _make_mock_row(
            prompt=tricky,
            response=long_text,
            tools='[{"type": "function", "function": {"name": "f\\u00e9"}}]',
            metadata={"user_agent": "x", "n": 1.5},
            request_payload="{not json",
            error="boom",
            cost_usd=None,
        ),
        _make_mock_row(prompt=None, response=long_text * 2, tools=None),
    ]
    for row in rows:
        for include_content in (False, True):
            written = "".join(export._record_pieces(row, include_content=include_content))
            assert written == _old_line(row, include_content)
            assert json.loads(written) == json.loads(_old_line(row, include_content))


class _Pool:
    def __init__(self, pages: list[list[dict]]) -> None:
        self.pages = pages
        conn = MagicMock()
        conn.fetch = AsyncMock(side_effect=lambda *a, **k: self.pages.pop(0) if self.pages else [])
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=conn)
        ctx.__aexit__ = AsyncMock(return_value=None)
        self.acquire = MagicMock(return_value=ctx)


@pytest.mark.asyncio
async def test_a_page_goes_out_in_bounded_chunks_with_the_loop_given_back(monkeypatch):
    """A page of long prompts was one 35-126 MB string, built in one 114-375 ms step."""
    import asyncio

    from serving.servers.routers.admin import export

    monkeypatch.setattr(export, "log_admin_action", AsyncMock())
    prompt = json.dumps([{"role": "user", "content": "x" * 100_000}])
    rows = [_make_mock_row(request_id=f"req-{i:03d}", prompt=prompt) for i in range(40)]
    db = MagicMock()
    db.pool = _Pool([rows])

    response = await export.admin_export_requests(
        request=_request(),
        filters=_filters(include_content=True),
        actor=ADMIN_ACTOR,
        db_logger=db,
    )

    ticks = 0
    done = False

    async def ticker() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    chunks: list[str] = []
    turns_before: list[int] = []
    # Read as fast as possible, never awaiting anything of our own.
    async for chunk in response.body_iterator:
        turns_before.append(ticks)
        chunks.append(chunk)
    done = True
    await task

    body = "".join(chunks)
    lines = body.splitlines()
    assert [json.loads(line)["request_id"] for line in lines] == [f"req-{i:03d}" for i in range(40)]
    assert body == "".join(_old_line(row, True) for row in rows)
    assert len(chunks) >= 4
    # No chunk is much past the target: one piece at most beyond it.
    assert max(len(chunk) for chunk in chunks) < export._CHUNK_CHARS + export._FIELD_SLICE_CHARS * 2
    # Between one chunk and the next, other tasks ran.
    assert all(later > earlier for earlier, later in itertools.pairwise(turns_before))
