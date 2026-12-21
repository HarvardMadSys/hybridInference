"""Admin per-request and per-route metrics endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Generic, TypeVar

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ValidationError

from serving.accounting_api import primary_amounts
from serving.schemas_admin import (
    AdminClearErrorRequestsResponse,
    AdminMetricDistribution,
    AdminPerformanceMetricsResponse,
    AdminPerformanceMetricsWindow,
    AdminRecentRequestContentResponse,
    AdminRecentRequestItem,
    AdminRecentRequestsResponse,
    AdminRequestMetricsBucket,
    AdminRequestMetricsResponse,
    AdminRequestMetricsWindow,
    AdminRequestOffloadGroup,
    AdminRequestOffloadsResponse,
    AdminRequestPerfBreakdownResponse,
    AdminRequestPerfDistribution,
    AdminRequestPerfGroup,
    AdminRequestPerfTrendBucket,
    AdminRequestPerfTrendResponse,
    AdminRequestPerfTrendSeries,
    AdminTtftScatterModel,
    AdminTtftScatterPoint,
    AdminTtftScatterResponse,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_db_logger,
    get_log_store,
    get_operational_store,
    verify_admin_access,
)
from serving.servers.routers.admin import request_volume
from serving.servers.routers.admin._common import (
    REQUEST_OUTCOME_FILTERS,
    _build_histogram,
    _escape_ilike_substring_term,
    _round_or_none,
    request_source_is_batch,
    resolve_request_outcome_filter,
    resolve_request_source_filter,
)
from serving.servers.routers.admin._refreshing_cache import RefreshingResult
from serving.storage import account_rows, admin_view_results, perf_metrics_index
from serving.storage.pools import DatabaseBusyError
from serving.storage.utils import coerce_json_object
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from serving.audit import AuditActor

router = APIRouter(prefix="/admin")
logger = get_logger(__name__)


REQUEST_METRIC_WINDOWS: tuple[tuple[str, str, int, int], ...] = (
    ("1h", "Last 1 hour", 60, 5),
    ("1d", "Last 1 day", 1440, 60),
    ("1w", "Last 1 week", 10080, 360),
    ("1mo", "Last 1 month", 43200, 1440),
)


# Inner edges for histogram buckets, passed to width_bucket(x, ARRAY[...]).
# With N = len(edges), width_bucket returns bucket 0 for x < edges[0]
# (underflow; ignored here because these metrics are never negative),
# buckets 1..N-1 for bounded ranges [edges[k-1], edges[k]), and bucket N
# for the final open-ended overflow bucket [edges[-1], +inf).
_TOKEN_HISTOGRAM_EDGES: tuple[float, ...] = (0, 32, 128, 512, 2048, 8192, 32768, 131072)
_LATENCY_HISTOGRAM_EDGES: tuple[float, ...] = (0, 50, 100, 250, 500, 1000, 2500, 5000, 10000)
_THROUGHPUT_HISTOGRAM_EDGES: tuple[float, ...] = (0, 5, 10, 25, 50, 100, 250, 500, 1000)

# Exact percentiles over a month of logs, and the newest scatter points of each
# series over 90 days, take seconds to minutes on a production-sized api_logs
# and need not be fresher than a few minutes; each view shows when its numbers
# were computed. So both are computed in the background, kept in memory and in
# the database, and served from there (see ``_refreshing_cache``;
# ``PERFORMANCE_METRICS`` and ``TTFT_SCATTER`` follow their loaders below).
_PERFORMANCE_CACHE_FRESH_SECONDS = 300.0
# How long a request finding no result at all waits for the first: below the
# console proxy's 30 s timeout. After it the console polls.
_PERFORMANCE_FIRST_WAIT_SECONDS = 20.0
# How long after a failed computation a stale result is served without trying
# again (an explicit refresh always tries): the console's polling then ends
# with the failure reported, and a failing query is not rerun on every poll.
_PERFORMANCE_RETRY_SECONDS = 120.0


def _distribution_from_row(
    row: Any,
    prefix: str,
    edges: tuple[float, ...],
    bucket_counts: dict[int, int],
) -> AdminMetricDistribution:
    """Build a distribution from a stats row + histogram counts dict."""
    percentiles = row[f"{prefix}_percentiles"] or ()
    p50, p90, p95, p99 = (*percentiles, None, None, None, None)[:4]
    return AdminMetricDistribution(
        count=int(row[f"{prefix}_count"] or 0),
        mean=_round_or_none(row[f"{prefix}_mean"]),
        min=_round_or_none(row[f"{prefix}_min"]),
        max=_round_or_none(row[f"{prefix}_max"]),
        p50=_round_or_none(p50),
        p90=_round_or_none(p90),
        p95=_round_or_none(p95),
        p99=_round_or_none(p99),
        histogram=_build_histogram(edges, bucket_counts),
    )


# Shared CTE prefix used by both the stats query and the histogram query for
# each window. Defining it once keeps the row filter / throughput derivation in sync
# so the "histogram sums to count" invariant cannot drift.
_PERF_METRICS_CTE = f"""
WITH base AS (
    SELECT
        prompt_tokens,
        completion_tokens,
        ttft_ms,
        latency_ms,
        stream
    FROM api_logs
    WHERE timestamp >= NOW() - ($1::int * interval '1 minute')
      -- Successful requests less embeddings, verbatim the covering index's
      -- predicate so these statements run as index-only scans over it.
      AND {perf_metrics_index.ROW_FILTER}
),
derived AS (
    SELECT
        prompt_tokens,
        completion_tokens,
        CASE
            WHEN stream = TRUE AND ttft_ms IS NOT NULL
                THEN ttft_ms::float
        END AS ttft_ms,
        CASE
            WHEN stream = TRUE
                AND ttft_ms IS NOT NULL
                AND completion_tokens IS NOT NULL
                AND completion_tokens > 1
                AND latency_ms IS NOT NULL
                AND latency_ms > ttft_ms
                THEN (completion_tokens - 1)::float * 1000.0
                     / NULLIF(latency_ms - ttft_ms, 0)
        END AS throughput_tps
    FROM base
)
"""


_DECODE_MIN_WINDOW_MS = 2000
_DECODE_MIN_TOKENS = 8


def _decode_throughput_tps(
    stream: bool | None,
    latency_ms: int | None,
    ttft_ms: int | None,
    completion_tokens: int | None,
) -> float | None:
    """Output-token throughput (tok/s) over the decode phase, or None if undefined.

    Matches the convention used by /admin/performance-metrics: first token is
    delivered at ttft_ms, so the decode phase produces (completion_tokens - 1)
    tokens during (latency_ms - ttft_ms). Streaming-only; needs >1 output token.

    Additionally returns None when the decode window is shorter than
    `_DECODE_MIN_WINDOW_MS` (2000 ms) or fewer than `_DECODE_MIN_TOKENS` (8)
    completion tokens were produced. Sub-2-second decode windows and very short
    streams produce noise-dominated throughput numbers (e.g. ~100k tok/s) when
    upstream SSE is buffered or the response collapses to ~0-1 ms of decode
    time, so we render those rows as undefined rather than displaying
    physically implausible values.
    """
    if stream is not True:
        return None
    if ttft_ms is None or ttft_ms <= 0:
        return None
    if latency_ms is None or latency_ms <= ttft_ms:
        return None
    if completion_tokens is None or completion_tokens <= 1:
        return None
    if latency_ms - ttft_ms < _DECODE_MIN_WINDOW_MS:
        return None
    if completion_tokens < _DECODE_MIN_TOKENS:
        return None
    return (completion_tokens - 1) / ((latency_ms - ttft_ms) / 1000.0)


# SQL twin of :func:`_decode_throughput_tps` over an ``api_logs l`` row, for
# aggregate queries that must agree with the per-row Decode column. The
# thresholds are interpolated from the same constants so the two can't drift.
# The streaming guard is left to the caller's row filter (``l.stream = TRUE``),
# and ``_DECODE_MIN_TOKENS`` (> 1) subsumes the helper's "more than one output
# token" check.
_DECODE_THROUGHPUT_SQL = f"""
                    CASE
                        WHEN l.ttft_ms IS NOT NULL AND l.ttft_ms > 0
                            AND l.latency_ms IS NOT NULL
                            AND l.latency_ms - l.ttft_ms >= {_DECODE_MIN_WINDOW_MS}
                            AND l.completion_tokens IS NOT NULL
                            AND l.completion_tokens >= {_DECODE_MIN_TOKENS}
                            THEN (l.completion_tokens - 1)::float * 1000.0
                                 / (l.latency_ms - l.ttft_ms)
                    END""".strip()

# Cap on (model, endpoint) pairs returned by the per-route summary. Well above
# any realistic route count, so it only guards against a pathological spread of
# historical endpoint labels blowing up the payload.
_PERF_BREAKDOWN_MAX_GROUPS = 100

# The per-route summary computes exact percentiles over every matching row, and
# the group cap above applies only after aggregation, so it saves no scan work.
# The panel behind it refetches on each settled filter change and on Refresh,
# and an admin can pick a 90-day lookback. Cache per filter tuple for a few
# seconds and serialize misses, so a burst of filter edits — or a second admin
# on the same tab — cannot pile overlapping month-scale scans onto the pool.
# Same reasoning as PERFORMANCE_METRICS; keyed because this view is
# parameterized rather than fixed-window. Queued misses for *different* filters
# still run once the lock frees (the query cannot be cancelled server-side),
# but at most one runs at a time.
_PERF_BREAKDOWN_CACHE_TTL_SECONDS = 20.0
# Bound on distinct filter tuples kept. A session of filter edits walks through
# many keys, and each entry holds only a small summary.
_PERF_BREAKDOWN_CACHE_MAX_ENTRIES = 32
# (pool id, days, user_id, session_id, model_id, request_type, source, batch_id,
# hours)
_PerfBreakdownKey = tuple[
    int, int, str | None, str | None, str | None, str | None, str | None, str | None, int | None
]
_PERF_BREAKDOWN_CACHE: dict[_PerfBreakdownKey, tuple[float, AdminRequestPerfBreakdownResponse]] = {}
_PERF_BREAKDOWN_LOCK: asyncio.Lock | None = None
_PERF_BREAKDOWN_LOCK_LOOP: asyncio.AbstractEventLoop | None = None

# The trend view scans the same rows as the breakdown, bucketed, so it gets the
# same treatment: its own keyed cache, sharing the TTL, entry cap and lock (one
# heavy scan at a time across both views is exactly the bound that matters).
# (pool id, days, user_id, session_id, model_id, request_type, source, batch_id,
# served_model, served_endpoint, hours)
_PerfTrendKey = tuple[
    int,
    int,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
    int | None,
]
_PERF_TREND_CACHE: dict[_PerfTrendKey, tuple[float, AdminRequestPerfTrendResponse]] = {}

# Bucket width per lookback, mirroring REQUEST_METRIC_WINDOWS: a day of hourly
# buckets is the case this view was built for, and longer windows coarsen rather
# than return hundreds of points nobody can read on a sparkline.
_TREND_BUCKET_MINUTES: tuple[tuple[int, int], ...] = ((1, 60), (7, 360), (30, 1440), (90, 1440))
# The same for a sub-day ``hours`` window, keyed by its upper bound in hours: an
# hour in 5-minute buckets and six in 15-minute ones keep roughly the dozen to
# two dozen points a day of hourly buckets has, so a short spike is not averaged
# into one bar.
_TREND_BUCKET_MINUTES_BY_HOURS: tuple[tuple[int, int], ...] = ((1, 5), (6, 15), (24, 60))
# Upper bound on ``hours``: a longer window is ``days``.
_PERF_MAX_HOURS = 24
# Fewer series than the flat table: each carries a full bucket grid, and a chart
# with more lines than this is unreadable anyway. The cap only bites on an
# unselected request — asking for one route (served_model / served_endpoint)
# returns it whether or not it is among the busiest, so every row the summary
# offers can be opened even though the summary lists up to
# _PERF_BREAKDOWN_MAX_GROUPS of them.
_PERF_TREND_MAX_SERIES = 12

# The offload summary scans the same window as the breakdown, grouped by served
# route and offload reason, so it gets the same treatment: its own keyed cache,
# sharing the TTL, entry cap and lock. The key has the breakdown's shape.
_OFFLOAD_SUMMARY_CACHE: dict[_PerfBreakdownKey, tuple[float, AdminRequestOffloadsResponse]] = {}
# Only models with an offload route produce offloaded requests, so a window
# rarely has more than a few groups; the cap bounds the payload regardless, and
# keeps the busiest.
_OFFLOAD_SUMMARY_MAX_GROUPS = 100

# The Recent Requests total is a COUNT(*) over the whole lookback. Under a filter
# that has to read each row (an outcome, a request type) that is every row of a
# week or more, and on a large table it took longer than the console waits for a
# response -- while the page it was holding up takes milliseconds. So the count
# gets this long, side by side with the page; past it, Postgres cancels it and the
# list goes out with a lower bound and ``has_more`` instead of a total.
_RECENT_REQUESTS_COUNT_BUDGET_MS = 3000
# One account's page, read newest first through the account's own rows
# (``account_id`` with nothing but a time range beside it): it reads at most
# ``offset + limit + 1`` of them, so this is a backstop. Past it the list answers
# a 503, as the user Requests page does, rather than holding a pool connection
# for the general pool's minute.
_ACCOUNT_PAGE_STATEMENT_TIMEOUT_MS = 5000
_ACCOUNT_PAGE_READ_SETTINGS = (
    f"SET LOCAL statement_timeout = '{_ACCOUNT_PAGE_STATEMENT_TIMEOUT_MS}ms'; "
    f"{account_rows.NEWEST_FIRST_READ_SETTINGS}"
)
# Totals per filter tuple, so paging through one filtered list counts it once.
# A count that ran past the budget is cached as None: it would again on the next
# page. Longer-lived than the summaries above because paging is slower than
# editing a filter, and a total a minute old is still the right order of size.
# Same entry cap as the caches above.
_RECENT_REQUESTS_COUNT_TTL_SECONDS = 60.0
# (pool id, COUNT statement, its bind params)
_RecentRequestsCountKey = tuple[int, str, tuple[Any, ...]]
_RECENT_REQUESTS_COUNT_CACHE: dict[_RecentRequestsCountKey, tuple[float, tuple[int | None]]] = {}


def _perf_breakdown_lock() -> asyncio.Lock:
    """Return a lock bound to the active event loop for breakdown cache misses."""
    global _PERF_BREAKDOWN_LOCK, _PERF_BREAKDOWN_LOCK_LOOP

    loop = asyncio.get_running_loop()
    if _PERF_BREAKDOWN_LOCK is None or _PERF_BREAKDOWN_LOCK_LOOP is not loop:
        _PERF_BREAKDOWN_LOCK = asyncio.Lock()
        _PERF_BREAKDOWN_LOCK_LOOP = loop
    return _PERF_BREAKDOWN_LOCK


def _perf_cache_get(
    cache: dict[Any, tuple[float, Any]],
    key: Any,
    ttl_seconds: float = _PERF_BREAKDOWN_CACHE_TTL_SECONDS,
) -> Any | None:
    """Return a still-fresh cached value for *key*, dropping it once stale."""
    entry = cache.get(key)
    if entry is None:
        return None
    cached_at, response = entry
    if time.monotonic() - cached_at >= ttl_seconds:
        cache.pop(key, None)
        return None
    return response


def _perf_cache_put(cache: dict[Any, tuple[float, Any]], key: Any, response: Any) -> None:
    """Cache *response* under *key*, evicting the oldest entries past the cap."""
    # Re-insert rather than assign so the key moves to the end: dicts preserve
    # insertion order, which is what makes "pop the first key" evict the oldest.
    cache.pop(key, None)
    cache[key] = (time.monotonic(), response)
    while len(cache) > _PERF_BREAKDOWN_CACHE_MAX_ENTRIES:
        cache.pop(next(iter(cache)))


def _perf_distribution_from_row(row: Any, prefix: str) -> AdminRequestPerfDistribution:
    """Build a mean/P10/median/P90 summary from a ``{prefix}_*`` aggregate row."""
    percentiles = row[f"{prefix}_percentiles"] or ()
    p10, p50, p90 = (*percentiles, None, None, None)[:3]
    return AdminRequestPerfDistribution(
        count=int(row[f"{prefix}_count"] or 0),
        mean=_round_or_none(row[f"{prefix}_mean"]),
        p10=_round_or_none(p10),
        p50=_round_or_none(p50),
        p90=_round_or_none(p90),
    )


@router.get("/request-metrics", response_model=AdminRequestMetricsResponse)
async def admin_get_request_metrics(
    source: str | None = None,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> AdminRequestMetricsResponse:
    """Return request count trends for admin dashboard lookback windows.

    ``source`` narrows the counts as it narrows the request list:
    ``"interactive"`` for the requests callers made directly, ``"batch"`` for
    those the batch worker ran, ``"all"`` (or omission) for both, as before; any
    other value is a 422. Whatever it is, every bucket and window also reports
    the batch worker's requests in it (``batch_request_count`` /
    ``batch_requests``) and how many of them failed, so a chart of the
    interactive counts can stack them on top. A row whose error starts with
    ``UpstreamModelQueued:`` is left out of every count: the model was waiting
    for capacity and nothing ran. The request list still shows that row.

    Client disconnects — the caller hung up mid-stream — are counted in their own
    ``client_disconnect_*`` field and excluded from ``error_*``. They are split
    out rather than folded into the error counts because they are client
    behavior, not a service fault: an hour of abandoned streams otherwise reads
    as an hour of outage.

    A disconnect is status 499 *and* the ``terminal_state`` the cancellation
    path records, never the status on its own — an upstream that answers 499 is
    a real failure and has to stay in ``error_*``. See
    ``_common.client_disconnect_sql`` for the full reasoning.

    Completed hours come from the hourly rollup; only the newest hours and the
    part of each window before its first whole hour are counted from
    ``api_logs`` per load. See :mod:`.request_volume`.
    """
    # Validated (a 422) before any work, as the list validates it.
    resolve_request_source_filter(source)
    source = source or "all"
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    per_window = await request_volume.load_window_buckets(
        db_logger.pool,
        [
            (window_minutes, bucket_minutes)
            for *_, window_minutes, bucket_minutes in REQUEST_METRIC_WINDOWS
        ],
    )

    windows: list[AdminRequestMetricsWindow] = []
    for (key, label, window_minutes, bucket_minutes), bars in zip(
        REQUEST_METRIC_WINDOWS, per_window, strict=True
    ):
        total = request_volume.VolumeCounts()
        buckets: list[AdminRequestMetricsBucket] = []
        for start_time, counts in bars:
            total.add(counts)
            shown = counts.of_source(source)
            buckets.append(
                AdminRequestMetricsBucket(
                    start_time=start_time,
                    request_count=shown.request_count,
                    success_count=shown.success_count,
                    error_count=shown.error_count,
                    client_disconnect_count=shown.client_disconnect_count,
                    avg_latency_ms=shown.avg_latency_ms,
                    batch_request_count=counts.batch_request_count,
                    batch_error_count=counts.batch_error_count,
                )
            )
        shown = total.of_source(source)
        windows.append(
            AdminRequestMetricsWindow(
                key=key,
                label=label,
                window_minutes=window_minutes,
                bucket_minutes=bucket_minutes,
                total_requests=shown.request_count,
                success_requests=shown.success_count,
                error_requests=shown.error_count,
                client_disconnect_requests=shown.client_disconnect_count,
                avg_latency_ms=shown.avg_latency_ms,
                batch_requests=total.batch_request_count,
                batch_error_requests=total.batch_error_count,
                buckets=buckets,
            )
        )

    return AdminRequestMetricsResponse(
        generated_at=datetime.now(UTC),
        source=source,
        windows=windows,
    )


async def _load_performance_metrics(db_logger) -> AdminPerformanceMetricsResponse:
    """Return prompt/response length and latency distributions per lookback window.

    For each window, computes percentiles (p50/p90/p95/p99), mean/min/max, count,
    and a small histogram for:

    - prompt_tokens (over rows where prompt_tokens > 0)
    - completion_tokens (over rows where completion_tokens > 0)
    - ttft_ms (over streaming rows with ttft_ms NOT NULL)
    - throughput_tps (over streaming rows with completion_tokens > 1, derived from
      (completion_tokens - 1) * 1000 / (latency_ms - ttft_ms); requires
      latency_ms > ttft_ms — non-positive decode time clamped to NULL)

    Only successful requests (status_code 200-399) are included.
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    token_edges = list(_TOKEN_HISTOGRAM_EDGES)
    latency_edges = list(_LATENCY_HISTOGRAM_EDGES)
    throughput_edges = list(_THROUGHPUT_HISTOGRAM_EDGES)

    windows: list[AdminPerformanceMetricsWindow] = []
    async with db_logger.pool.acquire() as conn:
        for key, label, window_minutes, _bucket_minutes in REQUEST_METRIC_WINDOWS:
            # The count and the histogram read one snapshot, and one NOW(): read
            # in two, a row committed between them lands in a bucket but not in
            # the count, and the histogram no longer sums to it.
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                # Aggregate stats — one row, one query per window.
                stats_row = await conn.fetchrow(
                    _PERF_METRICS_CTE
                    + """
                    SELECT
                        COUNT(*) FILTER (
                            WHERE prompt_tokens IS NOT NULL AND prompt_tokens > 0
                        ) AS pt_count,
                        AVG(prompt_tokens) FILTER (
                            WHERE prompt_tokens IS NOT NULL AND prompt_tokens > 0
                        ) AS pt_mean,
                        MIN(prompt_tokens) FILTER (
                            WHERE prompt_tokens IS NOT NULL AND prompt_tokens > 0
                        ) AS pt_min,
                        MAX(prompt_tokens) FILTER (
                            WHERE prompt_tokens IS NOT NULL AND prompt_tokens > 0
                        ) AS pt_max,
                        percentile_cont(ARRAY[0.5, 0.9, 0.95, 0.99]::float8[])
                            WITHIN GROUP (ORDER BY prompt_tokens)
                            FILTER (WHERE prompt_tokens IS NOT NULL AND prompt_tokens > 0)
                            AS pt_percentiles,

                        COUNT(*) FILTER (
                            WHERE completion_tokens IS NOT NULL AND completion_tokens > 0
                        ) AS ct_count,
                        AVG(completion_tokens) FILTER (
                            WHERE completion_tokens IS NOT NULL AND completion_tokens > 0
                        ) AS ct_mean,
                        MIN(completion_tokens) FILTER (
                            WHERE completion_tokens IS NOT NULL AND completion_tokens > 0
                        ) AS ct_min,
                        MAX(completion_tokens) FILTER (
                            WHERE completion_tokens IS NOT NULL AND completion_tokens > 0
                        ) AS ct_max,
                        percentile_cont(ARRAY[0.5, 0.9, 0.95, 0.99]::float8[])
                            WITHIN GROUP (ORDER BY completion_tokens)
                            FILTER (WHERE completion_tokens IS NOT NULL AND completion_tokens > 0)
                            AS ct_percentiles,

                        COUNT(*) FILTER (WHERE ttft_ms IS NOT NULL) AS tt_count,
                        AVG(ttft_ms) FILTER (WHERE ttft_ms IS NOT NULL) AS tt_mean,
                        MIN(ttft_ms) FILTER (WHERE ttft_ms IS NOT NULL) AS tt_min,
                        MAX(ttft_ms) FILTER (WHERE ttft_ms IS NOT NULL) AS tt_max,
                        percentile_cont(ARRAY[0.5, 0.9, 0.95, 0.99]::float8[])
                            WITHIN GROUP (ORDER BY ttft_ms)
                            FILTER (WHERE ttft_ms IS NOT NULL) AS tt_percentiles,

                        COUNT(*) FILTER (WHERE throughput_tps IS NOT NULL) AS tp_count,
                        AVG(throughput_tps) FILTER (WHERE throughput_tps IS NOT NULL) AS tp_mean,
                        MIN(throughput_tps) FILTER (WHERE throughput_tps IS NOT NULL) AS tp_min,
                        MAX(throughput_tps) FILTER (WHERE throughput_tps IS NOT NULL) AS tp_max,
                        percentile_cont(ARRAY[0.5, 0.9, 0.95, 0.99]::float8[])
                            WITHIN GROUP (ORDER BY throughput_tps)
                            FILTER (WHERE throughput_tps IS NOT NULL) AS tp_percentiles
                    FROM derived
                    """,
                    window_minutes,
                )

                # Histogram counts — one row per (metric, bucket).
                hist_rows = await conn.fetch(
                    _PERF_METRICS_CTE
                    + """
                    SELECT 'prompt_tokens' AS metric,
                           width_bucket(prompt_tokens::float, $2::float[]) AS bucket,
                           COUNT(*) AS cnt
                    FROM derived
                    WHERE prompt_tokens IS NOT NULL AND prompt_tokens > 0
                    GROUP BY bucket
                    UNION ALL
                    SELECT 'completion_tokens' AS metric,
                           width_bucket(completion_tokens::float, $2::float[]) AS bucket,
                           COUNT(*) AS cnt
                    FROM derived
                    WHERE completion_tokens IS NOT NULL AND completion_tokens > 0
                    GROUP BY bucket
                    UNION ALL
                    SELECT 'ttft_ms' AS metric,
                           width_bucket(ttft_ms, $3::float[]) AS bucket,
                           COUNT(*) AS cnt
                    FROM derived
                    WHERE ttft_ms IS NOT NULL
                    GROUP BY bucket
                    UNION ALL
                    SELECT 'throughput_tps' AS metric,
                           width_bucket(throughput_tps, $4::float[]) AS bucket,
                           COUNT(*) AS cnt
                    FROM derived
                    WHERE throughput_tps IS NOT NULL
                    GROUP BY bucket
                    """,
                    window_minutes,
                    token_edges,
                    latency_edges,
                    throughput_edges,
                )

            histograms: dict[str, dict[int, int]] = {
                "prompt_tokens": {},
                "completion_tokens": {},
                "ttft_ms": {},
                "throughput_tps": {},
            }
            for row in hist_rows:
                metric = row["metric"]
                bucket = int(row["bucket"] or 0)
                cnt = int(row["cnt"] or 0)
                # width_bucket can return 0 for negative values; for token
                # metrics this can't happen (filtered to > 0), but for throughput_tps
                # we already clamped. Fold any underflow into bucket 1 just
                # in case so that sum(histogram) == count holds.
                target = bucket if bucket >= 1 else 1
                histograms[metric][target] = histograms[metric].get(target, 0) + cnt

            # `stats_row` is always non-None: an aggregate SELECT without
            # GROUP BY returns exactly one row even when `derived` is empty.
            window = AdminPerformanceMetricsWindow(
                key=key,
                label=label,
                window_minutes=window_minutes,
                prompt_tokens=_distribution_from_row(
                    stats_row, "pt", _TOKEN_HISTOGRAM_EDGES, histograms["prompt_tokens"]
                ),
                completion_tokens=_distribution_from_row(
                    stats_row, "ct", _TOKEN_HISTOGRAM_EDGES, histograms["completion_tokens"]
                ),
                ttft_ms=_distribution_from_row(
                    stats_row, "tt", _LATENCY_HISTOGRAM_EDGES, histograms["ttft_ms"]
                ),
                throughput_tps=_distribution_from_row(
                    stats_row, "tp", _THROUGHPUT_HISTOGRAM_EDGES, histograms["throughput_tps"]
                ),
            )
            windows.append(window)

    return AdminPerformanceMetricsResponse(
        generated_at=datetime.now(UTC),
        windows=windows,
    )


async def _get_cached_performance_metrics(
    db_logger,
    *,
    refresh: bool = False,
) -> AdminPerformanceMetricsResponse:
    """Performance metrics from :data:`PERFORMANCE_METRICS`; ``refresh`` starts new ones."""
    served = await PERFORMANCE_METRICS.get(
        db_logger.pool, lambda: _load_performance_metrics(db_logger), refresh=refresh
    )
    response = served.value or AdminPerformanceMetricsResponse(generated_at=None, windows=[])
    return response.model_copy(
        update={"refreshing": served.refreshing, "refresh_error": served.refresh_error}
    )


async def warm_performance_caches(db_logger) -> None:
    """Prepare Routing → Performance's cached views before the first admin asks.

    First the admin views' background indexes on api_logs -- the performance
    distributions' covering index and the request lists' source index -- each
    built concurrently if missing: minutes on a large api_logs, during which
    the stored results are served. Then each view, one after the other, so a
    starting gateway adds one heavy scan at a time. A failure is logged and
    left to the next start; the views work without the indexes, only slower.
    """
    pool = db_logger.pool
    try:
        await perf_metrics_index.ensure_index(pool)
    except Exception:
        logger.exception("api_logs background indexes: build failed")
    await PERFORMANCE_METRICS.warm(pool, lambda: _load_performance_metrics(db_logger))
    await TTFT_SCATTER.warm(pool, lambda: _load_ttft_scatter(db_logger))


@router.get("/performance-metrics", response_model=AdminPerformanceMetricsResponse)
async def admin_get_performance_metrics(
    refresh: bool = False,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> AdminPerformanceMetricsResponse:
    """Return performance distributions, at most a few minutes old.

    ``generated_at`` says when they were computed; ``refresh`` starts a new
    computation and returns at once, with ``refreshing`` set while it runs.
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")
    return await _get_cached_performance_metrics(db_logger, refresh=refresh)


@router.get("/ttft-scatter", response_model=AdminTtftScatterResponse)
async def admin_get_ttft_scatter(
    refresh: bool = False,
    provider: str | None = None,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> AdminTtftScatterResponse:
    """Return TTFT vs input length scatter data, at most a few minutes old.

    ``generated_at`` says when it was computed; ``refresh`` starts a new
    computation and returns at once, with ``refreshing`` set while it runs. See
    :func:`_load_ttft_scatter` for what it holds.

    ``provider`` returns only that provider's series. The console shows one
    provider at a time, and every provider's series together run to megabytes;
    the whole scatter is still what is computed and kept.
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")
    served = await TTFT_SCATTER.get(
        db_logger.pool, lambda: _load_ttft_scatter(db_logger), refresh=refresh
    )
    response = served.value or AdminTtftScatterResponse(generated_at=None, models=[])
    update: dict[str, Any] = {
        "refreshing": served.refreshing,
        "refresh_error": served.refresh_error,
    }
    if provider is not None:
        update["models"] = [m for m in response.models if m.provider == provider]
    return response.model_copy(update=update)


async def _load_ttft_scatter(db_logger) -> AdminTtftScatterResponse:
    """Return TTFT vs input length scatter data per (model, provider).

    For each (model_id, provider) pair, returns up to the last 1000 successful
    streaming requests *per cache class* (cached, measured miss, and unknown)
    with a recorded TTFT and a non-empty prompt. Unknown rows remain visible:
    a provider that never reports cache usage is still part of TTFT behavior,
    and hiding it made its chart disappear. Partitioning by class keeps the
    rarer uncached/unknown series well-populated instead of being crowded out
    by cache hits. The query is bounded to the last 90 days so the
    `ROW_NUMBER()` scan stays bounded as `api_logs` grows. `cache_hit` is
    true iff `cache_read_tokens > 0`, false iff it is a measured zero, and
    null when the provider did not report cache usage.
    """
    async with db_logger.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            WITH ranked AS (
                SELECT
                    model_id,
                    provider,
                    prompt_tokens,
                    ttft_ms,
                    cache_read_tokens,
                    timestamp,
                    ROW_NUMBER() OVER (
                        PARTITION BY
                            model_id, provider,
                            CASE
                                WHEN cache_read_tokens IS NULL THEN 'unknown'
                                WHEN cache_read_tokens > 0 THEN 'hit'
                                ELSE 'miss'
                            END
                        ORDER BY timestamp DESC
                    ) AS rn
                FROM api_logs
                WHERE timestamp >= NOW() - INTERVAL '90 days'
                  AND ttft_ms IS NOT NULL
                  AND prompt_tokens IS NOT NULL
                  AND prompt_tokens > 0
                  AND status_code BETWEEN 200 AND 399
                  AND stream = TRUE
            )
            SELECT model_id, provider, prompt_tokens, ttft_ms,
                   cache_read_tokens, timestamp
            FROM ranked
            WHERE rn <= 1000
            ORDER BY model_id, provider, timestamp DESC
            """
        )

    by_pair: dict[tuple[str, str], list[AdminTtftScatterPoint]] = {}
    for row in rows:
        key = (row["model_id"], row["provider"])
        cache_read = row["cache_read_tokens"]
        point = AdminTtftScatterPoint(
            prompt_tokens=int(row["prompt_tokens"]),
            ttft_ms=int(row["ttft_ms"]),
            cache_hit=None if cache_read is None else cache_read > 0,
            timestamp=row["timestamp"],
        )
        by_pair.setdefault(key, []).append(point)

    models = [
        AdminTtftScatterModel(model_id=model_id, provider=provider, points=points)
        for (model_id, provider), points in by_pair.items()
    ]
    models.sort(key=lambda m: len(m.points), reverse=True)

    return AdminTtftScatterResponse(generated_at=datetime.now(UTC), models=models)


_ResponseT = TypeVar("_ResponseT", AdminPerformanceMetricsResponse, AdminTtftScatterResponse)


def _definition(*parts: Any) -> str:
    """Fingerprint of a view's computation: its loader's source, constants and response shape."""
    text = []
    for part in parts:
        if inspect.isfunction(part):
            try:
                text.append(inspect.getsource(part))
            except OSError:  # no source shipped: fall back to the name
                text.append(part.__qualname__)
        elif isinstance(part, type) and issubclass(part, BaseModel):
            text.append(json.dumps(part.model_json_schema(), sort_keys=True))
        else:
            text.append(repr(part))
    return hashlib.sha256("\n".join(text).encode()).hexdigest()[:16]


class _StoredView(Generic[_ResponseT]):
    """A view's result in ``admin_view_results``; keyed by the database pool."""

    def __init__(self, name: str, model: type[_ResponseT], definition: str) -> None:
        self.name = name
        self.model = model
        self.definition = definition

    async def generation(self, pool: asyncpg.Pool) -> int:
        return await admin_view_results.generation(pool)

    async def read(self, pool: asyncpg.Pool) -> tuple[_ResponseT, datetime, int] | None:
        stored = await admin_view_results.read(pool, self.name, self.definition)
        if stored is None:
            return None
        payload, generation = stored
        try:
            value = self.model.model_validate(payload)
        except ValidationError as exc:
            logger.warning(f"{self.name}: ignoring a stored result that no longer parses: {exc}")
            return None
        if value.generated_at is None:
            return None
        return value, value.generated_at, generation

    async def write(
        self, pool: asyncpg.Pool, value: _ResponseT, computed_at: datetime, generation: int
    ) -> bool:
        # The served state (refreshing, refresh_error) is the request's, not the result's.
        payload = value.model_dump(mode="json", exclude={"refreshing", "refresh_error"})
        return await admin_view_results.write(
            pool, self.name, self.definition, payload, computed_at, generation
        )


PERFORMANCE_METRICS: RefreshingResult[AdminPerformanceMetricsResponse] = RefreshingResult(
    "performance_metrics",
    fresh_seconds=_PERFORMANCE_CACHE_FRESH_SECONDS,
    first_wait_seconds=_PERFORMANCE_FIRST_WAIT_SECONDS,
    retry_seconds=_PERFORMANCE_RETRY_SECONDS,
    store=_StoredView(
        "performance_metrics",
        AdminPerformanceMetricsResponse,
        _definition(
            _load_performance_metrics,
            _PERF_METRICS_CTE,
            REQUEST_METRIC_WINDOWS,
            _TOKEN_HISTOGRAM_EDGES,
            _LATENCY_HISTOGRAM_EDGES,
            _THROUGHPUT_HISTOGRAM_EDGES,
            AdminPerformanceMetricsResponse,
        ),
    ),
)
TTFT_SCATTER: RefreshingResult[AdminTtftScatterResponse] = RefreshingResult(
    "ttft_scatter",
    fresh_seconds=_PERFORMANCE_CACHE_FRESH_SECONDS,
    first_wait_seconds=_PERFORMANCE_FIRST_WAIT_SECONDS,
    retry_seconds=_PERFORMANCE_RETRY_SECONDS,
    store=_StoredView(
        "ttft_scatter",
        AdminTtftScatterResponse,
        _definition(_load_ttft_scatter, AdminTtftScatterResponse),
    ),
)


def _build_recent_requests_filters(
    *,
    days: int,
    user_id: str | None = None,
    account_id: str | None = None,
    session_id: str | None = None,
    model_id: str | None = None,
    model_exact: bool = False,
    status_code: int | None = None,
    outcome: str | None = None,
    request_type: str | None = None,
    source: str | None = None,
    batch_id: str | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> tuple[list[str], list[Any], bool]:
    """Build the WHERE clauses + bind params shared by the Recent Requests views.

    Returns ``(clauses, params, needs_user_join)``. Placeholders are numbered
    from ``$1`` in the returned param order, so a caller can append its own
    params (LIMIT/OFFSET, a group cap) after these. ``needs_user_join`` is True
    when a clause references the joined ``users`` row — api_logs is high-volume,
    so callers skip that join whenever no predicate needs it.

    The list view and the per-route performance summary run over the same rows,
    so both build their filters here: a predicate added for one can't silently
    leave the other summarizing a different slice of traffic.
    """
    # Always bound by the lookback window so no query scans the full retention
    # range.
    clauses: list[str] = []
    params: list[Any] = [days]
    clauses.append(f"l.timestamp >= NOW() - make_interval(days => ${len(params)}::int)")
    needs_user_join = False

    # A stretch inside the lookback, half-open like a volume card's bar: the bar
    # an admin clicks lists the requests it counted.
    if start_time is not None:
        params.append(start_time)
        clauses.append(f"l.timestamp >= ${len(params)}")
    if end_time is not None:
        params.append(end_time)
        clauses.append(f"l.timestamp < ${len(params)}")

    if user_id:
        # Substring match across the user id and the joined user's name, email
        # and login name (the first-run administrator has no email) so admins
        # can search by any of the identifiers shown in the table, not just an
        # exact user id. Matching runs server-side across the full lookback
        # window, so it isn't limited to the current page of results.
        params.append(_escape_ilike_substring_term(user_id))
        idx = len(params)
        login_name = "u.login_name"
        clauses.append(
            f"(l.user_id ILIKE '%' || ${idx} || '%' ESCAPE '\\' "
            f"OR u.user_name ILIKE '%' || ${idx} || '%' ESCAPE '\\' "
            f"OR u.email ILIKE '%' || ${idx} || '%' ESCAPE '\\' "
            f"OR {login_name} ILIKE '%' || ${idx} || '%' ESCAPE '\\')"
        )
        needs_user_join = True

    if account_id:
        # Exact, unlike the substring search above: one account's requests, as
        # Admin → Users lists them for the account it shows. A range of
        # ``idx_api_logs_user_cost``, where the search can use no index and
        # reads every account's rows of the lookback until it has a page.
        params.append(account_id)
        clauses.append(f"l.user_id = ${len(params)}")

    if session_id:
        # Exact match, and on the column rather than ``metadata->>'session_id'``:
        # a session id is an identifier a caller either has or does not, and the
        # column carries the ``(session_id, timestamp DESC)`` index that makes
        # "the rest of this conversation" a cheap lookup rather than a scan of
        # the whole lookback window. Substring matching it, as the user filter
        # does, would forfeit both.
        params.append(session_id)
        clauses.append(f"l.session_id = ${len(params)}")

    if model_id and model_exact:
        # One model's requests and no other's, as a link to them means: a
        # substring would take in every model whose id contains this one.
        params.append(model_id)
        clauses.append(f"l.model_id = ${len(params)}")
    elif model_id:
        params.append(_escape_ilike_substring_term(model_id))
        clauses.append(f"l.model_id ILIKE '%' || ${len(params)} || '%' ESCAPE '\\'")

    if status_code is not None:
        clauses.append(f"l.status_code = ${len(params) + 1}")
        params.append(status_code)

    # Outcome class: errors, errors excluding client disconnects, or the
    # disconnects on their own. The predicate is constant, so it composes with
    # the LIMIT/OFFSET placeholders a caller appends after these params.
    outcome_sql = resolve_request_outcome_filter(outcome)
    if outcome_sql:
        clauses.append(outcome_sql)

    # Optional request-type filter so admins can isolate embedding traffic
    # (tagged ``metadata.request_type = "embedding"``) from chat/completions,
    # which carry no such tag. Embedding rows are interleaved with much
    # higher-volume chat traffic and ordered by time, so without this filter
    # they are easily pushed past the first page — the reason they looked
    # "missing" from the admin dashboard while still visible in a user's own
    # (low-volume) Recent Requests view. Bound as a constant predicate (no new
    # parameter) so the LIMIT/OFFSET placeholder indices stay correct.
    if request_type == "embedding":
        clauses.append("(l.metadata->>'request_type') = 'embedding'")
    elif request_type == "chat":
        clauses.append("(l.metadata->>'request_type') IS DISTINCT FROM 'embedding'")

    # Interactive traffic or the batch worker's (see REQUEST_SOURCE_FILTERS): the
    # Recent Requests tab leaves the batch requests to the Batches tab, where a
    # single batch can put thousands of rows in an hour. Constant predicate.
    source_sql = resolve_request_source_filter(source)
    if source_sql:
        clauses.append(source_sql)

    if batch_id:
        # Exact, like the session: a batch id is an identifier one has or not.
        params.append(batch_id)
        clauses.append(f"l.batch_job_id = ${len(params)}")

    return clauses, params, needs_user_join


def _lookback_reaching(days: int, start_time: datetime | None, end_time: datetime | None) -> int:
    """The lookback in days, widened to reach *start_time*, as far as 90 days.

    A naive or inverted stretch is a 422, as the export's is: a naive time would
    be read as the database server's local time, and a stretch that ends before
    it starts can only answer with nothing.
    """
    for name, value in (("start_time", start_time), ("end_time", end_time)):
        if value is not None and value.tzinfo is None:
            raise HTTPException(422, f"{name} must be timezone-aware (e.g. 2024-01-01T00:00:00Z)")
    if start_time is not None and end_time is not None and end_time <= start_time:
        raise HTTPException(422, "end_time must be after start_time")
    if start_time is None:
        return days
    # Whole days back to the start, and one more: the lookback is measured from
    # the database's clock, which may run a little ahead of this one.
    reach = (datetime.now(UTC) - start_time) // timedelta(days=1) + 1
    return max(days, min(int(reach), 90))


async def _count_recent_requests(pool: Any, count_sql: str, params: list[Any]) -> int | None:
    """Count the rows *count_sql* matches, or None once the budget runs out.

    In a transaction only so ``SET LOCAL`` limits the timeout to this statement
    and the connection returns to the pool without it.
    """
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                await conn.execute(
                    f"SET LOCAL statement_timeout = {_RECENT_REQUESTS_COUNT_BUDGET_MS}"
                )
                row = await conn.fetchrow(count_sql, *params)
        except asyncpg.QueryCanceledError:
            return None
    return int(row["total"] or 0) if row else 0


@router.get("/recent-requests", response_model=AdminRecentRequestsResponse)
async def admin_list_recent_requests(
    request: Request,
    limit: int = 50,
    offset: int = 0,
    days: int = 7,
    user_id: str | None = None,
    account_id: str | None = None,
    session_id: str | None = None,
    model_id: str | None = None,
    model_exact: bool = False,
    status_code: int | None = None,
    outcome: str | None = None,
    request_type: str | None = None,
    source: str | None = None,
    batch_id: str | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    refresh: bool = False,
    admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> AdminRecentRequestsResponse:
    """List recent API requests across all users.

    ``total`` is exact when ``total_exact`` is true. Counting every match runs
    beside the page under a time budget (see ``_RECENT_REQUESTS_COUNT_BUDGET_MS``);
    past it, ``total`` is the rows through this page, a lower bound, and
    ``has_more`` says whether another page exists.

    Query Parameters:
    - limit: Max results (default: 50, max: 200)
    - offset: Pagination offset
    - days: Lookback window in days (default: 7, clamped to [1, 90])
    - user_id: Filter by user ID, name, or email (substring match)
    - account_id: Filter to one account's requests (exact match on
      ``api_logs.user_id``): Admin → Users lists an account's requests by it.
      With nothing but a time range beside it, the page is read newest first,
      ties broken by cost, through the account's own rows only
      (:mod:`serving.storage.account_rows`), however the planner estimates it,
      under a statement timeout past which the list answers a 503
    - session_id: Filter to one session (exact match on ``api_logs.session_id``)
    - model_id: Filter by model ID (substring match)
    - model_exact: Match ``model_id`` exactly instead: one model's requests,
      as the Request log opens them from a model's "See the errors" link
    - status_code: Filter by HTTP status code
    - outcome: Outcome class to show — ``"all"``, ``"errors"`` (every non-2xx/3xx
      or errored row, client disconnects included), ``"client_disconnect"``
      (status 499 only), ``"errors_excluding_disconnects"`` (real failures,
      with the 499s filtered out) or ``"model_queued"`` (an on-demand model's
      upstream answering that it waits for capacity: a wait, so in neither
      error class). An unrecognized value is a 422 rather than a silently
      unfiltered page
    - request_type: ``"embedding"`` to show only embedding requests, ``"chat"``
      to exclude them; any other value (or omission) applies no type filter
    - source: ``"interactive"`` for the requests callers made directly,
      ``"batch"`` for those the batch worker ran, ``"all"`` (or omission) for
      both; any other value is a 422
    - batch_id: Filter to one batch's requests (exact match)
    - start_time, end_time: Only the requests logged from ``start_time``
      (inclusive) to ``end_time`` (exclusive), each optional and
      timezone-aware ISO 8601 -- a Request volume bar's stretch. A start before
      the lookback widens it to reach the start, as far as 90 days
    - refresh: Count again rather than reuse a total counted moments ago for
      the same filters (the tab's Refresh)

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    days = _lookback_reaching(max(1, min(days, 90)), start_time, end_time)

    where_clauses, params, needs_user_join = _build_recent_requests_filters(
        days=days,
        user_id=user_id,
        account_id=account_id,
        session_id=session_id,
        model_id=model_id,
        model_exact=model_exact,
        status_code=status_code,
        outcome=outcome,
        request_type=request_type,
        source=source,
        batch_id=batch_id,
        start_time=start_time,
        end_time=end_time,
    )
    where_sql = "WHERE " + " AND ".join(where_clauses)
    # One account's page is read through that account's rows alone, newest
    # first, when nothing but a time range narrows them: such a page reads at
    # most ``offset + limit + 1`` of the account's rows. Left to its estimates,
    # the planner walks the timestamp index across every account's rows of the
    # lookback for an account with few recent requests, or one its statistics
    # count as heavy: the panel of such an account took the general pool's
    # minute and then failed. Any other filter keeps the planner's choice: with
    # the order forced, a filter few of a busy account's rows match would read
    # all of its rows of the lookback to find them, and an exact session or
    # batch has a narrower index of its own.
    account_range, _, _ = _build_recent_requests_filters(
        days=days, account_id=account_id, start_time=start_time, end_time=end_time
    )
    by_account = bool(account_id) and where_clauses == account_range
    order_sql = account_rows.newest_first("l") if by_account else "l.timestamp DESC"

    # Only join users when a filter needs it — u.user_name/u.email are only
    # referenced by the user predicate, and api_logs is high-volume so the join
    # is worth avoiding otherwise.
    count_join_sql = "LEFT JOIN users u ON u.id = l.user_id " if needs_user_join else ""
    count_sql = f"SELECT COUNT(*) as total FROM api_logs l {count_join_sql}{where_sql}"
    count_key: _RecentRequestsCountKey = (id(db_logger.pool), count_sql, tuple(params))
    cached = (
        None
        if refresh
        else _perf_cache_get(
            _RECENT_REQUESTS_COUNT_CACHE, count_key, _RECENT_REQUESTS_COUNT_TTL_SECONDS
        )
    )

    # Get paginated results. prompt/response are deliberately excluded — they
    # are fetched on-demand via /admin/recent-requests/{id}/content when the
    # admin expands a row. One row past the page says whether another page
    # exists, which the total cannot when it is only a lower bound.
    limit_idx = len(params) + 1
    offset_idx = len(params) + 2
    page_sql = f"""
            SELECT
                l.request_id, l.user_id, u.user_name, u.email AS user_email,
                l.model_id, l.provider, l.timestamp,
                l.status_code, l.latency_ms, l.ttft_ms, l.stream,
                l.prompt_tokens, l.completion_tokens, l.reasoning_tokens,
                l.cache_read_tokens, l.cache_write_tokens,
                l.total_tokens, l.cost_usd, l.cost_amount, l.error,
                l.metadata->>'ip' AS user_ip,
                l.metadata->>'peer_ip' AS peer_ip,
                l.metadata->>'ip_source' AS ip_source,
                l.metadata->>'x_forwarded_for' AS x_forwarded_for,
                l.metadata->>'user_agent' AS user_agent,
                l.metadata->>'referer' AS referer,
                l.metadata->>'agent' AS agent,
                l.metadata->>'session_id' AS session_id,
                l.metadata->>'session_id_source' AS session_id_source,
                l.metadata->>'surface' AS request_surface,
                l.metadata->>'request_type' AS request_type,
                -- Set only where a row names a caller the gateway identified
                -- but did not authenticate (a blocked IP presenting a revoked
                -- or expired key). Such a caller is kept out of the user_id
                -- column, which every other consumer reads as authenticated
                -- activity, so this view is the one that names the account --
                -- and says what state its credential is in rather than showing
                -- it as an ordinary caller.
                l.metadata->>'credential_state' AS credential_state,
                l.metadata->>'credential_owner_id' AS credential_owner_id,
                -- How the gateway itself ended the stream. Only the
                -- cancellation path sets it, so it is what separates a real
                -- client disconnect from an upstream that answered 499.
                l.metadata->>'terminal_state' AS terminal_state,
                l.metadata->'routewise' AS routewise,
                l.num_turns, l.num_user_turns, l.num_tool_calls,
                l.batch_job_id
            FROM api_logs l
            LEFT JOIN users u ON u.id = l.user_id
            {where_sql}
            ORDER BY {order_sql}
            LIMIT ${limit_idx} OFFSET ${offset_idx}
            """

    async def _fetch_page() -> list[Any]:
        async with db_logger.pool.acquire() as conn:
            if not by_account:
                return await conn.fetch(page_sql, *params, limit + 1, offset)
            try:
                async with conn.transaction(readonly=True):
                    await conn.execute(_ACCOUNT_PAGE_READ_SETTINGS)
                    return await conn.fetch(page_sql, *params, limit + 1, offset)
            except asyncpg.QueryCanceledError as exc:
                # Stopped at its statement timeout: the database is too slow just now.
                raise DatabaseBusyError(
                    f"an account's recent requests ran past {_ACCOUNT_PAGE_STATEMENT_TIMEOUT_MS} ms"
                ) from exc

    total: int | None
    if cached is not None:
        rows = await _fetch_page()
        (total,) = cached
    else:
        # Side by side, on two connections: the page is never held up by a
        # count beyond the count's own budget.
        rows, total = await asyncio.gather(
            _fetch_page(), _count_recent_requests(db_logger.pool, count_sql, params)
        )
        _perf_cache_put(_RECENT_REQUESTS_COUNT_CACHE, count_key, (total,))
    has_more = len(rows) > limit
    rows = rows[:limit]

    requests = [
        AdminRecentRequestItem(
            request_id=row["request_id"],
            user_id=row["user_id"],
            user_name=row["user_name"],
            user_email=row["user_email"],
            user_ip=row["user_ip"],
            peer_ip=row["peer_ip"],
            ip_source=row["ip_source"],
            x_forwarded_for=row["x_forwarded_for"],
            user_agent=row["user_agent"],
            referer=row["referer"],
            agent=row["agent"],
            session_id=row["session_id"],
            session_id_source=row["session_id_source"],
            request_surface=row["request_surface"],
            model_id=row["model_id"],
            provider=row["provider"],
            timestamp=row["timestamp"],
            status_code=row["status_code"],
            latency_ms=row["latency_ms"],
            ttft_ms=row["ttft_ms"],
            decode_throughput_tps=_decode_throughput_tps(
                row["stream"],
                row["latency_ms"],
                row["ttft_ms"],
                row["completion_tokens"],
            ),
            stream=row["stream"],
            prompt_tokens=row["prompt_tokens"],
            completion_tokens=row["completion_tokens"],
            reasoning_tokens=row["reasoning_tokens"],
            cache_read_tokens=row["cache_read_tokens"],
            cache_write_tokens=row["cache_write_tokens"],
            total_tokens=row["total_tokens"],
            cost_usd=float(row["cost_usd"]) if row["cost_usd"] is not None else None,
            **primary_amounts(row),
            error=row["error"],
            routewise=coerce_json_object(row.get("routewise")),
            request_type=row.get("request_type"),
            credential_state=row.get("credential_state"),
            credential_owner_id=row.get("credential_owner_id"),
            terminal_state=row.get("terminal_state"),
            num_turns=row.get("num_turns"),
            num_user_turns=row.get("num_user_turns"),
            num_tool_calls=row.get("num_tool_calls"),
            batch_job_id=row.get("batch_job_id"),
        )
        for row in rows
    ]

    return AdminRecentRequestsResponse(
        requests=requests,
        total=total if total is not None else offset + len(requests),
        total_exact=total is not None,
        has_more=has_more,
        limit=limit,
        offset=offset,
    )


async def _load_request_perf_breakdown(
    db_logger,
    *,
    days: int,
    user_id: str | None,
    session_id: str | None,
    model_id: str | None,
    request_type: str | None,
    source: str | None = None,
    batch_id: str | None = None,
    hours: int | None = None,
) -> AdminRequestPerfBreakdownResponse:
    """Aggregate TTFT, decode throughput and request shape per served (model, endpoint).

    One grouped scan over the filtered window. Callers go through
    :func:`_get_cached_request_perf_breakdown` so a burst of filter changes does
    not run this repeatedly; ``days`` and ``hours`` are expected pre-clamped by
    the handler. ``hours``, when given, narrows the window to that many hours
    (see :func:`_perf_window_start`).

    Rows are restricted to *successful streaming* requests
    (``status_code`` 200-399, ``stream = TRUE``): a failed request has no
    meaningful latency profile, and TTFT on a non-streamed response is just its
    total latency, which would drag the percentiles toward whole-response time.
    Throughput uses the same guardrails as the table's per-row Decode column
    (see :func:`_decode_throughput_tps`), so a row's value and this summary
    can be reconciled. Embedding traffic never streams, so it drops out here
    regardless of ``request_type``.

    The request shape (input, cached and output tokens per request) is
    summarized over the same rows, so it describes the requests the timings
    were measured on: a route whose TTFT is high because its prompts are long
    shows both.
    """
    where_clauses, params, needs_user_join = _build_recent_requests_filters(
        days=days,
        user_id=user_id,
        session_id=session_id,
        model_id=model_id,
        request_type=request_type,
        source=source,
        batch_id=batch_id,
        start_time=_perf_window_start(datetime.now(UTC), hours),
    )
    where_clauses.append("l.status_code BETWEEN 200 AND 399")
    where_clauses.append("l.stream = TRUE")
    where_sql = "WHERE " + " AND ".join(where_clauses)
    join_sql = "LEFT JOIN users u ON u.id = l.user_id " if needs_user_join else ""
    # Fetch one extra group so a capped result can be reported as truncated
    # rather than silently passing for the whole picture. Postgres placeholders
    # are 1-based, so the cap binds as $(len(params) + 1) — appended after the
    # filter params the helper already numbered.
    group_limit_idx = len(params) + 1
    params.append(_PERF_BREAKDOWN_MAX_GROUPS + 1)

    async with db_logger.pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            WITH base AS (
                SELECT
                    COALESCE(NULLIF(l.served_model_id, ''), l.model_id) AS served_model,
                    COALESCE(NULLIF(l.served_endpoint_id, ''), l.provider) AS served_endpoint,
                    -- ttft_ms > 0 (not merely NOT NULL) so both metrics agree on
                    -- what counts as a measured first token, as the row-level
                    -- helper does.
                    CASE
                        WHEN l.ttft_ms IS NOT NULL AND l.ttft_ms > 0
                            THEN l.ttft_ms::float
                    END AS ttft_ms,
                    {_DECODE_THROUGHPUT_SQL} AS throughput_tps,
                    -- Request shape. A positive prompt count is what says the
                    -- usage was reported at all (as the provider cache figures
                    -- read it), so a row without one adds nothing to any of
                    -- the three; a NULL cache read is "not reported", not zero.
                    CASE WHEN l.prompt_tokens > 0
                        THEN l.prompt_tokens::float
                    END AS input_tokens,
                    CASE WHEN l.prompt_tokens > 0
                        THEN l.cache_read_tokens::float
                    END AS cached_tokens,
                    CASE WHEN l.prompt_tokens > 0
                        THEN l.completion_tokens::float
                    END AS output_tokens
                FROM api_logs l
                {join_sql}{where_sql}
            )
            SELECT
                served_model,
                served_endpoint,
                COUNT(*) AS request_count,

                COUNT(ttft_ms) AS tt_count,
                AVG(ttft_ms) AS tt_mean,
                percentile_cont(ARRAY[0.1, 0.5, 0.9]::float8[])
                    WITHIN GROUP (ORDER BY ttft_ms)
                    FILTER (WHERE ttft_ms IS NOT NULL) AS tt_percentiles,

                COUNT(throughput_tps) AS tp_count,
                AVG(throughput_tps) AS tp_mean,
                percentile_cont(ARRAY[0.1, 0.5, 0.9]::float8[])
                    WITHIN GROUP (ORDER BY throughput_tps)
                    FILTER (WHERE throughput_tps IS NOT NULL) AS tp_percentiles,

                COUNT(input_tokens) AS in_count,
                AVG(input_tokens) AS in_mean,
                percentile_cont(ARRAY[0.1, 0.5, 0.9]::float8[])
                    WITHIN GROUP (ORDER BY input_tokens)
                    FILTER (WHERE input_tokens IS NOT NULL) AS in_percentiles,

                COUNT(cached_tokens) AS ca_count,
                AVG(cached_tokens) AS ca_mean,
                percentile_cont(ARRAY[0.1, 0.5, 0.9]::float8[])
                    WITHIN GROUP (ORDER BY cached_tokens)
                    FILTER (WHERE cached_tokens IS NOT NULL) AS ca_percentiles,

                COUNT(output_tokens) AS out_count,
                AVG(output_tokens) AS out_mean,
                percentile_cont(ARRAY[0.1, 0.5, 0.9]::float8[])
                    WITHIN GROUP (ORDER BY output_tokens)
                    FILTER (WHERE output_tokens IS NOT NULL) AS out_percentiles
            FROM base
            GROUP BY served_model, served_endpoint
            ORDER BY request_count DESC, served_model ASC, served_endpoint ASC
            LIMIT ${group_limit_idx}
            """,
            *params,
        )

    truncated = len(rows) > _PERF_BREAKDOWN_MAX_GROUPS
    groups = [
        AdminRequestPerfGroup(
            model_id=row["served_model"],
            endpoint_id=row["served_endpoint"],
            request_count=int(row["request_count"] or 0),
            ttft_ms=_perf_distribution_from_row(row, "tt"),
            decode_throughput_tps=_perf_distribution_from_row(row, "tp"),
            prompt_tokens=_perf_distribution_from_row(row, "in"),
            cache_read_tokens=_perf_distribution_from_row(row, "ca"),
            completion_tokens=_perf_distribution_from_row(row, "out"),
        )
        for row in rows[:_PERF_BREAKDOWN_MAX_GROUPS]
    ]

    return AdminRequestPerfBreakdownResponse(
        generated_at=datetime.now(UTC),
        days=days,
        hours=hours,
        groups=groups,
        truncated=truncated,
    )


async def _get_cached_request_perf_breakdown(
    db_logger,
    *,
    days: int,
    user_id: str | None,
    session_id: str | None,
    model_id: str | None,
    request_type: str | None,
    source: str | None = None,
    batch_id: str | None = None,
    refresh: bool = False,
    hours: int | None = None,
) -> AdminRequestPerfBreakdownResponse:
    """Load the per-route breakdown, reusing a recent result for these filters."""
    key: _PerfBreakdownKey = (
        id(db_logger.pool),
        days,
        user_id or None,
        session_id or None,
        model_id or None,
        request_type or None,
        source or None,
        batch_id or None,
        hours,
    )
    if not refresh:
        cached = _perf_cache_get(_PERF_BREAKDOWN_CACHE, key)
        if cached is not None:
            return cached

    async with _perf_breakdown_lock():
        # Re-check inside the lock: a request that queued behind an identical
        # miss takes that result instead of running the same scan again.
        if not refresh:
            cached = _perf_cache_get(_PERF_BREAKDOWN_CACHE, key)
            if cached is not None:
                return cached

        response = await _load_request_perf_breakdown(
            db_logger,
            days=days,
            user_id=user_id,
            session_id=session_id,
            model_id=model_id,
            request_type=request_type,
            source=source,
            batch_id=batch_id,
            hours=hours,
        )
        _perf_cache_put(_PERF_BREAKDOWN_CACHE, key, response)
        return response


@router.get(
    "/recent-requests/performance",
    response_model=AdminRequestPerfBreakdownResponse,
)
async def admin_recent_requests_performance(
    days: int = 7,
    hours: int | None = None,
    user_id: str | None = None,
    session_id: str | None = None,
    model_id: str | None = None,
    request_type: str | None = None,
    source: str | None = None,
    batch_id: str | None = None,
    refresh: bool = False,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> AdminRequestPerfBreakdownResponse:
    """Return TTFT / decode-throughput percentiles per served (model, endpoint).

    Backs the per-route summary above the Recent Requests table, so endpoints
    serving the same model can be compared against each other. See
    :func:`_load_request_perf_breakdown` for which rows are summarized.

    Query Parameters:
    - days: Lookback window in days (default: 7, clamped to [1, 90])
    - hours: A sub-day lookback in hours, clamped to [1, 24]; takes precedence
      over ``days``
    - user_id: Filter by user ID, name, or email (substring match)
    - session_id: Filter to one session, as on ``/recent-requests``
    - model_id: Filter by requested model ID (substring match)
    - request_type: ``"embedding"`` / ``"chat"``, as on ``/recent-requests``
    - source / batch_id: Interactive or batch requests, or one batch's, as on
      ``/recent-requests``
    - refresh: Bypass the short-lived per-filter cache (the panel's Refresh)

    ``outcome`` and ``status_code`` are deliberately not accepted — this view
    is always scoped to successful requests.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    days, hours = _clamp_perf_window(days, hours)
    return await _get_cached_request_perf_breakdown(
        db_logger,
        days=days,
        hours=hours,
        user_id=user_id,
        session_id=session_id,
        model_id=model_id,
        request_type=request_type,
        source=source,
        batch_id=batch_id,
        refresh=refresh,
    )


async def _load_request_offloads(
    db_logger,
    *,
    days: int,
    user_id: str | None,
    session_id: str | None,
    model_id: str | None,
    request_type: str | None,
    source: str | None = None,
    batch_id: str | None = None,
) -> AdminRequestOffloadsResponse:
    """Count the requests sent to an offload route, per (model, offload route).

    A request was offloaded when its log's ``metadata`` carries ``offload``. The
    router sets it on a request it sent to the model's offload route
    (``routing.offload``), whether the offload route served it, a later route
    did, or the request failed, and both the streamed and the non-streamed
    logging paths keep it. A row the offload route served
    names it as its served endpoint. Any other offloaded row names another
    route -- the one that served it after the offload route failed, or the one
    whose error was reported -- so there the offload route is its
    ``offload_endpoint_id``.

    One grouped scan over the filtered window, by model, route and offload
    reason. The rows that were not offloaded are grouped too, under a ``NULL``
    reason, so a window sum over a model's groups is every request it had --
    what the offloaded share is read against -- without a second scan. Callers
    go through :func:`_get_cached_request_offloads`; ``days`` is expected
    pre-clamped by the handler.

    No outcome is excluded, unlike the performance summary: an offloaded request
    that failed on the offload route was still offloaded. ``failed_count`` counts
    those, leaving client disconnects and "model queued" answers out as the
    table's outcome filter does.
    """
    where_clauses, params, needs_user_join = _build_recent_requests_filters(
        days=days,
        user_id=user_id,
        session_id=session_id,
        model_id=model_id,
        request_type=request_type,
        source=source,
        batch_id=batch_id,
    )
    where_sql = "WHERE " + " AND ".join(where_clauses)
    join_sql = "LEFT JOIN users u ON u.id = l.user_id " if needs_user_join else ""
    failed_sql = REQUEST_OUTCOME_FILTERS["errors_excluding_disconnects"]

    async with db_logger.pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            WITH base AS (
                SELECT
                    COALESCE(NULLIF(l.served_model_id, ''), l.model_id) AS served_model,
                    COALESCE(
                        NULLIF(l.metadata->>'offload_endpoint_id', ''),
                        NULLIF(l.served_endpoint_id, ''),
                        l.provider
                    ) AS route,
                    NULLIF(l.metadata->>'offload', '') AS reason,
                    {failed_sql} AS failed
                FROM api_logs l
                {join_sql}{where_sql}
            ),
            grouped AS (
                SELECT
                    served_model,
                    route,
                    reason,
                    COUNT(*) AS request_count,
                    COUNT(*) FILTER (WHERE failed) AS failed_count,
                    SUM(COUNT(*)) OVER (PARTITION BY served_model) AS model_request_count
                FROM base
                GROUP BY served_model, route, reason
            )
            SELECT served_model, route, reason, request_count, failed_count,
                model_request_count
            FROM grouped
            WHERE reason IS NOT NULL
            """,
            *params,
        )

    folded: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        group = folded.setdefault(
            (row["served_model"], row["route"]),
            {
                "request_count": 0,
                "failed_count": 0,
                "reasons": {},
                "model_request_count": int(row["model_request_count"] or 0),
            },
        )
        count = int(row["request_count"] or 0)
        group["request_count"] += count
        group["failed_count"] += int(row["failed_count"] or 0)
        group["reasons"][row["reason"]] = count

    ranked = sorted(folded.items(), key=lambda item: (-item[1]["request_count"], item[0]))
    return AdminRequestOffloadsResponse(
        generated_at=datetime.now(UTC),
        days=days,
        total_offloaded=sum(group["request_count"] for group in folded.values()),
        groups=[
            AdminRequestOffloadGroup(model_id=model, endpoint_id=endpoint, **group)
            for (model, endpoint), group in ranked[:_OFFLOAD_SUMMARY_MAX_GROUPS]
        ],
        truncated=len(ranked) > _OFFLOAD_SUMMARY_MAX_GROUPS,
    )


async def _get_cached_request_offloads(
    db_logger,
    *,
    days: int,
    user_id: str | None,
    session_id: str | None,
    model_id: str | None,
    request_type: str | None,
    source: str | None = None,
    batch_id: str | None = None,
    refresh: bool = False,
) -> AdminRequestOffloadsResponse:
    """Load the offload summary, reusing a recent result for these filters."""
    key: _PerfBreakdownKey = (
        id(db_logger.pool),
        days,
        user_id or None,
        session_id or None,
        model_id or None,
        request_type or None,
        source or None,
        batch_id or None,
    )
    if not refresh:
        cached = _perf_cache_get(_OFFLOAD_SUMMARY_CACHE, key)
        if cached is not None:
            return cached

    async with _perf_breakdown_lock():
        # Re-check inside the lock, as the breakdown does: a request that queued
        # behind an identical miss takes that result instead of scanning again.
        if not refresh:
            cached = _perf_cache_get(_OFFLOAD_SUMMARY_CACHE, key)
            if cached is not None:
                return cached

        response = await _load_request_offloads(
            db_logger,
            days=days,
            user_id=user_id,
            session_id=session_id,
            model_id=model_id,
            request_type=request_type,
            source=source,
            batch_id=batch_id,
        )
        _perf_cache_put(_OFFLOAD_SUMMARY_CACHE, key, response)
        return response


@router.get(
    "/recent-requests/offloads",
    response_model=AdminRequestOffloadsResponse,
)
async def admin_recent_requests_offloads(
    days: int = 1,
    user_id: str | None = None,
    session_id: str | None = None,
    model_id: str | None = None,
    request_type: str | None = None,
    source: str | None = None,
    batch_id: str | None = None,
    refresh: bool = False,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> AdminRequestOffloadsResponse:
    """Count the requests each model sent to its offload route, per offload route.

    Backs the offloaded-requests table on the Recent Requests tab. See
    :func:`_load_request_offloads` for what counts as offloaded.

    Query Parameters:
    - days: Lookback window in days (default: 1, clamped to [1, 90])
    - user_id: Filter by user ID, name, or email (substring match)
    - session_id: Filter to one session, as on ``/recent-requests``
    - model_id: Filter by requested model ID (substring match)
    - request_type: ``"embedding"`` / ``"chat"``, as on ``/recent-requests``
    - source / batch_id: Interactive or batch requests, or one batch's, as on
      ``/recent-requests``
    - refresh: Bypass the short-lived per-filter cache (the tab's Refresh)

    ``outcome`` and ``status_code`` are not accepted: every offloaded request
    is counted, and ``failed_count`` says how many failed.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    return await _get_cached_request_offloads(
        db_logger,
        days=max(1, min(days, 90)),
        user_id=user_id,
        session_id=session_id,
        model_id=model_id,
        request_type=request_type,
        source=source,
        batch_id=batch_id,
        refresh=refresh,
    )


def _clamp_perf_window(days: int, hours: int | None) -> tuple[int, int | None]:
    """Clamp a performance view's lookback: ``days`` to [1, 90], ``hours`` to [1, 24].

    A given ``hours`` wins, and ``days`` then becomes 1 — the day that bounds the
    scan (see :func:`_perf_window_start`), and the value the response reports.
    A full day of hours is ``days=1`` exactly, so it shares that form, cache
    entry and ``hours: null``.
    """
    if hours is not None:
        hours = max(1, min(hours, _PERF_MAX_HOURS))
        return 1, (hours if hours < _PERF_MAX_HOURS else None)
    return max(1, min(days, 90)), None


def _perf_window_start(now: datetime, hours: int | None) -> datetime | None:
    """Where an ``hours`` window starts, or None for a whole-day lookback.

    Applied as a ``start_time`` on top of the one-day lookback the filters always
    bind, so the scan stays on the timestamp index and the SQL keeps one shape.
    """
    return now - timedelta(hours=hours) if hours is not None else None


def _trend_bucket_minutes(days: int, hours: int | None = None) -> int:
    """Bucket width for a lookback: hourly for a day, finer below it, coarser beyond."""
    if hours is not None:
        for max_hours, minutes in _TREND_BUCKET_MINUTES_BY_HOURS:
            if hours <= max_hours:
                return minutes
        return _TREND_BUCKET_MINUTES_BY_HOURS[-1][1]
    for max_days, minutes in _TREND_BUCKET_MINUTES:
        if days <= max_days:
            return minutes
    return _TREND_BUCKET_MINUTES[-1][1]


def _trend_grid(
    now: datetime, days: int, bucket_minutes: int, hours: int | None = None
) -> list[datetime]:
    """Bucket start times covering the window, oldest first.

    Aligned to absolute epoch multiples of the bucket width — the same flooring
    the SQL applies — so a fetched bucket lands on exactly one grid slot.
    """
    width = bucket_minutes * 60
    window = hours * 3600 if hours is not None else days * 86400
    end = int(now.timestamp()) // width * width
    start = end - (window // width) * width
    return [datetime.fromtimestamp(ts, tz=UTC) for ts in range(start, end + width, width)]


async def _load_request_perf_trend(
    db_logger,
    *,
    days: int,
    user_id: str | None,
    session_id: str | None,
    model_id: str | None,
    request_type: str | None,
    served_model: str | None = None,
    served_endpoint: str | None = None,
    source: str | None = None,
    batch_id: str | None = None,
    hours: int | None = None,
) -> AdminRequestPerfTrendResponse:
    """Bucket TTFT and decode throughput over time, per served (model, endpoint).

    The flat summary in :func:`_load_request_perf_breakdown` answers "which
    endpoint is slower"; this answers "when did it change" — the same rows and
    the same filters, grouped by time bucket as well as by route, so a regression
    that started an hour ago is visible instead of being averaged into a day.

    Series are ranked by traffic and capped, and every series carries the full
    bucket grid: quiet buckets come back with ``request_count`` 0 and no
    statistics, so a gap reads as a gap rather than as a straight line drawn
    between two distant points.

    ``served_model`` / ``served_endpoint`` select one route exactly (matched
    against the same grouping keys). The UI passes the route it opened, so a
    quiet route the traffic ranking would have dropped is still available.
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    bucket_minutes = _trend_bucket_minutes(days, hours)
    # One clock for the WHERE bound and the grid, so the grid's first slot is the
    # bucket the window's oldest row floors into.
    now = datetime.now(UTC)
    where_clauses, params, needs_user_join = _build_recent_requests_filters(
        days=days,
        user_id=user_id,
        session_id=session_id,
        model_id=model_id,
        request_type=request_type,
        source=source,
        batch_id=batch_id,
        start_time=_perf_window_start(now, hours),
    )
    where_clauses.append("l.status_code BETWEEN 200 AND 399")
    where_clauses.append("l.stream = TRUE")
    # Exact match on the grouping keys, not the ILIKE model filter above: this
    # selects the one route the caller opened.
    if served_model:
        params.append(served_model)
        where_clauses.append(
            f"COALESCE(NULLIF(l.served_model_id, ''), l.model_id) = ${len(params)}"
        )
    if served_endpoint:
        params.append(served_endpoint)
        where_clauses.append(
            f"COALESCE(NULLIF(l.served_endpoint_id, ''), l.provider) = ${len(params)}"
        )
    where_sql = "WHERE " + " AND ".join(where_clauses)
    join_sql = "LEFT JOIN users u ON u.id = l.user_id " if needs_user_join else ""
    bucket_idx = len(params) + 1
    params.append(bucket_minutes * 60)
    series_idx = len(params) + 1
    # One extra series, so a capped result is reported rather than passing for
    # the whole picture.
    params.append(_PERF_TREND_MAX_SERIES + 1)

    async with db_logger.pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            WITH base AS (
                SELECT
                    COALESCE(NULLIF(l.served_model_id, ''), l.model_id) AS served_model,
                    COALESCE(NULLIF(l.served_endpoint_id, ''), l.provider) AS served_endpoint,
                    to_timestamp(
                        floor(extract(epoch FROM l.timestamp) / ${bucket_idx}::int)
                        * ${bucket_idx}::int
                    ) AS bucket_start,
                    CASE
                        WHEN l.ttft_ms IS NOT NULL AND l.ttft_ms > 0
                            THEN l.ttft_ms::float
                    END AS ttft_ms,
                    {_DECODE_THROUGHPUT_SQL} AS throughput_tps
                FROM api_logs l
                {join_sql}{where_sql}
            ),
            totals AS (
                SELECT served_model, served_endpoint, COUNT(*) AS total
                FROM base
                GROUP BY served_model, served_endpoint
            ),
            ranked AS (
                SELECT
                    served_model,
                    served_endpoint,
                    total,
                    ROW_NUMBER() OVER (
                        ORDER BY total DESC, served_model ASC, served_endpoint ASC
                    ) AS rn
                FROM totals
            )
            SELECT
                b.served_model,
                b.served_endpoint,
                r.total,
                r.rn,
                b.bucket_start,
                COUNT(*) AS request_count,
                AVG(b.ttft_ms) AS tt_mean,
                percentile_cont(ARRAY[0.5, 0.9]::float8[])
                    WITHIN GROUP (ORDER BY b.ttft_ms)
                    FILTER (WHERE b.ttft_ms IS NOT NULL) AS tt_percentiles,
                AVG(b.throughput_tps) AS tp_mean,
                percentile_cont(ARRAY[0.5, 0.9]::float8[])
                    WITHIN GROUP (ORDER BY b.throughput_tps)
                    FILTER (WHERE b.throughput_tps IS NOT NULL) AS tp_percentiles
            FROM base b
            JOIN ranked r
              ON r.served_model = b.served_model
             AND r.served_endpoint = b.served_endpoint
            WHERE r.rn <= ${series_idx}
            GROUP BY b.served_model, b.served_endpoint, r.total, r.rn, b.bucket_start
            ORDER BY r.rn ASC, b.bucket_start ASC
            """,
            *params,
        )

    grid = _trend_grid(now, days, bucket_minutes, hours)
    # rn > cap means busier routes crowded this one out; drop it but say so.
    truncated = any(int(row["rn"]) > _PERF_TREND_MAX_SERIES for row in rows)

    by_series: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if int(row["rn"]) > _PERF_TREND_MAX_SERIES:
            continue
        key = (row["served_model"], row["served_endpoint"])
        entry = by_series.setdefault(key, {"total": int(row["total"] or 0), "buckets": {}})
        tt_p50, tt_p90 = (*(row["tt_percentiles"] or ()), None, None)[:2]
        tp_p50, tp_p90 = (*(row["tp_percentiles"] or ()), None, None)[:2]
        entry["buckets"][row["bucket_start"]] = AdminRequestPerfTrendBucket(
            start_time=row["bucket_start"],
            request_count=int(row["request_count"] or 0),
            ttft_ms_mean=_round_or_none(row["tt_mean"]),
            ttft_ms_p50=_round_or_none(tt_p50),
            ttft_ms_p90=_round_or_none(tt_p90),
            decode_throughput_tps_mean=_round_or_none(row["tp_mean"]),
            decode_throughput_tps_p50=_round_or_none(tp_p50),
            decode_throughput_tps_p90=_round_or_none(tp_p90),
        )

    series = [
        AdminRequestPerfTrendSeries(
            model_id=model,
            endpoint_id=endpoint,
            request_count=entry["total"],
            buckets=[
                entry["buckets"].get(
                    slot, AdminRequestPerfTrendBucket(start_time=slot, request_count=0)
                )
                for slot in grid
            ],
        )
        for (model, endpoint), entry in by_series.items()
    ]

    return AdminRequestPerfTrendResponse(
        generated_at=now,
        days=days,
        hours=hours,
        bucket_minutes=bucket_minutes,
        series=series,
        truncated=truncated,
    )


async def _get_cached_request_perf_trend(
    db_logger,
    *,
    days: int,
    user_id: str | None,
    session_id: str | None,
    model_id: str | None,
    request_type: str | None,
    served_model: str | None = None,
    served_endpoint: str | None = None,
    source: str | None = None,
    batch_id: str | None = None,
    refresh: bool = False,
    hours: int | None = None,
) -> AdminRequestPerfTrendResponse:
    """Load the per-route trend, reusing a recent result for these filters."""
    key: _PerfTrendKey = (
        id(db_logger.pool),
        days,
        user_id or None,
        session_id or None,
        model_id or None,
        request_type or None,
        source or None,
        batch_id or None,
        served_model or None,
        served_endpoint or None,
        hours,
    )
    if not refresh:
        cached = _perf_cache_get(_PERF_TREND_CACHE, key)
        if cached is not None:
            return cached

    async with _perf_breakdown_lock():
        if not refresh:
            cached = _perf_cache_get(_PERF_TREND_CACHE, key)
            if cached is not None:
                return cached

        response = await _load_request_perf_trend(
            db_logger,
            days=days,
            user_id=user_id,
            session_id=session_id,
            model_id=model_id,
            request_type=request_type,
            served_model=served_model,
            served_endpoint=served_endpoint,
            source=source,
            batch_id=batch_id,
            hours=hours,
        )
        _perf_cache_put(_PERF_TREND_CACHE, key, response)
        return response


@router.get(
    "/recent-requests/performance/trend",
    response_model=AdminRequestPerfTrendResponse,
)
async def admin_recent_requests_performance_trend(
    days: int = 1,
    hours: int | None = None,
    user_id: str | None = None,
    session_id: str | None = None,
    model_id: str | None = None,
    request_type: str | None = None,
    served_model: str | None = None,
    served_endpoint: str | None = None,
    source: str | None = None,
    batch_id: str | None = None,
    refresh: bool = False,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> AdminRequestPerfTrendResponse:
    """Return TTFT / decode-throughput trends per served (model, endpoint).

    The time-series companion to ``/admin/recent-requests/performance``: same
    rows, same filters, bucketed so a change can be located in time. Defaults to
    the last day in hourly buckets; longer lookbacks coarsen the bucket
    (``bucket_minutes`` in the response says which was used).

    Query Parameters:
    - days: Lookback window in days (default: 1, clamped to [1, 90])
    - hours: A sub-day lookback in hours, clamped to [1, 24]; takes precedence
      over ``days`` and buckets finer (5 minutes for an hour, 15 for up to six)
    - user_id: Filter by user ID, name, or email (substring match)
    - model_id: Filter by requested model ID (substring match)
    - request_type: ``"embedding"`` / ``"chat"``, as on ``/recent-requests``
    - served_model / served_endpoint: exact served route to return, so a route
      outside the busiest ``_PERF_TREND_MAX_SERIES`` can still be charted
    - source / batch_id: Interactive or batch requests, or one batch's, as on
      ``/recent-requests``
    - refresh: Bypass the short-lived per-filter cache

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    days, hours = _clamp_perf_window(days, hours)
    return await _get_cached_request_perf_trend(
        db_logger,
        days=days,
        hours=hours,
        user_id=user_id,
        session_id=session_id,
        model_id=model_id,
        request_type=request_type,
        served_model=served_model,
        served_endpoint=served_endpoint,
        source=source,
        batch_id=batch_id,
        refresh=refresh,
    )


@router.get(
    "/recent-requests/{request_id}/content",
    response_model=AdminRecentRequestContentResponse,
)
async def admin_get_recent_request_content(
    request_id: str,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> AdminRecentRequestContentResponse:
    """Return prompt + response for a single api_logs row.

    Used to lazy-load the expanded view in the admin Recent Requests panel so
    the list endpoint doesn't have to ship those potentially large columns
    for rows the admin never expands. Read from ``api_logs_full``, which puts
    back the content the content ring holds (:mod:`serving.storage.log_content`).

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    async with db_logger.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT prompt, response FROM api_logs_full WHERE request_id = $1 LIMIT 1",
            request_id,
        )

    if row is None:
        raise HTTPException(404, "Request not found")

    return AdminRecentRequestContentResponse(
        prompt=row["prompt"],
        response=row["response"],
        reasoning_content=extract_reasoning_content(row["response"]),
    )


@router.post("/recent-requests/clear-errors", response_model=AdminClearErrorRequestsResponse)
async def admin_clear_error_requests(
    hours: int = 1,
    source: str | None = None,
    actor: AuditActor = Depends(get_admin_audit_actor),
    log_store=Depends(get_log_store),
    op_store=Depends(get_operational_store),
) -> AdminClearErrorRequestsResponse:
    """Hard-delete error requests logged within the last *hours* hours.

    Clears exactly the rows surfaced by the Recent Requests ``outcome=errors``
    filter (``error`` set, or a missing / non-2xx-3xx status code), which
    includes client disconnects — narrowing it to the ``errors`` an admin sees
    under a different outcome would silently change what this button deletes.
    Defaults to the past hour. ``source`` narrows it as it narrows the list
    (``"interactive"``: what the Recent Requests tab shows, leaving the batch
    worker's rows alone); omitted, every source's errors go. The action is
    recorded in the admin audit log.

    The Request volume cards' stored hours and the Users table's stored days
    that the deleted rows were in are dropped in the delete's own transaction,
    to be counted again from what is left: if dropping them fails, nothing is
    deleted and the request fails, for the admin to retry. The list's cached
    totals are dropped too.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if log_store is None:
        raise HTTPException(500, "Database not configured")

    hours = max(1, min(hours, 24))
    batch = request_source_is_batch(source)
    deleted_count = await log_store.delete_recent_error_requests(
        hours=hours, on_deleted=request_volume.invalidate_hours, batch=batch
    )

    if op_store is not None:
        await log_admin_action(
            op_store,
            action="clear_error_requests",
            details={"hours": hours, "source": source, "deleted_count": deleted_count},
            actor=actor,
        )

    _RECENT_REQUESTS_COUNT_CACHE.clear()

    return AdminClearErrorRequestsResponse(
        deleted_count=deleted_count,
        hours=hours,
        message=f"Cleared {deleted_count} error request(s) from the past {hours}h.",
    )


def extract_reasoning_content(response_str: str | None) -> str | None:
    """Extract reasoning_content from a stored OpenAI-style response JSON.

    Returns the concatenated reasoning_content / reasoning string from
    response.choices[*].message.reasoning_content (or .reasoning),
    or response.messages[*].reasoning_content, joined by blank lines.
    Returns None if nothing found or response is not parseable.
    """
    if not response_str:
        return None
    try:
        data = json.loads(response_str)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    pieces: list[str] = []

    def _add_from_message(msg: Any) -> None:
        if not isinstance(msg, dict):
            return
        value = msg.get("reasoning_content")
        if not (isinstance(value, str) and value.strip()):
            value = msg.get("reasoning")
        if isinstance(value, str) and value.strip():
            pieces.append(value.strip())

    choices = data.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict):
                _add_from_message(choice.get("message"))

    messages = data.get("messages")
    if isinstance(messages, list):
        for message in messages:
            _add_from_message(message)

    content = data.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "thinking":
                value = item.get("thinking")
                if isinstance(value, str) and value.strip():
                    pieces.append(value.strip())

    if not pieces:
        return None
    return "\n\n".join(pieces)
