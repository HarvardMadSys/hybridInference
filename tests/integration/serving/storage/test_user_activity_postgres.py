"""The dashboard's activity against PostgreSQL: its days and breakdown equal the rows they sum.

``/user/usage/activity`` reads a period's days through the daily rollup
(``user_usage_rollup.fetch_usage_days``) and a breakdown of its newest requests
from ``api_logs`` (``user_activity.fetch_breakdown``). These hold both to what
summing the user's rows directly gives -- the days to a plain ``GROUP BY`` day,
kept here as the oracle, and the breakdown to the inserted rows themselves --
over rows placed on every seam: the periods' first days, the settled day,
today's start, rows without a timestamp, a status, a cost, a latency or a
token count, and days the rollup has not stored, has dropped, or stored before
the sums existed.

Each comparison of the days runs the oracle and the read in one transaction,
so both see the same ``NOW()`` and the same rows.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio

from serving.exceptions import MODEL_QUEUED_ERROR_PREFIX
from serving.storage import user_activity, user_usage_rollup
from serving.storage.postgres_log import PostgresLogStore
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]

# ---------------------------------------------------------------------------
# The oracle for the days: the user's rows of the span, summed by UTC day.
# ---------------------------------------------------------------------------

_DAYS_ORACLE_SQL = """
SELECT (timestamp AT TIME ZONE 'UTC')::date AS day,
       COUNT(*) AS requests,
       COALESCE(SUM(cost_usd), 0) AS cost_usd,
       COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS cost_amount,
       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
       COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
       COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
       SUM(reasoning_tokens) AS reasoning_tokens,
       COUNT(reasoning_tokens) AS reasoning_known
FROM api_logs
WHERE user_id = $1
  AND timestamp >= ($2::date::timestamp AT TIME ZONE 'UTC')
  AND timestamp < (($3::date + 1)::timestamp AT TIME ZONE 'UTC')
GROUP BY 1
"""


def _oracle_days(rows, first_day, last_day) -> list[dict]:
    by_day = {row["day"]: row for row in rows}
    days = []
    for n in range((last_day - first_day).days + 1):
        day = first_day + timedelta(days=n)
        row = by_day.get(day)
        known = int(row["reasoning_known"]) if row else 0
        days.append(
            {
                "day": day,
                "requests": int(row["requests"]) if row else 0,
                "cost_usd": float(row["cost_usd"]) if row else 0.0,
                "cost_amount": Decimal(row["cost_amount"]) if row else Decimal(0),
                **{
                    column: int(row[column]) if row else 0
                    for column in (
                        "prompt_tokens",
                        "completion_tokens",
                        "cache_read_tokens",
                        "cache_write_tokens",
                    )
                },
                "reasoning_tokens": int(row["reasoning_tokens"]) if known else None,
                "reasoning_tokens_known_requests": known,
            }
        )
    return days


# ---------------------------------------------------------------------------
# The oracle for the breakdown: the inserted rows, counted in Python.
# ---------------------------------------------------------------------------


def _oracle_breakdown(records: list[dict], user_id: str, start, end, window: int) -> dict:
    """What the breakdown of *user_id*'s rows in ``[start, end)`` must say."""
    rows = [
        r
        for r in records
        if r["user_id"] == user_id and r["timestamp"] is not None and start <= r["timestamp"] < end
    ]
    # Newest first; no test places two rows of one account at one instant.
    rows.sort(key=lambda r: r["timestamp"], reverse=True)
    rows = rows[:window]
    models: dict[str, dict] = {}
    for r in rows:
        shown = r["requested"] or r["model_id"]
        model = models.setdefault(
            shown,
            {
                "model_id": shown,
                "requests": 0,
                "ok": 0,
                "failed": 0,
                "queued": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cached_tokens": 0,
                "cost_usd": Decimal(0),
                "cost_amount": Decimal(0),
                "latencies": [],
                "ttfts": [],
            },
        )
        model["requests"] += 1
        ok = (r["status_code"] or 0) < 400
        queued = not ok and (r["error"] or "").startswith(MODEL_QUEUED_ERROR_PREFIX)
        model["ok" if ok else "queued" if queued else "failed"] += 1
        model["prompt_tokens"] += r["prompt_tokens"] or 0
        model["completion_tokens"] += r["completion_tokens"] or 0
        model["cached_tokens"] += r["cache_read_tokens"] or 0
        model["cost_usd"] += r["cost_usd"] or 0
        native = r["cost_amount"] if r["cost_amount"] is not None else r["cost_usd"]
        model["cost_amount"] += native or 0
        if ok and r["latency_ms"] is not None:
            model["latencies"].append(r["latency_ms"])
        if ok and r["ttft_ms"] is not None:
            model["ttfts"].append(r["ttft_ms"])

    def mean(values: list[int]) -> float | None:
        return round(sum(values) / len(values), 1) if values else None

    shaped = {}
    for shown, model in models.items():
        latencies, ttfts = model.pop("latencies"), model.pop("ttfts")
        shaped[shown] = {
            **model,
            "cost_usd": float(model["cost_usd"]),
            "avg_latency_ms": mean(latencies),
            "avg_ttft_ms": mean(ttfts),
        }
    ok_rows = [r for r in rows if (r["status_code"] or 0) < 400]
    return {
        "requests": len(rows),
        "ok": len(ok_rows),
        "failed": sum(m["failed"] for m in shaped.values()),
        "queued": sum(m["queued"] for m in shaped.values()),
        "window": window,
        "capped": len(rows) >= window,
        "avg_latency_ms": mean([r["latency_ms"] for r in ok_rows if r["latency_ms"] is not None]),
        "avg_ttft_ms": mean([r["ttft_ms"] for r in ok_rows if r["ttft_ms"] is not None]),
        "models": shaped,
    }


def _assert_breakdown(got: dict, want: dict) -> None:
    models = want["models"]
    assert {k: v for k, v in got.items() if k != "models"} == {
        k: v for k, v in want.items() if k != "models"
    }
    assert {m["model_id"]: m for m in got["models"]} == models
    # The highest cost first, then the most requests, then by name.
    assert [m["model_id"] for m in got["models"]] == sorted(
        models, key=lambda shown: (-models[shown]["cost_amount"], -models[shown]["requests"], shown)
    )


# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------

_USERS = ["heavy", "light", "quiet", "absent"]

# How the requests ended, and what they recorded: (status, error, model, auto
# model asked for, latency, time to first token, prompt, completion, cache
# read, reasoning, cost). Every shape the breakdown tells apart.
_SHAPES = [
    (200, None, "m-a", None, 120, 40, 100, 20, 10, 5, Decimal("0.12345678")),
    (None, None, "m-b", None, None, None, None, None, None, None, None),
    (500, "UpstreamError: boom", "m-a", None, 900, None, 50, 0, 0, None, Decimal("0")),
    (
        503,
        f"{MODEL_QUEUED_ERROR_PREFIX} waiting for capacity",
        "m-c",
        None,
        30,
        None,
        0,
        0,
        0,
        None,
        None,
    ),
    (200, None, "m-a", "auto-x", 300, 80, 7, 3, 0, 0, Decimal("1.5")),
    (429, "RateLimited: slow down", "m-b", None, 5, None, None, None, None, None, None),
    (
        503,
        "ServiceUnavailable: no endpoint",
        "m-c",
        None,
        12,
        None,
        1,
        0,
        0,
        None,
        Decimal("0.00000001"),
    ),
    (
        201,
        None,
        "m-b",
        None,
        45,
        15,
        2_000_000_000,
        2_000_000_000,
        1,
        2_000_000_000,
        Decimal("2500.00000001"),
    ),
]


@pytest_asyncio.fixture
async def db():
    """An isolated schema with the log and rollup tables, as the migrations leave them."""
    schema = "user_activity_" + uuid.uuid4().hex
    admin = await postgres.connect()
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await postgres.create_pool(
        min_size=1, max_size=4, server_settings={"search_path": schema}
    )
    try:
        async with pool.acquire() as conn:
            for table in ("users", "api_keys", "user_daily_cost"):
                await conn.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")
            await mig.ensure_api_logs_tables(conn)
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def _log(conn, records: list[dict], user_id, at, shape) -> None:
    (
        status,
        error,
        model,
        requested,
        latency,
        ttft,
        prompt,
        completion,
        cache_read,
        reasoning,
        cost,
    ) = shape
    # A native amount unlike its USD value, so the native sum is checked on its
    # own; a row of every other one predates its native column (NULL), which
    # the sums read as its USD value.
    native = cost * Decimal("6.7180") if cost is not None and len(records) % 2 == 0 else None
    record = {
        "user_id": user_id,
        "timestamp": at,
        "status_code": status,
        "error": error,
        "model_id": model,
        "requested": requested,
        "latency_ms": latency,
        "ttft_ms": ttft,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_read_tokens": cache_read,
        "cost_usd": cost,
        "cost_amount": native,
    }
    records.append(record)
    await conn.execute(
        "INSERT INTO api_logs (request_id, model_id, provider, user_id, timestamp, status_code, "
        "error, metadata, latency_ms, ttft_ms, prompt_tokens, completion_tokens, "
        "cache_read_tokens, cache_write_tokens, reasoning_tokens, total_tokens, cost_usd, "
        "cost_amount) "
        "VALUES ($1, $2, 'p', $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12, 1, $13, 0, $14, $15)",
        uuid.uuid4().hex,
        model,
        user_id,
        at,
        status,
        error,
        json.dumps({"auto": {"requested": requested}} if requested else {}),
        latency,
        ttft,
        prompt,
        completion,
        cache_read,
        reasoning,
        cost,
        native,
    )


async def _seed(pool) -> dict:
    """Rows on every seam, placed relative to the database's own clock."""
    records: list[dict] = []
    async with pool.acquire() as conn:
        clock = await conn.fetchrow(
            "SELECT NOW() AS now, "
            "date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS today, "
            f"({user_usage_rollup.SETTLED_DAY_SQL}::timestamp AT TIME ZONE 'UTC') AS settled"
        )
        now, today, settled = clock["now"], clock["today"], clock["settled"]
        us = timedelta(microseconds=1)
        first_week, first_month = today - timedelta(days=6), today - timedelta(days=29)
        seams = [
            today - timedelta(days=45),  # before either period
            first_month - us,  # the instant before the 30 days
            first_month,  # their first instant
            first_month + timedelta(hours=5),
            today - timedelta(days=17, hours=-3),
            first_week - us,  # the instant before the 7 days
            first_week,  # their first instant
            first_week + timedelta(hours=1),
            settled - timedelta(days=2) - us,  # a day's last instant
            settled - timedelta(days=2),  # the next day's first
            settled - us,  # the last instant the rollup may store
            settled,  # the first one always counted live
            today - us,
            today,
            now - timedelta(seconds=1),
        ]
        n = 0
        for i, at in enumerate(seams):
            # Rows at one seam a millisecond apart: no two at one instant.
            for j in range(1 + i % 4):
                await _log(
                    conn,
                    records,
                    "heavy",
                    at + timedelta(milliseconds=j),
                    _SHAPES[n % len(_SHAPES)],
                )
                n += 1
        await _log(conn, records, "heavy", None, _SHAPES[0])  # no timestamp
        await _log(conn, records, "light", today + timedelta(minutes=1), _SHAPES[4])
        await _log(conn, records, "light", first_week + timedelta(days=2), _SHAPES[3])
        await _log(conn, records, "quiet", today - timedelta(days=60), _SHAPES[0])
        # A row with no user is in no one's figures.
        await _log(conn, records, None, today, _SHAPES[0])
    return {"now": now, "today": today, "settled": settled, "records": records}


#: The spans compared, as how many days before today they start and end: the
#: periods the dashboard reads, today alone, and spans that end before today --
#: last week, and one wholly before the settled day -- so that no part of the
#: read reaches past a span's last day.
_SPANS = [
    *((days - 1, 0) for days in user_activity.PERIOD_DAYS.values()),
    (0, 0),
    (7, 1),
    (20, 10),
]


async def _compare_days(pool) -> None:
    """Oracle and the rollup's days agree for every user and span, in one snapshot."""
    async with pool.acquire() as conn:
        for user_id in _USERS:
            for first_back, last_back in _SPANS:
                async with conn.transaction(isolation="repeatable_read"):
                    today = await conn.fetchval("SELECT (NOW() AT TIME ZONE 'UTC')::date")
                    first_day = today - timedelta(days=first_back)
                    last_day = today - timedelta(days=last_back)
                    oracle = await conn.fetch(_DAYS_ORACLE_SQL, user_id, first_day, last_day)
                    got = await user_usage_rollup.fetch_usage_days(
                        conn, user_id, first_day, last_day
                    )
                    window = await user_usage_rollup.fetch_usage_windows(conn, user_id, {"today"})
                span = (user_id, first_day, last_day)
                assert got == _oracle_days(oracle, first_day, last_day), span
                if last_day == today:
                    # Today's entry is the dashboard's today.
                    assert {k: v for k, v in got[-1].items() if k != "day"} == window["today"]
                # Same types too: the dashboard renders them.
                for day in got:
                    assert type(day["cost_usd"]) is float
                    assert type(day["cost_amount"]) is Decimal
                    assert all(
                        type(day[c]) is int
                        for c in ("requests", "prompt_tokens", "completion_tokens")
                    )


async def _stored_days(pool) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM user_usage_daily_coverage "
            "WHERE definition = $1 AND usage_definition = $2",
            user_usage_rollup.DEFINITION,
            user_usage_rollup.USAGE_DEFINITION,
        )


# ---------------------------------------------------------------------------
# The days
# ---------------------------------------------------------------------------


async def test_the_days_match_with_nothing_stored(db):
    await _seed(db)
    assert await _stored_days(db) == 0

    await _compare_days(db)


async def test_the_days_match_once_they_are_stored(db):
    await _seed(db)
    assert await user_usage_rollup.backfill_missing(db) > 40

    await _compare_days(db)


async def test_dropped_days_are_counted_live_not_added(db):
    clock = await _seed(db)
    await user_usage_rollup.backfill_missing(db)
    settled_day = clock["settled"].date()
    today = clock["today"].date()
    # Adjacent days read as one run, and one apart; one is the week's first.
    dropped = [settled_day - timedelta(days=d) for d in (1, 2)] + [today - timedelta(days=6)]
    async with db.acquire() as conn:
        await conn.execute(
            "DELETE FROM user_usage_daily_coverage WHERE day = ANY($1::date[])", dropped
        )
        # A stored row without coverage must be neither read nor added.
        await conn.execute(
            "UPDATE user_usage_daily SET request_count = 999, cost_usd = 999, "
            "cost_amount = 999, prompt_tokens = 999, reasoning_tokens_known = 999 "
            "WHERE day = ANY($1::date[])",
            dropped,
        )

    await _compare_days(db)


async def test_days_stored_before_the_sums_existed_are_counted_live(db):
    await _seed(db)
    await user_usage_rollup.backfill_missing(db)
    async with db.acquire() as conn:
        await conn.execute(
            "UPDATE user_usage_daily_coverage SET usage_definition = '' "
            "WHERE day IN (SELECT day FROM user_usage_daily_coverage ORDER BY day DESC LIMIT 10)"
        )
        await conn.execute(
            "UPDATE user_usage_daily SET cost_usd = 0, cost_amount = 0, prompt_tokens = 0, "
            "completion_tokens = 0, cache_read_tokens = 0, cache_write_tokens = 0, "
            "reasoning_tokens = 0, reasoning_tokens_known = 0 "
            "WHERE day IN (SELECT day FROM user_usage_daily_coverage WHERE usage_definition = '')"
        )

    await _compare_days(db)


# ---------------------------------------------------------------------------
# The breakdown
# ---------------------------------------------------------------------------


def _period(clock: dict, days: int):
    end = clock["today"] + timedelta(days=1)
    return end - timedelta(days=days), end


@pytest.mark.parametrize("days", sorted(user_activity.PERIOD_DAYS.values()))
async def test_the_breakdown_counts_the_period_as_its_rows_say(db, days):
    clock = await _seed(db)
    start, end = _period(clock, days)

    async with db.acquire() as conn:
        for user_id in _USERS:
            got = await user_activity.fetch_breakdown(conn, user_id, start, end)
            want = _oracle_breakdown(
                clock["records"], user_id, start, end, user_activity.BREAKDOWN_WINDOW
            )
            _assert_breakdown(got, want)
    # The seeded account is counted at all: a mean, each ending, an auto model.
    heavy = _oracle_breakdown(clock["records"], "heavy", start, end, user_activity.BREAKDOWN_WINDOW)
    assert heavy["ok"] and heavy["failed"] and heavy["queued"] and heavy["avg_ttft_ms"]
    assert "auto-x" in heavy["models"]
    assert "m-a" in heavy["models"]


async def test_a_capped_breakdown_counts_the_newest_rows(db, monkeypatch):
    monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", 9)
    clock = await _seed(db)
    start, end = _period(clock, 30)

    async with db.acquire() as conn:
        got = await user_activity.fetch_breakdown(conn, "heavy", start, end)

    want = _oracle_breakdown(clock["records"], "heavy", start, end, 9)
    assert (got["requests"], got["capped"], got["window"]) == (9, True, 9)
    _assert_breakdown(got, want)


async def test_the_breakdown_reads_no_further_than_its_window(db, monkeypatch):
    """Through ``idx_api_logs_user_cost`` newest first, whatever the planner estimates."""
    monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", 5)
    clock = await _seed(db)
    start, end = _period(clock, 30)

    async with db.acquire() as conn, conn.transaction(readonly=True):
        await conn.execute(user_activity._BREAKDOWN_READ_SETTINGS)
        plan = await conn.fetchval(
            f"EXPLAIN (ANALYZE, FORMAT JSON) {user_activity.breakdown_sql()}", "heavy", start, end
        )

    def scans(node):
        if "Index Name" in node or node.get("Node Type") == "Seq Scan":
            yield node
        for child in node.get("Plans", ()):
            yield from scans(child)

    (scan,) = scans(json.loads(plan)[0]["Plan"])
    assert scan.get("Index Name") == "idx_api_logs_user_cost"
    assert scan["Actual Rows"] <= 5


async def test_a_breakdown_stopped_at_its_timeout_leaves_the_days(db, monkeypatch):
    """The days are answered, the breakdown is None, and the connection is usable."""
    await _seed(db)
    monkeypatch.setattr(
        user_activity, "_BREAKDOWN_READ_SETTINGS", "SET LOCAL statement_timeout = '50ms'"
    )
    monkeypatch.setattr(
        user_activity,
        "breakdown_sql",
        lambda: "SELECT pg_sleep(5) FROM (SELECT $1::text, $2::timestamptz, $3::timestamptz) p",
    )

    async with db.acquire() as conn:
        activity = await user_activity.fetch_activity(conn, "heavy", 7)
        assert await conn.fetchval("SELECT 1") == 1

    assert activity["breakdown"] is None
    assert len(activity["days"]) == 7
    assert sum(day["requests"] for day in activity["days"]) > 0


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


async def test_the_store_reads_the_activity_and_keeps_it_a_minute(db):
    clock = await _seed(db)
    store = PostgresLogStore(db, fence_secret=postgres.FENCE_SECRET)

    first = await store.get_user_activity("light", 7)

    assert [day["day"] for day in first["days"]] == [
        (clock["today"] - timedelta(days=6 - n)).date() for n in range(7)
    ]
    assert sum(day["requests"] for day in first["days"]) == 2
    assert first["breakdown"]["requests"] == 2
    async with db.acquire() as conn:
        await _log(conn, clock["records"], "light", clock["now"], _SHAPES[0])
    # Within the TTL, the same answer ...
    assert await store.get_user_activity("light", 7) == first
    # ... the other period is read afresh ...
    assert (await store.get_user_activity("light", 30))["breakdown"]["requests"] == 3
    # ... and a new store reads the new row.
    other = PostgresLogStore(db, fence_secret=postgres.FENCE_SECRET)
    assert (await other.get_user_activity("light", 7))["breakdown"]["requests"] == 3
