"""/user/usage/activity: the dashboard's days and breakdown, their shape, cache and route.

The figures equal summing the rows directly
(``tests/integration/serving/storage/test_user_activity_postgres.py`` holds the
SQL to that against PostgreSQL); these pin the shaping of a breakdown, what a
read asks for, what a stopped read answers, the store's cache and the route.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving import accounting
from serving.accounting import AccountingPolicy
from serving.servers.deps import get_current_user, get_log_store, get_operational_store
from serving.servers.routers import user_routes
from serving.servers.routers.admin import metrics as admin_metrics
from serving.storage import pools, postgres_log, user_activity, user_usage_rollup
from serving.storage.postgres_log import PostgresLogStore

_COUNTED = (
    "requests",
    "ok",
    "failed",
    "queued",
    "prompt_tokens",
    "completion_tokens",
    "cached_tokens",
    "latency_sum",
    "latency_count",
    "ttft_sum",
    "ttft_count",
)


def _row(grouping_set: int, **values) -> dict:
    """A row of the breakdown statement: nothing counted unless given."""
    return {
        "grouping_set": grouping_set,
        "beyond": False,
        "model_id": None,
        "key_id": None,
        "status_code": None,
        **dict.fromkeys(_COUNTED, 0),
        "cost_usd": 0.0,
        "cost_amount": Decimal(0),
        "latency_percentiles": None,
        "ttft_percentiles": None,
        "median_speed": None,
        **values,
    }


def _model_row(model_id: str, **values) -> dict:
    return _row(user_activity.BY_MODEL, model_id=model_id, **values)


def _key_row(key_id: int | None, **values) -> dict:
    return _row(user_activity.BY_KEY, key_id=key_id, **values)


def _status_row(status_code: int | None, **values) -> dict:
    return _row(user_activity.BY_STATUS, status_code=status_code, **values)


def _with_overall(*rows: dict, **overall) -> list[dict]:
    """*rows* and the statement's overall row: their counts summed, unless given."""
    summed = {
        column: sum(row[column] for row in rows if row["grouping_set"] == user_activity.BY_MODEL)
        for column in (*_COUNTED, "cost_usd", "cost_amount")
    }
    return [*rows, _row(user_activity.OVERALL, **{**summed, **overall})]


def _day(day: date, **values) -> dict:
    """A day as the rollup reads it: zeros unless given."""
    return {
        "day": day,
        "requests": 0,
        "cost_usd": 0.0,
        "cost_amount": Decimal(0),
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": None,
        "reasoning_tokens_known_requests": 0,
        **values,
    }


# ---------------------------------------------------------------------------
# A breakdown's shape
# ---------------------------------------------------------------------------


def test_a_breakdown_takes_its_totals_from_the_overall_row_and_orders_its_models():
    rows = _with_overall(
        _model_row("cheap", requests=9, ok=9, cost_usd=0.5, cost_amount=Decimal("0.5")),
        _model_row(
            "dear",
            requests=4,
            ok=1,
            failed=2,
            queued=1,
            prompt_tokens=100,
            completion_tokens=20,
            cached_tokens=40,
            cost_usd=2.0,
            cost_amount=Decimal("2.0"),
            latency_sum=300,
            latency_count=1,
        ),
        # Same cost as "cheap": the more requests first, then the name.
        _model_row("also-cheap", requests=9, ok=9, cost_usd=0.5, cost_amount=Decimal("0.5")),
        _model_row("busy", requests=12, ok=12, cost_usd=0.5, cost_amount=Decimal("0.5")),
    )

    breakdown = user_activity.breakdown_of(rows)

    assert [m["model_id"] for m in breakdown["models"]] == ["dear", "busy", "also-cheap", "cheap"]
    assert (breakdown["requests"], breakdown["ok"], breakdown["failed"], breakdown["queued"]) == (
        34,
        31,
        2,
        1,
    )
    assert breakdown["window"] == user_activity.BREAKDOWN_WINDOW
    assert breakdown["capped"] is False
    dear = breakdown["models"][0]
    assert (dear["prompt_tokens"], dear["completion_tokens"], dear["cached_tokens"]) == (
        100,
        20,
        40,
    )
    assert dear["avg_latency_ms"] == 300.0
    assert dear["avg_ttft_ms"] is None
    assert type(dear["cost_usd"]) is float
    assert dear["cost_amount"] == Decimal("2.0")


def test_the_totals_are_the_overall_rows_not_the_models_added_up():
    # The statement's overall row counts every request of the window once; the
    # models' rows are not summed for it.
    rows = [
        _model_row("a", requests=2, ok=2),
        _row(user_activity.OVERALL, requests=5, ok=4, failed=1),
    ]

    breakdown = user_activity.breakdown_of(rows)

    assert (breakdown["requests"], breakdown["ok"], breakdown["failed"]) == (5, 4, 1)


def test_its_means_weigh_each_request_not_each_model():
    rows = _with_overall(
        _model_row(
            "a", requests=3, ok=3, latency_sum=300, latency_count=3, ttft_sum=30, ttft_count=1
        ),
        _model_row("b", requests=1, ok=1, latency_sum=1000, latency_count=1),
    )

    breakdown = user_activity.breakdown_of(rows)

    # (300 + 1000) / 4, not the mean of 100 and 1000.
    assert breakdown["avg_latency_ms"] == 325.0
    assert breakdown["avg_ttft_ms"] == 30.0
    assert [m["avg_latency_ms"] for m in breakdown["models"]] == [100.0, 1000.0]


def test_a_mean_is_rounded_to_a_tenth():
    (model,) = user_activity.breakdown_of(
        _with_overall(_model_row("a", requests=3, ok=3, latency_sum=100, latency_count=3))
    )["models"]

    assert model["avg_latency_ms"] == 33.3


def test_its_percentiles_and_speeds_are_the_statements_rounded_to_a_tenth():
    rows = _with_overall(
        _model_row(
            "a",
            requests=3,
            ok=3,
            latency_percentiles=[812.25, 1900.0],
            median_speed=41.26,
        ),
        _model_row("b", requests=1, ok=1),
        latency_percentiles=[1234.56, 2345.64],
        ttft_percentiles=[310.04, 905.55],
    )

    breakdown = user_activity.breakdown_of(rows)

    assert (breakdown["p50_latency_ms"], breakdown["p95_latency_ms"]) == (1234.6, 2345.6)
    assert (breakdown["p50_ttft_ms"], breakdown["p95_ttft_ms"]) == (310.0, 905.5)
    a, b = breakdown["models"]
    assert (a["p50_latency_ms"], a["output_tokens_per_sec"]) == (812.2, 41.3)
    # No OK request with a latency, no stream long enough: nothing to report.
    assert (b["p50_latency_ms"], b["output_tokens_per_sec"]) == (None, None)


@pytest.mark.parametrize("rows", [[], [_row(user_activity.OVERALL)]], ids=["no-row", "empty"])
def test_a_breakdown_of_nothing_has_no_figures(rows):
    # PostgreSQL answers an empty window with no row (every grouping set has
    # ``beyond``); an overall row of nothing would say the same.
    breakdown = user_activity.breakdown_of(rows)

    assert breakdown == {
        "requests": 0,
        "ok": 0,
        "failed": 0,
        "queued": 0,
        "window": user_activity.BREAKDOWN_WINDOW,
        "capped": False,
        "avg_latency_ms": None,
        "avg_ttft_ms": None,
        "p50_latency_ms": None,
        "p95_latency_ms": None,
        "p50_ttft_ms": None,
        "p95_ttft_ms": None,
        "models": [],
        "keys": [],
        "failures": [],
    }


def test_a_breakdown_of_exactly_its_window_is_not_capped(monkeypatch):
    monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", 10)
    rows = _with_overall(_model_row("a", requests=10, ok=10))

    breakdown = user_activity.breakdown_of(rows)

    assert (breakdown["requests"], breakdown["capped"]) == (10, False)


def test_a_row_after_the_window_caps_the_breakdown_and_is_counted_nowhere(monkeypatch):
    monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", 10)
    window = _with_overall(
        _model_row("a", requests=10, ok=10, latency_percentiles=[100.0, 200.0]),
        _key_row(7, requests=10, ok=10),
        latency_percentiles=[100.0, 200.0],
    )
    # The row after the window, a failure of another model and key, in groups
    # of its own.
    after = {"requests": 1, "failed": 1, "beyond": True, "cost_usd": 9.0}
    beyond = [
        _row(user_activity.OVERALL, **after),
        _model_row("b", **after),
        _key_row(8, **after),
        _status_row(500, **after),
    ]

    breakdown = user_activity.breakdown_of(window + beyond)

    assert breakdown["capped"] is True
    assert {k: breakdown[k] for k in ("requests", "ok", "failed", "queued")} == {
        "requests": 10,
        "ok": 10,
        "failed": 0,
        "queued": 0,
    }
    assert [m["model_id"] for m in breakdown["models"]] == ["a"]
    assert [k["key_id"] for k in breakdown["keys"]] == [7]
    assert breakdown["failures"] == []
    assert (breakdown["p50_latency_ms"], breakdown["p95_latency_ms"]) == (100.0, 200.0)


def test_its_keys_are_ordered_by_cost_then_requests_the_keyless_last_of_equals():
    rows = _with_overall(
        _model_row("m", requests=10, ok=10),
        _key_row(None, requests=3, ok=3, cost_usd=0.1, cost_amount=Decimal("0.1")),
        _key_row(7, requests=3, ok=3, cost_usd=0.1, cost_amount=Decimal("0.1")),
        _key_row(
            9,
            requests=2,
            ok=1,
            failed=1,
            prompt_tokens=40,
            cost_usd=0.5,
            cost_amount=Decimal("0.5"),
        ),
        _key_row(8, requests=2, ok=2, cost_usd=0.1, cost_amount=Decimal("0.1")),
    )

    keys = user_activity.breakdown_of(rows)["keys"]

    assert [key["key_id"] for key in keys] == [9, 7, None, 8]
    assert keys[0] == {
        "key_id": 9,
        "requests": 2,
        "ok": 1,
        "failed": 1,
        "queued": 0,
        "prompt_tokens": 40,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "cost_usd": 0.5,
        "cost_amount": Decimal("0.5"),
    }


def test_its_failures_are_the_failed_statuses_commonest_first():
    rows = _with_overall(
        _model_row("m", requests=20, ok=12, failed=6, queued=2),
        # OK requests, under no status or a 200: no failure.
        _status_row(None, requests=2, ok=2),
        _status_row(200, requests=10, ok=10),
        _status_row(500, requests=2, failed=2),
        _status_row(429, requests=3, failed=3),
        _status_row(400, requests=1, failed=1),
        # "Model queued" answers are counted on their own, not as failures.
        _status_row(503, requests=2, queued=2),
    )

    failures = user_activity.breakdown_of(rows)["failures"]

    assert failures == [
        {"status_code": 429, "requests": 3},
        {"status_code": 500, "requests": 2},
        {"status_code": 400, "requests": 1},
    ]


def test_the_statement_reads_the_newest_rows_of_the_window_and_one_more(monkeypatch):
    monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", 123)
    sql = user_activity.breakdown_sql()

    assert "ORDER BY timestamp DESC, cost_usd DESC" in sql
    # The window, and the row after it to tell whether there were more ...
    assert "LIMIT 124" in sql
    # ... which its own groups keep out of the window's. Over a ROWS frame, so
    # that a server before PostgreSQL 16 reads no row past it to find its peers.
    assert (
        "row_number() OVER (ORDER BY timestamp DESC, cost_usd DESC ROWS UNBOUNDED PRECEDING)" in sql
    )
    assert "> 123 AS beyond" in sql
    assert "WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3" in sql
    # The model asked for, never the one an auto model served it with.
    assert "COALESCE(metadata->'auto'->>'requested', model_id) AS model_id" in sql
    assert "GROUP BY beyond, GROUPING SETS ((model_id), (key_id), (status_code), ())" in sql


def test_the_statement_reads_no_prompt_or_response_and_tests_only_the_queued_error():
    sql = user_activity.breakdown_sql()

    for column in ("prompt", "response", "request_payload", "tools", "last_user_msg_chars"):
        assert re.search(rf"\b{column}\b", sql) is None, column
    # The error column is only matched against the "model queued" prefix,
    # never read out.
    assert sql.count("error") == sql.count(user_activity._NOT_QUEUED) * 2


def test_the_grouping_set_numbers_match_grouping():
    # GROUPING(model_id, key_id, status_code): a bit per column not grouped by.
    assert (
        user_activity.BY_MODEL,
        user_activity.BY_KEY,
        user_activity.BY_STATUS,
        user_activity.OVERALL,
    ) == (0b011, 0b101, 0b110, 0b111)


def test_output_speed_is_measured_as_the_admin_performance_views_measure_it():
    sql = user_activity.breakdown_sql()

    assert user_activity.DECODE_MIN_WINDOW_MS == admin_metrics._DECODE_MIN_WINDOW_MS
    assert user_activity.DECODE_MIN_TOKENS == admin_metrics._DECODE_MIN_TOKENS
    assert f"latency_ms - ttft_ms >= {admin_metrics._DECODE_MIN_WINDOW_MS}" in sql
    assert f"completion_tokens >= {admin_metrics._DECODE_MIN_TOKENS}" in sql
    assert "(completion_tokens - 1)::float8 * 1000.0 / (latency_ms - ttft_ms)" in sql
    assert "stream IS TRUE" in sql


def test_the_read_settings_bound_the_statement_and_its_plan():
    settings = user_activity._BREAKDOWN_READ_SETTINGS

    assert (
        f"statement_timeout = '{int(user_activity.BREAKDOWN_STATEMENT_TIMEOUT_SEC * 1000)}ms'"
        in settings
    )
    for setting in (
        "enable_sort = off",
        "enable_incremental_sort = off",
        "enable_bitmapscan = off",
    ):
        assert setting in settings


def test_the_days_before_are_read_under_a_short_timeout():
    settings = user_activity._PREVIOUS_READ_SETTINGS
    timeout_ms = int(user_activity.PREVIOUS_STATEMENT_TIMEOUT_SEC * 1000)

    assert settings == f"SET LOCAL statement_timeout = '{timeout_ms}ms'"
    # Shorter than the general pool's command timeout, which bounds the days.
    assert user_activity.PREVIOUS_STATEMENT_TIMEOUT_SEC < pools.COMMAND_TIMEOUT_SEC


# ---------------------------------------------------------------------------
# The previous period's totals
# ---------------------------------------------------------------------------


def test_the_totals_of_days_add_up_each_figure():
    days = [
        _day(
            date(2026, 12, 1),
            requests=2,
            cost_usd=0.25,
            cost_amount=Decimal("0.25"),
            prompt_tokens=10,
            completion_tokens=5,
            cache_read_tokens=4,
            cache_write_tokens=1,
        ),
        _day(date(2026, 12, 2)),
        _day(
            date(2026, 12, 3),
            requests=3,
            cost_usd=0.5,
            cost_amount=Decimal("0.5"),
            prompt_tokens=20,
            completion_tokens=7,
            reasoning_tokens=9,
            reasoning_tokens_known_requests=1,
        ),
    ]

    assert user_activity.total_of(days) == {
        "requests": 5,
        "cost_usd": 0.75,
        "cost_amount": Decimal("0.75"),
        "prompt_tokens": 30,
        "completion_tokens": 12,
        "cache_read_tokens": 4,
        "cache_write_tokens": 1,
        "reasoning_tokens": 9,
        "reasoning_tokens_known_requests": 1,
    }


def test_the_totals_of_days_that_report_no_reasoning_say_so():
    total = user_activity.total_of([_day(date(2026, 12, 1), requests=1), _day(date(2026, 12, 2))])

    assert (total["reasoning_tokens"], total["reasoning_tokens_known_requests"]) == (None, 0)
    assert user_activity.total_of([])["requests"] == 0


# ---------------------------------------------------------------------------
# What a read asks for, and what a stopped one answers
# ---------------------------------------------------------------------------


def _conn(fetch) -> MagicMock:
    conn = MagicMock()
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=None)
    transaction.__aexit__ = AsyncMock(return_value=None)
    conn.transaction = MagicMock(return_value=transaction)
    conn.execute = AsyncMock()
    conn.fetch = fetch
    return conn


async def test_a_breakdown_stopped_at_its_timeout_is_none():
    conn = _conn(AsyncMock(side_effect=asyncpg.QueryCanceledError("canceling statement")))

    start = datetime(2026, 12, 3, tzinfo=UTC)
    end = datetime(2026, 12, 10, tzinfo=UTC)

    assert await user_activity.fetch_breakdown(conn, "u1", start, end) is None
    conn.transaction.assert_called_once_with(readonly=True)


async def test_any_other_failure_of_the_breakdown_is_raised():
    conn = _conn(AsyncMock(side_effect=asyncpg.PostgresConnectionError("gone")))

    with pytest.raises(asyncpg.PostgresConnectionError):
        await user_activity.fetch_breakdown(
            conn, "u1", datetime(2026, 12, 3, tzinfo=UTC), datetime(2026, 12, 10, tzinfo=UTC)
        )


async def test_previous_totals_stopped_at_their_timeout_are_none(monkeypatch):
    async def stopped(conn, user_id, first_day, last_day):
        raise asyncpg.QueryCanceledError("canceling statement due to statement timeout")

    monkeypatch.setattr(user_usage_rollup, "fetch_usage_days", stopped)
    conn = _conn(AsyncMock())

    previous = await user_activity.fetch_previous(conn, "u1", date(2026, 11, 26), date(2026, 12, 2))

    assert previous is None
    conn.transaction.assert_called_once_with(readonly=True)


async def test_any_other_failure_of_the_previous_totals_is_raised(monkeypatch):
    async def gone(conn, user_id, first_day, last_day):
        raise asyncpg.PostgresConnectionError("gone")

    monkeypatch.setattr(user_usage_rollup, "fetch_usage_days", gone)

    with pytest.raises(asyncpg.PostgresConnectionError):
        await user_activity.fetch_previous(
            _conn(AsyncMock()), "u1", date(2026, 11, 26), date(2026, 12, 2)
        )


@pytest.mark.parametrize(
    ("days", "first", "earlier"),
    [(7, date(2026, 12, 3), date(2026, 11, 26)), (30, date(2026, 11, 10), date(2026, 10, 11))],
)
async def test_the_activity_reads_its_days_the_days_before_and_their_requests(
    monkeypatch, days, first, earlier
):
    asked: dict = {"days": []}

    async def fake_days(conn, user_id, first_day, last_day):
        asked["days"].append((user_id, first_day, last_day))
        span = (last_day - first_day).days + 1
        return [_day(first_day + timedelta(days=n), requests=n + 1) for n in range(span)]

    async def fake_breakdown(conn, user_id, start, end):
        asked["breakdown"] = (user_id, start, end)
        return None

    monkeypatch.setattr(user_usage_rollup, "fetch_usage_days", fake_days)
    monkeypatch.setattr(user_activity, "fetch_breakdown", fake_breakdown)
    conn = _conn(AsyncMock())

    activity = await user_activity.fetch_activity(conn, "u1", days, today=date(2026, 12, 9))

    # The period's days first, then the as many days before, each in a read of
    # its own: the period's read stays one period long.
    assert asked["days"] == [
        ("u1", first, date(2026, 12, 9)),
        ("u1", earlier, first - timedelta(days=1)),
    ]
    assert [day["day"] for day in activity["days"]] == [
        first + timedelta(days=n) for n in range(days)
    ]
    # The days before are added up: requests 1 to days ...
    assert activity["previous"]["requests"] == days * (days + 1) // 2
    # ... in a read-only transaction under their own statement timeout.
    conn.transaction.assert_called_once_with(readonly=True)
    conn.execute.assert_awaited_once_with(user_activity._PREVIOUS_READ_SETTINGS)
    assert activity["breakdown"] is None
    # The breakdown covers the period's days, to the end of today.
    assert asked["breakdown"] == (
        "u1",
        datetime(first.year, first.month, first.day, tzinfo=UTC),
        datetime(2026, 12, 10, tzinfo=UTC),
    )


# ---------------------------------------------------------------------------
# The store's cache
# ---------------------------------------------------------------------------


def _pool() -> MagicMock:
    conn = MagicMock()
    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire)
    return pool


@pytest.fixture
def reads(monkeypatch) -> list[tuple[str, int]]:
    calls: list[tuple[str, int]] = []

    async def fake_fetch(conn, user_id, days):
        calls.append((user_id, days))
        await asyncio.sleep(0)
        return {
            "days": [_day(date(2026, 12, 9), requests=len(calls))],
            "previous": user_activity.total_of([]),
            "breakdown": user_activity.breakdown_of(
                _with_overall(_model_row("m", requests=1, ok=1))
            ),
        }

    monkeypatch.setattr(user_activity, "fetch_activity", fake_fetch)
    return calls


async def test_a_user_and_period_are_read_once_within_the_ttl(reads):
    store = PostgresLogStore(_pool())

    first = await store.get_user_activity("u1", 7)
    second = await store.get_user_activity("u1", 7)

    assert first == second
    assert reads == [("u1", 7)]


async def test_concurrent_calls_share_one_read(reads):
    store = PostgresLogStore(_pool())

    results = await asyncio.gather(*(store.get_user_activity("u1", 30) for _ in range(25)))

    assert reads == [("u1", 30)]
    assert all(result == results[0] for result in results)


async def test_users_and_periods_are_read_separately(reads):
    store = PostgresLogStore(_pool())

    await store.get_user_activity("u1", 7)
    await store.get_user_activity("u2", 7)
    await store.get_user_activity("u1", 30)

    assert reads == [("u1", 7), ("u2", 7), ("u1", 30)]


async def test_a_caller_cannot_change_what_the_next_one_is_told(reads):
    store = PostgresLogStore(_pool())

    first = await store.get_user_activity("u1", 7)
    first["days"][0]["requests"] = -1
    first["breakdown"]["models"][0]["model_id"] = "changed"

    again = await store.get_user_activity("u1", 7)
    assert again["days"][0]["requests"] == 1
    assert again["breakdown"]["models"][0]["model_id"] == "m"


async def test_the_ttl_is_about_a_minute():
    assert 30 <= postgres_log.USER_ACTIVITY_CACHE_TTL_SEC <= 120


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------


_DAYS = [
    _day(date(2026, 12, 8)),
    _day(
        date(2026, 12, 9),
        requests=5,
        cost_usd=0.75,
        cost_amount=Decimal("0.75"),
        prompt_tokens=50,
        completion_tokens=10,
        cache_read_tokens=20,
        reasoning_tokens=7,
        reasoning_tokens_known_requests=2,
    ),
]

_PREVIOUS = user_activity.total_of(
    [_day(date(2026, 12, 1), requests=4, cost_usd=0.5, cost_amount=Decimal("0.5"))]
)


def _breakdown(*key_rows: dict) -> dict:
    return user_activity.breakdown_of(
        _with_overall(
            _model_row(
                "m1",
                requests=5,
                ok=3,
                failed=1,
                queued=1,
                cost_usd=0.75,
                cost_amount=Decimal("0.75"),
                latency_sum=600,
                latency_count=3,
                latency_percentiles=[150.0, 290.0],
                median_speed=55.5,
            ),
            _status_row(429, requests=1, failed=1),
            *key_rows,
            latency_percentiles=[150.0, 290.0],
            ttft_percentiles=[80.0, 120.0],
        )
    )


def _log_store(breakdown=None, *, missing: bool = False) -> AsyncMock:
    store = AsyncMock()
    store.get_user_activity.return_value = {
        "days": [dict(day) for day in _DAYS],
        "previous": dict(_PREVIOUS),
        "breakdown": None if missing else (breakdown or _breakdown()),
    }
    return store


def _op_store(*keys: dict) -> AsyncMock:
    store = AsyncMock()
    store.list_account_keys.return_value = list(keys)
    return store


def _account_key(key_id: int, prefix: str, name: str | None = None, status: str = "active"):
    return {"id": key_id, "key_prefix": prefix, "name": name, "status": status}


async def _activity(period="7d", *, log_store=None, op_store=None):
    return await user_routes.get_usage_activity(
        period=period,
        current_user={"user_id": "u1"},
        log_store=log_store or _log_store(),
        op_store=op_store,
    )


@pytest.mark.parametrize(("period", "days"), [("7d", 7), ("30d", 30)])
async def test_the_route_asks_for_its_period(period, days):
    store = _log_store()

    resp = await _activity(period, log_store=store)

    store.get_user_activity.assert_awaited_once_with("u1", days)
    assert resp.period == period


async def test_the_route_reports_each_day_from_its_midnight():
    body = (await _activity()).model_dump(mode="json")

    assert [day["bucket"] for day in body["days"]] == [
        "2026-12-08T00:00:00Z",
        "2026-12-09T00:00:00Z",
    ]
    today = body["days"][1]
    assert today["requests"] == 5
    assert today["cost_usd"] == 0.75
    assert (today["prompt_tokens"], today["completion_tokens"], today["cache_read_tokens"]) == (
        50,
        10,
        20,
    )
    assert (today["reasoning_tokens"], today["reasoning_tokens_known_requests"]) == (7, 2)
    # A quiet day says its reasoning is unknown, not 0.
    assert body["days"][0]["reasoning_tokens"] is None
    # On a USD ledger, the shape of /user/usage: no native alias, no currency.
    assert "cost" not in today and "currency" not in today


async def test_the_route_reports_the_previous_periods_totals():
    previous = (await _activity()).model_dump(mode="json")["previous"]

    assert (previous["requests"], previous["cost_usd"]) == (4, 0.5)
    assert previous["reasoning_tokens"] is None
    assert "cost" not in previous and "currency" not in previous


async def test_the_route_answers_without_the_previous_totals():
    log_store = _log_store()
    log_store.get_user_activity.return_value["previous"] = None

    body = (await _activity(log_store=log_store)).model_dump(mode="json")

    assert body["previous"] is None
    assert len(body["days"]) == 2
    assert body["breakdown"]["requests"] == 5


async def test_the_route_reports_the_breakdown():
    breakdown = (await _activity()).model_dump(mode="json")["breakdown"]

    assert {k: breakdown[k] for k in ("requests", "ok", "failed", "queued", "capped")} == {
        "requests": 5,
        "ok": 3,
        "failed": 1,
        "queued": 1,
        "capped": False,
    }
    assert breakdown["window"] == user_activity.BREAKDOWN_WINDOW
    assert breakdown["avg_latency_ms"] == 200.0
    assert (breakdown["p50_latency_ms"], breakdown["p95_latency_ms"]) == (150.0, 290.0)
    assert (breakdown["p50_ttft_ms"], breakdown["p95_ttft_ms"]) == (80.0, 120.0)
    assert breakdown["failures"] == [{"status_code": 429, "requests": 1}]
    (model,) = breakdown["models"]
    assert (model["model_id"], model["requests"], model["cost_usd"]) == ("m1", 5, 0.75)
    assert (model["p50_latency_ms"], model["output_tokens_per_sec"]) == (150.0, 55.5)


async def test_the_route_names_each_key_from_the_accounts_own_keys():
    log_store = _log_store(
        _breakdown(
            _key_row(11, requests=3, ok=3, cost_usd=0.5, cost_amount=Decimal("0.5")),
            _key_row(None, requests=1, ok=1, cost_usd=0.05, cost_amount=Decimal("0.05")),
            _key_row(12, requests=1, ok=1, cost_usd=0.1, cost_amount=Decimal("0.1")),
            # Keys the account no longer has: summed into one entry.
            _key_row(98, requests=2, ok=1, failed=1, cost_usd=0.01, cost_amount=Decimal("0.01")),
            _key_row(99, requests=4, ok=4, cost_usd=0.03, cost_amount=Decimal("0.03")),
        )
    )
    op_store = _op_store(
        _account_key(11, "hyi-abc", "laptop"),
        _account_key(12, "hyi-def", None, status="revoked"),
        _account_key(13, "hyi-ghi", "unused"),
    )

    keys = (await _activity(log_store=log_store, op_store=op_store)).model_dump(mode="json")[
        "breakdown"
    ]["keys"]

    op_store.list_account_keys.assert_awaited_once_with("u1")
    assert [(k["source"], k["key_prefix"], k["name"], k["active"]) for k in keys] == [
        ("key", "hyi-abc", "laptop", True),
        ("key", "hyi-def", None, False),
        ("no_key", None, None, None),
        ("other", None, None, None),
    ]
    other = keys[3]
    assert (other["requests"], other["ok"], other["failed"], other["cost_usd"]) == (6, 5, 1, 0.04)
    # The internal ids stay inside.
    assert all("key_id" not in key for key in keys)


async def test_the_route_reads_no_keys_for_a_breakdown_without_any():
    op_store = _op_store()

    resp = await _activity(op_store=op_store)

    op_store.list_account_keys.assert_not_awaited()
    assert resp.breakdown.keys == []


async def test_without_the_operational_store_the_keys_are_left_out():
    log_store = _log_store(_breakdown(_key_row(11, requests=3, ok=3)))

    resp = await _activity(log_store=log_store, op_store=None)

    assert resp.breakdown.keys == []


async def test_the_route_answers_the_days_without_a_breakdown():
    op_store = _op_store()

    resp = await _activity(log_store=_log_store(missing=True), op_store=op_store)

    assert resp.breakdown is None
    assert len(resp.days) == 2
    op_store.list_account_keys.assert_not_awaited()


async def test_the_route_needs_the_log_store():
    with pytest.raises(HTTPException) as refused:
        await user_routes.get_usage_activity(
            period="7d", current_user={"user_id": "u1"}, log_store=None, op_store=None
        )
    assert refused.value.status_code == 500


async def test_on_a_cny_ledger_the_route_reports_native_amounts(monkeypatch):
    monkeypatch.setattr(
        accounting,
        "_policy",
        AccountingPolicy("CNY", Decimal("6.7180"), "2026-11-05", "synthetic fixed rate"),
    )
    days = [_day(date(2026, 12, 9), requests=1, cost_usd=0.1, cost_amount=Decimal("0.6718"))]
    breakdown = user_activity.breakdown_of(
        _with_overall(
            _model_row("m1", requests=1, ok=1, cost_usd=0.1, cost_amount=Decimal("0.6718")),
            _key_row(11, requests=1, ok=1, cost_usd=0.1, cost_amount=Decimal("0.6718")),
        )
    )
    store = AsyncMock()
    store.get_user_activity.return_value = {
        "days": days,
        "previous": user_activity.total_of(days),
        "breakdown": breakdown,
    }

    body = (
        await _activity(log_store=store, op_store=_op_store(_account_key(11, "hyi-abc")))
    ).model_dump(mode="json")

    (day,) = body["days"]
    assert (day["cost"], day["cost_usd"], day["currency"]) == (0.6718, 0.1, "CNY")
    assert (body["previous"]["cost"], body["previous"]["currency"]) == (0.6718, "CNY")
    (model,) = body["breakdown"]["models"]
    assert (model["cost"], model["cost_usd"], model["currency"]) == (0.6718, 0.1, "CNY")
    (key,) = body["breakdown"]["keys"]
    assert (key["cost"], key["cost_usd"], key["currency"]) == (0.6718, 0.1, "CNY")


async def test_over_http_the_period_defaults_to_a_week_and_is_checked():
    app = FastAPI()
    app.include_router(user_routes.router)
    store = _log_store()
    app.dependency_overrides[get_log_store] = lambda: store
    app.dependency_overrides[get_operational_store] = lambda: None
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "u1"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        default = await client.get("/user/usage/activity")
        month = await client.get("/user/usage/activity?period=30d")
        refused = await client.get("/user/usage/activity?period=year")

    assert default.status_code == 200
    assert default.json()["period"] == "7d"
    assert month.status_code == 200
    assert refused.status_code == 422
    assert [call.args for call in store.get_user_activity.await_args_list] == [
        ("u1", 7),
        ("u1", 30),
    ]
