"""The results writer: one row at a time, bounded, never blocking the caller."""

from __future__ import annotations

import asyncio

from serving.experiments.writer import ResultWriter
from serving.storage.experiment_store import ExperimentResult


def _sample(n: int) -> ExperimentResult:
    return ExperimentResult(
        experiment_id="e1",
        experiment_version=1,
        variant_kind="engine",
        shadow_request_id=f"shd_{n}",
        source_model="chat-a",
        surface="chat",
        target_mode="route",
        target_model="chat-a",
    )


class _Store:
    def __init__(self, *, gate: asyncio.Event | None = None, result: bool = True) -> None:
        self.recorded: list[str] = []
        self.gate = gate
        self.result = result
        self.concurrent = 0
        self.max_concurrent = 0

    async def record(self, sample: ExperimentResult) -> bool:
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        try:
            if self.gate is not None:
                await self.gate.wait()
            self.recorded.append(sample.shadow_request_id)
            return self.result
        finally:
            self.concurrent -= 1


async def test_rows_are_written_one_at_a_time_in_order():
    store = _Store()
    writer = ResultWriter(store)
    writer.start()
    for n in range(5):
        writer.put(_sample(n))
    await writer.stop(timeout_s=2)
    assert store.recorded == [f"shd_{n}" for n in range(5)]
    assert store.max_concurrent == 1
    assert (writer.written, writer.dropped, writer.unwritten) == (5, 0, 0)


async def test_a_full_queue_drops_its_oldest_row():
    gate = asyncio.Event()
    store = _Store(gate=gate)
    writer = ResultWriter(store, max_queued=2)
    writer.start()
    writer.put(_sample(0))
    await asyncio.sleep(0)  # the worker takes shd_0 and waits on the store
    for n in range(1, 5):
        writer.put(_sample(n))
    assert writer.dropped == 2
    assert writer.unwritten == 3
    gate.set()
    await writer.stop(timeout_s=2)
    assert store.recorded == ["shd_0", "shd_3", "shd_4"]


async def test_stop_gives_up_after_its_timeout_and_counts_what_it_left():
    store = _Store(gate=asyncio.Event())
    writer = ResultWriter(store)
    writer.start()
    for n in range(3):
        writer.put(_sample(n))
    await asyncio.sleep(0)
    await writer.stop(timeout_s=0.05)
    assert store.recorded == []
    assert writer.dropped == 2
    # A stopped writer takes nothing more.
    writer.put(_sample(9))
    assert writer.dropped == 3
    assert writer.unwritten == 0


async def test_refused_rows_are_counted_apart():
    store = _Store(result=False)
    told: list[str] = []
    writer = ResultWriter(store, on_written=lambda sample: told.append(sample.shadow_request_id))
    writer.start()
    writer.put(_sample(0))
    await writer.stop(timeout_s=2)
    assert (writer.written, writer.not_written) == (0, 1)
    assert told == []


async def test_each_row_written_is_told_and_a_failing_listener_stops_nothing():
    store = _Store()
    told: list[str] = []

    def listen(sample: ExperimentResult) -> None:
        told.append(sample.shadow_request_id)
        raise RuntimeError("the listener broke")

    writer = ResultWriter(store, on_written=listen)
    writer.start()
    for n in range(3):
        writer.put(_sample(n))
    await writer.stop(timeout_s=2)
    assert told == ["shd_0", "shd_1", "shd_2"]
    assert (writer.written, writer.not_written) == (3, 0)


async def test_stopping_a_writer_never_started_drops_its_queue():
    writer = ResultWriter(_Store())
    writer.put(_sample(0))
    await writer.stop()
    assert writer.dropped == 1
