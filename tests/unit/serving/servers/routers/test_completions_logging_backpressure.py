"""Regression tests for the bounded request-log queue (issue #133).

Before the fix, ``CompletionsLogger.schedule_log`` spawned one asyncio task
per payload with no admission bound: a stalled database accumulated one
pending task (plus its full prompt/response payload) per completed request,
graceful shutdown never waited for them, and queued billing rows were lost.
"""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest

from serving.observability.alert_config import TrackedTaskFailureRateConfig
from serving.observability.alert_rules import TrackedTaskFailureRateRule
from serving.observability.log_handler import (
    AlertingLogHandler,
    install_alert_log_handler,
    uninstall_alert_log_handler,
)
from serving.servers import handoff
from serving.servers.routers import completions_logging
from serving.servers.routers.completions_logging import (
    _LOG_BATCH_MAX_SIZE,
    _LOG_QUEUE_MAXSIZE,
    _LOG_WORKERS,
    CompletionsLogger,
)
from serving.utils import context as req_ctx


def _store(hang: asyncio.Event | None = None) -> MagicMock:
    store = MagicMock()
    if hang is None:
        store.log_request = AsyncMock(return_value=None)
    else:

        async def _slow(**kwargs: object) -> None:
            await hang.wait()

        store.log_request = AsyncMock(side_effect=_slow)
    return store


async def _wait_for_writes(store: MagicMock, count: int) -> None:
    """Pump the loop until the pool has pulled ``count`` payloads."""
    for _ in range(200):
        if store.log_request.await_count >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"expected {count} writes, saw {store.log_request.await_count}")


async def _wait_for_first_write(store: MagicMock) -> None:
    """Pump the loop until the worker has pulled the first payload."""
    await _wait_for_writes(store, 1)


@pytest.mark.asyncio
async def test_stalled_db_bounds_queued_payloads():
    """A stalled DB must not accumulate one pending task per request."""
    hang = asyncio.Event()
    store = _store(hang)
    cl = CompletionsLogger(log_store=store)

    cl.schedule_log("req-0", {"request_id": "req-0"})
    await _wait_for_first_write(store)

    total = _LOG_QUEUE_MAXSIZE + 976
    for i in range(1, total):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
        if i % 64 == 0:
            await asyncio.sleep(0)

    # A fixed worker pool instead of one task per write, and the queued
    # payload count remains capped; everything beyond the survivors was
    # dropped loudly, not silently piled up.
    assert cl._queue.qsize() <= _LOG_QUEUE_MAXSIZE
    assert len(cl._background_tasks) == _LOG_WORKERS
    # The queue plus the workers' in-flight rows hold at most the bound; no
    # per-request tasks exist.
    admitted = store.log_request.await_count + cl._queue.qsize()
    assert total - admitted == cl._dropped_count

    hang.set()
    await cl.stop()
    # Draining writes exactly the admitted survivors; drops are unchanged.
    assert store.log_request.await_count == admitted
    assert cl._dropped_count == total - admitted


@pytest.mark.asyncio
async def test_stop_is_idempotent_and_stops_the_worker():
    cl = CompletionsLogger(log_store=_store())
    cl.schedule_log("req-1", {"request_id": "req-1"})
    await cl.stop()
    await cl.stop()
    assert cl._workers is None


@pytest.mark.asyncio
async def test_concurrent_stop_calls_wait_for_the_same_drain():
    """A second stop must not mark STOPPED while the first is still draining."""
    hang = asyncio.Event()
    store = _store(hang)
    cl = CompletionsLogger(log_store=store)
    count = 8
    for i in range(count):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await _wait_for_writes(store, _LOG_WORKERS)

    first = asyncio.create_task(cl.stop())
    for _ in range(100):
        if cl._lifecycle.value == "stopping":
            break
        await asyncio.sleep(0)
    assert cl._lifecycle.value == "stopping"

    second = asyncio.create_task(cl.stop())
    await asyncio.sleep(0)
    assert not first.done()
    assert not second.done()
    # The second caller has not jumped the drain to publish a terminal state.
    assert cl._lifecycle.value == "stopping"
    assert cl._workers is not None

    hang.set()
    await asyncio.gather(first, second)

    assert cl._lifecycle.value == "stopped"
    assert cl._workers is None
    assert cl._in_flight == 0
    assert store.log_request.await_count == count


@pytest.mark.asyncio
async def test_cancelling_the_stop_owner_still_releases_concurrent_callers():
    """Cancelling the caller doing the drain must not strand another stop().

    Cancellation still propagates to the owner, but its finally block ends the
    pool and wakes the waiter, which then observes the same terminal state.
    """
    hang = asyncio.Event()
    store = _store(hang)
    cl = CompletionsLogger(log_store=store)
    for i in range(8):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await _wait_for_writes(store, _LOG_WORKERS)

    owner = asyncio.create_task(cl.stop())
    for _ in range(100):
        if cl._lifecycle.value == "stopping":
            break
        await asyncio.sleep(0)
    assert cl._lifecycle.value == "stopping"
    waiter = asyncio.create_task(cl.stop())
    await asyncio.sleep(0)
    assert not owner.done()
    assert not waiter.done()

    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    await asyncio.wait_for(waiter, timeout=1.0)

    assert cl._lifecycle.value == "stopped"
    assert cl._workers is None
    assert cl._in_flight == 0
    await asyncio.sleep(0)
    assert not cl._background_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scheduled", "expected_queued", "expected_inflight"),
    [
        # Three blocked writes and an empty queue: the old message said
        # "0 queued payloads discarded", which read as no loss even though
        # every in-flight write was cancelled.
        (3, 0, 3),
        # Both kinds of loss at once: four writes in flight, two still queued.
        (6, 2, 4),
    ],
)
async def test_stop_timeout_reports_queued_and_inflight_loss(
    caplog,
    scheduled: int,
    expected_queued: int,
    expected_inflight: int,
):
    hang = asyncio.Event()
    store = _store(hang)
    cl = CompletionsLogger(log_store=store)
    for i in range(scheduled):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await _wait_for_writes(store, min(scheduled, _LOG_WORKERS))

    with caplog.at_level(logging.ERROR, logger="serving.servers.routers.completions_logging"):
        await cl.stop(timeout=0.05)

    assert "timed out" in caplog.text
    assert f"discarded {expected_queued} queued row(s)" in caplog.text
    assert f"{expected_inflight} in-flight write(s) were cancelled" in caplog.text
    assert "outcome is uncertain" in caplog.text
    timeout_records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "request_log_drain_timeout"
    ]
    assert len(timeout_records) == 1
    assert timeout_records[0].queued_rows_discarded == expected_queued
    assert timeout_records[0].inflight_writes_uncertain == expected_inflight
    # The timeout path still ends the pool rather than leaking it.
    assert cl._in_flight == 0
    assert cl._workers is None
    hang.set()
    await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# Lifecycle: admission during shutdown, and a dead worker (2026-10-20 audit).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_unexpected_exit_preserves_pending_logs(caplog):
    """A worker that dies unexpectedly must not leave the queue accepting
    payloads with no consumer: pending rows are preserved and consumption
    restarts over the SAME queue, exactly once."""
    hang = asyncio.Event()
    store = _store(hang)
    cl = CompletionsLogger(log_store=store)

    for i in range(6):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await _wait_for_writes(store, _LOG_WORKERS)
    assert cl._workers and cl._queue is not None
    dead_worker = cl._workers[0]
    dead_worker.cancel()
    with contextlib_suppress():
        await dead_worker
    # Actual non-empty pending rows, not ``qsize() >= 0``. Six rows were
    # scheduled; four had been pulled and two are still queued.
    started = {call.kwargs["request_id"] for call in store.log_request.await_args_list}
    pending_before = [f"req-{i}" for i in range(6) if f"req-{i}" not in started]
    assert pending_before
    assert cl._queue.qsize() == len(pending_before)

    # The dead worker must be detected on the next admission, pending rows
    # preserved, and a new consumer started over the same queue.
    with caplog.at_level(logging.ERROR, logger="serving.servers.routers.completions_logging"):
        cl.schedule_log("req-6", {"request_id": "req-6"})
        hang.set()
        cl.schedule_log("req-7", {"request_id": "req-7"})
        await cl.stop()

    assert (
        "Request-log worker terminated unexpectedly" in caplog.text
        or "Request-log workers died" in caplog.text
    )
    assert cl._queue is not None and cl._queue.qsize() == 0  # restarted consumer drained it
    ids = [call.kwargs["request_id"] for call in store.log_request.await_args_list]
    assert set(pending_before) <= set(ids)
    assert "req-6" in ids and "req-7" in ids
    # The replacement joined the three live workers and all four ended with
    # stop(); nothing is left running.
    assert cl._workers is None


@pytest.mark.asyncio
async def test_stop_recovers_dead_workers_without_a_later_producer(caplog):
    """stop() itself must replace a dead pool, not wait out the drain timeout.

    No ``schedule_log`` follows the worker deaths here: the only trigger left
    is shutdown. The queued rows are the only copy of those reports, so the
    drain must repair the consumer before joining the queue.
    """
    hang = asyncio.Event()
    store = _store(hang)
    cl = CompletionsLogger(log_store=store)
    total = 10
    for i in range(total):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await _wait_for_writes(store, _LOG_WORKERS)

    assert cl._workers and cl._queue is not None
    started = {call.kwargs["request_id"] for call in store.log_request.await_args_list}
    pending = [f"req-{i}" for i in range(total) if f"req-{i}" not in started]
    assert pending
    assert cl._queue.qsize() == len(pending)

    for worker in cl._workers:
        worker.cancel()
        with contextlib_suppress():
            await worker
    # Let the repaired pool write the rows that were already queued.
    hang.set()

    with caplog.at_level(logging.ERROR, logger="serving.servers.routers.completions_logging"):
        await cl.stop(timeout=1.0)

    written = {call.kwargs["request_id"] for call in store.log_request.await_args_list}
    assert set(pending) <= written
    assert "timed out" not in caplog.text
    assert "terminated before drain" in caplog.text
    assert cl._workers is None
    assert cl._queue is not None and cl._queue.qsize() == 0


@pytest.mark.asyncio
async def test_worker_death_on_dead_loop_preserves_pending_and_refuses(caplog):
    """A worker that died on a loop other than the caller's cannot be
    restarted safely here; pending rows are kept (not wiped into an empty
    queue) and the admission is refused loudly."""
    hang = asyncio.Event()
    store = _store(hang)
    cl = CompletionsLogger(log_store=store)

    for i in range(6):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await _wait_for_writes(store, _LOG_WORKERS)
    dead_loop_original = cl._queue_loop
    assert dead_loop_original is not None and dead_loop_original is asyncio.get_running_loop()
    assert cl._queue is not None
    queue_before = cl._queue
    started = {call.kwargs["request_id"] for call in store.log_request.await_args_list}
    pending_before = [f"req-{i}" for i in range(6) if f"req-{i}" not in started]
    assert pending_before
    assert cl._queue.qsize() == len(pending_before)

    assert cl._workers
    for worker in cl._workers:
        worker.cancel()
        with contextlib_suppress():
            await worker
    # Simulate the queue belonging to a now-dead loop.
    dead_loop = asyncio.new_event_loop()
    cl._queue_loop = dead_loop
    try:
        with caplog.at_level(logging.ERROR, logger="serving.servers.routers.completions_logging"):
            cl.schedule_log("req-6", {"request_id": "req-6"})

        assert "refusing payload" in caplog.text
        # Pending rows preserved — the queue was NOT replaced with an empty one.
        assert cl._queue is queue_before
        assert cl._queue.qsize() == len(pending_before)
        assert cl._log_store.log_request.await_count == _LOG_WORKERS
    finally:
        hang.set()
        dead_loop.close()


def contextlib_suppress():
    import contextlib

    return contextlib.suppress(asyncio.CancelledError)


@pytest.mark.asyncio
async def test_stop_then_restart_is_not_possible_but_refusal_is_loud(caplog):
    """stop() is terminal: a restart must never produce two concurrent
    consumers of one queue. Post-stop admission is refused with the
    lifecycle named."""
    store = _store()
    cl = CompletionsLogger(log_store=store)
    cl.schedule_log("req-1", {"request_id": "req-1"})
    await cl.stop()

    assert cl._lifecycle.value == "stopped"
    with caplog.at_level(logging.ERROR, logger="serving.servers.routers.completions_logging"):
        cl.schedule_log("req-2", {"request_id": "req-2"})

    assert "Request-log admission refused" in caplog.text
    assert cl._log_store.log_request.await_count == 1


@pytest.mark.asyncio
async def test_fixed_pool_drains_concurrent_rows_faster_than_one_writer():
    """Multiple database writes overlap; one row no longer gates the queue.

    A write lasts until the test ends it, so the drain is counted in rounds of
    writes, not in seconds. One writer would need a round for every row.
    """
    hang = asyncio.Event()
    store = _store(hang)
    cl = CompletionsLogger(log_store=store)
    rounds = 3
    count = rounds * _LOG_WORKERS
    for i in range(count):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})

    for round_number in range(1, rounds + 1):
        await _wait_for_writes(store, round_number * _LOG_WORKERS)
        # End the writes under way; the ones that follow wait again.
        hang.set()
        hang.clear()
    await cl.stop()

    assert store.log_request.await_count == count
    assert rounds < count


@pytest.mark.asyncio
async def test_messages_surface_uses_bounded_queue_and_shutdown_drain(monkeypatch):
    """`/v1/messages` no longer creates its own unbounded logging task.

    Its payload goes through the shared CompletionsLogger: the same bounded
    queue and shutdown drain as chat and embeddings. The quota cost increment
    stays outside this assertion.
    """
    from serving.surfaces.messages import settlement as settlement_mod

    store = _store()
    cl = CompletionsLogger(log_store=store)
    created: list[asyncio.Task] = []
    real_create_task = asyncio.create_task

    def _capture_create_task(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        created.append(task)
        return task

    monkeypatch.setattr(asyncio, "create_task", _capture_create_task)
    settlement_mod._schedule_log_store_task(
        request_id="amsg-1",
        model_id="claude",
        provider="anthropic",
        usage={},
        latency_ms=1,
        status_code=200,
        pricing={},
        metadata={},
        params={},
        op_store=None,
        completions_logger=cl,
    )
    await cl.stop()

    # ``usage={}`` reports no cache usage, so the cache keys are omitted (stored
    # NULL, unknown) rather than logged as a fabricated 0 (a measured miss).
    store.log_request.assert_awaited_once_with(
        request_id="amsg-1",
        model_id="claude",
        served_model_id=None,
        provider="anthropic",
        prompt=[],
        response=None,
        usage={
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
        latency_ms=1,
        status_code=200,
        params={},
        metadata={},
        pricing={},
        ttft_ms=None,
        error=None,
        request_payload=None,
    )
    # Every task was a fixed-pool request-log worker; the Messages helper
    # created none of its own.
    assert 1 <= len(created) <= _LOG_WORKERS
    assert all(task.get_name().startswith("request_log_worker") for task in created)


@pytest.mark.asyncio
async def test_messages_stream_log_survives_shutdown_before_store_cleanup():
    """Rows queued by the Messages stream are drained by app shutdown order."""
    from serving.servers.routers import anthropic_messages as amod

    store = _store()
    cl = CompletionsLogger(log_store=store)
    amod._schedule_log_store_task(
        request_id="amsg-stream",
        model_id="claude",
        provider="anthropic",
        usage={"input_tokens": 3, "output_tokens": 4},
        latency_ms=9,
        status_code=200,
        pricing={},
        metadata={},
        params={},
        completions_logger=cl,
    )
    assert store.log_request.await_count == 0
    await cl.stop()
    assert store.log_request.await_count == 1


@pytest.mark.asyncio
async def test_a_row_whose_write_failed_is_counted_for_the_handoff():
    """Never written and never retried: the release handoff must not see it as done."""
    store = MagicMock()
    store.log_request = AsyncMock(side_effect=[RuntimeError("db down"), None])
    cl = CompletionsLogger(log_store=store)

    cl.schedule_log("req-1", {"request_id": "req-1"})
    cl.schedule_log("req-2", {"request_id": "req-2"})
    await _wait_for_writes(store, 2)
    await cl.stop()

    assert cl.pending() == {"queued": 0, "writing": 0, "dropped": 0, "failed": 1, "finished": True}


def _batch_store(
    *,
    log_requests: AsyncMock | None = None,
    log_request: AsyncMock | None = None,
) -> MagicMock:
    store = MagicMock()
    store.batch_log_requests = True
    store.log_requests = log_requests or AsyncMock(return_value=None)
    store.log_request = log_request or AsyncMock(return_value=None)
    return store


@pytest.mark.asyncio
@pytest.mark.parametrize("collecting", [False, True], ids=["queued", "collecting"])
async def test_batching_store_coalesces_burst_preserves_reservation_and_drains_fast_on_stop(
    monkeypatch, collecting: bool
):
    """Bursts coalesce into multi-row writes while preserving per-row context and fast stop().

    stop() finds the rows still queued, or a worker that has taken the first
    one and is waiting for more.
    """
    # An hour is far beyond the drain's own limit: a stop() that waited for the
    # window would lose the rows.
    monkeypatch.setattr("serving.servers.routers.completions_logging._LOG_BATCH_WINDOW_S", 3600.0)
    store = _batch_store()
    cl = CompletionsLogger(log_store=store)
    count = 20
    for i in range(count):
        cost = Decimal(f"0.0000{i:02d}")
        reservation = SimpleNamespace(
            reservation_id=f"res-{i}",
            cost=lambda amount=cost: amount,
            charged_by_day=lambda amount=cost: [("2026-12-24", amount, 1)],
        )
        with req_ctx.push(**{req_ctx.SPEND_RESERVATION: reservation}):
            cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}", "metadata": {"seq": i}})
        if collecting and i == 0:
            await asyncio.sleep(0)
            assert cl.pending()["writing"] == 1

    await cl.stop()

    store.log_request.assert_not_awaited()
    store.log_requests.assert_awaited_once()
    (rows,) = store.log_requests.await_args.args
    assert [(row["request_id"], row["metadata"]["spend_reservation"]) for row in rows] == [
        (f"req-{i}", f"res-{i}") for i in range(count)
    ]
    assert cl.pending() == {"queued": 0, "writing": 0, "dropped": 0, "failed": 0, "finished": True}


@pytest.mark.asyncio
async def test_batch_data_error_falls_back_per_row_and_keeps_valid_siblings():
    """One malformed row must not discard valid siblings in the same batch."""
    persisted: list[str] = []

    async def _write_one(**kwargs: object) -> None:
        rid = str(kwargs["request_id"])
        if rid == "req-2":
            raise ValueError("bad row")
        persisted.append(rid)

    store = _batch_store(
        log_requests=AsyncMock(side_effect=ValueError("invalid jsonb")),
        log_request=AsyncMock(side_effect=_write_one),
    )
    cl = CompletionsLogger(log_store=store)
    for i in range(4):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await cl.stop()

    assert store.log_requests.await_count >= 1
    assert sorted(persisted) == ["req-0", "req-1", "req-3"]
    assert cl.pending() == {"queued": 0, "writing": 0, "dropped": 0, "failed": 1, "finished": True}


@pytest.mark.asyncio
async def test_batch_unavailable_error_fast_fails_without_per_row_replay(caplog):
    """Database/pool unavailability fails the whole batch once instead of replaying every row."""
    store = _batch_store(
        log_requests=AsyncMock(side_effect=OSError("connection lost")),
        log_request=AsyncMock(return_value=None),
    )
    cl = CompletionsLogger(log_store=store)
    with caplog.at_level(logging.WARNING, logger="serving.observability.tracked_tasks"):
        for i in range(4):
            cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
        await cl.stop()

    assert store.log_requests.await_count >= 1
    assert store.log_request.await_count == 0
    assert cl.pending() == {"queued": 0, "writing": 0, "dropped": 0, "failed": 4, "finished": True}
    failed_events = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "tracked_task_completed"
        and getattr(record, "task_name", None) == "request_log"
        and getattr(record, "success", None) is False
    ]
    assert len(failed_events) == 4


async def _wait_until_written(cl: CompletionsLogger) -> None:
    """Pump the loop, without stopping the logger, until no row is waiting or being written."""
    async with asyncio.timeout(5):
        while not cl.pending()["finished"]:
            await asyncio.sleep(0)


def _retry_delays(monkeypatch, *delays: float, budget: float = 3600.0) -> None:
    monkeypatch.setattr(completions_logging, "_LOG_BATCH_WINDOW_S", 0.0)
    monkeypatch.setattr(completions_logging, "_LOG_RETRY_DELAYS_S", delays, raising=False)
    monkeypatch.setattr(completions_logging, "_LOG_RETRY_BUDGET_S", budget, raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [1, 4], ids=["single", "batch"])
async def test_a_write_the_database_was_briefly_unavailable_for_is_sent_again(monkeypatch, rows):
    _retry_delays(monkeypatch, 0.0, 0.0)
    write = AsyncMock(side_effect=[OSError("connection lost"), None])
    store = _batch_store(**{"log_request" if rows == 1 else "log_requests": write})
    cl = CompletionsLogger(log_store=store)
    for i in range(rows):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await _wait_until_written(cl)

    assert write.await_count == 2
    assert write.await_args_list[0] == write.await_args_list[1]
    assert store.log_request.await_count + store.log_requests.await_count == 2
    assert cl.pending() == {"queued": 0, "writing": 0, "dropped": 0, "failed": 0, "finished": True}
    await cl.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [1, 4], ids=["single", "batch"])
@pytest.mark.parametrize(
    ("error", "budget", "attempts"),
    [
        (OSError("connection lost"), 3600.0, 3),
        (OSError("connection lost"), -1.0, 1),
        (asyncpg.InterfaceError("pool is closed"), 3600.0, 1),
    ],
    ids=["unavailable", "out-of-time", "closed-pool"],
)
async def test_a_write_that_keeps_failing_is_given_up_and_counted_once(
    monkeypatch, rows, error, budget, attempts
):
    _retry_delays(monkeypatch, 0.0, 0.0, budget=budget)
    write = AsyncMock(side_effect=error)
    store = _batch_store(**{"log_request" if rows == 1 else "log_requests": write})
    cl = CompletionsLogger(log_store=store)
    for i in range(rows):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await _wait_until_written(cl)

    assert write.await_count == attempts
    assert store.log_request.await_count + store.log_requests.await_count == attempts
    assert cl.pending()["failed"] == rows
    await cl.stop()


@pytest.mark.asyncio
async def test_stop_ends_a_back_off_and_the_rows_are_still_written(monkeypatch):
    # An hour is far beyond the drain's own limit: a stop() that waited for the
    # back-off would lose the rows.
    _retry_delays(monkeypatch, 3600.0, budget=7200.0)
    failed = asyncio.Event()

    async def _write(_rows: list[dict[str, object]]) -> None:
        if not failed.is_set():
            failed.set()
            raise OSError("connection lost")

    store = _batch_store(log_requests=AsyncMock(side_effect=_write))
    cl = CompletionsLogger(log_store=store)
    for i in range(4):
        cl.schedule_log(f"req-{i}", {"request_id": f"req-{i}"})
    await asyncio.wait_for(failed.wait(), 5)
    for _ in range(5):
        await asyncio.sleep(0)
    assert cl.pending()["writing"] == 4

    await cl.stop(timeout=5)

    assert store.log_requests.await_count == 2
    assert cl.pending() == {"queued": 0, "writing": 0, "dropped": 0, "failed": 0, "finished": True}


@pytest.mark.asyncio
async def test_batch_reservation_metadata_error_counts_failure_and_keeps_valid_siblings():
    """A reservation error on one row must not drop siblings or hide the failure from handoff."""
    written: list[dict[str, object]] = []

    async def _write_batch(rows: list[dict[str, object]]) -> None:
        written.extend(rows)

    store = _batch_store(log_requests=AsyncMock(side_effect=_write_batch))
    cl = CompletionsLogger(log_store=store)

    def _broken_cost() -> Decimal:
        raise RuntimeError("corrupt reservation")

    valid_0 = SimpleNamespace(
        reservation_id="res-0",
        cost=lambda: Decimal("0.000010"),
        charged_by_day=lambda: [("2026-12-24", Decimal("0.000010"), 1)],
    )
    broken_1 = SimpleNamespace(
        reservation_id="res-1",
        cost=_broken_cost,
        charged_by_day=lambda: [],
    )
    valid_2 = SimpleNamespace(
        reservation_id="res-2",
        cost=lambda: Decimal("0.000020"),
        charged_by_day=lambda: [("2026-12-24", Decimal("0.000020"), 1)],
    )

    for idx, res in enumerate((valid_0, broken_1, valid_2)):
        with req_ctx.push(**{req_ctx.SPEND_RESERVATION: res}):
            cl.schedule_log(f"req-{idx}", {"request_id": f"req-{idx}", "metadata": {"seq": idx}})

    await cl.stop()

    assert [row["request_id"] for row in written] == ["req-0", "req-2"]
    assert [row["metadata"]["spend_reservation"] for row in written] == ["res-0", "res-2"]
    assert cl.pending() == {"queued": 0, "writing": 0, "dropped": 0, "failed": 1, "finished": True}
    assert "request_log_lost" in handoff.blockers(SimpleNamespace(completions_logger=cl))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["reservation_error", "db_row_error"])
async def test_batch_partial_failure_keeps_per_row_failure_rate_denominator(caplog, failure_mode):
    """One failing row in a 64-row batch must register as 1/64 (1.56%), not 1/1 (100%)."""
    persisted: list[str] = []

    async def _write_batch(rows: list[dict[str, object]]) -> None:
        if failure_mode == "db_row_error":
            raise ValueError("invalid row in batch")
        persisted.extend(str(row["request_id"]) for row in rows)

    async def _write_single(**kwargs: object) -> None:
        rid = str(kwargs["request_id"])
        if failure_mode == "db_row_error" and rid == "req-7":
            raise ValueError("bad row")
        persisted.append(rid)

    store = _batch_store(
        log_requests=AsyncMock(side_effect=_write_batch),
        log_request=AsyncMock(side_effect=_write_single),
    )
    cl = CompletionsLogger(log_store=store)
    handler = AlertingLogHandler(maxsize=1_000)
    install_alert_log_handler(handler)
    try:
        with caplog.at_level(logging.INFO, logger="serving.observability.tracked_tasks"):
            for idx in range(_LOG_BATCH_MAX_SIZE):
                if failure_mode == "reservation_error" and idx == 7:
                    broken = SimpleNamespace(
                        reservation_id="res-bad",
                        cost=MagicMock(side_effect=RuntimeError("corrupt reservation")),
                        charged_by_day=lambda: [],
                    )
                    with req_ctx.push(**{req_ctx.SPEND_RESERVATION: broken}):
                        cl.schedule_log(f"req-{idx}", {"request_id": f"req-{idx}"})
                else:
                    cl.schedule_log(f"req-{idx}", {"request_id": f"req-{idx}"})
            await cl.stop()

        records: list[logging.LogRecord] = []
        while not handler.queue.empty():
            rec = handler.queue.get_nowait()
            if (
                getattr(rec, "event", None) == "tracked_task_completed"
                and getattr(rec, "task_name", None) == "request_log"
            ):
                records.append(rec)
    finally:
        uninstall_alert_log_handler(handler)

    assert store.log_requests.await_count == 1
    assert len(persisted) == _LOG_BATCH_MAX_SIZE - 1
    assert "req-7" not in persisted
    assert cl.pending() == {"queued": 0, "writing": 0, "dropped": 0, "failed": 1, "finished": True}
    assert len(records) == _LOG_BATCH_MAX_SIZE
    assert [r.success for r in records].count(True) == _LOG_BATCH_MAX_SIZE - 1
    assert [r.success for r in records].count(False) == 1

    rule = TrackedTaskFailureRateRule(
        TrackedTaskFailureRateConfig(
            window_sec=300, threshold_pct=5.0, min_samples=25, cooldown_sec=0
        )
    )
    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        for record in records:
            await rule.on_record(record)
    mock_alert.assert_not_awaited()
