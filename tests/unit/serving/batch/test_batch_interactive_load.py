"""InteractiveLoad: in-flight interactive requests per model."""

from __future__ import annotations

import time

import pytest

from serving.batch.interactive_load import InteractiveLoad, SharedInteractiveLoad


def test_never_negative():
    load = InteractiveLoad()
    outer = load.track("a")
    inner = load.track("a")
    outer.__enter__()
    inner.__enter__()
    load._in_flight.clear()  # an exit with nothing counted must not go below zero

    inner.__exit__(None, None, None)
    outer.__exit__(None, None, None)

    assert load.in_flight("a") == 0


class _PublishStore:
    """Records what is published; a write fails while ``down``."""

    def __init__(self) -> None:
        self.published: list[dict[str, int]] = []
        self.down = False

    async def publish_interactive_load(self, *, process_id, load):
        self.published.append(load)
        if self.down:
            raise OSError("down")


@pytest.fixture
def clock(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


async def _tick(shared: SharedInteractiveLoad, clock: list[float], times: int = 1) -> None:
    for _ in range(times):
        clock[0] += shared.publish_seconds
        await shared.publish()


async def test_an_idle_process_publishes_only_its_heartbeat(clock):
    # An empty load has no counts to keep fresh, yet it was written every 2 s.
    store = _PublishStore()
    shared = SharedInteractiveLoad(store, process_id="p", local=InteractiveLoad())
    await shared.publish()

    await _tick(shared, clock, times=30)  # a minute

    assert store.published == [{}] * 7


async def test_load_is_published_every_time_and_its_end_at_once(clock):
    store = _PublishStore()
    local = InteractiveLoad()
    shared = SharedInteractiveLoad(store, process_id="p", local=local)
    await shared.publish()

    with local.track("a"):
        await _tick(shared, clock, times=3)
    await _tick(shared, clock, times=2)

    assert store.published == [{}, {"a": 1}, {"a": 1}, {"a": 1}, {}]


async def test_an_empty_load_that_could_not_be_published_is_tried_again(clock):
    store = _PublishStore()
    shared = SharedInteractiveLoad(store, process_id="p", local=InteractiveLoad())
    store.down = True
    with pytest.raises(OSError, match="down"):
        await shared.publish()

    store.down = False
    await _tick(shared, clock)

    assert store.published == [{}, {}]
