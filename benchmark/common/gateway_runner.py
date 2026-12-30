#!/usr/bin/env python3
"""Single-worker Uvicorn wrapper exposing local white-box telemetry for benchmarking.

Starts the unmodified production FastAPI app (:func:`serving.servers.app.create_app`)
matching ``deploy/docker/Dockerfile.backend`` (``server.run()``, defaulting to
``uvloop`` + ``httptools`` with proxy/server headers disabled) and attaches local
``POST /__bench__/reset`` and ``GET /__bench__/telemetry`` endpoints backed by
fixed-memory piecewise histograms (uncapped for 1h/24h runs).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import importlib
import math
import os
import resource
import sys
import time
from array import array
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
for candidate in (str(REPO_ROOT / "apps" / "backend"), str(REPO_ROOT)):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

_LOOP_SAMPLE_INTERVAL_S = 0.01
# Three piecewise linear bands covering 0..60,000 ms (~62 KiB fixed RAM):
# [0,100) @ 0.1ms (1,000), [100,1000) @ 1ms (900), [1000,60000] @ 10ms (5,900).
_B0_END, _B1_END, _HIST_LEN = 1000, 1900, 7800


def _resolve_msgspec_json_enabled() -> bool | None:
    """Return whether ``serving.protocols.json_codec`` is active when available."""
    try:
        jc_mod = importlib.import_module("serving.protocols.json_codec")
    except ImportError:
        return None
    fn = getattr(jc_mod, "is_stream_msgspec_enabled", None)
    if callable(fn):
        return bool(fn())
    if callable(getattr(jc_mod, "loads_json", None)):
        return True
    return None


def resolve_stream_codec_runtime() -> dict[str, Any]:
    """Return actual resolved stream codec toggles and backend in effect.

    Reports ``batch_codec_enabled`` (bool), ``active_stream_codec_backend``
    (``"stdlib" | "msgspec" | "rust" | "unknown" | "unknown:<name>"``), and
    ``msgspec_json_enabled`` (``bool | None``). Probes actual loaded functions
    on ``serving.protocols.stream_codec`` and ``serving.protocols.json_codec``
    without falling back to raw environment variables or silently coercing
    unrecognized backend names to ``"stdlib"``.
    """
    msgspec_json = _resolve_msgspec_json_enabled()
    try:
        sc_mod = importlib.import_module("serving.protocols.stream_codec")
    except ImportError:
        return {
            "batch_codec_enabled": False,
            "active_stream_codec_backend": "msgspec" if msgspec_json is True else "stdlib",
            "msgspec_json_enabled": msgspec_json,
        }

    enabled_fn = getattr(sc_mod, "is_stream_batch_codec_enabled", None)
    batch_enabled = bool(enabled_fn()) if callable(enabled_fn) else False
    if not batch_enabled:
        return {
            "batch_codec_enabled": False,
            "active_stream_codec_backend": "msgspec" if msgspec_json is True else "stdlib",
            "msgspec_json_enabled": msgspec_json,
        }

    backend_fn = getattr(sc_mod, "get_stream_codec_backend", None)
    if not callable(backend_fn):
        backend = "unknown"
    else:
        raw_backend = str(backend_fn()).strip().lower()
        if raw_backend in ("msgspec", "rust", "stdlib"):
            backend = raw_backend
        elif raw_backend == "python":
            backend = "stdlib"
        elif raw_backend:
            backend = f"unknown:{raw_backend}"
        else:
            backend = "unknown"
    return {
        "batch_codec_enabled": True,
        "active_stream_codec_backend": backend,
        "msgspec_json_enabled": msgspec_json,
    }


def _parse_optional_pos_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        val = int(raw.strip())
    except ValueError:
        return None
    return val if val >= 1 else None


def _resolve_runtime_repro_config() -> dict[str, Any]:
    """Capture upstream concurrency limits and GC tuning for manifest reproducibility."""
    init_lim = _parse_optional_pos_int(os.environ.get("UPSTREAM_CONCURRENCY_INITIAL_LIMIT"))
    max_lim = _parse_optional_pos_int(os.environ.get("UPSTREAM_CONCURRENCY_MAX_LIMIT"))
    if init_lim is None or max_lim is None:
        try:
            from serving.config.settings import get_settings

            settings = get_settings()
            if init_lim is None:
                init_lim = int(settings.upstream_concurrency_initial_limit)
            if max_lim is None:
                max_lim = int(settings.upstream_concurrency_max_limit)
        except Exception:
            pass
    return {
        "upstream_concurrency_initial_limit": init_lim,
        "upstream_concurrency_max_limit": max_lim,
        "gc_freeze_env": os.environ.get("HI_GC_FREEZE"),
        "gc_thresholds_env": os.environ.get("HI_GC_THRESHOLDS"),
        "gc_thresholds": [int(x) for x in gc.get_threshold()],
    }


class _LatencyHistogram:
    """Uncapped, fixed-memory latency histogram (zero per-sample boxed floats)."""

    __slots__ = ("_buckets", "_count", "_max_ms")

    def __init__(self) -> None:
        self.reset()

    def record(self, ms: float) -> None:
        ms = max(0.0, ms)
        self._count += 1
        if ms > self._max_ms:
            self._max_ms = ms
        if ms < 100.0:
            idx = int(ms * 10.0)
        elif ms < 1000.0:
            idx = _B0_END + int(ms - 100.0)
        else:
            idx = min(_HIST_LEN - 1, _B1_END + int((ms - 1000.0) * 0.1))
        self._buckets[idx] += 1

    def reset(self) -> None:
        self._buckets = array("Q", [0] * _HIST_LEN)
        self._count = 0
        self._max_ms = 0.0

    def summary(self) -> dict[str, float | int]:
        n = self._count
        if n == 0:
            return {"count": 0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "p999": 0.0, "max": 0.0}
        targets = tuple(max(1, math.ceil(q * n)) for q in (0.50, 0.95, 0.99, 0.999))
        found = [self._max_ms] * len(targets)
        acc = ti = 0
        for idx, cnt in enumerate(self._buckets):
            if not cnt:
                continue
            acc += cnt
            while ti < len(targets) and acc >= targets[ti]:
                mid = (
                    (idx + 0.5) * 0.1
                    if idx < _B0_END
                    else (
                        100.5 + (idx - _B0_END)
                        if idx < _B1_END
                        else 1000.0 + (idx - _B1_END + 0.5) * 10.0
                    )
                )
                found[ti] = min(self._max_ms, mid)
                ti += 1
            if ti == len(targets):
                break
        return {
            "count": n,
            "p50": round(found[0], 3),
            "p95": round(found[1], 3),
            "p99": round(found[2], 3),
            "p999": round(found[3], 3),
            "max": round(self._max_ms, 3),
        }

    def sparse_histogram(self) -> dict[str, Any]:
        """Export exact piecewise-v1 sparse bucket counts for lossless multi-worker merging."""
        return {
            "version": "piecewise-v1",
            "unit": "ms",
            "count": self._count,
            "max_ms": round(self._max_ms, 3),
            "buckets": [[idx, int(cnt)] for idx, cnt in enumerate(self._buckets) if cnt],
        }


def _pool_stats(pool: Any | None) -> dict[str, int] | None:
    if pool is None:
        return None
    size = int(pool.get_size()) if hasattr(pool, "get_size") else 0
    idle = int(pool.get_idle_size()) if hasattr(pool, "get_idle_size") else 0
    max_size = int(pool.get_max_size()) if hasattr(pool, "get_max_size") else 0
    return {"size": size, "idle": idle, "in_use": max(0, size - idle), "max_size": max_size}


class _StageHistogram:
    """Piecewise latency histogram plus exact sum for additive stage means."""

    __slots__ = ("_hist", "_sum_ms")

    def __init__(self) -> None:
        self._hist = _LatencyHistogram()
        self._sum_ms = 0.0

    def record(self, ms: float) -> None:
        val = max(0.0, ms)
        self._hist.record(val)
        self._sum_ms += val

    def reset(self) -> None:
        self._hist.reset()
        self._sum_ms = 0.0

    def summary(self) -> dict[str, float | int]:
        out = self._hist.summary()
        cnt = int(out["count"])
        out["mean_ms"] = round(self._sum_ms / cnt, 4) if cnt > 0 else 0.0
        out["sum_ms"] = round(self._sum_ms, 3)
        return out


class _PoolTelemetry:
    """In-process acquire wait, hold time, and synchronous DB lifecycle stage timing.

    Measures exact synchronous timestamps around ``await`` points instead of attaching
    asyncpg's ``add_query_logger`` (which schedules ``loop.call_soon`` per query and
    races with ``__aexit__`` under CPU saturation). ``sql_exec_ms`` and
    ``stages["client_query_await_ms"]`` reflect client-observed query await (wire RTT +
    server SQL exec + Python event-loop wake-up delay). For zero-query checkouts,
    ``stages["no_query_hold_ms"]`` records the non-release hold duration
    (``t_exit_enter - t_acquired``, excluding ``pool_release_ms``) so all six hold
    components sum identically to ``stages["hold_time_ms"]["sum_ms"]``.
    """

    __slots__ = (
        "acquire_errors",
        "acquire_wait",
        "client_query_await",
        "hold_time",
        "inter_query_gap",
        "no_query_checkouts",
        "no_query_hold",
        "pool_release",
        "post_query_to_release",
        "pre_query_gap",
        "queries_total",
        "sql_exec",
        "stage_acquire_wait",
        "stage_hold_time",
    )

    def __init__(self) -> None:
        self.acquire_wait = _LatencyHistogram()
        self.hold_time = _LatencyHistogram()
        self.sql_exec = _LatencyHistogram()
        self.stage_acquire_wait = _StageHistogram()
        self.pre_query_gap = _StageHistogram()
        self.client_query_await = _StageHistogram()
        self.inter_query_gap = _StageHistogram()
        self.post_query_to_release = _StageHistogram()
        self.no_query_hold = _StageHistogram()
        self.pool_release = _StageHistogram()
        self.stage_hold_time = _StageHistogram()
        self.acquire_errors = 0
        self.queries_total = 0
        self.no_query_checkouts = 0

    def reset(self) -> None:
        self.acquire_wait.reset()
        self.hold_time.reset()
        self.sql_exec.reset()
        self.stage_acquire_wait.reset()
        self.pre_query_gap.reset()
        self.client_query_await.reset()
        self.inter_query_gap.reset()
        self.post_query_to_release.reset()
        self.no_query_hold.reset()
        self.pool_release.reset()
        self.stage_hold_time.reset()
        self.acquire_errors = 0
        self.queries_total = 0
        self.no_query_checkouts = 0

    def snapshot(self) -> dict[str, Any]:
        return {
            "acquire_wait_ms": self.acquire_wait.summary(),
            "hold_time_ms": self.hold_time.summary(),
            "sql_exec_ms": self.sql_exec.summary(),
            "acquire_errors": self.acquire_errors,
            "histograms": {
                "acquire_wait_ms": self.acquire_wait.sparse_histogram(),
                "hold_time_ms": self.hold_time.sparse_histogram(),
                "sql_exec_ms": self.sql_exec.sparse_histogram(),
            },
            "stages": {
                "acquire_wait_ms": self.stage_acquire_wait.summary(),
                "pre_query_gap_ms": self.pre_query_gap.summary(),
                "client_query_await_ms": self.client_query_await.summary(),
                "inter_query_gap_ms": self.inter_query_gap.summary(),
                "post_query_to_release_ms": self.post_query_to_release.summary(),
                "no_query_hold_ms": self.no_query_hold.summary(),
                "pool_release_ms": self.pool_release.summary(),
                "hold_time_ms": self.stage_hold_time.summary(),
                "queries_total": self.queries_total,
                "no_query_checkouts": self.no_query_checkouts,
            },
        }


class _CheckoutTimingState:
    """Mutable per-checkout timestamps accumulated synchronously across query awaits."""

    __slots__ = ("query_await_s", "query_count", "t_first_send", "t_last_return", "tel")

    def __init__(self, tel: _PoolTelemetry) -> None:
        self.tel = tel
        self.t_first_send = 0.0
        self.t_last_return = 0.0
        self.query_await_s = 0.0
        self.query_count = 0

    def record_query(self, t_start: float, t_end: float) -> None:
        if self.t_first_send == 0.0:
            self.t_first_send = t_start
        self.t_last_return = t_end
        dt = max(0.0, t_end - t_start)
        self.query_await_s += dt
        self.query_count += 1
        self.tel.sql_exec.record(dt * 1000.0)
        self.tel.queries_total += 1


class _TimedTransactionProxy:
    """Bracket ``transaction()`` enter/exit awaits synchronously without query loggers."""

    __slots__ = ("_state", "_tx")

    def __init__(self, tx: Any, state: _CheckoutTimingState) -> None:
        self._tx = tx
        self._state = state

    async def __aenter__(self) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._tx.__aenter__()
        finally:
            self._state.record_query(t0, time.perf_counter())

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._tx.__aexit__(exc_type, exc, tb)
        finally:
            self._state.record_query(t0, time.perf_counter())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tx, name)


class _TimedConnectionProxy:
    """Lightweight connection proxy recording synchronous query-await timestamps.

    Delegates all unwrapped attributes (such as ``_protocol``, ``is_closed``, and
    ``terminate`` used by :func:`serving.storage.pools._cleanup_before_release`) directly
    to the underlying connection without invoking ``add_query_logger``.
    """

    __slots__ = ("_conn", "_state")

    def __init__(self, conn: Any, state: _CheckoutTimingState) -> None:
        self._conn = conn
        self._state = state

    async def fetch(self, query: str, *args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._conn.fetch(query, *args, **kwargs)
        finally:
            self._state.record_query(t0, time.perf_counter())

    async def fetchrow(self, query: str, *args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._conn.fetchrow(query, *args, **kwargs)
        finally:
            self._state.record_query(t0, time.perf_counter())

    async def fetchval(self, query: str, *args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._conn.fetchval(query, *args, **kwargs)
        finally:
            self._state.record_query(t0, time.perf_counter())

    async def execute(self, query: str, *args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._conn.execute(query, *args, **kwargs)
        finally:
            self._state.record_query(t0, time.perf_counter())

    async def executemany(self, command: str, args: Any, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._conn.executemany(command, args, **kwargs)
        finally:
            self._state.record_query(t0, time.perf_counter())

    async def copy_records_to_table(self, table_name: str, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._conn.copy_records_to_table(table_name, **kwargs)
        finally:
            self._state.record_query(t0, time.perf_counter())

    async def prepare(self, query: str, **kwargs: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return await self._conn.prepare(query, **kwargs)
        finally:
            self._state.record_query(t0, time.perf_counter())

    def transaction(self, *args: Any, **kwargs: Any) -> _TimedTransactionProxy:
        return _TimedTransactionProxy(self._conn.transaction(*args, **kwargs), self._state)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class _TimedPoolAcquireContext:
    """Wrap an asyncpg ``PoolAcquireContext`` with synchronous 5-stage lifecycle timing."""

    __slots__ = ("_orig", "_state", "_t_acquired", "_tel")

    def __init__(self, orig: Any, tel: _PoolTelemetry) -> None:
        self._orig, self._tel = orig, tel
        self._state: _CheckoutTimingState | None = None
        self._t_acquired = 0.0

    async def _timed_acquire(self, awaitable: Any) -> Any:
        t0 = time.perf_counter()
        try:
            conn = await awaitable
        except BaseException:
            wait_ms = (time.perf_counter() - t0) * 1000.0
            self._tel.acquire_wait.record(wait_ms)
            self._tel.stage_acquire_wait.record(wait_ms)
            self._tel.acquire_errors += 1
            raise
        self._t_acquired = time.perf_counter()
        wait_ms = (self._t_acquired - t0) * 1000.0
        self._tel.acquire_wait.record(wait_ms)
        self._tel.stage_acquire_wait.record(wait_ms)
        return conn

    async def __aenter__(self) -> Any:
        conn = await self._timed_acquire(self._orig.__aenter__())
        self._state = _CheckoutTimingState(self._tel)
        return _TimedConnectionProxy(conn, self._state)

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        t_exit_enter = time.perf_counter()
        state = self._state
        self._state = None
        try:
            return await self._orig.__aexit__(exc_type, exc, tb)
        finally:
            if self._t_acquired > 0.0:
                t_released = time.perf_counter()
                hold_ms = (t_released - self._t_acquired) * 1000.0
                self._tel.hold_time.record(hold_ms)
                self._tel.stage_hold_time.record(hold_ms)
                self._tel.pool_release.record((t_released - t_exit_enter) * 1000.0)
                if state is not None and state.query_count > 0:
                    pre_ms = (state.t_first_send - self._t_acquired) * 1000.0
                    query_ms = state.query_await_s * 1000.0
                    span_ms = (state.t_last_return - state.t_first_send) * 1000.0
                    inter_ms = max(0.0, span_ms - query_ms)
                    post_ms = (t_exit_enter - state.t_last_return) * 1000.0
                    self._tel.pre_query_gap.record(pre_ms)
                    self._tel.client_query_await.record(query_ms)
                    self._tel.inter_query_gap.record(inter_ms)
                    self._tel.post_query_to_release.record(post_ms)
                else:
                    self._tel.no_query_hold.record((t_exit_enter - self._t_acquired) * 1000.0)
                    self._tel.no_query_checkouts += 1

    def __await__(self) -> Any:
        return self._timed_acquire(self._orig).__await__()


class _BenchTelemetry:
    """In-process white-box counters collected inside the gateway event loop."""

    def __init__(
        self,
        *,
        configured_loop: str = "uvloop",
        configured_http: str = "httptools",
        worker_id: str = "w0",
        generation: int = 1,
        config_version: str = "v1",
    ) -> None:
        self._configured_loop = configured_loop
        self._configured_http = configured_http
        self._worker_id = worker_id
        self._generation = int(generation)
        self._config_version = config_version
        self._ready_at_unix_ms: int | None = None
        self._reset_seq = 0
        self._snapshot_seq = 0
        self._lag_hist = _LatencyHistogram()
        self._request_pool_tel = _PoolTelemetry()
        self._general_pool_tel = _PoolTelemetry()
        self._pool_tel_by_id: dict[int, _PoolTelemetry] = {}
        self._orig_pool_acquire: Any | None = None
        self._gc_start_ts: float | None = None
        self._task: asyncio.Task[None] | None = None
        self._base_log_dropped = self._base_log_failed = 0
        self.reset()

    def worker_identity(self) -> dict[str, Any]:
        """Return live process identity, generation, accounting mode, and CPU affinity."""
        try:
            from serving.shared_spend import mode as spend_mode

            accounting_mode = str(spend_mode.current())
        except Exception:
            accounting_mode = "unknown"
        allowed_cpus: list[int] | None = None
        if hasattr(os, "sched_getaffinity"):
            with contextlib.suppress(OSError):
                allowed_cpus = sorted(os.sched_getaffinity(0))
        return {
            "worker_id": self._worker_id,
            "pid": os.getpid(),
            "generation": self._generation,
            "config_version": self._config_version,
            "accounting_mode": accounting_mode,
            "ready_at_unix_ms": self._ready_at_unix_ms,
            "allowed_cpus": allowed_cpus,
            "reset_seq": self._reset_seq,
            "snapshot_seq": self._snapshot_seq,
        }

    def record_database_busy(self) -> None:
        self._database_busy_errors += 1

    def _on_gc(self, phase: str, info: dict[str, Any]) -> None:
        if phase == "start":
            self._gc_start_ts = time.perf_counter()
        elif phase == "stop":
            gen = int(info.get("generation", 0))
            if 0 <= gen <= 2:
                self._gc_counts[gen] += 1
            if self._gc_start_ts is not None:
                ms = (time.perf_counter() - self._gc_start_ts) * 1000.0
                self._gc_start_ts = None
                self._gc_pause_ms_total += ms
                self._gc_pause_ms_max = max(self._gc_pause_ms_max, ms)
                if 0 <= gen <= 2:
                    self._gc_total_by_gen[gen] += ms
                    self._gc_max_by_gen[gen] = max(self._gc_max_by_gen[gen], ms)

    def _install_pool_hooks(self, app: Any) -> None:
        import asyncpg.pool

        pools = getattr(getattr(app.state, "services", None), "db_pools", None)
        if pools is None or self._orig_pool_acquire is not None:
            return
        for pool_obj, tel in (
            (getattr(pools, "request_pool", None), self._request_pool_tel),
            (getattr(pools, "pool", None), self._general_pool_tel),
        ):
            if pool_obj is not None:
                self._pool_tel_by_id[id(pool_obj)] = tel
        if not self._pool_tel_by_id:
            return
        orig = asyncpg.pool.Pool.acquire
        self._orig_pool_acquire = orig
        tel_by_id = self._pool_tel_by_id

        def _instrumented(pool_self: Any, *, timeout: float | None = None) -> Any:
            ctx = orig(pool_self, timeout=timeout)
            tel = tel_by_id.get(id(pool_self))
            return ctx if tel is None else _TimedPoolAcquireContext(ctx, tel)

        asyncpg.pool.Pool.acquire = _instrumented  # type: ignore[method-assign]

    async def _sample_loop(self, app: Any) -> None:
        expected, tick = time.perf_counter() + _LOOP_SAMPLE_INTERVAL_S, 0
        while True:
            await asyncio.sleep(_LOOP_SAMPLE_INTERVAL_S)
            now = time.perf_counter()
            self._lag_hist.record(max(0.0, (now - expected) * 1000.0))
            expected = now + _LOOP_SAMPLE_INTERVAL_S
            tick += 1
            if tick % 10 == 0:
                self._sample_peaks(app)

    def _sample_peaks(self, app: Any) -> None:
        from serving.http import AsyncHTTPClient

        services = getattr(app.state, "services", None)
        if services is not None:
            pools = getattr(services, "db_pools", None)
            if pools is not None:
                if req_st := _pool_stats(getattr(pools, "request_pool", None)):
                    self._peak_req_in_use = max(self._peak_req_in_use, req_st["in_use"])
                if gen_st := _pool_stats(getattr(pools, "pool", None)):
                    self._peak_gen_in_use = max(self._peak_gen_in_use, gen_st["in_use"])
            clogger = getattr(services, "completions_logger", None)
            if clogger is not None and clogger._queue is not None:
                self._peak_log_qsize = max(self._peak_log_qsize, clogger._queue.qsize())
        conn = getattr(getattr(AsyncHTTPClient._shared, "_session", None), "connector", None)
        if (acquired := getattr(conn, "_acquired", None)) is not None:
            self._peak_upstream_acquired = max(self._peak_upstream_acquired, len(acquired))

    def start(self, app: Any, *, pools: bool = True) -> None:
        if pools:
            self._install_pool_hooks(app)
        gc.callbacks.append(self._on_gc)
        self._ready_at_unix_ms = int(time.time() * 1000)
        self.reset(app)
        self._task = asyncio.create_task(self._sample_loop(app))

    async def stop(self) -> None:
        with contextlib.suppress(ValueError):
            gc.callbacks.remove(self._on_gc)
        if self._orig_pool_acquire is not None:
            import asyncpg.pool

            with contextlib.suppress(Exception):
                asyncpg.pool.Pool.acquire = self._orig_pool_acquire  # type: ignore[method-assign]
            self._orig_pool_acquire = None
        self._pool_tel_by_id.clear()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def reset(self, app: Any | None = None) -> None:
        self._reset_seq += 1
        self._lag_hist.reset()
        self._gc_counts = [0, 0, 0]
        self._gc_total_by_gen = [0.0, 0.0, 0.0]
        self._gc_max_by_gen = [0.0, 0.0, 0.0]
        self._gc_pause_ms_total = self._gc_pause_ms_max = 0.0
        self._base_usage = resource.getrusage(resource.RUSAGE_SELF)
        self._base_mono = time.monotonic()
        self._peak_req_in_use = self._peak_gen_in_use = 0
        self._peak_log_qsize = self._peak_upstream_acquired = self._database_busy_errors = 0
        self._request_pool_tel.reset()
        self._general_pool_tel.reset()
        clogger = (
            getattr(getattr(app.state, "services", None), "completions_logger", None)
            if app
            else None
        )
        if clogger is not None:
            self._base_log_dropped = int(getattr(clogger, "_dropped_count", 0))
            self._base_log_failed = int(getattr(clogger, "_failed_count", 0))

    def snapshot(self, app: Any) -> dict[str, Any]:
        from serving.http import AsyncHTTPClient

        self._snapshot_seq += 1
        self._sample_peaks(app)
        now_u, now_m = resource.getrusage(resource.RUSAGE_SELF), time.monotonic()
        user_s = max(0.0, now_u.ru_utime - self._base_usage.ru_utime)
        sys_s = max(0.0, now_u.ru_stime - self._base_usage.ru_stime)
        wall_s = max(1e-6, now_m - self._base_mono)
        loop = asyncio.get_running_loop()
        services = getattr(app.state, "services", None)
        pools = getattr(services, "db_pools", None) if services else None
        clogger = getattr(services, "completions_logger", None) if services else None
        dropped_tot = int(getattr(clogger, "_dropped_count", 0)) if clogger else 0
        failed_tot = int(getattr(clogger, "_failed_count", 0)) if clogger else 0
        q_obj = getattr(clogger, "_queue", None) if clogger else None
        conn = getattr(getattr(AsyncHTTPClient._shared, "_session", None), "connector", None)
        codec_rt = resolve_stream_codec_runtime()
        repro_rt = _resolve_runtime_repro_config()
        return {
            "worker": self.worker_identity(),
            "runtime": {
                "event_loop_class": f"{type(loop).__module__}.{type(loop).__qualname__}",
                "configured_loop": self._configured_loop,
                "configured_http": self._configured_http,
                "gc_enabled": gc.isenabled(),
                "batch_codec_enabled": codec_rt["batch_codec_enabled"],
                "active_stream_codec_backend": codec_rt["active_stream_codec_backend"],
                "msgspec_json_enabled": codec_rt["msgspec_json_enabled"],
                **repro_rt,
            },
            "event_loop_lag_ms": self._lag_hist.summary(),
            "event_loop_lag_histogram": self._lag_hist.sparse_histogram(),
            "rusage": {
                "user_sec": round(user_s, 4),
                "sys_sec": round(sys_s, 4),
                "wall_sec": round(wall_s, 4),
                "cpu_percent": round(100.0 * (user_s + sys_s) / wall_s, 2),
            },
            "gc": {
                "enabled": gc.isenabled(),
                **{
                    f"gen{g}": {
                        "runs": self._gc_counts[g],
                        "pause_ms_total": round(self._gc_total_by_gen[g], 3),
                        "pause_ms_max": round(self._gc_max_by_gen[g], 3),
                    }
                    for g in range(3)
                },
                "pause_ms_total": round(self._gc_pause_ms_total, 3),
                "pause_ms_max": round(self._gc_pause_ms_max, 3),
            },
            "db_pools": {
                "request_pool": _pool_stats(getattr(pools, "request_pool", None)),
                "general_pool": _pool_stats(getattr(pools, "pool", None)),
                "peak_request_in_use": self._peak_req_in_use,
                "peak_general_in_use": self._peak_gen_in_use,
                "database_busy_errors": self._database_busy_errors,
                "request_pool_timings": self._request_pool_tel.snapshot(),
                "general_pool_timings": self._general_pool_tel.snapshot(),
            },
            "log_queue": {
                "qsize": q_obj.qsize() if q_obj is not None else 0,
                "peak_qsize": self._peak_log_qsize,
                "maxsize": q_obj.maxsize if q_obj is not None else 0,
                "dropped_window": max(0, dropped_tot - self._base_log_dropped),
                "failed_window": max(0, failed_tot - self._base_log_failed),
                "dropped_total": dropped_tot,
                "failed_total": failed_tot,
            },
            "upstream_http": {
                "acquired": len(getattr(conn, "_acquired", ())) if conn else 0,
                "peak_acquired": self._peak_upstream_acquired,
                "limit": int(getattr(conn, "limit", 0) or 0) if conn else 0,
            },
        }


def build_bench_app(
    *,
    configured_loop: str = "uvloop",
    configured_http: str = "httptools",
    disable_gc: bool = False,
    instrument_pools: bool = True,
    worker_id: str = "w0",
    generation: int = 1,
    config_version: str = "v1",
) -> Any:
    """Wrap the production FastAPI app with benchmark-only local telemetry endpoints."""
    from fastapi.responses import JSONResponse

    from serving.servers.app import create_app
    from serving.storage.pools import DatabaseBusyError

    app = create_app()
    telemetry = _BenchTelemetry(
        configured_loop=configured_loop,
        configured_http=configured_http,
        worker_id=worker_id,
        generation=generation,
        config_version=config_version,
    )
    if (orig_busy := app.exception_handlers.get(DatabaseBusyError)) is not None:

        async def _counted_busy(request: Any, exc: Any) -> Any:
            telemetry.record_database_busy()
            return await orig_busy(request, exc)

        app.exception_handlers[DatabaseBusyError] = _counted_busy

    orig_lifespan = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def wrapped_lifespan(target_app: Any):
        async with orig_lifespan(target_app):
            gc_was_enabled = gc.isenabled()
            if disable_gc:
                gc.collect()
                gc.disable()
            telemetry.start(target_app, pools=instrument_pools)
            try:
                yield
            finally:
                await telemetry.stop()
                if disable_gc and gc_was_enabled:
                    gc.enable()

    app.router.lifespan_context = wrapped_lifespan

    @app.post("/__bench__/reset")
    async def bench_reset() -> JSONResponse:
        telemetry.reset(app)
        return JSONResponse({"ok": True, "worker": telemetry.worker_identity()})

    @app.get("/__bench__/telemetry")
    async def bench_telemetry() -> JSONResponse:
        return JSONResponse(telemetry.snapshot(app))

    return app


def main() -> None:
    """Start single-worker Uvicorn with white-box benchmark telemetry enabled."""
    import uvicorn

    p = argparse.ArgumentParser(description="Run single-worker HybridInference for benchmarking")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--backlog", type=int, default=4096)
    p.add_argument("--loop", choices=("uvloop", "asyncio", "auto"), default="uvloop")
    p.add_argument("--http", choices=("httptools", "h11", "auto"), default="httptools")
    p.add_argument(
        "--disable-gc", action="store_true", help="Diagnostic ablation only (not for production)"
    )
    p.add_argument("--request-probe", choices=("detail", "light", "no-log"))
    p.add_argument("--routing-probe", action="store_true")
    p.add_argument("--request-pool", type=int)
    p.add_argument("--worker-id", default="w0")
    p.add_argument("--generation", type=int, default=1)
    p.add_argument("--config-version", default="v1")
    args = p.parse_args()
    if (args.request_probe or args.routing_probe) and args.host != "127.0.0.1":
        p.error("request and routing probes require loopback")
    if args.request_pool:
        from serving.storage import pools

        pools.REQUEST_POOL_MAX_SIZE = args.request_pool

    app = build_bench_app(
        configured_loop=args.loop,
        configured_http=args.http,
        disable_gc=args.disable_gc,
        instrument_pools=args.request_probe != "light",
        worker_id=args.worker_id,
        generation=args.generation,
        config_version=args.config_version,
    )
    if args.request_probe:
        from benchmark.common.probe import install

        install(
            app,
            args.request_probe != "light",
            args.request_probe == "no-log",
            worker_id=args.worker_id,
            generation=args.generation,
        )
    if args.routing_probe:
        from benchmark.routing.probe import install_routing_probe

        install_routing_probe(
            app,
            worker_id=args.worker_id,
            generation=args.generation,
        )
    uvicorn.Server(
        uvicorn.Config(
            app,
            host=args.host,
            port=args.port,
            workers=1,
            loop=args.loop,
            http=args.http,
            proxy_headers=False,
            server_header=False,
            timeout_graceful_shutdown=5,
            backlog=args.backlog,
            access_log=False,
            log_level="warning",
        )
    ).run()


if __name__ == "__main__":
    main()
