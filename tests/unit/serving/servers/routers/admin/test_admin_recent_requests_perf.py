"""Tests for /admin/recent-requests time bound + lazy content endpoint.

Verifies the perf-oriented changes from issue #348:

- The list endpoint always binds the timestamp predicate via ``make_interval``
  with a parameterized ``days`` value, default 7, clamped to ``[1, 90]``.
- ``prompt`` / ``response`` are no longer in the list payload.
- New ``GET /admin/recent-requests/{request_id}/content`` endpoint returns
  prompt + response, 404s for missing rows, and rejects unauthenticated callers.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers import admin

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _make_db_logger_with_capture() -> tuple[Any, dict[str, list[Any]]]:
    """Mock db_logger whose conn captures every fetch/fetchrow call.

    Returns a (logger, calls) pair where ``calls`` is a dict with keys
    ``"fetchrow"`` and ``"fetch"``. Each value is a list of the arg-tuples
    passed to the corresponding asyncpg method.
    """
    calls: dict[str, list[Any]] = {"fetchrow": [], "fetch": []}

    async def _fetchrow(query: str, *args: Any) -> Any:
        calls["fetchrow"].append((query, args))
        # COUNT(*) query: shape "SELECT COUNT(*) as total FROM api_logs ..."
        if "COUNT(*)" in query:
            return {"total": 0}
        # /content endpoint shape
        if "SELECT prompt, response FROM api_logs" in query:
            # Default: not found; tests override per-call via side_effect when
            # they need a row to come back.
            return None
        return None

    async def _fetch(query: str, *args: Any) -> list[Any]:
        calls["fetch"].append((query, args))
        return []

    conn = MagicMock()
    conn.fetchrow = AsyncMock(side_effect=_fetchrow)
    conn.fetch = AsyncMock(side_effect=_fetch)
    # The list's COUNT sets its own statement timeout first.
    conn.execute = AsyncMock(return_value="SET")

    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=None)

    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire)

    logger = MagicMock()
    logger.pool = pool

    return logger, calls


@pytest.fixture(autouse=True)
def _isolate_perf_breakdown_cache():
    """Clear the per-filter caches so each test issues its own queries."""
    from serving.servers.routers.admin import metrics as admin_metrics

    admin_metrics._PERF_BREAKDOWN_CACHE.clear()
    admin_metrics._RECENT_REQUESTS_COUNT_CACHE.clear()
    yield
    admin_metrics._PERF_BREAKDOWN_CACHE.clear()
    admin_metrics._RECENT_REQUESTS_COUNT_CACHE.clear()


@pytest.fixture
def admin_app_with_capture() -> tuple[FastAPI, dict[str, list[Any]], Any]:
    logger, calls = _make_db_logger_with_capture()
    router = FixedRouter()
    app = FastAPI(title="Admin Recent Requests Perf Test")
    app.state.services = AppServices(router=router, db_logger=logger)  # type: ignore[attr-defined]
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.include_router(admin.router)
    return app, calls, logger


@pytest.fixture
async def admin_client_capture(
    admin_app_with_capture: tuple[FastAPI, dict[str, list[Any]], Any],
) -> AsyncGenerator[tuple[AsyncClient, dict[str, list[Any]], Any], None]:
    app, calls, logger = admin_app_with_capture
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, calls, logger


# ---------------------------------------------------------------------------
# /admin/recent-requests — time bound
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_default_days_is_seven(admin_client_capture):
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests")
    assert resp.status_code == 200, resp.text

    # Both COUNT and SELECT must include the make_interval predicate, and the
    # first bound parameter must be 7 (the default lookback).
    assert calls["fetchrow"], "expected COUNT query to run"
    count_query, count_args = calls["fetchrow"][0]
    assert "make_interval(days =>" in count_query
    assert "l.timestamp >= NOW() - make_interval" in count_query
    assert count_args[0] == 7

    assert calls["fetch"], "expected SELECT query to run"
    select_query, select_args = calls["fetch"][0]
    assert "make_interval(days =>" in select_query
    assert select_args[0] == 7

    # And prompt/response must not be in the list SELECT — they are fetched
    # on demand via the /content endpoint. (Match boundaries to avoid false
    # positives on `l.prompt_tokens`.)
    assert "l.prompt," not in select_query
    assert "l.prompt " not in select_query
    assert "l.response," not in select_query
    assert "l.response " not in select_query
    assert "l.metadata->>'ip' AS user_ip" in select_query
    assert "l.metadata->>'peer_ip' AS peer_ip" in select_query
    assert "l.metadata->>'user_agent' AS user_agent" in select_query
    assert "l.metadata->>'referer' AS referer" in select_query
    assert "l.metadata->>'agent' AS agent" in select_query


@pytest.mark.asyncio
async def test_list_custom_days(admin_client_capture):
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests?days=30")
    assert resp.status_code == 200, resp.text
    _, count_args = calls["fetchrow"][0]
    _, select_args = calls["fetch"][0]
    assert count_args[0] == 30
    assert select_args[0] == 30


@pytest.mark.asyncio
async def test_list_days_clamped_high(admin_client_capture):
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests?days=200")
    assert resp.status_code == 200, resp.text
    _, count_args = calls["fetchrow"][0]
    _, select_args = calls["fetch"][0]
    assert count_args[0] == 90
    assert select_args[0] == 90


@pytest.mark.asyncio
async def test_list_days_clamped_low(admin_client_capture):
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests?days=0")
    assert resp.status_code == 200, resp.text
    _, count_args = calls["fetchrow"][0]
    _, select_args = calls["fetch"][0]
    assert count_args[0] == 1
    assert select_args[0] == 1


@pytest.mark.asyncio
async def test_list_model_filter_uses_partial_match(admin_client_capture):
    client, calls, _logger = admin_client_capture

    resp = await client.get("/admin/recent-requests?model_id=4O-MINI")
    assert resp.status_code == 200, resp.text

    count_query, count_args = calls["fetchrow"][0]
    select_query, select_args = calls["fetch"][0]

    assert "l.model_id ILIKE '%' || $2 || '%' ESCAPE '\\'" in count_query
    assert "l.model_id ILIKE '%' || $2 || '%' ESCAPE '\\'" in select_query
    assert count_args[0] == 7
    assert count_args[1] == "4O-MINI"
    assert select_args[0] == 7
    assert select_args[1] == "4O-MINI"


@pytest.mark.asyncio
async def test_list_user_filter_matches_id_name_and_email(admin_client_capture):
    """The user filter is a substring match across user id, name, and email.

    Regression test for the bug where searching for a user only matched an
    exact user id, so admins effectively could only find users visible on the
    current page. Both COUNT and SELECT must run the broadened predicate (and
    the COUNT must join ``users`` so the name/email columns resolve).
    """
    client, calls, _logger = admin_client_capture

    resp = await client.get("/admin/recent-requests?user_id=alice")
    assert resp.status_code == 200, resp.text

    count_query, count_args = calls["fetchrow"][0]
    select_query, select_args = calls["fetch"][0]

    expected = (
        "(l.user_id ILIKE '%' || $2 || '%' ESCAPE '\\' "
        "OR u.user_name ILIKE '%' || $2 || '%' ESCAPE '\\' "
        "OR u.email ILIKE '%' || $2 || '%' ESCAPE '\\' "
        "OR u.login_name ILIKE '%' || $2 || '%' ESCAPE '\\')"
    )
    assert expected in count_query
    assert expected in select_query
    # COUNT must join users so u.user_name / u.email are available there too.
    assert "LEFT JOIN users u ON u.id = l.user_id" in count_query
    assert count_args[1] == "alice"
    assert select_args[1] == "alice"


@pytest.mark.asyncio
async def test_list_session_filter_is_an_exact_match_on_the_indexed_column(admin_client_capture):
    """The session filter is exact, and reads the column rather than metadata.

    A session id is an identifier a caller either has or does not, and the
    column carries the ``(session_id, timestamp DESC)`` index that makes "the
    rest of this conversation" a lookup instead of a scan. Substring-matching
    it, or reading ``metadata->>'session_id'``, would forfeit both.
    """
    client, calls, _logger = admin_client_capture

    resp = await client.get("/admin/recent-requests?session_id=7c6b5a49-3827")
    assert resp.status_code == 200, resp.text

    count_query, count_args = calls["fetchrow"][0]
    select_query, select_args = calls["fetch"][0]

    assert "l.session_id = $2" in count_query
    assert "l.session_id = $2" in select_query
    assert "ILIKE" not in count_query
    assert count_args[1] == "7c6b5a49-3827"
    assert select_args[1] == "7c6b5a49-3827"
    # Filtering by session alone must not drag in the users join.
    assert "LEFT JOIN users u ON u.id = l.user_id" not in count_query


@pytest.mark.asyncio
async def test_list_session_filter_composes_with_the_other_filters(admin_client_capture):
    """Placeholder numbering stays correct when filters combine."""
    client, calls, _logger = admin_client_capture

    resp = await client.get("/admin/recent-requests?user_id=alice&session_id=sess-1&model_id=gpt")
    assert resp.status_code == 200, resp.text

    _select_query, select_args = calls["fetch"][0]
    # days, user, session, model — in the order the builder appends them.
    assert select_args[0] == 7
    assert select_args[1] == "alice"
    assert select_args[2] == "sess-1"
    assert select_args[3] == "gpt"


@pytest.mark.asyncio
async def test_list_selects_the_session_and_its_source(admin_client_capture):
    """The row carries where the session was read from, not just its value."""
    client, calls, _logger = admin_client_capture

    resp = await client.get("/admin/recent-requests")
    assert resp.status_code == 200, resp.text

    select_query, _select_args = calls["fetch"][0]
    assert "l.metadata->>'session_id' AS session_id" in select_query
    assert "l.metadata->>'session_id_source' AS session_id_source" in select_query


@pytest.mark.asyncio
async def test_list_user_filter_escapes_like_wildcards(admin_client_capture):
    client, calls, _logger = admin_client_capture

    resp = await client.get("/admin/recent-requests?user_id=a%_b\\c")
    assert resp.status_code == 200, resp.text

    _count_query, count_args = calls["fetchrow"][0]
    _select_query, select_args = calls["fetch"][0]

    assert count_args[1] == r"a\%\_b\\c"
    assert select_args[1] == r"a\%\_b\\c"


@pytest.mark.asyncio
async def test_list_model_filter_returns_matching_rows_only(admin_client_capture):
    client, _calls, logger = admin_client_capture

    async def _fake_fetch(query: str, *args: Any) -> list[Any]:
        assert "l.model_id ILIKE '%' || $2 || '%' ESCAPE '\\'" in query
        assert args[1] == "4O-MINI"
        candidate_rows = [
            {
                "request_id": "req-match",
                "user_id": "user-1",
                "user_name": "u",
                "user_email": "u@example.com",
                "model_id": "gpt-4o-mini",
                "provider": "openai",
                "timestamp": datetime.now(UTC),
                "status_code": 200,
                "latency_ms": 100,
                "ttft_ms": 10,
                "stream": False,
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "reasoning_tokens": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "total_tokens": 2,
                "cost_usd": None,
                "error": None,
                "user_ip": None,
                "peer_ip": None,
                "ip_source": None,
                "x_forwarded_for": None,
                "user_agent": None,
                "referer": None,
                "agent": None,
                "session_id": None,
                "session_id_source": None,
                "request_surface": None,
                "routewise": None,
            },
            {
                "request_id": "req-non-match",
                "user_id": "user-2",
                "user_name": "v",
                "user_email": "v@example.com",
                "model_id": "claude-sonnet",
                "provider": "anthropic",
                "timestamp": datetime.now(UTC),
                "status_code": 200,
                "latency_ms": 120,
                "ttft_ms": 12,
                "stream": False,
                "prompt_tokens": 2,
                "completion_tokens": 2,
                "reasoning_tokens": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "total_tokens": 4,
                "cost_usd": None,
                "error": None,
                "user_ip": None,
                "peer_ip": None,
                "ip_source": None,
                "x_forwarded_for": None,
                "user_agent": None,
                "referer": None,
                "agent": None,
                "session_id": None,
                "session_id_source": None,
                "request_surface": None,
                "routewise": None,
            },
        ]

        query_term = str(args[1]).lower()
        return [row for row in candidate_rows if query_term in str(row["model_id"]).lower()]

    conn = await logger.pool.acquire().__aenter__()
    conn.fetch = AsyncMock(side_effect=_fake_fetch)
    conn.fetchrow = AsyncMock(return_value={"total": 1})

    resp = await client.get("/admin/recent-requests?model_id=4O-MINI")
    assert resp.status_code == 200, resp.text

    body = resp.json()
    assert body["total"] == 1
    assert [request["request_id"] for request in body["requests"]] == ["req-match"]
    assert body["requests"][0]["model_id"] == "gpt-4o-mini"


@pytest.mark.asyncio
async def test_list_reports_the_credential_state_beside_the_user(admin_client_capture):
    """An ``ip_blocked`` row names its account *and* says the key was dead.

    That path resolves the owner of the presented key without authenticating
    it, so the account alone would read as that user making an ordinary
    request. The state is what tells an operator the caller is a monitor or
    service account whose credential was rotated — and that repairing it will
    not lift the block.
    """
    client, _calls, logger = admin_client_capture

    async def _fake_fetch(query: str, *_args: Any) -> list[Any]:
        assert "l.metadata->>'credential_state' AS credential_state" in query
        assert "l.metadata->>'credential_owner_id' AS credential_owner_id" in query
        return [
            {
                # No user_id: the gateway identified this caller from the key
                # they presented, it did not authenticate them.
                "request_id": "req-blocked",
                "user_id": None,
                "user_name": None,
                "user_email": None,
                "model_id": "gpt-4o-mini",
                "provider": "openai",
                "timestamp": datetime.now(UTC),
                "status_code": 429,
                "latency_ms": 0,
                "ttft_ms": None,
                "stream": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "reasoning_tokens": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "total_tokens": None,
                "cost_usd": None,
                "error": "ip_blocked",
                "user_ip": "203.0.113.7",
                "peer_ip": None,
                "ip_source": None,
                "x_forwarded_for": None,
                "user_agent": None,
                "referer": None,
                "agent": None,
                "session_id": None,
                "session_id_source": None,
                "request_surface": None,
                "credential_state": "revoked",
                "credential_owner_id": "user-1",
                "routewise": None,
            }
        ]

    conn = await logger.pool.acquire().__aenter__()
    conn.fetch = AsyncMock(side_effect=_fake_fetch)
    conn.fetchrow = AsyncMock(return_value={"total": 1})

    resp = await client.get("/admin/recent-requests")
    assert resp.status_code == 200, resp.text

    item = resp.json()["requests"][0]
    assert item["error"] == "ip_blocked"
    assert item["user_id"] is None
    assert item["credential_owner_id"] == "user-1"
    assert item["credential_state"] == "revoked"


@pytest.mark.asyncio
async def test_list_credential_state_is_absent_on_an_ordinary_row(admin_client_capture):
    """A row whose caller authenticated normally carries no state at all."""
    client, _calls, logger = admin_client_capture

    async def _fake_fetch(query: str, *_args: Any) -> list[Any]:
        return [
            {
                "request_id": "req-ok",
                "user_id": "user-1",
                "user_name": "u",
                "user_email": "u@example.com",
                "model_id": "m",
                "provider": "p",
                "timestamp": datetime.now(UTC),
                "status_code": 200,
                "latency_ms": 100,
                "ttft_ms": 10,
                "stream": False,
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "reasoning_tokens": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "total_tokens": 2,
                "cost_usd": None,
                "error": None,
                "user_ip": None,
                "peer_ip": None,
                "ip_source": None,
                "x_forwarded_for": None,
                "user_agent": None,
                "referer": None,
                "agent": None,
                "session_id": None,
                "session_id_source": None,
                "request_surface": None,
                "routewise": None,
            }
        ]

    conn = await logger.pool.acquire().__aenter__()
    conn.fetch = AsyncMock(side_effect=_fake_fetch)
    conn.fetchrow = AsyncMock(return_value={"total": 1})

    resp = await client.get("/admin/recent-requests")
    assert resp.status_code == 200, resp.text

    item = resp.json()["requests"][0]
    assert item["credential_state"] is None
    assert item["credential_owner_id"] is None
    assert item["user_id"] == "user-1"


@pytest.mark.asyncio
async def test_list_model_filter_escapes_like_wildcards(admin_client_capture):
    client, calls, _logger = admin_client_capture

    resp = await client.get("/admin/recent-requests?model_id=gpt%_mini\\v2")
    assert resp.status_code == 200, resp.text

    count_query, count_args = calls["fetchrow"][0]
    select_query, select_args = calls["fetch"][0]

    assert "l.model_id ILIKE '%' || $2 || '%' ESCAPE '\\'" in count_query
    assert "l.model_id ILIKE '%' || $2 || '%' ESCAPE '\\'" in select_query
    assert count_args[1] == r"gpt\%\_mini\\v2"
    assert select_args[1] == r"gpt\%\_mini\\v2"


@pytest.mark.asyncio
async def test_list_response_omits_prompt_and_response(admin_client_capture):
    """Even if a row carried prompt/response by accident, the model strips them."""
    client, _calls, logger = admin_client_capture

    # Replace the conn.fetch side effect to return a fully-populated row that
    # *does* include prompt/response keys, to prove the response model drops
    # them rather than relying on the SQL alone.
    async def _fake_fetch(query: str, *_args: Any) -> list[Any]:
        if "FROM api_logs l" in query:
            return [
                {
                    "request_id": "req-1",
                    "user_id": "user-1",
                    "user_name": "u",
                    "user_email": "u@example.com",
                    "model_id": "m",
                    "provider": "p",
                    "timestamp": datetime.now(UTC),
                    "status_code": 200,
                    "latency_ms": 100,
                    "ttft_ms": 10,
                    "stream": False,
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "reasoning_tokens": None,
                    "cache_read_tokens": None,
                    "cache_write_tokens": None,
                    "total_tokens": 2,
                    "cost_usd": None,
                    "error": None,
                    "user_ip": None,
                    "peer_ip": "172.19.0.8",
                    "ip_source": "x-forwarded-for",
                    "x_forwarded_for": "203.0.113.8",
                    "user_agent": "pytest-client",
                    "referer": "https://example.com/app",
                    "agent": None,
                    "session_id": "sess-1",
                    "session_id_source": "metadata.user_id",
                    "request_surface": "openai_chat_completions",
                    "routewise": None,
                    # Deliberately seed prompt/response into the row to prove
                    # the response model strips them; if a future regression
                    # reintroduces them on AdminRecentRequestItem, this test
                    # will catch it.
                    "prompt": "should-not-appear",
                    "response": "should-not-appear",
                }
            ]
        return []

    conn = await logger.pool.acquire().__aenter__()
    conn.fetch = AsyncMock(side_effect=_fake_fetch)

    resp = await client.get("/admin/recent-requests")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["requests"], body
    item = body["requests"][0]
    assert "prompt" not in item
    assert "response" not in item


# ---------------------------------------------------------------------------
# /admin/recent-requests/{id}/content — lazy content fetch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_content_returns_prompt_and_response(admin_client_capture):
    client, _calls, logger = admin_client_capture
    conn = await logger.pool.acquire().__aenter__()

    async def _fake_fetchrow(query: str, *_args: Any) -> Any:
        if "SELECT prompt, response FROM api_logs" in query:
            return {"prompt": "hello", "response": "world"}
        return None

    conn.fetchrow = AsyncMock(side_effect=_fake_fetchrow)

    resp = await client.get("/admin/recent-requests/req-abc/content")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"prompt": "hello", "response": "world", "reasoning_content": None}


@pytest.mark.asyncio
async def test_content_returns_404_when_missing(admin_client_capture):
    client, _calls, _logger = admin_client_capture
    # Default mock fetchrow returns None for the content query → 404.
    resp = await client.get("/admin/recent-requests/does-not-exist/content")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_content_query_uses_request_id_param(admin_client_capture):
    """The /content endpoint must pass the request_id as a bound parameter,
    not interpolate it into the SQL string."""
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests/req-xyz/content")
    assert resp.status_code in (200, 404)
    content_calls = [
        (q, a) for q, a in calls["fetchrow"] if "SELECT prompt, response FROM api_logs" in q
    ]
    assert content_calls, "expected the /content fetchrow to be issued"
    query, args = content_calls[0]
    assert "WHERE request_id = $1" in query
    assert args == ("req-xyz",)


# ---------------------------------------------------------------------------
# Auth gating on the new endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_content_requires_admin_auth():
    """Without an admin token the endpoint must reject the caller."""
    logger, _calls = _make_db_logger_with_capture()
    router = FixedRouter()
    app = FastAPI(title="Admin Recent Requests Auth Test")
    app.state.services = AppServices(router=router, db_logger=logger)  # type: ignore[attr-defined]
    # Note: NO override of verify_admin_access here, so the real dependency runs.
    app.include_router(admin.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/admin/recent-requests/anything/content")
    assert resp.status_code in (401, 403), resp.text


# ---------------------------------------------------------------------------
# /admin/recent-requests — request_type filter
# ---------------------------------------------------------------------------


# The list SELECT always projects ``metadata->>'request_type' AS request_type``
# regardless of filtering, so "no filter applied" is asserted against the WHERE
# predicates rather than the bare column name.
_EMBEDDING_PREDICATE = "(l.metadata->>'request_type') = 'embedding'"
_CHAT_PREDICATE = "(l.metadata->>'request_type') IS DISTINCT FROM 'embedding'"


@pytest.mark.asyncio
async def test_list_no_request_type_filter_by_default(admin_client_capture):
    """Without request_type, neither query carries a request_type predicate."""
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests")
    assert resp.status_code == 200, resp.text

    count_query, _ = calls["fetchrow"][0]
    select_query, _ = calls["fetch"][0]
    for query in (count_query, select_query):
        assert _EMBEDDING_PREDICATE not in query
        assert _CHAT_PREDICATE not in query


@pytest.mark.asyncio
async def test_list_request_type_embedding_filters_both_queries(admin_client_capture):
    """request_type=embedding adds an equality predicate to COUNT and SELECT.

    The predicate is a constant (no bind param), so the existing positional
    parameters (days, limit, offset) keep their indices.
    """
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests?request_type=embedding")
    assert resp.status_code == 200, resp.text

    expected = "(l.metadata->>'request_type') = 'embedding'"
    count_query, count_args = calls["fetchrow"][0]
    select_query, select_args = calls["fetch"][0]
    assert expected in count_query
    assert expected in select_query
    # No new bind param introduced: days is still $1 and the only arg on COUNT.
    assert count_args == (7,)
    # SELECT carries (days, limit, offset) — embedding filter added no param.
    assert select_args[0] == 7
    assert len(select_args) == 3


@pytest.mark.asyncio
async def test_list_request_type_chat_excludes_embeddings(admin_client_capture):
    """request_type=chat adds an IS DISTINCT FROM 'embedding' predicate."""
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests?request_type=chat")
    assert resp.status_code == 200, resp.text

    expected = "(l.metadata->>'request_type') IS DISTINCT FROM 'embedding'"
    count_query, _ = calls["fetchrow"][0]
    select_query, _ = calls["fetch"][0]
    assert expected in count_query
    assert expected in select_query


@pytest.mark.asyncio
async def test_list_request_type_unknown_value_applies_no_filter(admin_client_capture):
    """An unrecognized request_type is ignored rather than 500ing or filtering."""
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests?request_type=bogus")
    assert resp.status_code == 200, resp.text

    count_query, _ = calls["fetchrow"][0]
    select_query, _ = calls["fetch"][0]
    for query in (count_query, select_query):
        assert _EMBEDDING_PREDICATE not in query
        assert _CHAT_PREDICATE not in query


# ---------------------------------------------------------------------------
# /admin/recent-requests/performance — per-(model, endpoint) summary
# ---------------------------------------------------------------------------


# Percentile arrays come back from ``percentile_cont(ARRAY[0.1, 0.5, 0.9])``, or
# as NULL when the FILTER excluded every row in the group.
_TTFT_PERCENTILES: tuple[float, ...] = (210.0, 425.0, 1250.0)
_THROUGHPUT_PERCENTILES: tuple[float, ...] = (18.25, 40.1, 63.75)


def _perf_group_row(
    *,
    served_model: str = "glm-4.6",
    served_endpoint: str = "glm-4.6:local-12003",
    request_count: int = 10,
    tt_count: int = 10,
    tt_mean: float | None = 480.4444,
    tt_percentiles: tuple[float, ...] | None = _TTFT_PERCENTILES,
    tp_count: int = 8,
    tp_mean: float | None = 42.375,
    tp_percentiles: tuple[float, ...] | None = _THROUGHPUT_PERCENTILES,
    shape: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # The request shape's input / cached / output aggregates, a plausible route
    # unless a test overrides them.
    tokens = {
        "in_count": 9,
        "in_mean": 12480.0,
        "in_percentiles": (850.0, 9200.0, 31000.0),
        "ca_count": 7,
        "ca_mean": 8000.0,
        "ca_percentiles": (0.0, 6400.0, 15000.0),
        "out_count": 9,
        "out_mean": 412.333,
        "out_percentiles": (40.0, 300.0, 900.0),
        **(shape or {}),
    }
    return {
        "served_model": served_model,
        "served_endpoint": served_endpoint,
        "request_count": request_count,
        "tt_count": tt_count,
        "tt_mean": tt_mean,
        "tt_percentiles": tt_percentiles,
        "tp_count": tp_count,
        "tp_mean": tp_mean,
        "tp_percentiles": tp_percentiles,
        **tokens,
    }


@pytest.mark.asyncio
async def test_perf_summary_scopes_to_successful_streaming_rows(admin_client_capture):
    """The summary aggregates only successful, streamed requests, over 7d by default."""
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests/performance")
    assert resp.status_code == 200, resp.text

    assert calls["fetch"], "expected the aggregate query to run"
    query, args = calls["fetch"][0]
    assert "l.timestamp >= NOW() - make_interval(days => $1::int)" in query
    assert "l.status_code BETWEEN 200 AND 399" in query
    assert "l.stream = TRUE" in query
    # days=7 default, then the group cap.
    assert args[0] == 7
    # No users join when no user filter is active (api_logs is high-volume).
    assert "LEFT JOIN users u" not in query


@pytest.mark.asyncio
async def test_perf_summary_groups_by_served_route(admin_client_capture):
    """Grouping keys are the served model/endpoint, falling back to model/provider."""
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests/performance")
    assert resp.status_code == 200, resp.text

    query, _args = calls["fetch"][0]
    assert "COALESCE(NULLIF(l.served_model_id, ''), l.model_id) AS served_model" in query
    assert "COALESCE(NULLIF(l.served_endpoint_id, ''), l.provider) AS served_endpoint" in query
    assert "GROUP BY served_model, served_endpoint" in query
    # Busiest route first so the cap drops the quietest pairs, not arbitrary ones.
    assert "ORDER BY request_count DESC" in query


@pytest.mark.asyncio
async def test_perf_summary_requests_p10_median_p90(admin_client_capture):
    """Every metric is summarized with mean + P10/median/P90 percentiles."""
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests/performance")
    assert resp.status_code == 200, resp.text

    query, _args = calls["fetch"][0]
    # TTFT, throughput, and the input / cached / output tokens of the shape.
    assert query.count("percentile_cont(ARRAY[0.1, 0.5, 0.9]::float8[])") == 5
    assert "AVG(ttft_ms) AS tt_mean" in query
    assert "AVG(throughput_tps) AS tp_mean" in query
    assert "COUNT(ttft_ms) AS tt_count" in query
    assert "COUNT(throughput_tps) AS tp_count" in query
    for column, prefix in (("input", "in"), ("cached", "ca"), ("output", "out")):
        assert f"AVG({column}_tokens) AS {prefix}_mean" in query
        assert f"COUNT({column}_tokens) AS {prefix}_count" in query
    # Only rows that report usage are shape samples.
    assert query.count("CASE WHEN l.prompt_tokens > 0") == 3


@pytest.mark.asyncio
async def test_perf_summary_throughput_matches_row_level_guardrails(admin_client_capture):
    """The aggregate's throughput expression mirrors ``_decode_throughput_tps``.

    A row's Decode column and this summary must be reconcilable, so the SQL
    carries the same decode-window / output-token floors as the Python helper
    rather than its own copy of the thresholds.
    """
    from serving.servers.routers.admin.metrics import (
        _DECODE_MIN_TOKENS,
        _DECODE_MIN_WINDOW_MS,
    )

    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests/performance")
    assert resp.status_code == 200, resp.text

    query, _args = calls["fetch"][0]
    assert f"l.latency_ms - l.ttft_ms >= {_DECODE_MIN_WINDOW_MS}" in query
    assert f"l.completion_tokens >= {_DECODE_MIN_TOKENS}" in query
    assert "(l.completion_tokens - 1)::float * 1000.0" in query


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query_string", "expected_days"),
    [("", 7), ("?days=30", 30), ("?days=999", 90), ("?days=0", 1)],
)
async def test_perf_summary_days_clamped(admin_client_capture, query_string, expected_days):
    client, calls, _logger = admin_client_capture
    resp = await client.get(f"/admin/recent-requests/performance{query_string}")
    assert resp.status_code == 200, resp.text
    _query, args = calls["fetch"][0]
    assert args[0] == expected_days
    assert resp.json()["days"] == expected_days


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query_string", "expected_hours"),
    [("?hours=1", 1), ("?hours=6", 6), ("?hours=23", 23), ("?hours=0", 1), ("?hours=6&days=30", 6)],
)
@pytest.mark.parametrize("path", ["performance", "performance/trend"])
async def test_perf_hours_window_narrows_the_day(
    admin_client_capture, path, query_string, expected_hours
):
    """``hours`` bounds the scan to that many hours, inside a one-day lookback."""
    client, calls, _logger = admin_client_capture
    before = datetime.now(UTC)
    resp = await client.get(f"/admin/recent-requests/{path}{query_string}")
    after = datetime.now(UTC)
    assert resp.status_code == 200, resp.text

    query, args = calls["fetch"][0]
    assert args[0] == 1
    assert "l.timestamp >= $2" in query
    start = args[1]
    assert before - timedelta(hours=expected_hours) <= start
    assert start <= after - timedelta(hours=expected_hours)
    body = resp.json()
    assert body["days"] == 1
    assert body["hours"] == expected_hours


@pytest.mark.asyncio
@pytest.mark.parametrize("query_string", ["?hours=24", "?hours=99", "?hours=24&days=30"])
@pytest.mark.parametrize("path", ["performance", "performance/trend"])
async def test_perf_a_full_day_of_hours_is_one_day(admin_client_capture, path, query_string):
    """``hours`` of a day or more is the plain one-day window, not a second form of it."""
    client, calls, _logger = admin_client_capture
    resp = await client.get(f"/admin/recent-requests/{path}{query_string}")
    assert resp.status_code == 200, resp.text

    query, args = calls["fetch"][0]
    assert args[0] == 1
    assert "l.timestamp >= $2" not in query
    body = resp.json()
    assert body["days"] == 1
    assert body["hours"] is None


@pytest.mark.asyncio
async def test_perf_without_hours_reports_none(admin_client_capture):
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests/performance?days=7")
    assert resp.status_code == 200, resp.text
    assert resp.json()["hours"] is None
    query, _args = calls["fetch"][0]
    assert "l.timestamp >= $2" not in query


@pytest.mark.parametrize(
    ("days", "hours", "expected"),
    [(1, 1, 5), (1, 6, 15), (1, 3, 15), (1, 12, 60), (1, 24, 60), (1, None, 60), (7, None, 360)],
)
def test_perf_trend_bucket_width(days, hours, expected):
    from serving.servers.routers.admin.metrics import _trend_bucket_minutes

    assert _trend_bucket_minutes(days, hours) == expected


def test_perf_trend_grid_covers_an_hours_window():
    """An hour in 5-minute buckets is 13 slots: twelve full ones and the current one."""
    from serving.servers.routers.admin.metrics import _trend_grid

    now = datetime(2026, 11, 28, 10, 7, tzinfo=UTC)
    grid = _trend_grid(now, 1, 5, hours=1)
    assert len(grid) == 13
    assert grid[0] == datetime(2026, 11, 28, 9, 5, tzinfo=UTC)
    assert grid[-1] == datetime(2026, 11, 28, 10, 5, tzinfo=UTC)


@pytest.mark.asyncio
async def test_perf_summary_reuses_list_filters(admin_client_capture):
    """User / model / type filters bind exactly as they do on the list view."""
    client, calls, _logger = admin_client_capture
    resp = await client.get(
        "/admin/recent-requests/performance?user_id=alice&model_id=GLM&request_type=chat"
    )
    assert resp.status_code == 200, resp.text

    query, args = calls["fetch"][0]
    assert (
        "(l.user_id ILIKE '%' || $2 || '%' ESCAPE '\\' "
        "OR u.user_name ILIKE '%' || $2 || '%' ESCAPE '\\' "
        "OR u.email ILIKE '%' || $2 || '%' ESCAPE '\\' "
        "OR u.login_name ILIKE '%' || $2 || '%' ESCAPE '\\')"
    ) in query
    assert "l.model_id ILIKE '%' || $3 || '%' ESCAPE '\\'" in query
    assert _CHAT_PREDICATE in query
    # The users join is added only because the user predicate needs it.
    assert "LEFT JOIN users u ON u.id = l.user_id" in query
    assert args[0] == 7
    assert args[1] == "alice"
    assert args[2] == "GLM"


@pytest.mark.asyncio
async def test_perf_summary_scopes_to_the_session(admin_client_capture):
    """The summary follows the list's session filter.

    It sits directly above the table and already mirrors user, model and type,
    so a session filter it ignored would put one conversation's rows beside
    every conversation's latency numbers.
    """
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests/performance?session_id=sess-1")
    assert resp.status_code == 200, resp.text

    query, args = calls["fetch"][0]
    assert "l.session_id = $2" in query
    assert args[1] == "sess-1"


@pytest.mark.asyncio
async def test_perf_trend_scopes_to_the_session(admin_client_capture):
    client, calls, _logger = admin_client_capture
    resp = await client.get("/admin/recent-requests/performance/trend?session_id=sess-1")
    assert resp.status_code == 200, resp.text

    query, args = calls["fetch"][0]
    assert "l.session_id = $2" in query
    assert args[1] == "sess-1"


@pytest.mark.asyncio
async def test_perf_summary_cache_is_keyed_on_the_session(admin_client_capture):
    """Two sessions must not share a cached summary.

    The cache key is what stops one conversation's numbers being served for
    another's for the length of the TTL — a filter added to the query but not
    to the key would do exactly that.
    """
    client, calls, _logger = admin_client_capture

    assert (await client.get("/admin/recent-requests/performance?session_id=a")).status_code == 200
    assert (await client.get("/admin/recent-requests/performance?session_id=b")).status_code == 200
    # Same filters as the first call: served from cache, no third query.
    assert (await client.get("/admin/recent-requests/performance?session_id=a")).status_code == 200

    session_args = [args[1] for _query, args in calls["fetch"]]
    assert session_args == ["a", "b"]


@pytest.mark.asyncio
async def test_perf_summary_ignores_error_filters(admin_client_capture):
    """errors_only / status_code are not accepted: this view is success-scoped."""
    client, calls, _logger = admin_client_capture
    resp = await client.get(
        "/admin/recent-requests/performance?errors_only=true&status_code=500",
    )
    assert resp.status_code == 200, resp.text

    query, _args = calls["fetch"][0]
    assert "l.error IS NOT NULL" not in query
    assert "l.status_code = $" not in query
    assert "l.status_code BETWEEN 200 AND 399" in query


@pytest.mark.asyncio
async def test_perf_summary_maps_rows_to_distributions(admin_client_capture):
    client, _calls, logger = admin_client_capture

    async def _fake_fetch(query: str, *_args: Any) -> list[Any]:
        assert "GROUP BY served_model, served_endpoint" in query
        return [
            _perf_group_row(),
            _perf_group_row(
                served_endpoint="glm-4.6:zai-api",
                request_count=4,
                tt_count=4,
                tt_mean=2100.0,
                tt_percentiles=(1500.0, 2000.0, 3100.0),
                # No measurable decode window on this route: Postgres returns
                # NULL for both the mean and the percentile array.
                tp_count=0,
                tp_mean=None,
                tp_percentiles=None,
                # A provider that never reports caching.
                shape={"ca_count": 0, "ca_mean": None, "ca_percentiles": None},
            ),
        ]

    conn = await logger.pool.acquire().__aenter__()
    conn.fetch = AsyncMock(side_effect=_fake_fetch)

    resp = await client.get("/admin/recent-requests/performance")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["truncated"] is False
    assert [g["endpoint_id"] for g in body["groups"]] == [
        "glm-4.6:local-12003",
        "glm-4.6:zai-api",
    ]
    local = body["groups"][0]
    assert local["model_id"] == "glm-4.6"
    assert local["request_count"] == 10
    assert local["ttft_ms"] == {
        "count": 10,
        "mean": 480.44,
        "p10": 210.0,
        "p50": 425.0,
        "p90": 1250.0,
    }
    assert local["decode_throughput_tps"] == {
        "count": 8,
        "mean": 42.38,
        "p10": 18.25,
        "p50": 40.1,
        "p90": 63.75,
    }
    assert local["prompt_tokens"] == {
        "count": 9,
        "mean": 12480.0,
        "p10": 850.0,
        "p50": 9200.0,
        "p90": 31000.0,
    }
    assert local["cache_read_tokens"]["p50"] == 6400.0
    assert local["completion_tokens"] == {
        "count": 9,
        "mean": 412.33,
        "p10": 40.0,
        "p50": 300.0,
        "p90": 900.0,
    }
    # A route with no measurable samples reports count 0 and no numbers, so the
    # UI can render it as undefined instead of zero.
    remote = body["groups"][1]
    empty = {"count": 0, "mean": None, "p10": None, "p50": None, "p90": None}
    assert remote["decode_throughput_tps"] == empty
    assert remote["cache_read_tokens"] == empty


@pytest.mark.asyncio
async def test_perf_summary_flags_truncation(admin_client_capture):
    """Over the cap, the extra probe row is dropped and truncated is reported."""
    from serving.servers.routers.admin.metrics import _PERF_BREAKDOWN_MAX_GROUPS

    client, _calls, logger = admin_client_capture

    async def _fake_fetch(query: str, *args: Any) -> list[Any]:
        # The query asks for one more group than it returns, to detect the cap.
        assert args[-1] == _PERF_BREAKDOWN_MAX_GROUPS + 1
        return [
            _perf_group_row(served_endpoint=f"endpoint-{i}")
            for i in range(_PERF_BREAKDOWN_MAX_GROUPS + 1)
        ]

    conn = await logger.pool.acquire().__aenter__()
    conn.fetch = AsyncMock(side_effect=_fake_fetch)

    resp = await client.get("/admin/recent-requests/performance")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["truncated"] is True
    assert len(body["groups"]) == _PERF_BREAKDOWN_MAX_GROUPS


@pytest.mark.asyncio
async def test_perf_summary_repeat_request_is_served_from_cache(admin_client_capture):
    """A repeat with identical filters reuses the result; refresh=true rescans."""
    client, calls, _logger = admin_client_capture

    assert (await client.get("/admin/recent-requests/performance")).status_code == 200
    assert len(calls["fetch"]) == 1

    assert (await client.get("/admin/recent-requests/performance")).status_code == 200
    assert len(calls["fetch"]) == 1, "identical filters should not rescan"

    assert (await client.get("/admin/recent-requests/performance?refresh=true")).status_code == 200
    assert len(calls["fetch"]) == 2, "refresh must bypass the cache"

    # A different lookback is a different cache key, so it scans on its own.
    assert (await client.get("/admin/recent-requests/performance?days=30")).status_code == 200
    assert len(calls["fetch"]) == 3
    assert calls["fetch"][-1][1][0] == 30


@pytest.mark.asyncio
async def test_perf_summary_requires_admin_auth():
    logger, _calls = _make_db_logger_with_capture()
    app = FastAPI(title="Admin Recent Requests Perf Auth Test")
    app.state.services = AppServices(router=FixedRouter(), db_logger=logger)  # type: ignore[attr-defined]
    # No verify_admin_access override: the real dependency runs.
    app.include_router(admin.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/admin/recent-requests/performance")
    assert resp.status_code in (401, 403), resp.text
