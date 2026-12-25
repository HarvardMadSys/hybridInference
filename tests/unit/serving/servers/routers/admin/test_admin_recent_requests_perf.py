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
from serving.audit import AuditActor, AuditTarget
from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers import admin
from serving.storage.base import OperationalStore

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _make_db_pools_with_capture() -> tuple[Any, dict[str, list[Any]]]:
    """Mock db_pools whose conn captures every fetch/fetchrow call.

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
        if "SELECT prompt, response, user_id FROM api_logs" in query:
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
    logger, calls = _make_db_pools_with_capture()
    router = FixedRouter()
    app = FastAPI(title="Admin Recent Requests Perf Test")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router, db_pools=logger, operational_store=MagicMock(spec=OperationalStore)
    )
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[get_admin_audit_actor] = lambda: AuditActor.admin("admin-1", None)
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
async def test_list_user_filter_matches_id_name_and_email(admin_client_capture):
    """The user filter is a substring match across user id, name, and email.

    Regression test for the bug where searching for a user only matched an
    exact user id, so admins effectively could only find users visible on the
    current page. The accounts are looked up first, and both COUNT and SELECT
    read the log by their ids: as one condition over the log and its joined
    ``users`` the search used no index and read every request of the period.
    """
    client, calls, _logger = admin_client_capture

    resp = await client.get("/admin/recent-requests?user_id=al_ice")
    assert resp.status_code == 200, resp.text

    count_query, count_args = calls["fetchrow"][0]
    (lookup_query, lookup_args), (select_query, select_args) = calls["fetch"]

    assert "FROM users WHERE" in lookup_query
    assert "api_logs" not in lookup_query
    for column in ("id", "user_name", "email", "login_name"):
        assert f"{column} ILIKE '%' || $1 || '%' ESCAPE '\\'" in lookup_query
    assert lookup_args == ("al\\_ice",)

    for query, args in ((count_query, count_args), (select_query, select_args)):
        assert "l.user_id = ANY($2::text[])" in query
        assert "ILIKE" not in query
        # No account matches here. The text itself is still looked for: the log
        # may hold an id that has no account.
        assert args[1] == ("al_ice",)
    assert "JOIN users" not in count_query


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
@pytest.mark.parametrize("stored", [True, False])
async def test_content_is_returned_with_an_audit_row(
    admin_client_capture, admin_app_with_capture, stored
):
    client, _calls, logger = admin_client_capture
    audit = admin_app_with_capture[0].state.services.operational_store.log_admin_action
    conn = await logger.pool.acquire().__aenter__()

    async def _fake_fetchrow(query: str, *_args: Any) -> Any:
        if "SELECT prompt, response, user_id FROM api_logs" in query:
            content = {"prompt": "hello", "response": "world"}
            return (content if stored else dict.fromkeys(content)) | {"user_id": "u-1"}
        return None

    conn.fetchrow = AsyncMock(side_effect=_fake_fetchrow)

    resp = await client.get("/admin/recent-requests/req-abc/content")
    assert resp.status_code == 200, resp.text
    if not stored:
        assert resp.json()["prompt"] is None
        audit.assert_not_awaited()
        return
    assert resp.json() == {"prompt": "hello", "response": "world", "reasoning_content": None}
    audit.assert_awaited_once()
    row = audit.await_args.kwargs
    assert row["action"] == "recent_requests.content.read"
    assert row["target"] == AuditTarget.user("u-1")
    assert row["details"] == {"request_id": "req-abc"}

    # Content whose read cannot be recorded is not returned.
    audit.side_effect = RuntimeError("audit log unavailable")
    with pytest.raises(RuntimeError, match="audit log unavailable"):
        await client.get("/admin/recent-requests/req-abc/content")


@pytest.mark.asyncio
async def test_content_returns_404_when_missing(admin_client_capture):
    client, _calls, _logger = admin_client_capture
    # Default mock fetchrow returns None for the content query → 404.
    resp = await client.get("/admin/recent-requests/does-not-exist/content")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Auth gating on the new endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["/admin/recent-requests/anything/content", "/admin/recent-requests/performance"],
)
async def test_recent_request_views_require_admin_auth(path):
    """Without an admin token the endpoint must reject the caller."""
    logger, _calls = _make_db_pools_with_capture()
    app = FastAPI(title="Admin Recent Requests Auth Test")
    app.state.services = AppServices(router=FixedRouter(), db_pools=logger)  # type: ignore[attr-defined]
    # Note: NO override of verify_admin_access here, so the real dependency runs.
    app.include_router(admin.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(path)
    assert resp.status_code in (401, 403), resp.text


# ---------------------------------------------------------------------------
# /admin/recent-requests — request_type filter
# ---------------------------------------------------------------------------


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
    ("path", "query_string", "expected_hours"),
    [
        ("performance", "?hours=1", 1),
        ("performance", "?hours=23", 23),
        ("performance", "?hours=0", 1),
        ("performance", "?hours=6&days=30", 6),
        ("performance/trend", "?hours=1", 1),
        ("performance/trend", "?hours=6&days=30", 6),
    ],
)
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


@pytest.mark.parametrize(
    ("days", "hours", "expected"),
    [(1, 1, 5), (1, 6, 15), (1, 24, 60), (1, None, 60), (7, None, 360)],
)
def test_perf_trend_bucket_width(days, hours, expected):
    from serving.servers.routers.admin.metrics import _trend_bucket_minutes

    assert _trend_bucket_minutes(days, hours) == expected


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
