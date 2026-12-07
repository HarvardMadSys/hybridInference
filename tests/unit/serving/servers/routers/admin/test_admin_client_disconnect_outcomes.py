"""Client disconnects are their own outcome class in the Recent Requests views.

A caller that hangs up mid-stream is logged by
``completions_stream._finalize_cancelled`` as status 499 with a non-null
``error``, so the historical "errors only" predicate swept it up alongside real
failures — an hour of abandoned streams read as an hour of outage. These tests
pin the split:

- ``/admin/request-metrics`` counts them in ``client_disconnect_count`` and
  keeps them out of ``error_count``, so the two can be read side by side.
- ``/admin/recent-requests`` and the JSONL export accept an ``outcome`` filter
  that can isolate the disconnects or hold them out of the error list, while the
  older ``errors_only`` boolean keeps its exact meaning.

The status alone is not the test. Both failure handlers log whatever status the
upstream exception carried, so a provider that answers 499 is an ordinary
failure at status 499 — it must stay in the error counts, not vanish into the
disconnects. Every predicate therefore also requires the ``terminal_state`` the
gateway's own cancellation path records.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers import admin
from serving.servers.routers.admin import metrics, request_volume
from serving.servers.routers.admin._common import (
    CLIENT_DISCONNECT_STATUS_CODE,
    CLIENT_DISCONNECT_TERMINAL_STATE,
)
from tests.fixtures.audit import ADMIN_ACTOR

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

# One stretch of time with a mix of every outcome. The endpoint copies these
# counts through, so the assertions below are on which SQL column each lands in —
# the predicates that produce them are pinned separately, against the query text.
_BUCKET = {
    "request_count": 10,
    "success_count": 6,
    "error_count": 1,
    "client_disconnect_count": 3,
    "latency_count": 6,
    "latency_sum_ms": 1200,
    # None of them run by the batch worker.
    **{f"batch_{name}": 0 for name in request_volume.COUNT_COLUMNS[:6]},
}


def _make_db_logger_with_capture(
    fetch_rows: list[dict[str, Any]] | None = None,
) -> tuple[Any, dict[str, list[Any]]]:
    """Mock db_logger whose conn records every fetch/fetchrow call.

    ``fetch_rows`` is returned from every ``fetch``.
    """
    calls: dict[str, list[Any]] = {"fetchrow": [], "fetch": []}

    async def _fetchrow(query: str, *args: Any) -> Any:
        calls["fetchrow"].append((query, args))
        if "COUNT(*)" in query:
            return {"total": 0}
        return None

    async def _fetch(query: str, *args: Any) -> list[Any]:
        calls["fetch"].append((query, args))
        return list(fetch_rows or [])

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
    logger.log_admin_action = AsyncMock()

    return logger, calls


@pytest.fixture(autouse=True)
def _isolate_count_cache():
    """Keep one test's cached list total out of the next: pool ids are reused."""
    metrics._RECENT_REQUESTS_COUNT_CACHE.clear()
    yield
    metrics._RECENT_REQUESTS_COUNT_CACHE.clear()


def _build_app(logger: Any) -> FastAPI:
    app = FastAPI(title="Admin Client Disconnect Test")
    app.state.services = AppServices(router=FixedRouter(), db_logger=logger)  # type: ignore[attr-defined]
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.include_router(admin.router)
    return app


@pytest.fixture
async def admin_client_capture() -> AsyncGenerator[tuple[AsyncClient, dict[str, list[Any]]], None]:
    logger, calls = _make_db_logger_with_capture()
    transport = ASGITransport(app=_build_app(logger))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, calls


# ---------------------------------------------------------------------------
# /admin/request-metrics
# ---------------------------------------------------------------------------


def _make_metrics_db_logger(
    end_time: datetime, counted_from: datetime
) -> tuple[Any, list[tuple[str, tuple[Any, ...]]]]:
    """Mock db_logger for ``/admin/request-metrics``.

    Every stored hour reads back empty, and every live range counts nothing
    except the one starting at *counted_from*, which counts ``_BUCKET``.
    """
    calls: list[tuple[str, tuple[Any, ...]]] = []
    hour = timedelta(hours=1)

    async def _fetch(query: str, *args: Any) -> list[Any]:
        calls.append((query, args))
        if query == request_volume._STORED_SQL:
            start, end = args
            hours = []
            while start < end:
                hours.append(start)
                start += hour
            return [{"hour_bucket": h, **dict.fromkeys(_BUCKET, 0)} for h in hours]
        if query == request_volume._RANGE_COUNTS_SQL:
            return [
                {
                    "range_start": start,
                    "range_end": end,
                    **(_BUCKET if start == counted_from else dict.fromkeys(_BUCKET, 0)),
                }
                for start, end in zip(*args, strict=True)
            ]
        raise AssertionError(f"unexpected query: {query}")

    conn = MagicMock()
    conn.fetchval = AsyncMock(return_value=end_time)
    conn.fetch = AsyncMock(side_effect=_fetch)
    conn.execute = AsyncMock(return_value="SET")

    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=None)
    logger = MagicMock()
    logger.pool = MagicMock()
    logger.pool.acquire = MagicMock(return_value=acquire)
    return logger, calls


@pytest.mark.asyncio
async def test_request_metrics_counts_disconnects_apart_from_errors():
    """499 lands in client_disconnect_count and is excluded from error_count."""
    end_time = datetime(2026, 10, 18, 12, 37, tzinfo=UTC)
    # The hour card's first 5-minute bar, counted live.
    first_bar = end_time - timedelta(hours=1)
    logger, calls = _make_metrics_db_logger(end_time, counted_from=first_bar)
    transport = ASGITransport(app=_build_app(logger))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/admin/request-metrics")

    assert resp.status_code == 200, resp.text
    body = resp.json()

    hour = next(window for window in body["windows"] if window["key"] == "1h")
    assert hour["client_disconnect_requests"] == 3
    assert hour["error_requests"] == 1
    assert hour["buckets"][0]["client_disconnect_count"] == 3
    assert hour["buckets"][0]["error_count"] == 1

    # Status and terminal state together are the disconnect test, never the
    # status on its own, and the error count holds disconnects out with
    # ``IS NOT TRUE``, not ``NOT``: on a row with no status or no metadata the
    # conjunction is NULL, and plain ``NOT NULL`` is NULL — which would drop
    # those rows out of error_count entirely.
    query = next(q for q, _ in calls if q == request_volume._RANGE_COUNTS_SQL)
    disconnect = (
        f"(l.status_code = {CLIENT_DISCONNECT_STATUS_CODE} "
        f"AND l.metadata->>'terminal_state' = '{CLIENT_DISCONNECT_TERMINAL_STATE}')"
    )
    # The capacity-wait exclusion sits in front of the disconnect test. The
    # disconnect itself is still status and terminal state together.
    ran = "(l.error IS NULL OR l.error NOT LIKE 'UpstreamModelQueued:%')"
    assert f"COUNT(*) FILTER (WHERE {ran} AND {disconnect})" in query
    assert f"AND {disconnect} IS NOT TRUE)" in query


# ---------------------------------------------------------------------------
# /admin/recent-requests — outcome filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected_sql"),
    [
        (
            "client_disconnect",
            "(l.status_code = 499 AND l.metadata->>'terminal_state' = 'client_disconnect')",
        ),
        (
            "errors_excluding_disconnects",
            "AND l.metadata->>'terminal_state' = 'client_disconnect') IS NOT TRUE",
        ),
        ("errors", "l.error IS NOT NULL"),
        ("model_queued", "(l.error LIKE 'UpstreamModelQueued:%')"),
    ],
)
async def test_list_outcome_filter_reaches_both_queries(
    admin_client_capture, outcome: str, expected_sql: str
):
    """The outcome predicate scopes the page *and* the total shown beside it."""
    client, calls = admin_client_capture
    resp = await client.get(f"/admin/recent-requests?outcome={outcome}")
    assert resp.status_code == 200, resp.text

    count_query, _ = calls["fetchrow"][0]
    select_query, _ = calls["fetch"][0]
    assert expected_sql in count_query
    assert expected_sql in select_query


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query", ["outcome=errors", "outcome=errors_excluding_disconnects", "errors_only=true"]
)
async def test_error_outcomes_leave_model_queued_rows_out(admin_client_capture, query: str):
    """A "model queued" 503 is a wait for capacity, not an error.

    The batch worker puts the item back without spending its attempt, so an hour
    of a model queued would otherwise fill the error list with one batch's waits.
    """
    client, calls = admin_client_capture
    resp = await client.get(f"/admin/recent-requests?{query}")
    assert resp.status_code == 200, resp.text
    select_query, _ = calls["fetch"][0]
    assert "(l.error LIKE 'UpstreamModelQueued:%') IS NOT TRUE" in select_query


@pytest.mark.asyncio
async def test_list_outcome_all_applies_no_predicate(admin_client_capture):
    client, calls = admin_client_capture
    resp = await client.get("/admin/recent-requests?outcome=all")
    assert resp.status_code == 200, resp.text
    select_query, _ = calls["fetch"][0]
    assert "terminal_state' = 'client_disconnect'" not in select_query
    assert "l.error IS NOT NULL" not in select_query


@pytest.mark.asyncio
async def test_list_errors_only_still_includes_disconnects(admin_client_capture):
    """``errors_only`` keeps its meaning — ``outcome=errors``, disconnects included.

    Bookmarked admin URLs and any external caller still get the rows
    ``outcome=errors`` lists; narrowing that predicate to leave the disconnects
    out would silently change what an unchanged request returns. ("Model
    queued" answers are left out of both, as a wait and not an error.)
    """
    client, calls = admin_client_capture
    resp = await client.get("/admin/recent-requests?errors_only=true")
    assert resp.status_code == 200, resp.text
    select_query, _ = calls["fetch"][0]
    assert "l.error IS NOT NULL" in select_query
    assert "terminal_state" not in select_query.split("WHERE", 1)[1]


@pytest.mark.asyncio
async def test_list_outcome_wins_over_errors_only(admin_client_capture):
    client, calls = admin_client_capture
    resp = await client.get("/admin/recent-requests?errors_only=true&outcome=client_disconnect")
    assert resp.status_code == 200, resp.text
    select_query, _ = calls["fetch"][0]
    assert "l.status_code = 499" in select_query
    assert "l.error IS NOT NULL" not in select_query.split("WHERE", 1)[1]


@pytest.mark.asyncio
async def test_list_rejects_unknown_outcome(admin_client_capture):
    """A mistyped outcome is a 422, never a silently unfiltered page.

    Answering "show me the client disconnects" with the whole stream is
    indistinguishable, to the admin reading it, from a window that had none.
    """
    client, calls = admin_client_capture
    resp = await client.get("/admin/recent-requests?outcome=client_disconnects")
    assert resp.status_code == 422, resp.text
    assert "client_disconnect" in resp.json()["detail"]
    assert not calls["fetch"], "must not query the database on a rejected filter"


@pytest.mark.asyncio
async def test_outcome_composes_with_paging_placeholders(admin_client_capture):
    """The predicate is constant, so LIMIT/OFFSET keep their bind positions."""
    client, calls = admin_client_capture
    resp = await client.get(
        "/admin/recent-requests?outcome=client_disconnect&model_id=glm&limit=25&offset=50"
    )
    assert resp.status_code == 200, resp.text
    select_query, select_args = calls["fetch"][0]
    # days, model_id, then the paging pair — the outcome adds no parameter. The
    # page asks for one row past the limit, to know whether another page exists.
    assert select_args == (7, "glm", 26, 50)
    assert "LIMIT $3 OFFSET $4" in select_query
