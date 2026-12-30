"""Unit tests for the Issue #2118 Phase 1 gateway streaming benchmark harness."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from benchmark.common.gateway_runner import _LatencyHistogram
from benchmark.common.harness import default_bench_db_name
from benchmark.streaming.run import (
    _aggregate_trials,
    diagnose_first_bottleneck,
    format_markdown_report,
)
from tests.fixtures.go_engine import go_engine

if TYPE_CHECKING:
    from collections.abc import Iterator


@contextlib.contextmanager
def _running_mock(
    binary: Path, tmp_path: Path, *, ttft_ms: float = 15, interval_ms: float = 5, frames: int = 10
) -> Iterator[str]:
    addr_file = tmp_path / f"mock-{time.time_ns()}.addr"
    proc = subprocess.Popen(
        [
            str(binary),
            "mock",
            "--addr",
            "127.0.0.1:0",
            "--addr-file",
            str(addr_file),
            "--ttft-ms",
            str(ttft_ms),
            "--frame-interval-ms",
            str(interval_ms),
            "--frames",
            str(frames),
            "--expected-model",
            "bench-upstream",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not addr_file.exists() or not addr_file.read_text(encoding="utf-8").strip():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        yield f"http://{addr_file.read_text(encoding='utf-8').strip()}"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def _run_load(binary: Path, url: str, **flags: Any) -> dict[str, Any]:
    cmd = [str(binary), "load", "--url", url, "--model", "bench-upstream"]
    for key, val in flags.items():
        if val is not None:
            cmd.extend([f"--{key.replace('_', '-')}", str(val)])
    return json.loads(subprocess.check_output(cmd, text=True))


@pytest.mark.unit
def test_worktree_bench_db_name_and_latency_histogram_uncapped() -> None:
    """Worktree DB names stay isolated, and _LatencyHistogram records >200k samples without capping."""
    name_a = default_bench_db_name(Path("/tmp/claude/worktree/bench-alpha"))
    name_b = default_bench_db_name(Path("/tmp/claude/worktree/bench-beta"))
    assert name_a != name_b
    for name in (name_a, name_b):
        assert re.fullmatch(r"[A-Za-z0-9_]+", name) and "_test_" in name

    hist = _LatencyHistogram()
    for i in range(250_005):
        hist.record(1.0 if i < 247_500 else (250.0 if i < 250_000 else 1500.0))
    snap = hist.summary()
    assert snap["count"] == 250_005
    assert snap["p50"] == pytest.approx(1.05, abs=0.1)
    assert snap["p99"] == pytest.approx(250.5, abs=1.0)
    assert snap["max"] == 1500.0


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain is required")
def test_go_engine_mock_and_load_pair_ttft_and_verify_disconnects(tmp_path: Path) -> None:
    """Compiled Go mock + load engine checks numbered frames, paired TTFT, and disconnects."""
    binary = go_engine()
    with _running_mock(binary, tmp_path, ttft_ms=15, interval_ms=5, frames=10) as mock_url:
        res = _run_load(
            binary,
            mock_url,
            mock_url=mock_url,
            concurrency=4,
            frames=10,
            frame_interval_ms=5,
            ramp_sec=0,
            duration_sec=0.8,
            drain_timeout_sec=5.0,
            prompt_bytes=128,
        )
        assert res["valid_run"] is True and res["invalid_reasons"] == []
        assert res["error_count"] == 0 and res["drain_timed_out"] == 0
        assert res["requests_started"] == res["streams_completed"] >= 4
        assert sum(res["integrity"].values()) == 0
        assert res["added_ttft_ms"]["count"] >= 4 and res["added_ttft_ms"]["p99"] < 25.0
        assert res["mock_after_drain"]["active_streams"] == 0

        disc = _run_load(
            binary,
            mock_url,
            mock_url=mock_url,
            frames=200,
            frame_interval_ms=25,
            disconnect_count=4,
        )
        assert disc["upstream_released"] is True and disc["cancelled_after_frame_2"] == 4
        assert (
            disc["mock_stats"]["active_streams"] == 0
            and disc["mock_stats"]["client_disconnects"] >= 4
        )


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain is required")
def test_go_engine_ttft_cohort_uses_request_start_and_drains_tail(tmp_path: Path) -> None:
    """TTFT membership follows request-start cohort (no warm-up leakage; tail TTFTs complete in drain)."""
    binary = go_engine()
    with _running_mock(binary, tmp_path, ttft_ms=110, interval_ms=15, frames=20) as mock_url:
        leak = _run_load(
            binary,
            mock_url,
            mock_url=mock_url,
            concurrency=1,
            frames=20,
            frame_interval_ms=15,
            ramp_sec=0.06,
            duration_sec=0.08,
            drain_timeout_sec=5.0,
        )
        assert leak["requests_started"] == leak["streams_completed"] == 1
        assert leak["window_requests_started"] == 0 and leak["added_ttft_ms"]["count"] == 0
        assert leak["warmup_added_ttft_ms"]["count"] == 1 and leak["valid_run"] is False
        assert "zero_window_requests_started" in leak["invalid_reasons"]
        assert (
            diagnose_first_bottleneck([{"load": leak, "telemetry": {}, "rss": {}}])["passed_all"]
            is False
        )

    with _running_mock(binary, tmp_path, ttft_ms=120, interval_ms=10, frames=5) as mock_url:
        tail = _run_load(
            binary,
            mock_url,
            mock_url=mock_url,
            concurrency=2,
            frames=5,
            frame_interval_ms=10,
            ramp_sec=0.0,
            duration_sec=0.06,
            drain_timeout_sec=5.0,
        )
        assert (
            tail["window_requests_started"] >= 2
            and tail["streams_completed"] == tail["requests_started"]
        )
        assert (
            tail["added_ttft_ms"]["count"] == tail["window_requests_started"]
            and tail["valid_run"] is True
        )


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain is required")
def test_go_engine_detects_drain_timeout_truncation_and_503_detail(tmp_path: Path) -> None:
    """Negative scenarios (hung drain, truncated/gapped stream, HTTP 503 detail) never pass."""
    binary = go_engine()
    mode_box, stop_hang = {"mode": "hang"}, threading.Event()

    class _FaultHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            if (length := int(self.headers.get("Content-Length", "0"))) > 0:
                _ = self.rfile.read(length)
            if mode_box["mode"] == "busy503":
                body = json.dumps(
                    {
                        "detail": "The service is busy and could not check this request in time. Retry shortly."
                    }
                ).encode()
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                self.wfile.write(
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000000]"}}]}\n\n'
                )
                if mode_box["mode"] == "truncate":
                    self.wfile.write(
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000002]"}}]}\n\n'
                    )
                    self.wfile.flush()
                    return
                self.wfile.flush()
                stop_hang.wait(timeout=5.0)
            except OSError:
                return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FaultHandler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        hang = _run_load(
            binary,
            base,
            concurrency=2,
            frames=5,
            frame_interval_ms=10,
            ramp_sec=0,
            duration_sec=0.15,
            drain_timeout_sec=0.25,
        )
        assert (
            hang["streams_completed"] == 0
            and hang["drain_timed_out"] >= 2
            and hang["error_rate"] == 1.0
            and hang["valid_run"] is False
        )
        assert (
            diagnose_first_bottleneck([{"load": hang, "telemetry": {}, "rss": {}}])["passed_all"]
            is False
        )
        stop_hang.set()

        mode_box["mode"] = "truncate"
        trunc = _run_load(
            binary,
            base,
            concurrency=2,
            frames=5,
            frame_interval_ms=10,
            ramp_sec=0,
            duration_sec=0.15,
            drain_timeout_sec=2.0,
        )
        assert (
            trunc["streams_completed"] == 0
            and trunc["corrupt_or_truncated_streams"] == trunc["requests_started"]
        )
        assert (
            trunc["integrity"]["missing_frames"] >= 1
            and trunc["integrity"]["truncated_streams"] >= 1
        )
        assert (
            diagnose_first_bottleneck([{"load": trunc, "telemetry": {}, "rss": {}}])["passed_all"]
            is False
        )

        mode_box["mode"] = "busy503"
        busy = _run_load(
            binary,
            base,
            concurrency=2,
            frames=5,
            frame_interval_ms=10,
            ramp_sec=0,
            duration_sec=0.15,
            drain_timeout_sec=2.0,
        )
        key = "503:The service is busy and could not check this request in time. Retry shortly."
        assert (
            busy["http_errors"] == busy["requests_started"]
            and busy["error_reasons"].get(key) == busy["requests_started"]
        )
        assert (
            diagnose_first_bottleneck([{"load": busy, "telemetry": {}, "rss": {}}])["passed_all"]
            is False
        )
    finally:
        stop_hang.set()
        srv.shutdown()
        srv.server_close()


def _synthetic_trial(
    conc: int,
    *,
    added_p99: float = 5.0,
    avg_active: float | None = None,
    fps: float | None = None,
    duration_sec: float = 60.0,
    cpu_pct: float = 20.0,
) -> dict[str, Any]:
    target = conc * 40.0
    zero_int = {
        "missing_frames": 0,
        "duplicate_frames": 0,
        "out_of_order_frames": 0,
        "truncated_streams": 0,
        "stream_read_errors": 0,
    }
    p_ok = {"count": 100, "p50": 0.5, "p95": 0.9, "p99": 1.2, "max": 2.0}
    return {
        "load": {
            "concurrency": conc,
            "duration_sec": duration_sec,
            "target_frames_per_sec": target,
            "delivered_frames_per_sec": target if fps is None else fps,
            "requests_started": 100,
            "streams_completed": 100,
            "drain_timed_out": 0,
            "valid_run": True,
            "invalid_reasons": [],
            "avg_active_streams": float(conc) if avg_active is None else avg_active,
            "peak_active_streams": conc,
            "error_rate": 0.0,
            "window_error_rate": 0.0,
            "error_reasons": {},
            "added_ttft_ms": {"count": 10, "p50": 2.0, "p95": 4.0, "p99": added_p99, "max": 8.0},
            "itl_ms": {"count": 100, "p50": 25.0, "p95": 26.0, "p99": 27.0, "max": 30.0},
            "integrity": zero_int,
        },
        "telemetry": {
            "runtime": {
                "event_loop_class": "uvloop.Loop",
                "configured_http": "httptools",
                "gc_enabled": True,
            },
            "rusage": {"cpu_percent": cpu_pct, "user_sec": 1.0, "sys_sec": 0.2, "wall_sec": 10.0},
            "event_loop_lag_ms": p_ok,
            "gc": {
                "enabled": True,
                "gen0": {"runs": 5, "pause_ms_total": 0.6, "pause_ms_max": 0.3},
                "gen1": {"runs": 1, "pause_ms_total": 0.4, "pause_ms_max": 0.4},
                "gen2": {"runs": 0, "pause_ms_total": 0.0, "pause_ms_max": 0.0},
                "pause_ms_total": 1.0,
                "pause_ms_max": 0.4,
            },
            "db_pools": {
                "request_pool": {"size": 2, "idle": 2, "in_use": 0, "max_size": 4},
                "general_pool": {"size": 2, "idle": 2, "in_use": 0, "max_size": 10},
                "peak_request_in_use": 1,
                "peak_general_in_use": 2,
                "database_busy_errors": 0,
                "request_pool_timings": {
                    "acquire_wait_ms": p_ok,
                    "hold_time_ms": p_ok,
                    "sql_exec_ms": p_ok,
                    "acquire_errors": 0,
                },
            },
            "log_queue": {
                "qsize": 0,
                "peak_qsize": 2,
                "maxsize": 1024,
                "dropped_window": 0,
                "failed_window": 0,
                "dropped_total": 0,
                "failed_total": 0,
            },
        },
        "rss": {"avg_mb": 120.0, "peak_mb": 135.5, "end_mb": 130.0},
    }


@pytest.mark.unit
def test_per_metric_median_active_streams_and_acceptance_vs_regression_modes() -> None:
    """Aggregation computes per-metric medians; diagnosis enforces active streams and acceptance gates."""
    agg = _aggregate_trials(
        [
            _synthetic_trial(256, added_p99=256.9, cpu_pct=80.9),
            _synthetic_trial(256, added_p99=433.4, cpu_pct=72.9),
            _synthetic_trial(256, added_p99=35.8, cpu_pct=68.9),
        ]
    )
    assert agg["load"]["added_ttft_ms"]["p99"] == 256.9
    assert agg["telemetry"]["rusage"]["cpu_percent"] == 72.9
    assert agg["repeat_summary"]["passed_trials"] == 1

    diag_under = diagnose_first_bottleneck([_synthetic_trial(1000, avg_active=900.0, fps=36_000.0)])
    assert diag_under["passed_all"] is False
    assert any("avg_active_streams" in r for r in diag_under["reasons"])
    assert any("delivered_fps" in r for r in diag_under["reasons"])

    short_1k = _synthetic_trial(1000, avg_active=996.0, fps=39_850.0, duration_sec=60.0)
    assert diagnose_first_bottleneck([short_1k], mode="regression")["passed_all"] is True
    diag_acc = diagnose_first_bottleneck([short_1k], mode="acceptance")
    assert diag_acc["passed_all"] is False and any("duration_sec" in r for r in diag_acc["reasons"])
    assert (
        diagnose_first_bottleneck(
            [_synthetic_trial(1000, avg_active=996.0, fps=39_850.0, duration_sec=3600.0)],
            mode="acceptance",
        )["passed_all"]
        is True
    )

    md = format_markdown_report(
        {
            "meta": {
                "git_commit": "abc1234",
                "python_version": "3.13.9",
                "cpu_count": 14,
                "runtime": {
                    "event_loop_class": "uvloop.Loop",
                    "configured_http": "httptools",
                    "gc_enabled": True,
                },
                "config": {"mode": "regression", "repeats": 3},
            },
            "direct_baseline": None,
            "rungs": [agg],
            "disconnect_check": None,
            "diagnosis": diagnose_first_bottleneck([agg]),
        }
    )
    assert "uvloop.Loop" in md and "72.9%" in md and "1/3" in md and "First breach at `C=256`" in md


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain is required")
@pytest.mark.parametrize(
    ("reset_status", "snap_status", "ramp_sec", "expected_prefixes"),
    [
        (500, 200, 0.0, ["telemetry_reset_failed:"]),
        (500, 200, 0.05, ["telemetry_reset_failed:"]),
        (200, 500, 0.0, ["telemetry_snapshot_failed:"]),
        (500, 500, 0.05, ["telemetry_reset_failed:", "telemetry_snapshot_failed:"]),
    ],
)
def test_go_engine_invalidates_trial_when_synchronized_telemetry_fails(
    tmp_path: Path,
    reset_status: int,
    snap_status: int,
    ramp_sec: float,
    expected_prefixes: list[str],
) -> None:
    """Failed synchronized telemetry reset/snapshot endpoints must mark the run invalid."""
    binary = go_engine()

    class _TelemetryFaultHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            if (length := int(self.headers.get("Content-Length", "0"))) > 0:
                _ = self.rfile.read(length)
            body = b'{"ok":true}' if reset_status == 200 else b'{"error":"reset boom"}'
            self.send_response(reset_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            body = b'{"rusage":{"cpu_percent":12.3}}' if snap_status == 200 else b'{"error":"boom"}'
            self.send_response(snap_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _TelemetryFaultHandler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    tel_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with _running_mock(binary, tmp_path, ttft_ms=10, interval_ms=5, frames=5) as mock_url:
            res = _run_load(
                binary,
                mock_url,
                mock_url=mock_url,
                telemetry_url=tel_url,
                concurrency=2,
                frames=5,
                frame_interval_ms=5,
                ramp_sec=ramp_sec,
                duration_sec=0.2,
                drain_timeout_sec=5.0,
            )
    finally:
        srv.shutdown()
        srv.server_close()

    assert res["valid_run"] is False
    for prefix in expected_prefixes:
        assert any(r.startswith(prefix) for r in res["invalid_reasons"]), res["invalid_reasons"]
    diag = diagnose_first_bottleneck([{"load": res, "telemetry": {}, "rss": {}}])
    assert diag["passed_all"] is False
    assert any("invalid_run(" in r for r in diag["reasons"])


@pytest.mark.unit
def test_diagnose_rejects_failed_request_log_writes_single_and_aggregated() -> None:
    """Failed asynchronous request-log writes must reject both single and aggregated trials."""
    single = _synthetic_trial(128)
    single["telemetry"]["log_queue"]["failed_window"] = 100
    diag = diagnose_first_bottleneck([single])
    assert diag["passed_all"] is False
    assert "log_write_failures=100" in diag["reasons"]
    assert any("DB writes failed (100 failed)" in h for h in diag["limiting_resource_hints"])

    # Fallback to failed_total when failed_window is omitted.
    fallback = _synthetic_trial(128)
    fallback["telemetry"]["log_queue"].pop("failed_window")
    fallback["telemetry"]["log_queue"]["failed_total"] = 7
    diag_fb = diagnose_first_bottleneck([fallback])
    assert diag_fb["passed_all"] is False
    assert "log_write_failures=7" in diag_fb["reasons"]

    # Worst-case failed_window is preserved across repeats even when the median is 0.
    ok1, ok2, bad = _synthetic_trial(128), _synthetic_trial(128), _synthetic_trial(128)
    bad["telemetry"]["log_queue"]["failed_window"] = 5
    agg = _aggregate_trials([ok1, ok2, bad])
    assert agg["telemetry"]["log_queue"]["failed_window"] == 5
    assert agg["repeat_summary"]["passed_trials"] == 2
    diag_agg = diagnose_first_bottleneck([agg])
    assert diag_agg["passed_all"] is False
    assert any("log_write_failures=5" in r for r in diag_agg["reasons"])


@pytest.mark.skipif(shutil.which("make") is None, reason="requires make")
def test_streaming_make_entrypoint() -> None:
    """Show help from the repository root without starting the gateway."""
    result = subprocess.run(
        ["make", "bench-streaming", "UV_RUN=env", "ARGS=--help"],
        cwd=Path(__file__).resolve().parents[3],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "--concurrencies" in result.stdout
