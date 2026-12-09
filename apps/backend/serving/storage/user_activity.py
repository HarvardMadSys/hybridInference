"""The user dashboard's activity: a period's days, and how its newest requests ended.

``/user/usage/activity`` answers for one account and the last 7 or 30 UTC days
(:data:`PERIOD_DAYS`), today the last, with three reads of its usage:

- its days, from the daily rollup (:func:`user_usage_rollup.fetch_usage_days`):
  the source and the definitions of the dashboard's totals (``/user/usage``),
  so a period's days add up to them;
- the totals of the as many days before them (:func:`fetch_previous`), from the
  same rollup, to compare the period with;
- a breakdown of its newest requests (:func:`fetch_breakdown`): how they ended
  (OK, failed, or waiting for capacity) and, for the failures, with which
  status; their latency, time to first token and output speed; and the models
  and the API keys they used.

Everything here is counted from a request's metadata: its model, key, status,
timings, tokens and cost. No prompt or response is read, and an error's text
only to tell a "model queued" answer from a failure; none of it is answered.

The days are read as ``/user/usage`` reads its windows
(:func:`user_usage_rollup.fetch_usage_windows`), on the same kind of
connection: the days the rollup has stored, and the rest counted live from
``api_logs``. Normally that is today alone; only when the rollup lacks days
(after a change to its definitions retires them, or while it catches up) are
more counted live, and that read is then bounded, like ``/user/usage``'s month
and all-time windows, by the general pool's command timeout
(``serving.storage.pools.COMMAND_TIMEOUT_SEC``) rather than a shorter one: the
days are the answer, and there is none without them.

The days before are read the same way, in a statement of their own. They are
all settled, so normally the rollup has stored every one of them and none is
counted live. When it lacks them, that read is stopped at
:data:`PREVIOUS_STATEMENT_TIMEOUT_SEC` and the totals are None: a comparison,
unlike the days, can be left out, and the period's own read stays one period
long.

No rollup holds a status, a latency or a model per user, so the breakdown reads
``api_logs``, the way ``/user/recent-requests`` reads its window: the account's
rows newest first through ``idx_api_logs_user_cost`` (``user_id``,
``timestamp``, ``cost_usd``), never more than :data:`BREAKDOWN_WINDOW` of them
and the one after, whatever the account's volume. That one is counted nowhere:
it says that the period had more (``capped``), so that a heavy account's
breakdown covers only the latest part of it. A read still running at
:data:`BREAKDOWN_STATEMENT_TIMEOUT_SEC` is stopped and the breakdown is None:
the days are read first, in their own statement, and keep their answer.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import asyncpg

from serving.exceptions import not_model_queued_log_sql
from serving.storage import user_usage_rollup
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

logger = get_logger(__name__)

#: The periods the activity is read for: how many UTC days, today the last.
PERIOD_DAYS = {"7d": 7, "30d": 30}

#: The most requests a breakdown counts: the period's newest. Five times the
#: Requests page's window (``RECENT_REQUESTS_WINDOW``), whose reads take a
#: fraction of a second, so that the breakdown of all but the heaviest accounts
#: is their whole period and the heaviest cost a bounded read.
BREAKDOWN_WINDOW = 50_000

#: How long the breakdown's statement may run, in seconds: as long as a
#: Requests page read may. A read still running then is stopped, and the
#: breakdown is None rather than holding a general-pool connection for a minute.
BREAKDOWN_STATEMENT_TIMEOUT_SEC = 5.0

#: How long the read of the days before the period may run, in seconds: as long
#: as the breakdown's. Stored days take a fraction of that; a read still running
#: then, counting days the rollup lacks, is stopped and the totals are None.
PREVIOUS_STATEMENT_TIMEOUT_SEC = 5.0

#: A stream's output speed counts only when it decoded for this long and
#: produced this many tokens: shorter ones, buffered upstream or nearly empty,
#: give physically implausible speeds. The thresholds of the admin performance
#: views (``_DECODE_MIN_WINDOW_MS`` and ``_DECODE_MIN_TOKENS`` in
#: ``serving.servers.routers.admin.metrics``), so both pages measure alike.
DECODE_MIN_WINDOW_MS = 2000
DECODE_MIN_TOKENS = 8

# Set for the breakdown, in its read-only transaction: the statement timeout,
# no JIT compilation, and the one plan that keeps the read inside its window,
# as for the Requests page's reads (``_RECENT_REQUESTS_READ_SETTINGS`` in
# ``serving.servers.routers.user_routes``). With sorts and bitmap scans off,
# only ``idx_api_logs_user_cost`` read backwards within the account produces
# the window's order; left to its estimates, the planner may walk the
# timestamp index across every account's rows instead, or read all of the
# account's rows of the period to sort them. (Grouping the window still
# sorts it: every plan has those sorts, of at most the window's rows.)
_BREAKDOWN_READ_SETTINGS = (
    f"SET LOCAL statement_timeout = '{int(BREAKDOWN_STATEMENT_TIMEOUT_SEC * 1000)}ms'; "
    "SET LOCAL jit = off; "
    "SET LOCAL enable_sort = off; "
    "SET LOCAL enable_incremental_sort = off; "
    "SET LOCAL enable_bitmapscan = off"
)

# Set for the days before the period, in their read-only transaction: the
# statement timeout. The read is the rollup's own (``fetch_usage_days``), which
# turns JIT compilation off itself.
_PREVIOUS_READ_SETTINGS = (
    f"SET LOCAL statement_timeout = '{int(PREVIOUS_STATEMENT_TIMEOUT_SEC * 1000)}ms'"
)

# The model a row shows: the one the request asked for, also when automatic
# selection served it with another, as the Requests page shows it.
_SHOWN_MODEL = "COALESCE(metadata->'auto'->>'requested', model_id)"

# A request is OK below 400, or with no status at all (as in the request
# lists). From 400 on it failed, unless the upstream answered "model queued":
# the model waited for capacity and nothing ran, which is counted on its own.
_OK = "COALESCE(status_code, 0) < 400"
_NOT_QUEUED = not_model_queued_log_sql()

# An OK stream's output speed in tokens a second, or NULL: the tokens after the
# first over the time after it (the admin performance views' measure).
_DECODE_SPEED = f"""CASE
               WHEN {_OK} AND stream IS TRUE
                    AND ttft_ms > 0
                    AND latency_ms - ttft_ms >= {DECODE_MIN_WINDOW_MS}
                    AND completion_tokens >= {DECODE_MIN_TOKENS}
               THEN (completion_tokens - 1)::float8 * 1000.0 / (latency_ms - ttft_ms)
           END"""

# The breakdown's grouping sets, as ``GROUPING(model_id, key_id, status_code)``
# numbers them: a bit is set for each column the row's set does not group by.
BY_MODEL = 0b011
BY_KEY = 0b101
BY_STATUS = 0b110
OVERALL = 0b111


def breakdown_sql() -> str:
    """``$1``'s newest :data:`BREAKDOWN_WINDOW` rows in ``[$2, $3)``, grouped four ways.

    One row per model shown (:data:`BY_MODEL`), per API key (:data:`BY_KEY`,
    NULL for the requests made without one), per status (:data:`BY_STATUS`)
    and for them all (:data:`OVERALL`), which ``grouping_set`` tells apart.
    Each counts the requests and how they ended, their tokens and cost, the
    sums and counts of the OK ones' latencies and of the OK streams' times to
    first token, the median and 95th percentile of each, and the median output
    speed of the OK streams that decoded long enough to measure one.

    The row after the window, when the period has one, is read too and grouped
    apart from the window's: its groups are the ones ``beyond`` is true for.
    ``row_number()`` numbers the rows over a ROWS frame, as PostgreSQL 16 does
    unasked: over the default RANGE frame, an older server reads on past each
    row to the end of its peers, and so one row more than the window and the
    one after it.
    """
    return f"""
SELECT GROUPING(model_id, key_id, status_code) AS grouping_set,
       beyond, model_id, key_id, status_code,
       COUNT(*) AS requests,
       COUNT(*) FILTER (WHERE ok) AS ok,
       COUNT(*) FILTER (WHERE failed) AS failed,
       COUNT(*) FILTER (WHERE queued) AS queued,
       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
       COALESCE(SUM(cache_read_tokens), 0) AS cached_tokens,
       COALESCE(SUM(cost_usd), 0) AS cost_usd,
       COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS cost_amount,
       COALESCE(SUM(latency_ms) FILTER (WHERE ok), 0) AS latency_sum,
       COUNT(latency_ms) FILTER (WHERE ok) AS latency_count,
       COALESCE(SUM(ttft_ms) FILTER (WHERE ok AND stream IS TRUE), 0) AS ttft_sum,
       COUNT(ttft_ms) FILTER (WHERE ok AND stream IS TRUE) AS ttft_count,
       percentile_cont(ARRAY[0.5, 0.95]::float8[]) WITHIN GROUP (ORDER BY latency_ms)
           FILTER (WHERE ok) AS latency_percentiles,
       percentile_cont(ARRAY[0.5, 0.95]::float8[]) WITHIN GROUP (ORDER BY ttft_ms)
           FILTER (WHERE ok AND stream IS TRUE) AS ttft_percentiles,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY decode_speed) AS median_speed
FROM (
    SELECT {_SHOWN_MODEL} AS model_id, key_id, status_code, stream,
           {_OK} AS ok,
           COALESCE(status_code, 0) >= 400 AND {_NOT_QUEUED} AS failed,
           COALESCE(status_code, 0) >= 400 AND NOT {_NOT_QUEUED} AS queued,
           latency_ms, ttft_ms, prompt_tokens, completion_tokens, cache_read_tokens,
           cost_usd, cost_amount,
           {_DECODE_SPEED} AS decode_speed,
           row_number() OVER (ORDER BY timestamp DESC, cost_usd DESC ROWS UNBOUNDED PRECEDING)
               > {BREAKDOWN_WINDOW} AS beyond
    FROM api_logs
    WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3
    ORDER BY timestamp DESC, cost_usd DESC
    LIMIT {BREAKDOWN_WINDOW + 1}
) newest
GROUP BY beyond, GROUPING SETS ((model_id), (key_id), (status_code), ())
"""


# How a group's requests ended: they add up to its ``requests``.
_COUNTS = ("requests", "ok", "failed", "queued")


def _mean(total: Any, count: Any) -> float | None:
    """``total / count`` in milliseconds, rounded to a tenth; None for no count."""
    return round(float(total) / int(count), 1) if count else None


def _tenth(value: Any) -> float | None:
    """*value* rounded to a tenth, or None."""
    return None if value is None else round(float(value), 1)


def _percentiles(values: Sequence[Any] | None) -> tuple[float | None, float | None]:
    """The median and 95th percentile from a ``percentile_cont`` array, or Nones."""
    if not values:
        return None, None
    return _tenth(values[0]), _tenth(values[1])


def _usage(row: Mapping[str, Any]) -> dict[str, Any]:
    """A group's requests, how they ended, and their tokens and cost."""
    return {
        **{count: int(row[count]) for count in _COUNTS},
        "prompt_tokens": int(row["prompt_tokens"]),
        "completion_tokens": int(row["completion_tokens"]),
        "cached_tokens": int(row["cached_tokens"]),
        "cost_usd": float(row["cost_usd"]),
        # The native ledger amount, exact; ``cost_usd`` stays its USD equivalent.
        "cost_amount": Decimal(row["cost_amount"]),
    }


def _costliest_first(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    """Order entries by cost, then requests, highest first."""
    return (-entry["cost_amount"], -entry["requests"])


def breakdown_of(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The breakdown from the rows of :func:`breakdown_sql`.

    ``requests`` counts the requests it covers: ``ok``, ``failed`` and
    ``queued`` add up to it, and ``capped`` says that the period had more
    than ``window``, :data:`BREAKDOWN_WINDOW`, of which it covers the newest.
    Latencies are over the OK requests that recorded one and times to first
    token over the OK streams: the mean, the median (``p50``) and the 95th
    percentile (``p95``), each None when none did.

    ``models`` has one entry per model shown, with its median latency and
    median output speed (None when no stream of it was long enough to measure);
    ``keys`` one per API key (``key_id``, None for the requests made without
    one); ``failures`` the failed requests' statuses, the commonest first, the
    "model queued" answers not among them. Models and keys are ordered by cost,
    then requests, highest first.
    """
    groups: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    capped = False
    for row in rows:
        if row["beyond"]:
            # The row after the window, counted nowhere: there were more.
            capped = True
            continue
        groups[int(row["grouping_set"])].append(row)
    overall = groups[OVERALL][0] if groups[OVERALL] else None

    models = []
    for row in groups[BY_MODEL]:
        median_latency, _ = _percentiles(row["latency_percentiles"])
        models.append(
            {
                "model_id": row["model_id"],
                **_usage(row),
                "avg_latency_ms": _mean(row["latency_sum"], row["latency_count"]),
                "avg_ttft_ms": _mean(row["ttft_sum"], row["ttft_count"]),
                "p50_latency_ms": median_latency,
                "output_tokens_per_sec": _tenth(row["median_speed"]),
            }
        )
    models.sort(key=lambda model: (*_costliest_first(model), model["model_id"]))

    keys = [{"key_id": row["key_id"], **_usage(row)} for row in groups[BY_KEY]]
    keys.sort(key=lambda key: (*_costliest_first(key), key["key_id"] is None, key["key_id"] or 0))

    failures = sorted(
        (
            {"status_code": int(row["status_code"]), "requests": int(row["failed"])}
            for row in groups[BY_STATUS]
            if row["failed"]
        ),
        key=lambda failure: (-failure["requests"], failure["status_code"]),
    )

    totals = {count: int(overall[count]) if overall else 0 for count in _COUNTS}
    p50_latency, p95_latency = _percentiles(overall["latency_percentiles"] if overall else None)
    p50_ttft, p95_ttft = _percentiles(overall["ttft_percentiles"] if overall else None)
    return {
        **totals,
        "window": BREAKDOWN_WINDOW,
        "capped": capped,
        "avg_latency_ms": _mean(overall["latency_sum"], overall["latency_count"])
        if overall
        else None,
        "avg_ttft_ms": _mean(overall["ttft_sum"], overall["ttft_count"]) if overall else None,
        "p50_latency_ms": p50_latency,
        "p95_latency_ms": p95_latency,
        "p50_ttft_ms": p50_ttft,
        "p95_ttft_ms": p95_ttft,
        "models": models,
        "keys": keys,
        "failures": failures,
    }


async def fetch_breakdown(
    conn: asyncpg.Connection, user_id: str, start: datetime, end: datetime
) -> dict[str, Any] | None:
    """The breakdown of *user_id*'s newest requests in ``[start, end)`` (:func:`breakdown_of`).

    None when its read ran past :data:`BREAKDOWN_STATEMENT_TIMEOUT_SEC` and was
    stopped.
    """
    try:
        async with conn.transaction(readonly=True):
            await conn.execute(_BREAKDOWN_READ_SETTINGS)
            rows = await conn.fetch(breakdown_sql(), user_id, start, end)
    except asyncpg.QueryCanceledError:
        logger.info(
            "user activity breakdown stopped after %gs for user_id=%s; answered without it",
            BREAKDOWN_STATEMENT_TIMEOUT_SEC,
            user_id,
        )
        return None
    return breakdown_of(rows)


def total_of(days: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The figures of *days* (entries of :func:`user_usage_rollup.fetch_usage_days`) summed.

    ``reasoning_tokens`` stays None unless a day reports one, as on a day.
    """
    total: dict[str, Any] = {
        "requests": 0,
        "cost_usd": 0.0,
        "cost_amount": Decimal(0),
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": None,
        "reasoning_tokens_known_requests": 0,
    }
    additive = [figure for figure in total if figure != "reasoning_tokens"]
    for day in days:
        for figure in additive:
            total[figure] += day[figure]
        if day["reasoning_tokens"] is not None:
            total["reasoning_tokens"] = (total["reasoning_tokens"] or 0) + day["reasoning_tokens"]
    return total


async def fetch_previous(
    conn: asyncpg.Connection, user_id: str, first_day: date, last_day: date
) -> dict[str, Any] | None:
    """The totals of *user_id*'s days from *first_day* to *last_day* (:func:`total_of`).

    None when their read ran past :data:`PREVIOUS_STATEMENT_TIMEOUT_SEC` and
    was stopped.
    """
    try:
        async with conn.transaction(readonly=True):
            await conn.execute(_PREVIOUS_READ_SETTINGS)
            days = await user_usage_rollup.fetch_usage_days(conn, user_id, first_day, last_day)
    except asyncpg.QueryCanceledError:
        logger.info(
            "user activity's previous totals stopped after %gs for user_id=%s; "
            "answered without them",
            PREVIOUS_STATEMENT_TIMEOUT_SEC,
            user_id,
        )
        return None
    return total_of(days)


def _day_start(day: date) -> datetime:
    """The UTC midnight that starts *day*."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


async def fetch_activity(
    conn: asyncpg.Connection, user_id: str, days: int, *, today: date | None = None
) -> dict[str, Any]:
    """*user_id*'s activity in the last *days* UTC days, *today* (UTC) the last.

    ``days`` has an entry for every day of the period, a quiet one with zeros
    (:func:`user_usage_rollup.fetch_usage_days`); ``previous`` the totals of
    the as many days before it (:func:`fetch_previous`), or None; and
    ``breakdown`` that of the period's newest requests (:func:`fetch_breakdown`),
    or None. Each is read in a statement of its own, the days first.
    """
    last_day = today or datetime.now(UTC).date()
    first_day = last_day - timedelta(days=days - 1)
    return {
        "days": await user_usage_rollup.fetch_usage_days(conn, user_id, first_day, last_day),
        "previous": await fetch_previous(
            conn, user_id, first_day - timedelta(days=days), first_day - timedelta(days=1)
        ),
        "breakdown": await fetch_breakdown(
            conn, user_id, _day_start(first_day), _day_start(last_day + timedelta(days=1))
        ),
    }
