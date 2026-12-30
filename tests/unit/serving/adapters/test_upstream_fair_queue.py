"""Unit tests for the outbound limiter's fair queue (``UPSTREAM_CONCURRENCY_FAIR_QUEUE``).

With it on, a slot that comes free on a full key goes to the waiting caller who has
had the least time on the key, instead of to whoever asked first (#136). What holds in
either order -- accounting, timeouts, AIMD -- is in ``test_upstream_limiter.py``.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import statistics

import pytest

from serving.adapters import upstream_limiter
from serving.adapters.upstream_limiter import (
    FAIR_QUEUE_MAX_LAG_S,
    UpstreamConcurrencyLimiter,
    UpstreamSaturated,
    key_fingerprint,
)
from serving.config.settings import Settings
from serving.utils import context as req_ctx

PROVIDER = "zai"
KEY = "sk-aaa"
REMOTE = "https://api.z.ai/v4"


class _Clock:
    """``time.monotonic`` for the limiter's module, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(upstream_limiter, "time", fake)
    return fake


def _limiter(**kwargs) -> UpstreamConcurrencyLimiter:
    defaults = {"initial_limit": 1, "max_limit": 1, "acquire_timeout": 5.0, "fair_queue": True}
    return UpstreamConcurrencyLimiter(**{**defaults, **kwargs})


def _bucket(limiter: UpstreamConcurrencyLimiter):
    return limiter._buckets[(PROVIDER, key_fingerprint(KEY))]


async def _acquire(limiter: UpstreamConcurrencyLimiter, user: str | None, **context):
    if user is not None:
        context["user_id"] = user
    with req_ctx.push(**context):
        return await limiter.acquire(PROVIDER, KEY, base_url=REMOTE)


async def _queue(limiter, user: str | None, **context) -> asyncio.Task:
    """Start one request that has to wait, and let it join the queue."""
    task = asyncio.ensure_future(_acquire(limiter, user, **context))
    await asyncio.sleep(0)
    assert not task.done()
    return task


async def _serve_order(clock: _Clock, first_slot, tasks: dict[str, asyncio.Task]) -> list[str]:
    """Give one slot back a second and return the order the waiters got it in."""
    order: list[str] = []
    slot = first_slot
    waiting = dict(tasks)
    while waiting:
        clock.now += 1
        slot.release(status_code=200)
        done, _ = await asyncio.wait(waiting.values(), return_when=asyncio.FIRST_COMPLETED)
        assert len(done) == 1
        name = next(name for name, task in waiting.items() if task in done)
        order.append(name)
        slot = waiting.pop(name).result()
    slot.release(status_code=200)
    return order


async def test_a_light_caller_goes_before_the_backlog_of_a_heavy_one(clock):
    limiter = _limiter()
    held = await _acquire(limiter, "heavy")
    clock.now += 5
    tasks = {f"heavy-{i}": await _queue(limiter, "heavy") for i in range(3)}
    tasks["light"] = await _queue(limiter, "light")

    assert await _serve_order(clock, held, tasks) == ["light", "heavy-0", "heavy-1", "heavy-2"]


async def test_arrival_order_when_turned_off(clock):
    limiter = _limiter(fair_queue=False)
    held = await _acquire(limiter, "heavy")
    clock.now += 5
    tasks = {f"heavy-{i}": await _queue(limiter, "heavy") for i in range(3)}
    tasks["light"] = await _queue(limiter, "light")

    assert await _serve_order(clock, held, tasks) == ["heavy-0", "heavy-1", "heavy-2", "light"]


def test_the_fair_queue_is_the_default():
    assert Settings.model_fields["upstream_concurrency_fair_queue"].default is True
    assert UpstreamConcurrencyLimiter()._fair_queue is True


async def test_a_slot_still_held_counts_for_the_time_it_has_been_held(clock):
    """A caller whose streams have not ended yet has used the key all the same."""
    limiter = _limiter(initial_limit=3, max_limit=3)
    streams = [await _acquire(limiter, "streamer") for _ in range(2)]
    clock.now += 30
    short = await _acquire(limiter, "other")
    clock.now += 10
    tasks = {
        "streamer": await _queue(limiter, "streamer"),
        "other": await _queue(limiter, "other"),
    }

    # 10 slot-seconds against 80, although only "other" has given a slot back.
    assert await _serve_order(clock, short, tasks) == ["other", "streamer"]
    for stream in streams:
        stream.release(status_code=200)


async def test_a_new_caller_starts_level_with_the_least_served(clock):
    """Being new is no credit: it does not get slot after slot until it has caught up."""
    limiter = _limiter(initial_limit=2, max_limit=2)
    held = [await _acquire(limiter, "regular") for _ in range(2)]
    clock.now += 500
    new = [await _queue(limiter, "new") for _ in range(3)]
    regular = await _queue(limiter, "regular")

    clock.now += 1
    held[0].release(status_code=200)
    first = await new[0]
    clock.now += 3
    held[1].release(status_code=200)
    # It has had 3 seconds since it came, and the regular 5 beside the 1,000 before.
    second = await new[1]
    clock.now += 3
    first.release(status_code=200)
    # Now it has had 9, not 9 against the regular's 1,005.
    third = await regular
    assert not new[2].done()
    second.release(status_code=200)
    (await new[2]).release(status_code=200)
    third.release(status_code=200)


async def test_an_hour_alone_on_the_key_is_not_held_against_a_caller_for_an_hour(clock):
    limiter = _limiter()
    slot = await _acquire(limiter, "early")
    clock.now += 3600
    slot.release(status_code=200)

    held = await _acquire(limiter, "late")
    tasks = {"early": await _queue(limiter, "early"), "late": await _queue(limiter, "late")}
    uses = _bucket(limiter).waiters._uses
    assert uses["user_id:early"].used - uses["user_id:late"].used == FAIR_QUEUE_MAX_LAG_S

    # It is behind, so "late" goes first, but only until that much time has passed.
    clock.now += FAIR_QUEUE_MAX_LAG_S / 2
    held.release(status_code=200)
    slot = await tasks["late"]
    again = await _queue(limiter, "late")
    clock.now += FAIR_QUEUE_MAX_LAG_S / 2 + 1
    slot.release(status_code=200)
    (await tasks["early"]).release(status_code=200)
    (await again).release(status_code=200)


async def test_callers_who_used_the_same_share_the_slots_freed_at_once(clock):
    """Several slots freed in one tick are not all taken by whoever queued first."""
    limiter = _limiter(initial_limit=2, max_limit=2)
    held = [await _acquire(limiter, "holder") for _ in range(2)]
    first = [await _queue(limiter, "a") for _ in range(2)]
    second = [await _queue(limiter, "b") for _ in range(2)]

    for slot in held:
        slot.release(status_code=200)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert [task.done() for task in first] == [True, False]
    assert [task.done() for task in second] == [True, False]
    for task in (first[0], second[0]):
        task.result().release(status_code=200)
    for task in (first[1], second[1]):
        (await task).release(status_code=200)


async def test_a_caller_alone_in_the_queue_gets_every_slot(clock):
    """However much it used: nothing is kept back for callers who are not there."""
    limiter = _limiter()
    held = await _acquire(limiter, "heavy")
    clock.now += 10_000
    tasks = {f"heavy-{i}": await _queue(limiter, "heavy") for i in range(3)}

    assert await _serve_order(clock, held, tasks) == ["heavy-0", "heavy-1", "heavy-2"]


async def test_one_account_has_one_share_whichever_key_it_uses(clock):
    limiter = _limiter()
    held = await _acquire(limiter, "heavy", affinity_key="key-1")
    clock.now += 5
    tasks = {
        "heavy": await _queue(limiter, "heavy", affinity_key="key-2"),
        "light": await _queue(limiter, "light", affinity_key="key-3"),
    }
    assert await _serve_order(clock, held, tasks) == ["light", "heavy"]


@pytest.mark.parametrize("user", [None, "anonymous"])
async def test_without_an_account_the_affinity_key_tells_callers_apart(clock, user):
    limiter = _limiter()
    held = await _acquire(limiter, user, affinity_key="ip-1")
    clock.now += 5
    tasks = {
        "same": await _queue(limiter, user, affinity_key="ip-1"),
        "other": await _queue(limiter, user, affinity_key="ip-2"),
    }
    assert await _serve_order(clock, held, tasks) == ["other", "same"]


async def test_an_experiments_copy_is_not_counted_against_its_user(clock):
    """The copy runs as the user, who never sent it."""
    limiter = _limiter(initial_limit=2, max_limit=2)
    copy = await _acquire(limiter, "sampled", shadow_run="exp-1")
    held = await _acquire(limiter, "other")
    clock.now += 5
    tasks = {
        "other": await _queue(limiter, "other"),
        "sampled": await _queue(limiter, "sampled"),
    }
    assert await _serve_order(clock, held, tasks) == ["sampled", "other"]
    copy.release(status_code=200)


async def test_callers_nobody_can_tell_apart_are_not_the_gateway_itself(clock):
    """Their flood must not put the gateway's own health probes behind it."""
    limiter = _limiter()
    held = await _acquire(limiter, "anonymous", affinity_key=None)
    clock.now += 5
    tasks = {
        "unknown": await _queue(limiter, "anonymous", affinity_key=None),
        "probe": await _queue(limiter, None),
    }
    assert await _serve_order(clock, held, tasks) == ["probe", "unknown"]


async def test_the_gateways_own_requests_are_one_caller(clock):
    """A probe has no caller; it neither fails nor waits behind a backlog."""
    limiter = _limiter()
    held = await _acquire(limiter, "heavy")
    clock.now += 5
    tasks = {
        "heavy": await _queue(limiter, "heavy"),
        "probe": await _queue(limiter, None),
    }
    assert await _serve_order(clock, held, tasks) == ["probe", "heavy"]


async def test_a_waiter_that_leaves_is_charged_nothing_and_takes_no_turn():
    limiter = _limiter(acquire_timeout=0.02)
    held = await _acquire(limiter, "holder")
    with pytest.raises(UpstreamSaturated):
        await _acquire(limiter, "timed-out")
    cancelled = await _queue(limiter, "cancelled")
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled

    queue = _bucket(limiter).waiters
    assert len(queue) == 0 and not queue._lines
    assert {name: use.held for name, use in queue._uses.items() if use.held} == {
        "user_id:holder": 1
    }
    held.release(status_code=200)
    (await _acquire(limiter, "next")).release(status_code=200)


async def test_a_slot_granted_to_a_cancelled_waiter_goes_back_uncharged(clock):
    """The grant and the cancellation can land in one tick; the slot must return."""
    limiter = _limiter()
    held = await _acquire(limiter, "holder")
    clock.now += 1
    leaving = await _queue(limiter, "leaving")
    staying = await _queue(limiter, "staying")

    held.release(status_code=200)
    leaving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaving
    (await staying).release(status_code=200)

    bucket = _bucket(limiter)
    assert bucket.in_flight == 0
    assert all(use.held == 0 for use in bucket.waiters._uses.values())


async def test_try_acquire_charges_the_caller_too(clock):
    limiter = _limiter()
    with req_ctx.push(user_id="pooled"):
        slot = limiter.try_acquire(PROVIDER, KEY, base_url=REMOTE)
    assert slot is not None
    clock.now += 5
    tasks = {
        "pooled": await _queue(limiter, "pooled"),
        "light": await _queue(limiter, "light"),
    }
    assert await _serve_order(clock, slot, tasks) == ["light", "pooled"]


async def test_callers_are_forgotten_some_time_after_they_leave(clock):
    limiter = _limiter()
    for index in range(1000):
        slot = await _acquire(limiter, f"user-{index}")
        clock.now += 60
        slot.release(status_code=200)

    assert len(_bucket(limiter).waiters._uses) <= 256


async def test_a_wave_of_finished_waiters_is_dropped_in_one_pass(clock, monkeypatch):
    """A slot can come free after many waits ended and before those tasks have left."""
    limiter = _limiter()
    held = await _acquire(limiter, "holder")
    gone = [await _queue(limiter, f"gone-{index}") for index in range(200)]
    staying = await _queue(limiter, "staying")
    queue = _bucket(limiter).waiters
    for waiter in list(queue._items)[:200]:
        waiter.cancel()

    ranked = 0
    rank = type(queue)._rank

    def counting(self, caller, now):
        nonlocal ranked
        ranked += 1
        return rank(self, caller, now)

    monkeypatch.setattr(type(queue), "_rank", counting)
    held.release(status_code=200)
    (await staying).release(status_code=200)
    assert ranked <= 201 + 1
    await asyncio.gather(*gone, return_exceptions=True)


def test_the_queue_survives_a_new_event_loop(clock):
    """Slots held on a loop that is gone are no longer counted; use is kept."""
    limiter = _limiter()

    async def hold_and_abandon() -> None:
        await _acquire(limiter, "heavy")
        clock.now += 60

    async def serve() -> list[str]:
        held = await _acquire(limiter, "holder")
        assert _bucket(limiter).waiters._uses["user_id:heavy"].held == 0
        tasks = {
            "heavy": await _queue(limiter, "heavy"),
            "light": await _queue(limiter, "light"),
        }
        return await _serve_order(clock, held, tasks)

    asyncio.run(hold_and_abandon())
    assert asyncio.run(serve()) == ["light", "heavy"]


def _simulate(
    bucket,
    clock: _Clock,
    loop: asyncio.AbstractEventLoop,
    callers: dict[str, tuple[float, int, float]],
    *,
    seconds: float,
) -> dict[str, list[tuple[float, float]]]:
    """Run *callers* against one bucket on the fake clock.

    Args:
        callers: For each caller, when it starts, how many requests it keeps open,
            and how long it pauses after one ends before it sends the next. Every
            request holds its slot for 6 seconds.
        seconds: How long to run for.

    Returns:
        For each caller, when each request that got a slot was sent and how long it
        waited, in seconds.
    """
    served: dict[str, list[tuple[float, float]]] = {name: [] for name in callers}
    events: list[tuple[float, int, str, str]] = []
    numbers = itertools.count()
    waiting: dict[asyncio.Future[None], tuple[str, float]] = {}
    start = clock.now

    def at(delay: float, what: str, name: str) -> None:
        heapq.heappush(events, (clock.now + delay, next(numbers), what, name))

    for name, (begins, open_requests, _) in callers.items():
        for request in range(open_requests):
            at(begins + 0.1 * request, "ask", name)

    while events[0][0] < start + seconds:
        clock.now, _, what, name = heapq.heappop(events)
        if what == "ask":
            waiter = loop.create_future()
            waiting[waiter] = (name, clock.now)
            bucket.waiters.append(waiter, name)
            bucket.wake_waiters()
        else:
            at(callers[name][2], "ask", name)
            bucket.complete(None, name)
        for waiter in [waiter for waiter in waiting if waiter.done()]:
            name, since = waiting.pop(waiter)
            served[name].append((since - start, clock.now - since))
            at(6.0, "finish", name)
    return served


async def _in_either_order(clock, callers, *, seconds: float) -> dict[bool, dict]:
    """Simulate *callers* on a key of 8 slots in arrival order and fairly."""
    loop = asyncio.get_running_loop()
    results = {}
    for fair in (False, True):
        limiter = _limiter(initial_limit=8, max_limit=8, fair_queue=fair)
        bucket = limiter._bucket_for(PROVIDER, KEY)
        bucket.rebind_loop(loop)
        results[fair] = _simulate(bucket, clock, loop, callers, seconds=seconds)
    return results


def _waits(served, kind: str, since: float = 0.0) -> list[float]:
    """The waits of the requests that callers of *kind* sent from *since* on."""
    return [
        wait
        for name, requests in served.items()
        if name.startswith(kind)
        for sent, wait in requests
        if sent >= since
    ]


async def test_light_callers_barely_wait_through_a_flood(clock):
    """The case of #136: benchmarks keep a key full while others use it now and then."""
    callers = {f"heavy-{index}": (0.0, 3, 0.0) for index in range(16)}
    callers |= {f"light-{index}": (5.0 * (index + 1), 1, 20.0) for index in range(4)}
    results = await _in_either_order(clock, callers, seconds=600)

    # In arrival order a light request waits behind the 40 or so queued ones, for
    # longer than the default acquire timeout, when it would have given up.
    assert statistics.median(_waits(results[False], "light")) > 30
    # Served fairly it waits for one of the eight slots to come free, or for the
    # one after when they all went at once.
    fair = _waits(results[True], "light")
    assert statistics.median(fair) <= 6
    assert max(fair) <= 12
    # And the key does as much work: no slot was kept idle for them.
    work = {order: sum(map(len, served.values())) for order, served in results.items()}
    assert work[True] >= work[False] * 0.98


async def test_a_new_benchmark_does_not_push_the_regulars_aside(clock):
    """The first minute of a flood is when it hurts, and its sender has no history."""
    # Regulars out of step with one another, who leave the key some room.
    callers = {f"regular-{index}": (1.7 * index, 1, 13.0 + 0.3 * index) for index in range(12)}
    callers["bench"] = (600.0, 100, 0.0)
    results = await _in_either_order(clock, callers, seconds=720)

    assert max(_waits(results[False], "regular", since=600)) > 30
    assert max(_waits(results[True], "regular", since=600)) <= 6


async def test_an_early_caller_is_not_shut_out_when_others_arrive(clock):
    """An hour alone on the key must not cost it the next hour."""
    callers = {"early": (0.0, 8, 0.0)}
    callers |= {f"other-{index}": (3600 + 0.3 * index, 1, 0.0) for index in range(20)}
    results = await _in_either_order(clock, callers, seconds=3600 + 900)

    got = [sent + wait for sent, wait in results[True]["early"]]
    # The slots it already held when they came are its own until those requests end.
    turns = [when for when in got if when > 3600 + 10]
    assert turns[0] < 3600 + 180
    # From then on it has its share like the rest, one of 21 of the key's 8 slots.
    share = len(turns) / (sum(map(len, results[True].values())) - len(got) + len(turns))
    assert 0.5 / 21 < share < 2 / 21
