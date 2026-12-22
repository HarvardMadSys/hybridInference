"""The dashboard's activity against PostgreSQL: its days and breakdown equal the rows they sum.

``/user/usage/activity`` reads a period's days through the daily rollup
(``user_usage_rollup.fetch_usage_days``) and a breakdown of its newest requests
from ``api_logs`` (``user_activity.fetch_breakdown``). These hold both to what
summing the user's rows directly gives -- the days to a plain ``GROUP BY`` day,
kept here as the oracle, and the breakdown to the inserted rows themselves --
over rows placed on every seam: the periods' first days, the settled day,
today's start, rows without a timestamp, a status, a cost, a latency or a
token count, and days the rollup has not stored, has dropped, or stored before
the sums existed. The breakdown's medians and percentiles are held to
PostgreSQL's ``percentile_cont`` done by hand, its output speeds to the admin
performance views' measure, and its keys and failures to the rows' own.

Each comparison of the days runs the oracle and the read in one transaction,
so both see the same ``NOW()`` and the same rows.
"""

from __future__ import annotations

import json
import math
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
# The oracle for the days: the user's rows of the span, summed by UTC day, and
# for the previous period's totals, summed at once.
# ---------------------------------------------------------------------------

_SUMS = """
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
"""
_DAYS_ORACLE_SQL = f"SELECT (timestamp AT TIME ZONE 'UTC')::date AS day, {_SUMS} GROUP BY 1"
_TOTAL_ORACLE_SQL = f"SELECT {_SUMS}"


def _figures(row) -> dict:
    """A day's or a span's figures from a row of the oracle's sums; zeros for no row."""
    known = int(row["reasoning_known"]) if row else 0
    return {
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


def _oracle_days(rows, first_day, last_day) -> list[dict]:
    by_day = {row["day"]: row for row in rows}
    return [
        {"day": day, **_figures(by_day.get(day))}
        for day in (first_day + timedelta(days=n) for n in range((last_day - first_day).days + 1))
    ]


# ---------------------------------------------------------------------------
# The oracle for the breakdown: the inserted rows, counted in Python.
# ---------------------------------------------------------------------------


def _percentile_cont(values: list, fraction: float) -> float | None:
    """PostgreSQL's ``percentile_cont``: linear between the two nearest ranks."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    position = fraction * (len(ordered) - 1)
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] + (position - low) * (ordered[high] - ordered[low])


def _tenth(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


def _decode_speed(r: dict) -> float | None:
    """The admin performance views' output speed of an OK stream, or None."""
    if (r["status_code"] or 0) >= 400 or r["stream"] is not True:
        return None
    latency, ttft, completion = r["latency_ms"], r["ttft_ms"], r["completion_tokens"]
    if ttft is None or ttft <= 0 or latency is None or completion is None:
        return None
    if latency - ttft < user_activity.DECODE_MIN_WINDOW_MS:
        return None
    if completion < user_activity.DECODE_MIN_TOKENS:
        return None
    return (completion - 1) * 1000.0 / (latency - ttft)


def _oracle_breakdown(records: list[dict], user_id: str, start, end, window: int) -> dict:
    """What the breakdown of *user_id*'s rows in ``[start, end)`` must say."""
    rows = [
        r
        for r in records
        if r["user_id"] == user_id and r["timestamp"] is not None and start <= r["timestamp"] < end
    ]
    # Newest first; no test places two rows of one account at one instant.
    rows.sort(key=lambda r: r["timestamp"], reverse=True)
    capped = len(rows) > window
    rows = rows[:window]

    def ok(r: dict) -> bool:
        return (r["status_code"] or 0) < 400

    def queued(r: dict) -> bool:
        return not ok(r) and (r["error"] or "").startswith(MODEL_QUEUED_ERROR_PREFIX)

    def usage(group: list[dict]) -> dict:
        native = [
            r["cost_amount"] if r["cost_amount"] is not None else r["cost_usd"] for r in group
        ]
        return {
            "requests": len(group),
            "ok": sum(ok(r) for r in group),
            "failed": sum(not ok(r) and not queued(r) for r in group),
            "queued": sum(queued(r) for r in group),
            "prompt_tokens": sum(r["prompt_tokens"] or 0 for r in group),
            "completion_tokens": sum(r["completion_tokens"] or 0 for r in group),
            "cached_tokens": sum(r["cache_read_tokens"] or 0 for r in group),
            "cost_usd": float(sum((r["cost_usd"] or 0 for r in group), Decimal(0))),
            "cost_amount": sum((amount or 0 for amount in native), Decimal(0)),
        }

    def latencies(group: list[dict]) -> list[int]:
        return [r["latency_ms"] for r in group if ok(r) and r["latency_ms"] is not None]

    def ttfts(group: list[dict]) -> list[int]:
        return [
            r["ttft_ms"]
            for r in group
            if ok(r) and r["stream"] is True and r["ttft_ms"] is not None
        ]

    def mean(values: list[int]) -> float | None:
        return round(sum(values) / len(values), 1) if values else None

    def grouped(key) -> dict:
        groups: dict = {}
        for r in rows:
            groups.setdefault(key(r), []).append(r)
        return groups

    models = {
        shown: {
            "model_id": shown,
            **usage(group),
            "avg_latency_ms": mean(latencies(group)),
            "avg_ttft_ms": mean(ttfts(group)),
            "p50_latency_ms": _tenth(_percentile_cont(latencies(group), 0.5)),
            "output_tokens_per_sec": _tenth(
                _percentile_cont([s for s in map(_decode_speed, group) if s is not None], 0.5)
            ),
        }
        for shown, group in grouped(lambda r: r["requested"] or r["model_id"]).items()
    }
    keys = sorted(
        (
            {"key_id": key_id, **usage(group)}
            for key_id, group in grouped(lambda r: r["key_id"]).items()
        ),
        key=lambda k: (-k["cost_amount"], -k["requests"], k["key_id"] is None, k["key_id"] or 0),
    )
    failed: dict[int, int] = {}
    for r in rows:
        if not ok(r) and not queued(r):
            failed[r["status_code"]] = failed.get(r["status_code"], 0) + 1
    failures = sorted(
        ({"status_code": status, "requests": count} for status, count in failed.items()),
        key=lambda f: (-f["requests"], f["status_code"]),
    )
    totals = usage(rows)
    return {
        **{k: totals[k] for k in ("requests", "ok", "failed", "queued")},
        "window": window,
        "capped": capped,
        "avg_latency_ms": mean(latencies(rows)),
        "avg_ttft_ms": mean(ttfts(rows)),
        "p50_latency_ms": _tenth(_percentile_cont(latencies(rows), 0.5)),
        "p95_latency_ms": _tenth(_percentile_cont(latencies(rows), 0.95)),
        "p50_ttft_ms": _tenth(_percentile_cont(ttfts(rows), 0.5)),
        "p95_ttft_ms": _tenth(_percentile_cont(ttfts(rows), 0.95)),
        "models": models,
        "keys": keys,
        "failures": failures,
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

#: The accounts: one with rows on every seam, one with a few, one with rows
#: only before every span compared, one with rows only around the previous
#: periods' first days, and one with none.
_USERS = ["heavy", "light", "quiet", "earlier", "absent"]

# How the requests ended, and what they recorded: (status, error, model, auto
# model asked for, stream, latency, time to first token, prompt, completion,
# cache read, reasoning, cost). Every shape the breakdown tells apart.
_SHAPES = [
    (200, None, "m-a", None, True, 120, 40, 100, 20, 10, 5, Decimal("0.12345678")),
    (None, None, "m-b", None, None, None, None, None, None, None, None, None),
    (500, "UpstreamError: boom", "m-a", None, True, 900, None, 50, 0, 0, None, Decimal("0")),
    (
        503,
        f"{MODEL_QUEUED_ERROR_PREFIX} waiting for capacity",
        "m-c",
        None,
        False,
        30,
        None,
        0,
        0,
        0,
        None,
        None,
    ),
    (200, None, "m-a", "auto-x", True, 300, 80, 7, 3, 0, 0, Decimal("1.5")),
    (429, "RateLimited: slow down", "m-b", None, None, 5, None, None, None, None, None, None),
    (
        503,
        "ServiceUnavailable: no endpoint",
        "m-c",
        None,
        False,
        12,
        None,
        1,
        0,
        0,
        None,
        Decimal("0.00000001"),
    ),
    # Not a stream: its time to first token is not one, and is not counted.
    (
        201,
        None,
        "m-b",
        None,
        False,
        45,
        15,
        2_000_000_000,
        2_000_000_000,
        1,
        2_000_000_000,
        Decimal("2500.00000001"),
    ),
    # Streams long enough to measure an output speed: 199 tokens over 4.5 s,
    # and 7 over exactly the shortest window with exactly the fewest tokens ...
    (200, None, "m-a", None, True, 5000, 500, 40, 200, 0, None, Decimal("0.02")),
    (200, None, "m-a", None, True, 2400, 400, 10, 8, 0, None, Decimal("0.001")),
    # ... and ones that are not: a millisecond short, and a token short.
    (200, None, "m-b", None, True, 2449, 450, 10, 500, 0, None, Decimal("0.003")),
    (200, None, "m-a", None, True, 9000, 1000, 5, 7, 0, None, None),
]

#: The API keys the rows are made with, in turn: None for without one.
_KEYS = (11, None, 12, 13, 11)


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
        stream,
        latency,
        ttft,
        prompt,
        completion,
        cache_read,
        reasoning,
        cost,
    ) = shape
    key_id = _KEYS[len(records) % len(_KEYS)]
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
        "stream": stream,
        "key_id": key_id,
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
        "cost_amount, stream, key_id) "
        "VALUES ($1, $2, 'p', $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12, 1, $13, 0, $14, "
        "$15, $16, $17)",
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
        stream,
        key_id,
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
        # Out of the first hour of a UTC day the settled day is today, and its
        # seams are today's: each instant once, so no two rows share one.
        seams = list(dict.fromkeys(seams))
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
        # The previous periods' first instants, and the instants before them.
        for days in user_activity.PERIOD_DAYS.values():
            previous_start = today - timedelta(days=2 * days - 1)
            await _log(conn, records, "earlier", previous_start - us, _SHAPES[0])
            await _log(conn, records, "earlier", previous_start, _SHAPES[7])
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
    # The seeded account is counted at all: each ending, an auto model, a
    # spread of latencies and times to first token, an output speed between
    # two streams', keys and requests without one, and more than one failure.
    heavy = _oracle_breakdown(clock["records"], "heavy", start, end, user_activity.BREAKDOWN_WINDOW)
    assert heavy["ok"] and heavy["failed"] and heavy["queued"] and heavy["avg_ttft_ms"]
    assert "auto-x" in heavy["models"]
    assert heavy["p50_latency_ms"] < heavy["p95_latency_ms"]
    assert heavy["p50_ttft_ms"] < heavy["p95_ttft_ms"]
    assert 3.5 < heavy["models"]["m-a"]["output_tokens_per_sec"] < 44.2
    assert heavy["models"]["m-b"]["output_tokens_per_sec"] is None
    assert None in {key["key_id"] for key in heavy["keys"]} and len(heavy["keys"]) == 4
    assert len(heavy["failures"]) == 3


async def test_a_capped_breakdown_counts_the_newest_rows(db, monkeypatch):
    monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", 9)
    clock = await _seed(db)
    start, end = _period(clock, 30)

    async with db.acquire() as conn:
        got = await user_activity.fetch_breakdown(conn, "heavy", start, end)

    want = _oracle_breakdown(clock["records"], "heavy", start, end, 9)
    assert (got["requests"], got["capped"], got["window"]) == (9, True, 9)
    _assert_breakdown(got, want)


async def test_a_period_of_exactly_the_window_is_not_capped(db, monkeypatch):
    clock = await _seed(db)
    start, end = _period(clock, 7)
    light = _oracle_breakdown(clock["records"], "light", start, end, 50)["requests"]

    async with db.acquire() as conn:
        for window in (light + 1, light, light - 1):
            monkeypatch.setattr(user_activity, "BREAKDOWN_WINDOW", window)
            got = await user_activity.fetch_breakdown(conn, "light", start, end)
            want = _oracle_breakdown(clock["records"], "light", start, end, window)
            _assert_breakdown(got, want)
            assert got["capped"] is (window < light), window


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
    # The window, and the row after it.
    assert scan["Actual Rows"] <= 5 + 1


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
# The previous period
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored", [False, True], ids=["live", "stored"])
@pytest.mark.parametrize("days", sorted(user_activity.PERIOD_DAYS.values()))
async def test_the_previous_period_totals_the_days_before_it(db, days, stored):
    """As many days before the period, summed: what the same days' rows add up to."""
    await _seed(db)
    if stored:
        assert await user_usage_rollup.backfill_missing(db) > 40

    async with db.acquire() as conn:
        for user_id in _USERS:
            async with conn.transaction(isolation="repeatable_read"):
                today = await conn.fetchval("SELECT (NOW() AT TIME ZONE 'UTC')::date")
                first_day = today - timedelta(days=2 * days - 1)
                last_day = today - timedelta(days=days)
                oracle = await conn.fetchrow(_TOTAL_ORACLE_SQL, user_id, first_day, last_day)
                got = await user_activity.fetch_activity(conn, user_id, days, today=today)
            want = _figures(oracle)
            # Summed a day at a time, the USD cost may differ in its last digit.
            want["cost_usd"] = pytest.approx(want["cost_usd"], rel=1e-12, abs=1e-12)
            assert got["previous"] == want, (user_id, first_day, last_day)
            assert type(got["previous"]["cost_amount"]) is Decimal
            # The period's days start the day after.
            assert got["days"][0]["day"] == last_day + timedelta(days=1)

        # Each period's first instant counts in it, and the instant before not.
        async with conn.transaction(isolation="repeatable_read"):
            today = await conn.fetchval("SELECT (NOW() AT TIME ZONE 'UTC')::date")
            earlier = await user_activity.fetch_activity(conn, "earlier", days, today=today)
        assert earlier["previous"]["requests"] == 1


async def test_previous_totals_stopped_at_their_timeout_leave_the_rest(db, monkeypatch):
    """The days and the breakdown are answered, ``previous`` is None, the connection usable."""
    await _seed(db)
    monkeypatch.setattr(
        user_activity, "_PREVIOUS_READ_SETTINGS", "SET LOCAL statement_timeout = '50ms'"
    )
    read_days = user_usage_rollup.fetch_usage_days

    async with db.acquire() as conn:
        today = await conn.fetchval("SELECT (NOW() AT TIME ZONE 'UTC')::date")

        async def slow_before_the_period(connection, user_id, first_day, last_day):
            # Only the read of the days before the period, which end before
            # today, runs past its timeout.
            if last_day < today:
                await connection.execute("SELECT pg_sleep(5)")
            return await read_days(connection, user_id, first_day, last_day)

        monkeypatch.setattr(user_usage_rollup, "fetch_usage_days", slow_before_the_period)
        activity = await user_activity.fetch_activity(conn, "heavy", 7, today=today)
        assert await conn.fetchval("SELECT 1") == 1

    assert activity["previous"] is None
    assert [day["day"] for day in activity["days"]] == [
        today - timedelta(days=n) for n in range(6, -1, -1)
    ]
    assert sum(day["requests"] for day in activity["days"]) > 0
    assert activity["breakdown"]["requests"] > 0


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
