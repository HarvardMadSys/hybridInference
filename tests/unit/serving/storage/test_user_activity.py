"""/user/usage/activity: the dashboard's days and breakdown, their shape, cache and route.

The figures equal summing the rows directly
(``tests/integration/serving/storage/test_user_activity_postgres.py`` holds the
SQL to that against PostgreSQL); these pin the shaping of a breakdown, what a
read asks for, what a stopped read answers, the store's cache and the route.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving import accounting
from serving.accounting import AccountingPolicy
from serving.servers.deps import get_current_user, get_log_store
from serving.servers.routers import user_routes
from serving.storage import postgres_log, user_activity, user_usage_rollup
from serving.storage.postgres_log import PostgresLogStore


def _model_row(model_id: str, **values) -> dict:
    """A row of the breakdown statement: nothing counted unless given."""
    row = dict.fromkeys(
        (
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
        ),
        0,
    )
    return {
        "model_id": model_id,
        **row,
        "cost_usd": 0.0,
        "cost_amount": Decimal(0),
        **values,
    }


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


def test_a_breakdown_adds_up_its_models_and_orders_them():
    rows = [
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
    ]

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


def test_its_means_weigh_each_request_not_each_model():
    rows = [
        _model_row(
            "a", requests=3, ok=3, latency_sum=300, latency_count=3, ttft_sum=30, ttft_count=1
        ),
        _model_row("b", requests=1, ok=1, latency_sum=1000, latency_count=1),
    ]

    breakdown = user_activity.breakdown_of(rows)

    # (300 + 1000) / 4, not the mean of 100 and 1000.
    assert breakdown["avg_latency_ms"] == 325.0
    assert breakdown["avg_ttft_ms"] == 30.0
    assert [m["avg_latency_ms"] for m in breakdown["models"]] == [100.0, 1000.0]


def test_a_mean_is_rounded_to_a_tenth():
    (model,) = user_activity.breakdown_of(
        [_model_row("a", requests=3, ok=3, latency_sum=100, latency_count=3)]
    )["models"]

    assert model["avg_latency_ms"] == 33.3


def test_a_breakdown_of_nothing_has_no_means():
    breakdown = user_activity.breakdown_of([])

    assert breakdown == {
        "requests": 0,
        "ok": 0,
        "failed": 0,
        "queued": 0,
        "window": user_activity.BREAKDOWN_WINDOW,
        "capped": False,
        "avg_latency_ms": None,
        "avg_ttft_ms": None,
        "models": [],
    }


def test_a_breakdown_that_reached_its_window_is_capped(monkeypatch):
    monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", 10)

    assert user_activity.breakdown_of([_model_row("a", requests=9, ok=9)])["capped"] is False
    assert user_activity.breakdown_of([_model_row("a", requests=10, ok=10)])["capped"] is True


def test_the_statement_reads_the_newest_rows_of_the_window_only(monkeypatch):
    monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", 123)
    sql = user_activity.breakdown_sql()

    assert "ORDER BY timestamp DESC, cost_usd DESC" in sql
    assert "LIMIT 123" in sql
    assert "WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3" in sql
    # The model asked for, never the one an auto model served it with.
    assert "COALESCE(metadata->'auto'->>'requested', model_id) AS model_id" in sql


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


@pytest.mark.parametrize(("days", "first"), [(7, date(2026, 12, 3)), (30, date(2026, 11, 10))])
async def test_the_activity_reads_its_days_and_their_requests(monkeypatch, days, first):
    asked: dict = {}

    async def fake_days(conn, user_id, first_day, last_day):
        asked["days"] = (user_id, first_day, last_day)
        return ["the days"]

    async def fake_breakdown(conn, user_id, start, end):
        asked["breakdown"] = (user_id, start, end)
        return None

    monkeypatch.setattr(user_usage_rollup, "fetch_usage_days", fake_days)
    monkeypatch.setattr(user_activity, "fetch_breakdown", fake_breakdown)

    activity = await user_activity.fetch_activity(MagicMock(), "u1", days, today=date(2026, 12, 9))

    assert activity == {"days": ["the days"], "breakdown": None}
    assert asked["days"] == ("u1", first, date(2026, 12, 9))
    # The breakdown covers the same days, to the end of today.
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
            "breakdown": user_activity.breakdown_of([_model_row("m", requests=1, ok=1)]),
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

_BREAKDOWN = user_activity.breakdown_of(
    [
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
        )
    ]
)


def _log_store(breakdown=_BREAKDOWN) -> AsyncMock:
    store = AsyncMock()
    store.get_user_activity.return_value = {
        "days": [dict(day) for day in _DAYS],
        "breakdown": breakdown,
    }
    return store


@pytest.mark.parametrize(("period", "days"), [("7d", 7), ("30d", 30)])
async def test_the_route_asks_for_its_period(period, days):
    store = _log_store()

    resp = await user_routes.get_usage_activity(
        period=period, current_user={"user_id": "u1"}, log_store=store
    )

    store.get_user_activity.assert_awaited_once_with("u1", days)
    assert resp.period == period


async def test_the_route_reports_each_day_from_its_midnight():
    resp = await user_routes.get_usage_activity(
        period="7d", current_user={"user_id": "u1"}, log_store=_log_store()
    )
    body = resp.model_dump(mode="json")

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


async def test_the_route_reports_the_breakdown():
    resp = await user_routes.get_usage_activity(
        period="7d", current_user={"user_id": "u1"}, log_store=_log_store()
    )
    breakdown = resp.model_dump(mode="json")["breakdown"]

    assert {k: breakdown[k] for k in ("requests", "ok", "failed", "queued", "capped")} == {
        "requests": 5,
        "ok": 3,
        "failed": 1,
        "queued": 1,
        "capped": False,
    }
    assert breakdown["window"] == user_activity.BREAKDOWN_WINDOW
    assert breakdown["avg_latency_ms"] == 200.0
    (model,) = breakdown["models"]
    assert (model["model_id"], model["requests"], model["cost_usd"]) == ("m1", 5, 0.75)


async def test_the_route_answers_the_days_without_a_breakdown():
    resp = await user_routes.get_usage_activity(
        period="7d", current_user={"user_id": "u1"}, log_store=_log_store(breakdown=None)
    )

    assert resp.breakdown is None
    assert len(resp.days) == 2


async def test_the_route_needs_the_log_store():
    with pytest.raises(HTTPException) as refused:
        await user_routes.get_usage_activity(
            period="7d", current_user={"user_id": "u1"}, log_store=None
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
        [_model_row("m1", requests=1, ok=1, cost_usd=0.1, cost_amount=Decimal("0.6718"))]
    )
    store = AsyncMock()
    store.get_user_activity.return_value = {"days": days, "breakdown": breakdown}

    resp = await user_routes.get_usage_activity(
        period="7d", current_user={"user_id": "u1"}, log_store=store
    )
    body = resp.model_dump(mode="json")

    (day,) = body["days"]
    assert (day["cost"], day["cost_usd"], day["currency"]) == (0.6718, 0.1, "CNY")
    (model,) = body["breakdown"]["models"]
    assert (model["cost"], model["cost_usd"], model["currency"]) == (0.6718, 0.1, "CNY")


async def test_over_http_the_period_defaults_to_a_week_and_is_checked():
    app = FastAPI()
    app.include_router(user_routes.router)
    store = _log_store()
    app.dependency_overrides[get_log_store] = lambda: store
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
