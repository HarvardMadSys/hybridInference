"""Unit tests for synchronous 5-stage DB pool telemetry in gateway_runner."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from benchmark.common import gateway_runner
from benchmark.common.cluster import aggregate_worker_telemetry
from benchmark.common.gateway_runner import _PoolTelemetry, _TimedPoolAcquireContext


class _FakeClock:
    """Deterministic monotonic clock (in seconds) for exact stage-timing assertions."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance_ms(self, ms: float) -> None:
        self.now += ms / 1000.0


class _FakeTx:
    """Fake asyncpg transaction context manager advancing a fake clock."""

    def __init__(self, clock: _FakeClock, *, begin_ms: float = 0.5, end_ms: float = 0.8) -> None:
        self._clock = clock
        self._begin_ms = begin_ms
        self._end_ms = end_ms
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> _FakeTx:
        self._clock.advance_ms(self._begin_ms)
        self.entered = True
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self._clock.advance_ms(self._end_ms)
        self.exited = True
        return False


class _FakeConn:
    """Fake asyncpg pooled connection recording any forbidden query-logger attachments."""

    def __init__(
        self,
        clock: _FakeClock,
        *,
        query_ms: float = 1.5,
        fail_on_query: BaseException | None = None,
    ) -> None:
        self._clock = clock
        self._query_ms = query_ms
        self._fail_on_query = fail_on_query
        self.logger_calls = 0
        self.terminated = False
        self._closed = False
        self._protocol = object()

    def add_query_logger(self, cb: Any) -> None:
        self.logger_calls += 1

    def remove_query_logger(self, cb: Any) -> None:
        self.logger_calls += 1

    def is_closed(self) -> bool:
        return self._closed

    def terminate(self) -> None:
        self.terminated = True

    async def fetchrow(self, query: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self._clock.advance_ms(self._query_ms)
        if self._fail_on_query is not None:
            raise self._fail_on_query
        return {"query": query, "args": args}

    async def fetch(self, query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self._clock.advance_ms(self._query_ms)
        return [{"query": query}]

    async def execute(self, query: str, *args: Any, **kwargs: Any) -> str:
        self._clock.advance_ms(self._query_ms)
        return "OK"

    def transaction(self, *args: Any, **kwargs: Any) -> _FakeTx:
        return _FakeTx(self._clock)


class _FakeAcquireContext:
    """Fake asyncpg PoolAcquireContext with configurable acquire/release delays."""

    def __init__(
        self,
        clock: _FakeClock,
        conn: _FakeConn,
        *,
        acquire_ms: float = 2.0,
        release_ms: float = 3.0,
        acquire_error: BaseException | None = None,
    ) -> None:
        self._clock = clock
        self._conn = conn
        self._acquire_ms = acquire_ms
        self._release_ms = release_ms
        self._acquire_error = acquire_error

    async def __aenter__(self) -> _FakeConn:
        self._clock.advance_ms(self._acquire_ms)
        if self._acquire_error is not None:
            raise self._acquire_error
        return self._conn

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self._clock.advance_ms(self._release_ms)
        return False


@pytest.mark.asyncio
async def test_single_query_checkout_records_exact_5_stages_without_query_logger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-query checkout tracks exact additive stages and never uses add_query_logger."""
    clock = _FakeClock()
    monkeypatch.setattr(gateway_runner.time, "perf_counter", clock)
    tel = _PoolTelemetry()
    raw_conn = _FakeConn(clock, query_ms=1.5)
    orig_ctx = _FakeAcquireContext(clock, raw_conn, acquire_ms=2.0, release_ms=3.0)

    async with _TimedPoolAcquireContext(orig_ctx, tel) as conn:
        clock.advance_ms(0.25)  # pre_query_gap
        row = await conn.fetchrow("SELECT 1", "arg1")
        assert row == {"query": "SELECT 1", "args": ("arg1",)}
        clock.advance_ms(0.75)  # post_query_to_release

    assert raw_conn.logger_calls == 0

    snap = tel.snapshot()
    stages = snap["stages"]
    assert snap["acquire_errors"] == 0
    assert stages["queries_total"] == 1
    assert stages["no_query_checkouts"] == 0
    assert stages["acquire_wait_ms"]["mean_ms"] == pytest.approx(2.0, abs=1e-4)
    assert stages["pre_query_gap_ms"]["mean_ms"] == pytest.approx(0.25, abs=1e-4)
    assert stages["client_query_await_ms"]["mean_ms"] == pytest.approx(1.5, abs=1e-4)
    assert stages["inter_query_gap_ms"]["mean_ms"] == pytest.approx(0.0, abs=1e-4)
    assert stages["post_query_to_release_ms"]["mean_ms"] == pytest.approx(0.75, abs=1e-4)
    assert stages["pool_release_ms"]["mean_ms"] == pytest.approx(3.0, abs=1e-4)
    assert stages["hold_time_ms"]["mean_ms"] == pytest.approx(5.5, abs=1e-4)
    stage_sum = (
        stages["pre_query_gap_ms"]["mean_ms"]
        + stages["client_query_await_ms"]["mean_ms"]
        + stages["inter_query_gap_ms"]["mean_ms"]
        + stages["post_query_to_release_ms"]["mean_ms"]
        + stages["pool_release_ms"]["mean_ms"]
    )
    assert stage_sum == pytest.approx(stages["hold_time_ms"]["mean_ms"], abs=1e-4)
    assert snap["sql_exec_ms"]["count"] == 1
    assert snap["hold_time_ms"]["count"] == 1


@pytest.mark.asyncio
async def test_multi_query_transaction_preserves_additive_hold_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-query transaction checkouts capture inter-query gap and transaction awaits."""
    clock = _FakeClock()
    monkeypatch.setattr(gateway_runner.time, "perf_counter", clock)
    tel = _PoolTelemetry()
    raw_conn = _FakeConn(clock, query_ms=1.0)
    orig_ctx = _FakeAcquireContext(clock, raw_conn, acquire_ms=0.5, release_ms=2.0)

    async with _TimedPoolAcquireContext(orig_ctx, tel) as conn:
        clock.advance_ms(0.1)  # pre
        async with conn.transaction():  # +0.5 begin, +0.8 end
            clock.advance_ms(0.2)  # inter-1
            await conn.execute("UPDATE t SET x = 1")  # +1.0
            clock.advance_ms(0.3)  # inter-2
            await conn.fetch("SELECT * FROM t")  # +1.0
            clock.advance_ms(0.4)  # inter-3
        clock.advance_ms(0.6)  # post

    assert raw_conn.logger_calls == 0
    stages = tel.snapshot()["stages"]
    assert stages["queries_total"] == 4  # tx_begin + execute + fetch + tx_end
    assert stages["pre_query_gap_ms"]["mean_ms"] == pytest.approx(0.1, abs=1e-4)
    assert stages["client_query_await_ms"]["mean_ms"] == pytest.approx(3.3, abs=1e-4)
    assert stages["inter_query_gap_ms"]["mean_ms"] == pytest.approx(0.9, abs=1e-4)
    assert stages["post_query_to_release_ms"]["mean_ms"] == pytest.approx(0.6, abs=1e-4)
    assert stages["pool_release_ms"]["mean_ms"] == pytest.approx(2.0, abs=1e-4)
    assert stages["hold_time_ms"]["mean_ms"] == pytest.approx(6.9, abs=1e-4)


@pytest.mark.asyncio
async def test_query_failure_cancellation_and_cleanup_attribute_delegation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Errors/cancellations still record timings and proxy delegates pool cleanup attributes."""
    clock = _FakeClock()
    monkeypatch.setattr(gateway_runner.time, "perf_counter", clock)
    tel = _PoolTelemetry()
    raw_conn = _FakeConn(clock, query_ms=1.2, fail_on_query=asyncio.CancelledError())
    orig_ctx = _FakeAcquireContext(clock, raw_conn, acquire_ms=0.4, release_ms=1.1)

    with pytest.raises(asyncio.CancelledError):
        async with _TimedPoolAcquireContext(orig_ctx, tel) as conn:
            assert conn._protocol is raw_conn._protocol
            assert conn.is_closed() is False
            try:
                await conn.fetchrow("SELECT 1")
            finally:
                conn.terminate()

    assert raw_conn.terminated is True
    assert raw_conn.logger_calls == 0
    stages = tel.snapshot()["stages"]
    assert stages["queries_total"] == 1
    assert stages["client_query_await_ms"]["mean_ms"] == pytest.approx(1.2, abs=1e-4)
    assert stages["pool_release_ms"]["mean_ms"] == pytest.approx(1.1, abs=1e-4)
    assert stages["hold_time_ms"]["mean_ms"] == pytest.approx(2.3, abs=1e-4)


@pytest.mark.asyncio
async def test_acquire_error_no_query_checkout_reset_and_cluster_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acquire errors, zero-query checkouts, reset(), and cluster aggregation stay valid."""
    clock = _FakeClock()
    monkeypatch.setattr(gateway_runner.time, "perf_counter", clock)
    tel = _PoolTelemetry()

    err_ctx = _FakeAcquireContext(
        clock,
        _FakeConn(clock),
        acquire_ms=3000.0,
        acquire_error=TimeoutError("pool busy"),
    )
    with pytest.raises(TimeoutError):
        async with _TimedPoolAcquireContext(err_ctx, tel):
            pass

    snap = tel.snapshot()
    assert snap["acquire_errors"] == 1
    assert snap["acquire_wait_ms"]["count"] == 1
    assert snap["hold_time_ms"]["count"] == 0

    empty_ctx = _FakeAcquireContext(clock, _FakeConn(clock), acquire_ms=0.5, release_ms=1.0)
    async with _TimedPoolAcquireContext(empty_ctx, tel):
        clock.advance_ms(0.2)

    snap = tel.snapshot()
    assert snap["stages"]["no_query_checkouts"] == 1
    assert snap["stages"]["no_query_hold_ms"]["count"] == 1
    assert snap["stages"]["no_query_hold_ms"]["mean_ms"] == pytest.approx(0.2, abs=1e-4)
    assert snap["stages"]["hold_time_ms"]["mean_ms"] == pytest.approx(1.2, abs=1e-4)
    assert snap["stages"]["pool_release_ms"]["mean_ms"] == pytest.approx(1.0, abs=1e-4)
    assert snap["stages"]["client_query_await_ms"]["count"] == 0

    # Verify compatibility with aggregate_worker_telemetry()
    worker_tel = {
        "w0": {
            "rusage": {"user_sec": 1.0, "sys_sec": 0.2, "wall_sec": 10.0, "cpu_percent": 12.0},
            "event_loop_lag_ms": tel.acquire_wait.summary(),
            "event_loop_lag_histogram": tel.acquire_wait.sparse_histogram(),
            "db_pools": {
                "request_pool_timings": snap,
                "general_pool_timings": snap,
                "database_busy_errors": 0,
            },
            "log_queue": {"peak_qsize": 0, "dropped_window": 0, "failed_window": 0},
        }
    }
    agg = aggregate_worker_telemetry(per_worker_telemetry=worker_tel, expected_worker_ids=["w0"])
    assert agg["cluster"]["merged_request_pool_timings"]["hold_time_ms"]["count"] == 1

    tel.reset()
    reset_snap = tel.snapshot()
    assert reset_snap["acquire_errors"] == 0
    assert reset_snap["stages"]["queries_total"] == 0
    assert reset_snap["stages"]["no_query_checkouts"] == 0
    assert reset_snap["stages"]["no_query_hold_ms"]["count"] == 0
    assert reset_snap["stages"]["no_query_hold_ms"]["sum_ms"] == 0.0
    assert reset_snap["stages"]["hold_time_ms"]["count"] == 0


@pytest.mark.asyncio
async def test_mixed_query_and_zero_query_checkouts_additive_hold_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed query + zero-query checkouts close identically on hold_time_ms without double-counting release."""
    clock = _FakeClock()
    monkeypatch.setattr(gateway_runner.time, "perf_counter", clock)
    tel = _PoolTelemetry()

    for run_query in (True, False):
        raw_conn = _FakeConn(clock)
        orig_ctx = _FakeAcquireContext(clock, raw_conn, release_ms=1.0)
        async with _TimedPoolAcquireContext(orig_ctx, tel) as conn:
            if run_query:
                await conn.fetch("SELECT 1")
            else:
                clock.advance_ms(3.0)

    stages = tel.snapshot()["stages"]
    assert stages["no_query_checkouts"] == 1
    assert stages["no_query_hold_ms"]["count"] == 1
    assert stages["no_query_hold_ms"]["sum_ms"] == pytest.approx(3.0, abs=1e-4)
    assert stages["pool_release_ms"]["count"] == 2
    assert stages["pool_release_ms"]["sum_ms"] == pytest.approx(2.0, abs=1e-4)
    assert stages["hold_time_ms"]["sum_ms"] == pytest.approx(6.5, abs=1e-4)

    component_sum = sum(
        stages[k]["sum_ms"]
        for k in (
            "pre_query_gap_ms",
            "client_query_await_ms",
            "inter_query_gap_ms",
            "post_query_to_release_ms",
            "no_query_hold_ms",
            "pool_release_ms",
        )
    )
    assert component_sum == pytest.approx(stages["hold_time_ms"]["sum_ms"], abs=1e-4)
