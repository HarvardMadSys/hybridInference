"""SingleFlightCache: one computation per key at a time, kept for a short TTL."""

from __future__ import annotations

import asyncio
import weakref

import pytest

from serving.utils.single_flight import SingleFlightCache

pytestmark = pytest.mark.asyncio


class _Counter:
    """A computation that counts its runs and can be held open."""

    def __init__(self) -> None:
        self.runs = 0
        self.release = asyncio.Event()
        self.release.set()

    async def __call__(self) -> int:
        self.runs += 1
        await self.release.wait()
        return self.runs


async def test_concurrent_callers_share_one_computation():
    cache: SingleFlightCache[int] = SingleFlightCache(5.0)
    compute = _Counter()
    compute.release.clear()

    waiters = [asyncio.ensure_future(cache.get("k", compute)) for _ in range(50)]
    await asyncio.sleep(0)
    compute.release.set()

    assert await asyncio.gather(*waiters) == [1] * 50
    assert compute.runs == 1


async def test_a_failure_reaches_every_waiter_and_is_not_cached():
    cache: SingleFlightCache[int] = SingleFlightCache(5.0)
    release = asyncio.Event()
    runs = 0

    async def failing() -> int:
        nonlocal runs
        runs += 1
        await release.wait()
        raise RuntimeError("database down")

    waiters = [asyncio.ensure_future(cache.get("k", failing)) for _ in range(3)]
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*waiters, return_exceptions=True)

    assert [type(r) for r in results] == [RuntimeError] * 3
    assert runs == 1

    async def working() -> int:
        return 7

    assert await cache.get("k", working) == 7


async def test_a_cancelled_caller_does_not_cancel_the_others():
    cache: SingleFlightCache[int] = SingleFlightCache(5.0)
    compute = _Counter()
    compute.release.clear()

    first = asyncio.ensure_future(cache.get("k", compute))
    second = asyncio.ensure_future(cache.get("k", compute))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    compute.release.set()

    assert await second == 1
    assert first.cancelled()
    # And the value it computed is cached.
    assert await cache.get("k", compute) == 1
    assert compute.runs == 1


async def test_object_keys_are_compared_by_identity():
    cache: SingleFlightCache[int] = SingleFlightCache(60.0, max_entries=1)
    compute = _Counter()
    first, second = object(), object()

    assert await cache.get((first,), compute) == 1
    assert await cache.get((second,), compute) == 2
    assert await cache.get((second,), compute) == 2


async def test_invalid_settings_are_refused():
    with pytest.raises(ValueError):
        SingleFlightCache(0)
    with pytest.raises(ValueError):
        SingleFlightCache(1.0, max_entries=0)


async def _timers_due(loop: asyncio.AbstractEventLoop, monkeypatch, seconds: float) -> None:
    """Let the loop run every timer due within *seconds*, without waiting for them."""
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now + seconds)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    monkeypatch.undo()


class _Document:
    """A value whose release a weak reference shows."""


async def test_a_lapsed_value_is_freed_without_being_asked_for(monkeypatch):
    cache: SingleFlightCache[_Document] = SingleFlightCache(30.0)

    async def compute() -> _Document:
        return _Document()

    kept = weakref.ref(await cache.get("k", compute))
    loop = asyncio.get_running_loop()
    await _timers_due(loop, monkeypatch, 29.0)
    assert kept() is not None
    await _timers_due(loop, monkeypatch, 31.0)
    assert kept() is None


async def test_the_timer_of_a_replaced_value_leaves_its_successor(monkeypatch):
    cache: SingleFlightCache[int] = SingleFlightCache(30.0)
    compute = _Counter()
    loop = asyncio.get_running_loop()
    start = loop.time()

    assert await cache.get("k", compute) == 1
    cache.clear()
    # The successor is stored 20 s later, so only the first timer is due at 31 s.
    monkeypatch.setattr(loop, "time", lambda: start + 20.0)
    assert await cache.get("k", compute) == 2
    monkeypatch.undo()
    await _timers_due(loop, monkeypatch, 31.0)
    assert await cache.get("k", compute) == 2


async def test_no_timer_holds_a_cleared_value():
    cache: SingleFlightCache[_Document] = SingleFlightCache(30.0)

    async def compute() -> _Document:
        return _Document()

    kept = weakref.ref(await cache.get("k", compute))
    await asyncio.sleep(0)  # the task that computed it finishes
    cache.clear()
    assert kept() is None
