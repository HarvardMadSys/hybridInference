"""Admin analytics endpoint — aggregated request stats for the admin dashboard."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BeforeValidator

from serving.analytics.geo_demand import floor_hour, get_geo_demand
from serving.analytics.growth import TrendSummary, summarize
from serving.schemas_admin import (
    AdminAnalyticsResponse,
    AdminGrowthResponse,
    AnalyticsBreakdownEntry,
    AnalyticsModelUserEntry,
    AnalyticsModelUsers,
    AnalyticsUserEntry,
    GrowthPoint,
    GrowthTrend,
    SparklineBucket,
)
from serving.servers.deps import (
    get_db_pool,
    verify_admin_access,
)
from serving.servers.routers.admin._common import require_db_pool
from serving.storage import admin_view_results, daily_activity_rollup
from serving.utils.logging import get_logger
from serving.utils.single_flight import SingleFlightCache

if TYPE_CHECKING:
    from decimal import Decimal

logger = get_logger(__name__)

router = APIRouter(prefix="/admin")

GeoDays = Annotated[Literal[7, 14, 30, 90], BeforeValidator(int)]
GrowthDays = Annotated[Literal[30, 60, 90], BeforeValidator(int)]


# Period → (lookback_minutes, bucket_minutes)
_ANALYTICS_PERIODS: dict[str, tuple[int, int]] = {
    "hour": (60, 5),
    "day": (1440, 60),
    "week": (10080, 1440),
    "month": (43200, 1440),
}

# Bounds for the per-model top-users breakdown: at most this many models
# (ranked by user-attributed request volume), each with its busiest users.
_TOP_USERS_MODEL_LIMIT = 20
_TOP_USERS_PER_MODEL = 10

# One view runs two range scans over api_logs, a month of it for "month";
# the tab asks again on every visit, from every administrator. Each summary is
# answered from memory for this long, and concurrent misses share one run. It
# says when it was computed (generated_at). The key holds the erasure
# generation a user's hard delete advances, so no summary from before one --
# naming the deleted user -- is served after it.
_ANALYTICS_TTL_SECONDS = 30.0
_ANALYTICS_CACHE: SingleFlightCache[AdminAnalyticsResponse] = SingleFlightCache(
    _ANALYTICS_TTL_SECONDS, max_entries=16
)


def _breakdown_sql(column: str, top: int) -> str:
    """The *top* values of *column* by requests, and the rest summed as ``others``.

    ``others`` is sorted among them by its own count, and absent when nothing
    is left.
    """
    return f"""
        SELECT CASE WHEN rank <= {top} THEN name ELSE 'others' END AS name,
               SUM(req_count) AS req_count,
               SUM(req_count)::float / SUM(SUM(req_count)) OVER () AS fraction
        FROM (
            SELECT {column} AS name,
                   SUM(req_count) AS req_count,
                   ROW_NUMBER() OVER (ORDER BY SUM(req_count) DESC, {column}) AS rank
            FROM grouped
            GROUP BY {column}
        ) ranked
        GROUP BY LEAST(rank, {top} + 1), 1
    """


#: A user's display label: the email, else the login name of an account created
#: without one, else the id of a deleted account.
_EMAIL_SQL = "COALESCE(u.email, u.login_name, a.user_id)"

# Everything but the sparkline, from one scan of the window (``grouped``), in
# one row; the lists are JSON, ordered. $1: the window's minutes; $2, $3: the
# limits above. Equal counts are ordered by name, so that a view does not
# change between two runs.
#
# - Averages: AVG() semantics over the requests that have the value. It is NULL
#   for non-chat requests (embeddings, raw completions), so the averages cover
#   chat requests only and are NULL when the period has none.
# - per_user and accounts hold signed-in requests only.
# - Tokens = prompt + completion (total_tokens is only populated when the
#   provider returns it, so SUM(total_tokens) would undercount). The breakdown
#   splits that into prefill (prompt), the part of prefill served from the
#   prompt cache (cache_read, a subset of prompt), and output (completion,
#   reasoning included).
_SUMMARY_SQL = f"""
WITH grouped AS MATERIALIZED (
    SELECT model_id, provider, user_id,
           COUNT(*) AS req_count,
           COALESCE(SUM(prompt_tokens), 0) AS prompt_token_count,
           COALESCE(SUM(cache_read_tokens), 0) AS cache_read_token_count,
           COALESCE(SUM(completion_tokens), 0) AS completion_token_count,
           SUM(num_turns) AS turns, COUNT(num_turns) AS with_turns,
           SUM(num_user_turns) AS user_turns, COUNT(num_user_turns) AS with_user_turns
    FROM api_logs
    WHERE timestamp >= NOW() - ($1 * interval '1 minute')
    GROUP BY model_id, provider, user_id
),
per_user AS MATERIALIZED (
    SELECT model_id, user_id,
           SUM(req_count) AS req_count,
           SUM(prompt_token_count + completion_token_count) AS token_count,
           SUM(prompt_token_count) AS prompt_token_count,
           SUM(cache_read_token_count) AS cache_read_token_count,
           SUM(completion_token_count) AS completion_token_count
    FROM grouped
    WHERE user_id IS NOT NULL
    GROUP BY model_id, user_id
),
accounts AS MATERIALIZED (
    SELECT user_id, SUM(req_count) AS req_count FROM per_user GROUP BY user_id
),
top_users AS (
    SELECT a.user_id, {_EMAIL_SQL} AS email, a.req_count,
           a.req_count::float / SUM(a.req_count) OVER () AS fraction
    FROM accounts a LEFT JOIN users u ON u.id = a.user_id
    ORDER BY a.req_count DESC, a.user_id
    LIMIT 10
),
top_models AS (
    SELECT model_id,
           SUM(req_count) AS model_req_count,
           SUM(token_count) AS model_token_count,
           SUM(prompt_token_count) AS model_prompt_token_count,
           SUM(cache_read_token_count) AS model_cache_read_token_count,
           SUM(completion_token_count) AS model_completion_token_count
    FROM per_user
    GROUP BY model_id
    ORDER BY model_req_count DESC, model_id
    LIMIT $2
),
ranked_users AS (
    SELECT *, ROW_NUMBER() OVER (
               PARTITION BY model_id ORDER BY req_count DESC, token_count DESC, user_id
           ) AS rank
    FROM per_user JOIN top_models USING (model_id)
),
model_users AS (
    SELECT a.*, {_EMAIL_SQL} AS email
    FROM ranked_users a LEFT JOIN users u ON u.id = a.user_id
    WHERE a.rank <= $3
),
by_model AS ({_breakdown_sql("model_id", 5)}),
by_provider AS ({_breakdown_sql("provider", 4)})
SELECT
    (SELECT COUNT(*) FROM accounts) AS active_users,
    (SELECT SUM(turns) / NULLIF(SUM(with_turns), 0) FROM grouped) AS avg_turns,
    (SELECT SUM(user_turns) / NULLIF(SUM(with_user_turns), 0) FROM grouped) AS avg_user_turns,
    (SELECT COALESCE(json_agg(t ORDER BY req_count DESC, user_id), '[]')
     FROM top_users t) AS top_users,
    (SELECT COALESCE(json_agg(m ORDER BY req_count DESC, name), '[]')
     FROM by_model m) AS by_model,
    (SELECT COALESCE(json_agg(p ORDER BY req_count DESC, name), '[]')
     FROM by_provider p) AS by_provider,
    (SELECT COALESCE(json_agg(u ORDER BY model_req_count DESC, model_id, rank), '[]')
     FROM model_users u) AS by_model_top_users
"""


def _as_float(value: Decimal | None) -> float | None:
    """A numeric average as the response has it; None stays None."""
    return float(value) if value is not None else None


@router.get("/analytics/geo")
async def admin_get_geo_analytics(
    days: GeoDays = 14,
    _admin_id: str = Depends(verify_admin_access),
    pool=Depends(get_db_pool),
) -> dict:
    """Return hourly aggregate network-origin demand for the admin globe."""
    pool = require_db_pool(pool)

    # Cache only complete hours; including the partial current hour would freeze
    # an early snapshot until the one-hour cache entry expires.
    end = floor_hour(datetime.now(UTC))
    start = end - timedelta(days=days)

    return await get_geo_demand(pool, start, end)


def _as_trend(summary: TrendSummary) -> GrowthTrend:
    """Map the pure trend dataclass onto its response schema."""
    return GrowthTrend(
        slope_per_day=summary.slope_per_day,
        recent_avg=summary.recent_avg,
        previous_avg=summary.previous_avg,
        change_pct=summary.change_pct,
        compare_days=summary.compare_days,
    )


@router.get("/analytics/growth", response_model=AdminGrowthResponse)
async def admin_get_growth_analytics(
    days: GrowthDays = 30,
    _admin_id: str = Depends(verify_admin_access),
    pool=Depends(get_db_pool),
) -> AdminGrowthResponse:
    """Return the daily DAU / token series and its fitted growth slope.

    Scoped to whole UTC days and independent of the overview's period selector:
    a slope over daily buckets needs a range measured in weeks, not the hour or
    day the rest of the tab looks at. Completed days are read from the daily
    rollup in :mod:`serving.storage.daily_activity_rollup`; today is counted live.
    """
    pool = require_db_pool(pool)

    # ``end_day`` is today, still filling, and included.
    end_day = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start_day = end_day - timedelta(days=days - 1)

    async with pool.acquire() as conn:
        days_rows = await daily_activity_rollup.load_days(conn, start_day.date(), end_day.date())

    points = [
        GrowthPoint(
            day=datetime.combine(row["day"], datetime.min.time(), tzinfo=UTC),
            active_users=row["active_users"],
            new_users=row["new_users"],
            tokens=row["tokens"],
            requests=row["requests"],
            partial=row["day"] == end_day.date(),
        )
        for row in days_rows
    ]

    complete = [p for p in points if not p.partial]
    return AdminGrowthResponse(
        days=days,
        points=points,
        users_trend=_as_trend(summarize([float(p.active_users) for p in complete])),
        tokens_trend=_as_trend(summarize([float(p.tokens) for p in complete])),
        generated_at=datetime.now(UTC),
    )


@router.get("/analytics", response_model=AdminAnalyticsResponse)
async def admin_get_analytics(
    period: Literal["hour", "day", "week", "month"] = "day",
    _admin_id: str = Depends(verify_admin_access),
    pool=Depends(get_db_pool),
) -> AdminAnalyticsResponse:
    """Return analytics summary for the admin analytics tab.

    Served from a short shared cache (:data:`_ANALYTICS_TTL_SECONDS`): one
    computation per database, period and erasure generation at a time.
    """
    pool = require_db_pool(pool)

    try:
        generation = await admin_view_results.generation(pool)
    except Exception as exc:
        # Without the generation a cached summary could outlive a hard delete:
        # compute this one afresh.
        logger.warning(f"admin analytics: erasure generation unreadable, not cached: {exc!r}")
        return await _load_analytics(pool, period)
    return await _ANALYTICS_CACHE.get(
        (pool, period, generation), lambda: _load_analytics(pool, period)
    )


async def _load_analytics(pool, period: str) -> AdminAnalyticsResponse:
    """Compute the analytics summary for *period* from ``api_logs``."""
    lookback_minutes, bucket_minutes = _ANALYTICS_PERIODS[period]

    # Acquire ONE connection and run both queries sequentially. A connection
    # each can starve the pool when two admin analytics requests arrive
    # concurrently (pool max_size is small).
    async with pool.acquire() as conn:
        summary = await conn.fetchrow(
            _SUMMARY_SQL, lookback_minutes, _TOP_USERS_MODEL_LIMIT, _TOP_USERS_PER_MODEL
        )

        # Sparkline: align with the date_trunc + generate_series pattern used by
        # /admin/request-metrics so admin chart bucket boundaries are consistent.
        sparkline_rows = await conn.fetch(
            """
            WITH config AS (
                SELECT ($2::int * 60) AS bucket_seconds
            ),
            bounds AS (
                SELECT
                    date_trunc('minute', NOW()) AS end_time,
                    date_trunc('minute', NOW())
                        - ($1::int * interval '1 minute') AS start_time,
                    to_timestamp(
                        floor(
                            extract(
                                epoch FROM date_trunc('minute', NOW())
                                    - ($1::int * interval '1 minute')
                            ) / config.bucket_seconds
                        ) * config.bucket_seconds
                    ) AS aligned_start
                FROM config
            ),
            series AS (
                SELECT generate_series(
                    (SELECT aligned_start FROM bounds),
                    (SELECT end_time FROM bounds),
                    $2::int * interval '1 minute'
                ) AS bucket_start
            ),
            bucketed_logs AS (
                SELECT
                    to_timestamp(
                        floor(extract(epoch from timestamp) / ($2::int * 60))
                        * ($2::int * 60)
                    ) AS bucket_start,
                    COUNT(*) AS request_count
                FROM api_logs, bounds
                WHERE timestamp >= bounds.start_time
                  AND timestamp <= bounds.end_time
                GROUP BY 1
            )
            SELECT
                series.bucket_start,
                COALESCE(bucketed_logs.request_count, 0) AS request_count
            FROM series
            LEFT JOIN bucketed_logs
              ON bucketed_logs.bucket_start = series.bucket_start
            ORDER BY series.bucket_start ASC
            """,
            lookback_minutes,
            bucket_minutes,
        )

    # Group the flat per-(model, user) rows into one entry per model. Rows arrive
    # ordered by model_req_count DESC, so dict insertion order preserves the
    # model ranking (model_id is TEXT NOT NULL, so no null-key fallback needed).
    by_model_top_users_map: dict[str, AnalyticsModelUsers] = {}
    for row in json.loads(summary["by_model_top_users"]):
        model = str(row["model_id"])
        entry = by_model_top_users_map.get(model)
        if entry is None:
            entry = AnalyticsModelUsers(
                model=model,
                requests=int(row["model_req_count"]),
                tokens=int(row["model_token_count"]),
                prompt_tokens=int(row["model_prompt_token_count"]),
                cache_read_tokens=int(row["model_cache_read_token_count"]),
                completion_tokens=int(row["model_completion_token_count"]),
                users=[],
            )
            by_model_top_users_map[model] = entry
        entry.users.append(
            AnalyticsModelUserEntry(
                email=str(row["email"]),
                user_id=str(row["user_id"]),
                requests=int(row["req_count"]),
                tokens=int(row["token_count"]),
                prompt_tokens=int(row["prompt_token_count"]),
                cache_read_tokens=int(row["cache_read_token_count"]),
                completion_tokens=int(row["completion_token_count"]),
            )
        )

    return AdminAnalyticsResponse(
        period=period,
        active_users=int(summary["active_users"]),
        avg_turns=_as_float(summary["avg_turns"]),
        avg_user_turns=_as_float(summary["avg_user_turns"]),
        sparkline=[
            SparklineBucket(
                start_time=row["bucket_start"],
                request_count=int(row["request_count"] or 0),
            )
            for row in sparkline_rows
        ],
        top_users=[
            AnalyticsUserEntry(
                email=str(row["email"]),
                user_id=str(row["user_id"]),
                requests=int(row["req_count"]),
                fraction=float(row["fraction"]),
            )
            for row in json.loads(summary["top_users"])
        ],
        by_model=[
            AnalyticsBreakdownEntry(
                name=str(row["name"]) if row["name"] else "unknown",
                requests=int(row["req_count"]),
                fraction=float(row["fraction"]),
            )
            for row in json.loads(summary["by_model"])
        ],
        by_provider=[
            AnalyticsBreakdownEntry(
                name=str(row["name"]) if row["name"] else "unknown",
                requests=int(row["req_count"]),
                fraction=float(row["fraction"]),
            )
            for row in json.loads(summary["by_provider"])
        ],
        by_model_top_users=list(by_model_top_users_map.values()),
        generated_at=datetime.now(UTC),
    )
