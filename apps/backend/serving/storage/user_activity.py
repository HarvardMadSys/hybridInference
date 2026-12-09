"""The user dashboard's activity: a period's days, and how its newest requests ended.

``/user/usage/activity`` answers for one account and the last 7 or 30 UTC days
(:data:`PERIOD_DAYS`), today the last, with two reads of its usage:

- its days, from the daily rollup (:func:`user_usage_rollup.fetch_usage_days`):
  the source and the definitions of the dashboard's totals (``/user/usage``),
  so a period's days add up to them;
- a breakdown of its newest requests (:func:`fetch_breakdown`): how they ended
  (OK, failed, or waiting for capacity), their latency and time to first token,
  and the models they asked for.

No rollup holds a status, a latency or a model per user, so the breakdown reads
``api_logs``, the way ``/user/recent-requests`` reads its window: the account's
rows newest first through ``idx_api_logs_user_cost`` (``user_id``,
``timestamp``, ``cost_usd``), never past :data:`BREAKDOWN_WINDOW` of them,
whatever the account's volume. ``capped`` says that the period had more, so a
heavy account's breakdown covers only the latest part of it. A read still
running at :data:`BREAKDOWN_STATEMENT_TIMEOUT_SEC` is stopped and the breakdown
is None: the days are read first, in their own statement, and keep their answer.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import asyncpg

from serving.exceptions import not_model_queued_log_sql
from serving.storage import user_usage_rollup
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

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

# Set for the breakdown, in its read-only transaction: the statement timeout,
# no JIT compilation, and the one plan that keeps the read inside its window,
# as for the Requests page's reads (``_RECENT_REQUESTS_READ_SETTINGS`` in
# ``serving.servers.routers.user_routes``). With sorts and bitmap scans off,
# only ``idx_api_logs_user_cost`` read backwards within the account produces
# the window's order; left to its estimates, the planner may walk the
# timestamp index across every account's rows instead, or read all of the
# account's rows of the period to sort them.
_BREAKDOWN_READ_SETTINGS = (
    f"SET LOCAL statement_timeout = '{int(BREAKDOWN_STATEMENT_TIMEOUT_SEC * 1000)}ms'; "
    "SET LOCAL jit = off; "
    "SET LOCAL enable_sort = off; "
    "SET LOCAL enable_incremental_sort = off; "
    "SET LOCAL enable_bitmapscan = off"
)

# The model a row shows: the one the request asked for, also when automatic
# selection served it with another, as the Requests page shows it.
_SHOWN_MODEL = "COALESCE(metadata->'auto'->>'requested', model_id)"

# A request is OK below 400, or with no status at all (as in the request
# lists). From 400 on it failed, unless the upstream answered "model queued":
# the model waited for capacity and nothing ran, which is counted on its own.
_OK = "COALESCE(status_code, 0) < 400"
_NOT_QUEUED = not_model_queued_log_sql()


def breakdown_sql() -> str:
    """``$1``'s newest :data:`BREAKDOWN_WINDOW` rows in ``[$2, $3)``, by model.

    For each model shown: the requests, how they ended, their tokens and cost,
    and the sums and counts of the latencies and times to first token of the
    OK ones, so that the means of several models can be taken together.
    """
    return f"""
SELECT {_SHOWN_MODEL} AS model_id,
       COUNT(*) AS requests,
       COUNT(*) FILTER (WHERE {_OK}) AS ok,
       COUNT(*) FILTER (WHERE status_code >= 400 AND {_NOT_QUEUED}) AS failed,
       COUNT(*) FILTER (WHERE status_code >= 400 AND NOT {_NOT_QUEUED}) AS queued,
       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
       COALESCE(SUM(cache_read_tokens), 0) AS cached_tokens,
       COALESCE(SUM(cost_usd), 0) AS cost_usd,
       COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS cost_amount,
       COALESCE(SUM(latency_ms) FILTER (WHERE {_OK}), 0) AS latency_sum,
       COUNT(latency_ms) FILTER (WHERE {_OK}) AS latency_count,
       COALESCE(SUM(ttft_ms) FILTER (WHERE {_OK}), 0) AS ttft_sum,
       COUNT(ttft_ms) FILTER (WHERE {_OK}) AS ttft_count
FROM (
    SELECT model_id, metadata, status_code, error, latency_ms, ttft_ms,
           prompt_tokens, completion_tokens, cache_read_tokens, cost_usd, cost_amount
    FROM api_logs
    WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3
    ORDER BY timestamp DESC, cost_usd DESC
    LIMIT {BREAKDOWN_WINDOW}
) newest
GROUP BY 1
"""


# What each model row counts, summed over the models for the whole breakdown.
_COUNTS = ("requests", "ok", "failed", "queued")


def _mean(total: Any, count: Any) -> float | None:
    """``total / count`` in milliseconds, rounded to a tenth; None for no count."""
    return round(float(total) / int(count), 1) if count else None


def breakdown_of(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The breakdown from the rows of :func:`breakdown_sql`.

    ``requests`` counts the requests it covers: ``ok``, ``failed`` and
    ``queued`` add up to it, and ``capped`` says it reached ``window``,
    :data:`BREAKDOWN_WINDOW`. ``avg_latency_ms`` and ``avg_ttft_ms`` are the
    means over the OK requests that recorded one (a time to first token is
    recorded for a stream), None when none did. ``models`` has one entry per
    model shown, the highest cost first, then the most requests.
    """
    rows = list(rows)
    models = sorted(
        (
            {
                "model_id": row["model_id"],
                **{count: int(row[count]) for count in _COUNTS},
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
                "cached_tokens": int(row["cached_tokens"]),
                "cost_usd": float(row["cost_usd"]),
                # The native ledger amount, exact; ``cost_usd`` stays its USD equivalent.
                "cost_amount": Decimal(row["cost_amount"]),
                "avg_latency_ms": _mean(row["latency_sum"], row["latency_count"]),
                "avg_ttft_ms": _mean(row["ttft_sum"], row["ttft_count"]),
            }
            for row in rows
        ),
        key=lambda model: (-model["cost_amount"], -model["requests"], model["model_id"]),
    )
    totals = {count: sum(model[count] for model in models) for count in _COUNTS}
    return {
        **totals,
        "window": BREAKDOWN_WINDOW,
        "capped": totals["requests"] >= BREAKDOWN_WINDOW,
        "avg_latency_ms": _mean(
            sum(row["latency_sum"] for row in rows), sum(row["latency_count"] for row in rows)
        ),
        "avg_ttft_ms": _mean(
            sum(row["ttft_sum"] for row in rows), sum(row["ttft_count"] for row in rows)
        ),
        "models": models,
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


def _day_start(day: date) -> datetime:
    """The UTC midnight that starts *day*."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


async def fetch_activity(
    conn: asyncpg.Connection, user_id: str, days: int, *, today: date | None = None
) -> dict[str, Any]:
    """*user_id*'s activity in the last *days* UTC days, *today* (UTC) the last.

    ``days`` has an entry for every day of the period, a quiet one with zeros
    (:func:`user_usage_rollup.fetch_usage_days`); ``breakdown`` is that of the
    period's newest requests (:func:`fetch_breakdown`), or None.
    """
    last_day = today or datetime.now(UTC).date()
    first_day = last_day - timedelta(days=days - 1)
    return {
        "days": await user_usage_rollup.fetch_usage_days(conn, user_id, first_day, last_day),
        "breakdown": await fetch_breakdown(
            conn, user_id, _day_start(first_day), _day_start(last_day + timedelta(days=1))
        ),
    }
