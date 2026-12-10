"""Unit tests for ``/user/recent-requests``: its count cache and its bounds.

Exercises ``_get_cached_user_request_count`` and ``get_recent_requests`` in
``serving.servers.routers.user_routes`` against a mocked asyncpg-style
connection. We verify:

- Cache miss runs the COUNT exactly once.
- A subsequent call within TTL returns the cached value without querying.
- After the cached entry's timestamp ages past the TTL, the COUNT runs again.
- Distinct ``(user_id, key)`` entries are cached independently; a count by
  model, whatever the caller typed, is not cached at all.
- The cache evicts oldest entries once the size cap is reached.
- Every read reaches back over the account's newest ``RECENT_REQUESTS_WINDOW``
  rows only, under a statement timeout, and the offset stays inside them.
- A row shows of its RouteWise decision only the fields the console renders.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, MagicMock

import pytest

from routing.routewise.candidates import ProviderType
from serving.schemas_auth import RecentRequestRouteWise, RouteWiseProviderType
from serving.servers.routers import user_routes
from serving.servers.routers.user_routes import (
    _RECENT_REQUESTS_COUNT_CACHE,
    _RECENT_REQUESTS_COUNT_TTL_SECONDS,
    _SHOWN_MODEL_SQL,
    _SHOWN_ROUTEWISE_SQL,
    RECENT_REQUESTS_STATEMENT_TIMEOUT_SEC,
    RECENT_REQUESTS_WINDOW,
    _get_cached_user_request_count,
)
from serving.storage.bounded_log import LOGGED_ERROR_MAX_CHARS
from serving.storage.pools import DatabaseBusyError


@pytest.fixture(autouse=True)
def _reset_recent_requests_count_cache():
    """Clear the module-level cache between tests."""
    _RECENT_REQUESTS_COUNT_CACHE.clear()
    yield
    _RECENT_REQUESTS_COUNT_CACHE.clear()


def _make_conn(total: int = 7, capped: bool = False) -> AsyncMock:
    """Return a mock asyncpg connection whose ``fetchrow`` yields a COUNT row."""
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": total, "capped": capped})
    return conn


@pytest.mark.asyncio
async def test_cache_hit_skips_count_query():
    """Second call inside the TTL window must not re-issue the COUNT."""
    conn = _make_conn(total=42)

    first = await _get_cached_user_request_count(conn, "user-1", None)
    second = await _get_cached_user_request_count(conn, "user-1", None)

    assert first == (42, False)
    assert second == (42, False)
    assert conn.fetchrow.await_count == 1


@pytest.mark.asyncio
async def test_count_reruns_after_ttl_expiry():
    """Once the cached timestamp ages past the TTL, the COUNT runs again."""
    conn = _make_conn(total=42)

    await _get_cached_user_request_count(conn, "user-1", None)
    assert conn.fetchrow.await_count == 1

    # Age the cached entry past the TTL without sleeping.
    cached_ts, cached_total = _RECENT_REQUESTS_COUNT_CACHE[("user-1", None)]
    _RECENT_REQUESTS_COUNT_CACHE[("user-1", None)] = (
        cached_ts - _RECENT_REQUESTS_COUNT_TTL_SECONDS - 1.0,
        cached_total,
    )
    conn.fetchrow.return_value = {"total": 99, "capped": True}

    refreshed = await _get_cached_user_request_count(conn, "user-1", None)

    assert refreshed == (99, True)
    assert conn.fetchrow.await_count == 2


@pytest.mark.asyncio
async def test_distinct_keys_cache_independently():
    """Each (user, key) gets its own cache entry; a count by model is never cached."""
    conn = _make_conn()
    conn.fetchrow.side_effect = [{"total": n, "capped": False} for n in (10, 20, 30, 40, 21)]

    a = await _get_cached_user_request_count(conn, "user-1", None)
    b = await _get_cached_user_request_count(conn, "user-1", "gpt-4o")
    c = await _get_cached_user_request_count(conn, "user-2", None)
    d = await _get_cached_user_request_count(conn, "user-1", None, 7)

    assert [n for n, _ in (a, b, c, d)] == [10, 20, 30, 40]
    assert conn.fetchrow.await_count == 4

    # Subsequent hits served from cache, but the model's count runs again.
    a2 = await _get_cached_user_request_count(conn, "user-1", None)
    b2 = await _get_cached_user_request_count(conn, "user-1", "gpt-4o")
    c2 = await _get_cached_user_request_count(conn, "user-2", None)
    d2 = await _get_cached_user_request_count(conn, "user-1", None, 7)

    assert [n for n, _ in (a2, b2, c2, d2)] == [10, 21, 30, 40]
    assert conn.fetchrow.await_count == 5
    assert set(_RECENT_REQUESTS_COUNT_CACHE) == {("user-1", None), ("user-2", None), ("user-1", 7)}


@pytest.mark.asyncio
async def test_count_query_escapes_ilike_wildcards_in_model_id():
    """Literal ``%`` and ``_`` in ``model_id`` are escaped before ILIKE matching."""
    conn = _make_conn(total=5)

    await _get_cached_user_request_count(conn, "user-1", r"gpt%_4\\o")

    assert conn.fetchrow.await_count == 1
    args, _kwargs = conn.fetchrow.call_args
    sql = args[0]
    bind_params = args[1:]
    assert "user_id = $1" in sql
    assert f"{_SHOWN_MODEL_SQL} ILIKE '%' || $2 || '%' ESCAPE '\\'" in sql
    assert bind_params == ("user-1", r"gpt\%\_4\\\\o")


@pytest.mark.asyncio
async def test_the_count_reaches_back_over_the_window_only():
    """However much history the account has, the count reads its newest rows only."""
    conn = _make_conn(total=RECENT_REQUESTS_WINDOW, capped=True)

    counted = await _get_cached_user_request_count(conn, "user-1", "gpt-4o", 7)

    assert counted == (RECENT_REQUESTS_WINDOW, True)
    sql = " ".join(conn.fetchrow.call_args.args[0].split())
    assert (
        "FROM api_logs WHERE user_id = $1 ORDER BY timestamp DESC, cost_usd DESC "
        f"LIMIT {RECENT_REQUESTS_WINDOW}) AS recent" in sql
    )
    assert f"OFFSET {RECENT_REQUESTS_WINDOW}) AS capped" in sql


@pytest.mark.asyncio
async def test_count_query_omits_model_id_when_none():
    """Without ``model_id`` only the user bind param is passed."""
    conn = _make_conn(total=5)

    await _get_cached_user_request_count(conn, "user-1", None)

    args, _kwargs = conn.fetchrow.call_args
    sql = args[0]
    bind_params = args[1:]
    assert "user_id = $1" in sql
    assert "model_id" not in sql
    assert bind_params == ("user-1",)


@pytest.mark.asyncio
async def test_cache_evicts_oldest_entries_at_capacity(monkeypatch):
    """Once the cache hits its size cap, the LRU entry is evicted."""
    monkeypatch.setattr(user_routes, "_RECENT_REQUESTS_COUNT_CACHE_MAX_ENTRIES", 2)
    conn = _make_conn()
    conn.fetchrow.side_effect = [{"total": i, "capped": False} for i in range(10)]

    await _get_cached_user_request_count(conn, "user-1", None)
    await _get_cached_user_request_count(conn, "user-2", None)
    assert set(_RECENT_REQUESTS_COUNT_CACHE.keys()) == {
        ("user-1", None),
        ("user-2", None),
    }

    # Inserting a third distinct key evicts the least-recently-used entry.
    await _get_cached_user_request_count(conn, "user-3", None)
    assert set(_RECENT_REQUESTS_COUNT_CACHE.keys()) == {
        ("user-2", None),
        ("user-3", None),
    }

    # Reading user-2 promotes it; user-3 is now LRU.
    await _get_cached_user_request_count(conn, "user-2", None)
    await _get_cached_user_request_count(conn, "user-4", None)
    assert set(_RECENT_REQUESTS_COUNT_CACHE.keys()) == {
        ("user-2", None),
        ("user-4", None),
    }


def _row(**overrides):
    return {
        "request_id": "req-1",
        "model_id": "mid-b",
        "provider": "zai",
        "timestamp": datetime(2026, 10, 15, tzinfo=UTC),
        "status_code": 200,
        "latency_ms": 10,
        "ttft_ms": 5,
        "stream": False,
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "reasoning_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "total_tokens": 2,
        "cost_usd": 0.001,
        "error": None,
        "routewise": {
            "selected_provider_type": "quota",
            "backup_won": False,
            "primary_provider": "mid-b:zai-api",
        },
        "request_type": None,
        "is_auto": False,
        "api_key_id": None,
        **overrides,
    }


@pytest.mark.asyncio
async def test_a_request_for_an_auto_model_shows_the_auto_model_only():
    """The query names the auto model; the row withholds what would name the served one."""
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": 2})
    conn.fetch = AsyncMock(
        return_value=[
            _row(),
            _row(
                request_id="req-2",
                model_id="auto-balance",
                status_code=503,
                error="No provider is currently available for model 'mid-b'",
                is_auto=True,
            ),
        ]
    )
    page = await user_routes.get_recent_requests(
        limit=50,
        offset=0,
        model_id=None,
        key_prefix=None,
        current_user={"user_id": "user-1"},
        db_logger=_db_logger(conn),
        op_store=None,
    )

    sql = conn.fetch.call_args.args[0]
    assert f"{_SHOWN_MODEL_SQL} AS model_id" in sql
    named, auto = page.requests
    assert (named.model_id, named.provider, named.routewise) == (
        "mid-b",
        "zai",
        RecentRequestRouteWise(selected_provider_type="quota", backup_won=False),
    )
    assert (auto.model_id, auto.provider, auto.routewise) == ("auto-balance", "auto", None)
    assert "mid-b" not in (auto.error or "")


#: A RouteWise decision as the request log stores it for operators: endpoint ids
#: that say where each endpoint is, a failed attempt's error quoting an internal
#: address, the candidates' costs and weights, and the provider accounts' state.
_STORED_DECISION = {
    "selected_provider_type": "concurrency",
    "initial_selected_provider_type": "on_demand",
    "backup_won": True,
    "hedge_triggered": True,
    "primary_provider": "mid-b:10-api",
    "backup_provider": "mid-b:local-12003",
    "failed_attempts": [
        {
            "provider": "sglang",
            "endpoint_id": "mid-b:sglang-30000",
            "error_type": "ClientConnectorError",
            "error": (
                "Cannot connect to host gpu-node-7.cluster.internal:30000 ssl:default "
                "[Connect call failed ('10.0.3.7', 30000)]"
            ),
        }
    ],
    "fallback_excluded_endpoints": ["mid-b:sglang-30000"],
    "candidate_costs_usd": {"mid-b:local-12003": 0.0, "mid-b:zai-api": 0.0042},
    "candidate_provider_types": {"mid-b:local-12003": "concurrency", "mid-b:zai-api": "quota"},
    "lp_weights": {"mid-b:local-12003": 0.7, "mid-b:zai-api": 0.3},
    "quota_source": {"provider": "zhipu", "usage_label": "5-hour prompts", "unit": "prompts"},
    "quota_remaining": 477.0,
    "sc_active": 3,
    "sc_limit": 4,
    "budget_usd": 0.01,
    "api_reference_cost_usd": 0.0042,
}


async def _one_row_page(row):
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": 1})
    conn.fetch = AsyncMock(return_value=[row])
    page = await user_routes.get_recent_requests(
        limit=50,
        offset=0,
        model_id=None,
        key_prefix=None,
        current_user={"user_id": "user-1"},
        db_logger=_db_logger(conn),
        op_store=None,
    )
    return conn, page


@pytest.mark.asyncio
async def test_a_routewise_decision_shows_its_user_only_what_the_console_renders():
    """Endpoint ids, attempts, candidates and the providers' state stay with operators."""
    conn, page = await _one_row_page(_row(routewise=_STORED_DECISION))

    sql = conn.fetch.call_args.args[0]
    assert f"{_SHOWN_ROUTEWISE_SQL} AS routewise" in sql
    assert "metadata->'routewise' AS routewise" not in sql
    (item,) = page.requests
    assert item.routewise == RecentRequestRouteWise(
        selected_provider_type="concurrency", backup_won=True
    )
    shown = page.model_dump_json()
    withheld = (
        "cluster.internal",
        "10.0.3.7",
        "local-12003",
        "10-api",
        "sglang",
        "zai-api",
        "zhipu",
        "5-hour",
        "failed_attempts",
        "candidate_",
        "lp_weights",
        "quota_",
        "sc_",
        "budget",
        "reference_cost",
        "hedge",
        "on_demand",
    )
    assert [word for word in withheld if word in shown] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            {"selected_provider_type": "mid-b:local-12003", "backup_won": "yes"},
            RecentRequestRouteWise(),
        ),
        ({"selected_provider_type": ["quota"], "backup_won": 1}, RecentRequestRouteWise()),
        (
            '{"selected_provider_type": "quota", "backup_won": false}',
            RecentRequestRouteWise(selected_provider_type="quota", backup_won=False),
        ),
        ("not a decision", None),
        (["selected_provider_type"], None),
        (None, None),
    ],
)
async def test_a_decision_field_holding_another_type_is_not_shown(stored, shown):
    """A field is shown only when it holds a value of its own type."""
    _, page = await _one_row_page(_row(routewise=stored))

    (item,) = page.requests
    assert item.routewise == shown


def test_the_provider_types_a_row_shows_are_routewises_own():
    """A kind RouteWise gains is shown too, not dropped as a value of another type."""
    assert set(get_args(RouteWiseProviderType)) == {kind.value for kind in ProviderType}


@pytest.mark.asyncio
async def test_a_model_queued_answer_is_marked_though_its_error_is_scrubbed():
    """The dashboard shows a "model queued" 503 as a wait; any other 503 stays an error."""
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": 3})
    conn.fetch = AsyncMock(
        return_value=[
            _row(
                request_id="req-queued",
                status_code=503,
                error=(
                    "UpstreamModelQueued: 503, message='Service Unavailable', "
                    "url='http://upstream.internal:8010/v1/chat/completions' | upstream_body="
                    '{"error": {"message": "The model is waiting for a GPU. Retry shortly.", '
                    '"type": "model_queued", "code": "model_queued"}}'
                ),
            ),
            _row(
                request_id="req-503",
                status_code=503,
                error="ClientResponseError: 503, message='Service Unavailable'",
            ),
            _row(request_id="req-ok"),
        ]
    )
    page = await user_routes.get_recent_requests(
        limit=50,
        offset=0,
        model_id=None,
        key_prefix=None,
        current_user={"user_id": "user-1"},
        db_logger=_db_logger(conn),
        op_store=None,
    )

    queued, failed, ok = page.requests
    assert (queued.model_queued, failed.model_queued, ok.model_queued) == (True, False, False)
    # The flag is what says so: the user's error text is scrubbed of the class name.
    assert "UpstreamModelQueued" not in (queued.error or "")
    assert "upstream.internal" not in (queued.error or "")


@pytest.mark.asyncio
async def test_a_page_of_long_errors_is_scrubbed_in_a_few_seconds():
    """Each row's stored error is scrubbed as the page is built, in a worker thread.

    The error a row stores is up to 4096 characters of what the caller sent. The
    patterns that took time quadratic in a run of spaces or of dotted labels
    spent about a third of a second on one such row: this page of 200 held the
    gateway's only event loop for some 55 seconds. A run of bracketed numbers
    costs the linear ones most, as each has the shape of an IP literal that
    ``ipaddress`` refuses by raising. The page is built off the event loop, so
    the time is counted for the whole process. Scrubbed in linear time, it
    takes about a second, and twice that under CI's coverage tracer: the
    bound leaves room for a slower runner and stays far below a minute.
    """
    runs = [" ", "a.", "a-", "1.", "a.b-", "\t\n", "[1]"]
    width = LOGGED_ERROR_MAX_CHARS - len("Model 'ab' not found")
    rows = [
        _row(
            request_id=f"req-{index}",
            status_code=404,
            error=f"Model 'a{(run * width)[:width]}b' not found",
        )
        for index, run in enumerate((runs * 34)[:200])
    ]
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": len(rows), "capped": False})
    conn.fetch = AsyncMock(return_value=rows)

    started = time.process_time()
    page = await user_routes.get_recent_requests(
        limit=200,
        offset=0,
        model_id=None,
        key_prefix=None,
        current_user={"user_id": "user-1"},
        db_logger=_db_logger(conn),
        op_store=None,
    )
    elapsed = time.process_time() - started

    assert len(page.requests) == 200
    assert all(item.error and len(item.error) <= 500 for item in page.requests)
    assert elapsed < 10.0


@pytest.mark.asyncio
async def test_a_page_is_scrubbed_off_the_event_loop(monkeypatch):
    """A caller can raise what scrubbing a page costs, so no other request waits on it."""
    scrubbed_on: set[int] = set()
    scrub = user_routes.user_safe_error_for_log

    def recording_scrub(raw, status_code):
        scrubbed_on.add(threading.get_ident())
        return scrub(raw, status_code)

    monkeypatch.setattr(user_routes, "user_safe_error_for_log", recording_scrub)
    rows = [
        _row(request_id=f"req-{index}", status_code=502, error="upstream failed")
        for index in range(3)
    ]
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": len(rows), "capped": False})
    conn.fetch = AsyncMock(return_value=rows)

    page = await user_routes.get_recent_requests(
        limit=50,
        offset=0,
        model_id=None,
        key_prefix=None,
        current_user={"user_id": "user-1"},
        db_logger=_db_logger(conn),
        op_store=None,
    )

    assert [item.request_id for item in page.requests] == ["req-0", "req-1", "req-2"]
    assert scrubbed_on
    assert threading.get_ident() not in scrubbed_on


def _db_logger(conn):
    """A logger whose pool hands out *conn*, with the transaction the reads run in."""
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=None)
    transaction.__aexit__ = AsyncMock(return_value=None)
    conn.transaction = MagicMock(return_value=transaction)
    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=None)
    return SimpleNamespace(pool=SimpleNamespace(acquire=lambda: acquire))


def _keys_store(*keys: tuple[int, str]):
    store = MagicMock()
    store.list_account_keys = AsyncMock(
        return_value=[{"id": key_id, "key_prefix": prefix} for key_id, prefix in keys]
    )
    return store


@pytest.mark.asyncio
async def test_requests_name_the_key_they_were_made_with():
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": 3})
    conn.fetch = AsyncMock(
        return_value=[
            _row(request_id="by-laptop", api_key_id="7"),
            _row(request_id="by-gone-key", api_key_id="99"),
            _row(request_id="before-attribution"),
        ]
    )

    page = await user_routes.get_recent_requests(
        limit=50,
        offset=0,
        model_id=None,
        key_prefix=None,
        current_user={"user_id": "user-keys"},
        db_logger=_db_logger(conn),
        op_store=_keys_store((7, "hyi-laptop00")),
    )

    assert [r.key_prefix for r in page.requests] == ["hyi-laptop00", None, None]


@pytest.mark.asyncio
async def test_filtering_by_key_reads_that_keys_rows_of_the_account():
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": 1})
    conn.fetch = AsyncMock(return_value=[_row(api_key_id="8")])

    await user_routes.get_recent_requests(
        limit=50,
        offset=0,
        model_id=None,
        key_prefix="hyi-ci000000",
        current_user={"user_id": "user-filter"},
        db_logger=_db_logger(conn),
        op_store=_keys_store((7, "hyi-laptop00"), (8, "hyi-ci000000")),
    )

    sql, *params = conn.fetch.call_args.args
    assert "user_id = $1" in sql and "metadata->>'api_key_id' = $2" in sql
    assert params[:2] == ["user-filter", "8"]


@pytest.mark.asyncio
async def test_filtering_by_a_key_the_account_does_not_hold_is_404():
    from fastapi import HTTPException

    conn = AsyncMock()
    with pytest.raises(HTTPException) as refused:
        await user_routes.get_recent_requests(
            limit=50,
            offset=0,
            model_id=None,
            key_prefix="hyi-someone00",
            current_user={"user_id": "user-404"},
            db_logger=_db_logger(conn),
            op_store=_keys_store((7, "hyi-laptop00")),
        )

    assert refused.value.status_code == 404
    conn.fetch.assert_not_awaited()


async def _page(conn, *, offset=0, limit=50, model_id=None):
    return await user_routes.get_recent_requests(
        limit=limit,
        offset=offset,
        model_id=model_id,
        key_prefix=None,
        current_user={"user_id": "user-bounds"},
        db_logger=_db_logger(conn),
        op_store=None,
    )


@pytest.mark.asyncio
async def test_a_page_is_read_from_the_window_under_a_timeout():
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": RECENT_REQUESTS_WINDOW, "capped": True})
    conn.fetch = AsyncMock(return_value=[_row()])

    page = await _page(conn)

    assert (page.total, page.total_capped) == (RECENT_REQUESTS_WINDOW, True)
    sql = " ".join(conn.fetch.call_args.args[0].split())
    assert (
        "FROM api_logs WHERE user_id = $1 ORDER BY timestamp DESC, cost_usd DESC "
        f"LIMIT {RECENT_REQUESTS_WINDOW}) AS recent" in sql
    )
    # Both reads run in one read-only transaction that set the timeout and the plan.
    conn.transaction.assert_called_once_with(readonly=True)
    (settings,) = conn.execute.await_args.args
    timeout_ms = int(RECENT_REQUESTS_STATEMENT_TIMEOUT_SEC * 1000)
    assert f"SET LOCAL statement_timeout = '{timeout_ms}ms'" in settings
    assert "SET LOCAL enable_sort = off" in settings
    assert "SET LOCAL enable_bitmapscan = off" in settings


@pytest.mark.asyncio
async def test_an_offset_past_the_window_is_refused_before_any_read():
    from fastapi import HTTPException

    conn = AsyncMock()
    with pytest.raises(HTTPException) as refused:
        await _page(conn, offset=RECENT_REQUESTS_WINDOW)

    assert refused.value.status_code == 400
    assert str(RECENT_REQUESTS_WINDOW) in refused.value.detail
    conn.fetch.assert_not_awaited()
    conn.fetchrow.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_last_page_of_the_window_stops_at_it():
    conn = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={"total": RECENT_REQUESTS_WINDOW, "capped": True})
    conn.fetch = AsyncMock(return_value=[])

    page = await _page(conn, offset=RECENT_REQUESTS_WINDOW - 30, limit=200)

    assert page.limit == 30
    *_, limit, offset = conn.fetch.call_args.args
    assert (limit, offset) == (30, RECENT_REQUESTS_WINDOW - 30)


@pytest.mark.asyncio
async def test_a_read_past_its_timeout_is_a_busy_503_not_an_empty_history():
    import asyncpg

    conn = AsyncMock()
    conn.fetchrow = AsyncMock(side_effect=asyncpg.QueryCanceledError("statement timeout"))

    with pytest.raises(DatabaseBusyError):
        await _page(conn, model_id="zz-no-such-model")
