"""Focused cache and percentile-shape tests for admin performance metrics.

Covers the cached metric endpoints: the fixed-window
``/admin/performance-metrics`` (and its startup preparation with
``/admin/ttft-scatter``) and the filter-keyed ``/admin/recent-requests/performance``
breakdown. The shared refreshing cache itself is covered in
``test_admin_refreshing_cache.py``, and the stored results and covering index
against Postgres in ``tests/integration/serving/servers/routers/admin/test_admin_performance_views_postgres.py``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from serving.schemas_admin import (
    AdminPerformanceMetricsResponse,
    AdminRequestPerfBreakdownResponse,
    AdminTtftScatterResponse,
)
from serving.servers.routers.admin import metrics


class _MemoryStore:
    """Stands in for ``admin_view_results``: these tests have no database."""

    def __init__(self) -> None:
        self.rows: dict = {}

    async def generation(self, key):
        return 0

    async def read(self, key):
        return self.rows.get(key)

    async def write(self, key, value, computed_at, generation):
        self.rows[key] = (value, computed_at, generation)
        return True


@pytest.fixture(autouse=True)
def _reset_performance_caches(monkeypatch):
    """Keep the module-level cached results isolated between tests."""
    for cache in (metrics.PERFORMANCE_METRICS, metrics.TTFT_SCATTER):
        cache.clear()
        monkeypatch.setattr(cache, "store", _MemoryStore())
    monkeypatch.setattr(metrics.perf_metrics_index, "ensure_index", AsyncMock(return_value=True))
    yield
    metrics.PERFORMANCE_METRICS.clear()
    metrics.TTFT_SCATTER.clear()


def _response(count: int = 0) -> AdminPerformanceMetricsResponse:
    """A response told apart by *count*, as the cache returns copies."""
    window = metrics.AdminPerformanceMetricsWindow.model_validate(
        {
            "key": "1h",
            "label": "Last 1 hour",
            "window_minutes": 60,
            **{
                name: {"count": count, "histogram": []}
                for name in ("prompt_tokens", "completion_tokens", "ttft_ms", "throughput_tps")
            },
        }
    )
    return AdminPerformanceMetricsResponse(generated_at=datetime.now(UTC), windows=[window])


def _count(response: AdminPerformanceMetricsResponse) -> int:
    return response.windows[0].prompt_tokens.count


@pytest.mark.asyncio
async def test_warmup_and_routes_share_the_general_pool(monkeypatch):
    pool = object()
    scatter = AdminTtftScatterResponse(generated_at=datetime.now(UTC), models=[])
    load_metrics = AsyncMock(return_value=_response(7))
    load_scatter = AsyncMock(return_value=scatter)
    monkeypatch.setattr(metrics, "_load_performance_metrics", load_metrics)
    monkeypatch.setattr(metrics, "_load_ttft_scatter", load_scatter)

    await metrics.warm_performance_caches(pool)

    assert _count(await metrics.admin_get_performance_metrics(pool=pool)) == 7
    assert await metrics.admin_get_ttft_scatter(pool=pool) == scatter
    metrics.perf_metrics_index.ensure_index.assert_awaited_once_with(pool)
    load_metrics.assert_awaited_once_with(pool)
    load_scatter.assert_awaited_once_with(pool)


@pytest.mark.asyncio
async def test_performance_metrics_refresh_returns_at_once_and_says_it_is_refreshing(
    monkeypatch,
):
    pool = object()
    release = asyncio.Event()

    async def _load(_pool):
        if loader.await_count == 1:
            return _response(1)
        await release.wait()
        return _response(2)

    loader = AsyncMock(side_effect=_load)
    monkeypatch.setattr(metrics, "_load_performance_metrics", loader)

    await metrics._get_cached_performance_metrics(pool)
    during = await metrics._get_cached_performance_metrics(pool, refresh=True)
    assert (_count(during), during.refreshing) == (1, True)

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    after = await metrics._get_cached_performance_metrics(pool)
    assert (_count(after), after.refreshing) == (2, False)
    assert loader.await_count == 2


@pytest.mark.asyncio
async def test_performance_metrics_with_no_result_yet_is_an_empty_refreshing_response(
    monkeypatch,
):
    """A first computation longer than the wait answers empty, not after the proxy gave up."""
    pool = object()
    release = asyncio.Event()

    async def _load(_pool):
        await release.wait()
        return _response(1)

    monkeypatch.setattr(metrics, "_load_performance_metrics", AsyncMock(side_effect=_load))
    monkeypatch.setattr(metrics.PERFORMANCE_METRICS, "first_wait_seconds", 0.01)

    pending = await metrics._get_cached_performance_metrics(pool)
    assert (pending.generated_at, pending.windows, pending.refreshing) == (None, [], True)

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert _count(await metrics._get_cached_performance_metrics(pool)) == 1


@pytest.mark.asyncio
async def test_performance_metrics_concurrent_misses_share_one_load(monkeypatch):
    pool = object()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _load(_pool):
        started.set()
        await release.wait()
        return _response(1)

    loader = AsyncMock(side_effect=_load)
    monkeypatch.setattr(metrics, "_load_performance_metrics", loader)

    first_task = asyncio.create_task(metrics._get_cached_performance_metrics(pool))
    await started.wait()
    second_task = asyncio.create_task(metrics._get_cached_performance_metrics(pool))
    await asyncio.sleep(0)

    assert loader.await_count == 1
    release.set()
    assert _count(await first_task) == _count(await second_task) == 1
    assert loader.await_count == 1


def test_distribution_reads_array_percentiles_from_postgres():
    row = {
        "pt_count": 4,
        "pt_mean": 25.0,
        "pt_min": 10.0,
        "pt_max": 40.0,
        "pt_percentiles": [15.0, 30.0, 35.0, 39.0],
    }

    distribution = metrics._distribution_from_row(row, "pt", (0, 50), {1: 4})

    assert (distribution.p50, distribution.p90, distribution.p95, distribution.p99) == (
        15.0,
        30.0,
        35.0,
        39.0,
    )


# ---------------------------------------------------------------------------
# /admin/recent-requests/performance — per-filter cache
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_perf_breakdown_cache():
    """Keep the breakdown cache/lock state isolated between tests."""
    original_cache = dict(metrics._PERF_BREAKDOWN_CACHE)
    original_lock = metrics._PERF_BREAKDOWN_LOCK
    original_lock_loop = metrics._PERF_BREAKDOWN_LOCK_LOOP
    metrics._PERF_BREAKDOWN_CACHE.clear()
    metrics._PERF_BREAKDOWN_LOCK = None
    metrics._PERF_BREAKDOWN_LOCK_LOOP = None
    yield
    metrics._PERF_BREAKDOWN_CACHE.clear()
    metrics._PERF_BREAKDOWN_CACHE.update(original_cache)
    metrics._PERF_BREAKDOWN_LOCK = original_lock
    metrics._PERF_BREAKDOWN_LOCK_LOOP = original_lock_loop


def _breakdown(days: int = 7) -> AdminRequestPerfBreakdownResponse:
    return AdminRequestPerfBreakdownResponse(generated_at=datetime.now(UTC), days=days, groups=[])


_NO_FILTERS: dict[str, object] = {
    "user_id": None,
    "session_id": None,
    "model_id": None,
    "request_type": None,
}


@pytest.mark.asyncio
async def test_breakdown_cache_is_keyed_by_hours(monkeypatch):
    """An hour's summary must not be served for the day it sits inside."""
    pool = object()

    async def _load(_pool, *, days, hours=None, **_kwargs):
        return AdminRequestPerfBreakdownResponse(
            generated_at=datetime.now(UTC), days=days, hours=hours, groups=[]
        )

    loader = AsyncMock(side_effect=_load)
    monkeypatch.setattr(metrics, "_load_request_perf_breakdown", loader)

    day = await metrics._get_cached_request_perf_breakdown(pool, days=1, **_NO_FILTERS)
    hour = await metrics._get_cached_request_perf_breakdown(pool, days=1, hours=1, **_NO_FILTERS)
    six = await metrics._get_cached_request_perf_breakdown(pool, days=1, hours=6, **_NO_FILTERS)

    assert (day.hours, hour.hours, six.hours) == (None, 1, 6)
    assert loader.await_count == 3


@pytest.mark.asyncio
async def test_breakdown_refresh_bypasses_cache(monkeypatch):
    pool = object()
    first_response = _breakdown()
    second_response = _breakdown()
    loader = AsyncMock(side_effect=[first_response, second_response])
    monkeypatch.setattr(metrics, "_load_request_perf_breakdown", loader)

    await metrics._get_cached_request_perf_breakdown(pool, days=7, **_NO_FILTERS)
    refreshed = await metrics._get_cached_request_perf_breakdown(
        pool, days=7, refresh=True, **_NO_FILTERS
    )

    assert refreshed is second_response
    assert loader.await_count == 2


@pytest.mark.asyncio
async def test_breakdown_expired_entry_reloads(monkeypatch):
    pool = object()
    first_response = _breakdown()
    second_response = _breakdown()
    loader = AsyncMock(side_effect=[first_response, second_response])
    monkeypatch.setattr(metrics, "_load_request_perf_breakdown", loader)

    await metrics._get_cached_request_perf_breakdown(pool, days=7, **_NO_FILTERS)
    key, (cached_at, cached) = next(iter(metrics._PERF_BREAKDOWN_CACHE.items()))
    metrics._PERF_BREAKDOWN_CACHE[key] = (
        cached_at - metrics._PERF_BREAKDOWN_CACHE_TTL_SECONDS - 1,
        cached,
    )

    refreshed = await metrics._get_cached_request_perf_breakdown(pool, days=7, **_NO_FILTERS)

    assert refreshed is second_response
    assert loader.await_count == 2


@pytest.mark.asyncio
async def test_breakdown_concurrent_identical_misses_share_one_load(monkeypatch):
    """The second caller waits and reads the cache instead of rescanning."""
    pool = object()
    response = _breakdown()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _load(_pool, **_kwargs):
        started.set()
        await release.wait()
        return response

    loader = AsyncMock(side_effect=_load)
    monkeypatch.setattr(metrics, "_load_request_perf_breakdown", loader)

    first_task = asyncio.create_task(
        metrics._get_cached_request_perf_breakdown(pool, days=7, **_NO_FILTERS)
    )
    await started.wait()
    second_task = asyncio.create_task(
        metrics._get_cached_request_perf_breakdown(pool, days=7, **_NO_FILTERS)
    )
    await asyncio.sleep(0)

    assert loader.await_count == 1
    release.set()
    assert await first_task is response
    assert await second_task is response
    assert loader.await_count == 1


@pytest.mark.asyncio
async def test_breakdown_concurrent_misses_do_not_overlap(monkeypatch):
    """Distinct filters still queue: only one heavy scan runs at a time."""
    pool = object()
    in_flight = 0
    max_in_flight = 0
    release = asyncio.Event()

    async def _load(_pool, *, days, **_kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await release.wait()
            return _breakdown(days)
        finally:
            in_flight -= 1

    monkeypatch.setattr(metrics, "_load_request_perf_breakdown", AsyncMock(side_effect=_load))

    tasks = [
        asyncio.create_task(
            metrics._get_cached_request_perf_breakdown(pool, days=days, **_NO_FILTERS)
        )
        for days in (1, 7, 30, 90)
    ]
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*tasks)

    assert [r.days for r in results] == [1, 7, 30, 90]
    assert max_in_flight == 1


@pytest.mark.asyncio
async def test_breakdown_cache_is_bounded(monkeypatch):
    """A long session of filter edits can't grow the cache without limit."""
    pool = object()
    monkeypatch.setattr(
        metrics,
        "_load_request_perf_breakdown",
        AsyncMock(side_effect=lambda _db, **kwargs: _breakdown(kwargs["days"])),
    )

    for i in range(metrics._PERF_BREAKDOWN_CACHE_MAX_ENTRIES + 10):
        await metrics._get_cached_request_perf_breakdown(
            pool,
            days=7,
            user_id=f"user-{i}",
            session_id=None,
            model_id=None,
            request_type=None,
        )

    assert len(metrics._PERF_BREAKDOWN_CACHE) == metrics._PERF_BREAKDOWN_CACHE_MAX_ENTRIES
    # The oldest keys are the ones evicted.
    cached_users = {key[2] for key in metrics._PERF_BREAKDOWN_CACHE}
    assert "user-0" not in cached_users
    assert f"user-{metrics._PERF_BREAKDOWN_CACHE_MAX_ENTRIES + 9}" in cached_users
