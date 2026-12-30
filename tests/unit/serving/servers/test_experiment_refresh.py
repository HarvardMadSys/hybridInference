"""Every worker keeps reloading the experiments, and the retention job reads its setting live."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from serving.config.experiments import RETENTION_DAYS_KEY
from serving.servers.bootstrap import (
    _experiments_retention_days,
    _refresh_experiment_snapshots,
)


class _FlakyResolver:
    """Resolver whose first reload fails, as a database blip would."""

    def __init__(self) -> None:
        self.loads = 0

    async def load_all(self) -> bool:
        self.loads += 1
        if self.loads == 1:
            raise RuntimeError("database unavailable")
        return False


class _Runtime:
    """``RuntimeSettings.get_cached`` over a fixed cache."""

    def __init__(self, cache: dict[str, Any]) -> None:
        self.cache = cache

    def get_cached(self, key: str) -> tuple[bool, Any]:
        return (key in self.cache, self.cache.get(key))


@pytest.mark.unit
async def test_the_refresh_loop_survives_a_failed_reload_and_keeps_polling():
    resolver = _FlakyResolver()

    task = asyncio.create_task(_refresh_experiment_snapshots(resolver, interval_seconds=0.001))
    async with asyncio.timeout(10):
        while resolver.loads < 2:
            await asyncio.sleep(0.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # An experiment stopped while the first read failed is still picked up by a later one.
    assert resolver.loads > 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("cache", "days"),
    [
        ({RETENTION_DAYS_KEY: 8}, 8),
        ({RETENTION_DAYS_KEY: "12"}, 12),
        ({RETENTION_DAYS_KEY: 0}, 1),
        # Not loaded yet, or unreadable: no answer, so nothing is deleted by
        # age. The default would delete what a longer stored retention keeps.
        ({}, None),
        ({RETENTION_DAYS_KEY: None}, None),
        ({RETENTION_DAYS_KEY: "soon"}, None),
    ],
)
def test_the_retention_job_reads_the_days_each_time_it_runs(cache, days):
    runtime = _Runtime({})
    read = _experiments_retention_days(runtime)

    runtime.cache.update(cache)

    assert read() == days


@pytest.mark.unit
def test_the_retention_job_has_no_days_without_runtime_settings():
    assert _experiments_retention_days(None)() is None
