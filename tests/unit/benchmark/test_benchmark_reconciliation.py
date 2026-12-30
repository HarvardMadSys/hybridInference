"""Unit and counterexample regression tests for unified tracing, Mock attempts, and reconciliation."""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import threading
import time
import urllib.request
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from benchmark.common.cluster import EngineInfo
from benchmark.common.config import preset_run_spec, validate_run_spec
from benchmark.common.reconcile import UsageContract, reconcile_trial
from benchmark.common.report import (
    build_manifest,
    build_streaming_trial_record,
    build_throughput_trial_record,
    write_run_bundle,
)
from tests.fixtures.go_engine import go_engine

if TYPE_CHECKING:
    from collections.abc import Iterator


def _http_json(url: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> Any:
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if raw is not None else {}
    req = urllib.request.Request(url, data=raw, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


@contextlib.contextmanager
def _running_mock(
    binary: Path, tmp_path: Path, *, ttft_ms: float = 10, interval_ms: float = 5, frames: int = 6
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


def _clean_drain_state(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "reservations_after": 0,
        "progress_reserved": 0,
        "ledgers": [{"confirmed": True, "finished": True}],
        "log_queue": {
            "qsize": 0,
            "dropped_window": 0,
            "failed_window": 0,
            "post_drain_dropped_window": 0,
            "post_drain_failed_window": 0,
        },
        "mock_active_streams": 0,
        "mock_total_requests": 1,
        "upstream_http_acquired": 0,
        "request_pool_in_use": 0,
        "logs_finished": True,
        "backend_drain_timed_out": False,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }
    base.update(overrides)
    return base


def _rich_charge(
    user_id: str,
    api_key_id: int,
    project_id: str,
    amount: int,
    *,
    day: str = "2026-12-25",
    request_id: str | None = None,
) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "api_key_id": api_key_id,
        "project_id": project_id,
        "day": day,
        "amount": amount,
        "request_id": request_id,
    }


def _ok_attempt(
    bench_id: str,
    *,
    prompt_tokens: int = 16,
    completion_tokens: int = 4,
    frames_sent: int = 4,
    attempt_seq: int = 1,
    endpoint_alias: str = "primary",
    status: int = 200,
    outcome: str = "ok",
    usage_reported: bool = True,
) -> dict[str, Any]:
    return {
        "bench_id": bench_id,
        "endpoint_alias": endpoint_alias,
        "attempt_seq": attempt_seq,
        "status": status,
        "outcome": outcome,
        "frames_sent": frames_sent,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "usage_reported": usage_reported,
    }


def _stream_telemetry(*, wall_sec: float = 60.0) -> dict[str, Any]:
    return {
        "runtime": {
            "event_loop_class": "uvloop.Loop",
            "configured_http": "httptools",
            "gc_enabled": True,
        },
        "rusage": {"cpu_percent": 35.0, "user_sec": 18.0, "sys_sec": 3.0, "wall_sec": wall_sec},
        "event_loop_lag_ms": {"count": 1000, "p50": 0.4, "p95": 1.0, "p99": 2.0, "max": 5.0},
        "db_pools": {"database_busy_errors": 0},
        "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
    }


def _fake_engine_info() -> EngineInfo:
    return EngineInfo(
        mode="source",
        binary_path=Path("/tmp/fake/gateway_bench_engine"),
        binary_sha256="a" * 64,
        build_version="abc1234+bbbbbbbbbbbb",
        built_source_sha256="b" * 64,
        built_git_commit="abc1234",
        current_source_sha256="b" * 64,
        current_git_commit="abc1234",
        source_matches=True,
        go_version="go1.25.4",
        goos="linux",
        goarch="amd64",
    )


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain required")
def test_go_engine_mock_per_attempt_events_and_non_destructive_cursor(tmp_path: Path) -> None:
    """Mock tracks every upstream attempt independently and exposes non-destructive cursor reads."""
    binary = go_engine()
    with _running_mock(binary, tmp_path, ttft_ms=5, interval_ms=0, frames=2) as mock_url:
        _http_json(f"{mock_url}/__mock__/reset", method="POST")

        # Send two attempts with the SAME bench_id across primary and secondary aliases.
        payload = {
            "model": "bench-upstream",
            "stream": False,
            "messages": [{"role": "user", "content": "[bench_id:retry-req-1] hello"}],
        }
        _http_json(f"{mock_url}/v1/chat/completions", method="POST", body=payload)
        _http_json(f"{mock_url}/secondary/v1/chat/completions", method="POST", body=payload)

        # Non-destructive cursor: reading with after=0 twice returns identical events.
        first_read = _http_json(f"{mock_url}/__mock__/events?after=0")
        second_read = _http_json(f"{mock_url}/__mock__/events?after=0")
        assert first_read["events"] == second_read["events"]
        assert len(first_read["events"]) == 2
        ev1, ev2 = first_read["events"]
        assert (ev1["bench_id"], ev1["endpoint_alias"], ev1["attempt_seq"]) == (
            "retry-req-1",
            "primary",
            1,
        )
        assert (ev2["bench_id"], ev2["endpoint_alias"], ev2["attempt_seq"]) == (
            "retry-req-1",
            "secondary",
            2,
        )
        assert ev1["outcome"] == ev2["outcome"] == "ok"
        assert ev1["prompt_tokens"] == 16 and ev1["completion_tokens"] == 1
        assert ev1["usage_reported"] is True and ev1["first_content_us"] >= 0

        # Incremental cursor read returns zero new events until another attempt arrives.
        inc = _http_json(f"{mock_url}/__mock__/events?after={first_read['next_cursor']}")
        assert inc["events"] == []
        assert inc["next_cursor"] == first_read["next_cursor"]

        # Explicit reset clears retained events and resets the cursor.
        _http_json(f"{mock_url}/__mock__/reset", method="POST")
        after_reset = _http_json(f"{mock_url}/__mock__/events?after=0")
        assert after_reset["events"] == [] and after_reset["next_cursor"] == 0


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain required")
def test_go_engine_load_unified_id_headers_records_and_cross_t0_window(tmp_path: Path) -> None:
    """Go load sends X-Request-ID/User-Agent, writes per-request records, and tracks cross-T0."""
    binary = go_engine()
    records_file = tmp_path / "records.json"
    mock_events_file = tmp_path / "mock-events.json"

    with _running_mock(binary, tmp_path, ttft_ms=10, interval_ms=10, frames=6) as mock_url:
        # Ramp=0.12s, duration=0.35s guarantees at least one ramp stream spans T0.
        out = subprocess.check_output(
            [
                str(binary),
                "load",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "tr1-s",
                "--records-file",
                str(records_file),
                "--mock-events-file",
                str(mock_events_file),
                "--concurrency",
                "2",
                "--frames",
                "6",
                "--frame-interval-ms",
                "10",
                "--ramp-sec",
                "0.12",
                "--duration-sec",
                "0.35",
                "--drain-timeout-sec",
                "5.0",
            ],
            text=True,
        )
        rep = json.loads(out)
        assert rep["valid_run"] is True and rep["invalid_reasons"] == []
        assert rep["negative_added_ttft_count"] == 0
        assert rep["multi_attempt_count"] == 0
        assert rep["measured_window_sec"] > 0

        records = json.loads(records_file.read_text(encoding="utf-8"))
        mock_events = json.loads(mock_events_file.read_text(encoding="utf-8"))
        assert len(records) == rep["requests_started"]
        assert len(mock_events) == len(records)
        assert all(r["id"].startswith("tr1-s-w") for r in records)
        assert all(r["result"] == "ok" and r["frames_seen"] == 6 and r["saw_done"] for r in records)
        assert all(
            r["saw_usage"] and r["usage_prompt"] == 16 and r["usage_completion"] == 6
            for r in records
        )
        # Cross-T0 ramp request exists in records & mock_events (for full billing reconciliation)
        # while excluded from the in-window TTFT cohort.
        ramp_recs = [r for r in records if r["phase"] == "ramp"]
        win_recs = [r for r in records if r["phase"] == "window"]
        assert len(ramp_recs) >= 1 and len(win_recs) >= 1
        assert all(r["start_us"] < 0 for r in ramp_recs)
        assert rep["added_ttft_ms"]["count"] == len(win_recs)
        assert rep["warmup_added_ttft_ms"]["count"] == len(ramp_recs)

        # Invalid prefix with whitespace is rejected upfront.
        bad = subprocess.run(
            [str(binary), "load", "--url", mock_url, "--prefix", "bad prefix"],
            capture_output=True,
            text=True,
        )
        assert bad.returncode != 0

    # Verify load sends matching X-Request-ID, User-Agent, and [bench_id:...] tag.
    seen_headers: list[tuple[str | None, str | None, str]] = []

    class _HeaderCapture(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8")
            seen_headers.append(
                (self.headers.get("X-Request-ID"), self.headers.get("User-Agent"), raw_body)
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                b'data: {"choices":[{"index":0,"delta":{"content":"[000000]"}}]}\n\n'
                b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":1}}\n\n'
                b"data: [DONE]\n\n"
            )
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _HeaderCapture)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        subprocess.check_output(
            [
                str(binary),
                "load",
                "--url",
                f"http://127.0.0.1:{srv.server_address[1]}",
                "--prefix",
                "hdr-chk",
                "--concurrency",
                "1",
                "--frames",
                "1",
                "--frame-interval-ms",
                "0",
                "--ramp-sec",
                "0",
                "--duration-sec",
                "0.05",
                "--drain-timeout-sec",
                "2.0",
            ],
            text=True,
        )
    finally:
        srv.shutdown()
        srv.server_close()

    assert seen_headers
    for x_req_id, ua, body_txt in seen_headers:
        assert x_req_id is not None and x_req_id.startswith("hdr-chk-w0-s")
        assert ua == x_req_id
        assert f"[bench_id:{x_req_id}]" in body_txt


@pytest.mark.unit
def test_reconcile_catches_5559_delivered_vs_5536_logged_matching_total_usd() -> None:
    """Synthetic counterexample: 5559 delivered vs 5536 logged must fail even if aggregate USD matches."""
    total_delivered = 5559
    total_logged = 5536
    missing_count = total_delivered - total_logged
    contract = UsageContract.standard_synthetic(
        frames=400, price_per_million="1", padding_style="streaming"
    )
    unit_cost = contract.expected_micro_usd(16, 400)
    assert unit_cost == 416

    owners = [(f"user-{i}", 100 + i, f"proj-{i}") for i in range(96)]
    requests = [
        {
            "id": f"s96-w{i % 96}-s{i // 96 + 1}",
            "account": i % 96,
            "phase": "window",
            "status": 200,
            "result": "ok",
            "finish_unix_us": 1_000_000 + i,
            "frames_seen": 400,
            "expected_frames": 400,
            "saw_done": True,
        }
        for i in range(total_delivered)
    ]
    # Drop 23 logs while inflating the first logged row so aggregate logged_micro_usd
    # and user_daily_cost totals STILL equal 5559 * 416 = 2,312,544 micro-USD.
    logs = []
    charges: dict[str, list[list[Any]]] = {}
    upstream_events = []
    after_counters: dict[tuple[str, ...], tuple[int, int]] = {}
    for i, req in enumerate(requests):
        owner, key_id, proj = owners[req["account"]]
        upstream_events.append(
            {
                "bench_id": req["id"],
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "first_content_us": 200_000,
            }
        )
        charges[req["id"]] = [[key_id, unit_cost]]
        if i < total_logged:
            amt = unit_cost + (missing_count * unit_cost if i == 0 else 0)
            logs.append(
                {
                    "request_id": f"srv-{i}",
                    "user_id": owner,
                    "kid": str(key_id),
                    "client": req["id"],
                    "status_code": 200,
                    "amount": amt,
                    "prompt_tokens": 16,
                    "completion_tokens": 400,
                    "estimated": False,
                    "has_content": False,
                    "billing_day": "2026-12-25",
                }
            )
        for ck in (
            ("user", owner, "2026-12-25"),
            ("key", str(key_id), "2026-12-25"),
            ("scope", proj, "d:2026-12-25"),
            ("scope", proj, "m:2026-12"),
        ):
            n0, c0 = after_counters.get(ck, (0, 0))
            after_counters[ck] = (n0 + 1, c0 + unit_cost)

    res = reconcile_trial(
        requests=requests,
        logs=logs,
        samples={"charges": charges, "writes": {}, "busy": [], "cancelled": {}},
        owners=owners,
        before_counters={},
        after_counters=after_counters,
        contract=contract,
        request_probe="detail",
        upstream=upstream_events,
        drain_state=_clean_drain_state(),
    )
    assert res["expected_micro_usd"] == res["logged_micro_usd"] == res["charged_micro_usd"]
    assert res["accounted"] is False
    assert res["issues"]["missing"] == missing_count
    assert res["issues"]["usage_or_cost"] == 1


@pytest.mark.unit
def test_reconcile_catches_equal_amount_swapped_users() -> None:
    """Equal-amount charges swapped between Alice and Bob must fail identity and charge checks."""
    contract = UsageContract.standard_synthetic(
        frames=400, price_per_million="1", padding_style="streaming"
    )
    owners = [("alice", 10, "pa"), ("bob", 20, "pb")]
    requests = [
        {
            "id": "req-a",
            "account": 0,
            "status": 200,
            "result": "ok",
            "frames_seen": 400,
            "saw_done": True,
        },
        {
            "id": "req-b",
            "account": 1,
            "status": 200,
            "result": "ok",
            "frames_seen": 400,
            "saw_done": True,
        },
    ]
    # Swapped identities: req-a logged under Bob, req-b logged under Alice; aggregate is identical.
    logs = [
        {
            "request_id": "srv-a",
            "user_id": "bob",
            "kid": "20",
            "client": "req-a",
            "status_code": 200,
            "amount": 416,
            "prompt_tokens": 16,
            "completion_tokens": 400,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-b",
            "user_id": "alice",
            "kid": "10",
            "client": "req-b",
            "status_code": 200,
            "amount": 416,
            "prompt_tokens": 16,
            "completion_tokens": 400,
            "estimated": False,
            "has_content": False,
        },
    ]
    after = {
        ("user", "alice"): (1, 416),
        ("key", "10"): (1, 416),
        ("scope", "pad:"): (1, 416),
        ("scope", "pam:"): (1, 416),
        ("user", "bob"): (1, 416),
        ("key", "20"): (1, 416),
        ("scope", "pbd:"): (1, 416),
        ("scope", "pbm:"): (1, 416),
    }
    samples = {"charges": {"req-a": [[20, 416]], "req-b": [[10, 416]]}, "writes": {}}
    res = reconcile_trial(
        requests=requests,
        logs=logs,
        samples=samples,
        owners=owners,
        before_counters={},
        after_counters=after,
        contract=contract,
        upstream={"req-a": 100, "req-b": 100},
        drain_state=_clean_drain_state(),
    )
    assert res["expected_micro_usd"] == res["charged_micro_usd"] == 832
    assert res["accounted"] is False
    assert res["issues"]["identity"] == 2
    assert res["issues"]["charge"] == 2


@pytest.mark.unit
def test_reconcile_catches_duplicates_tail_frame_drops_leaks_and_id_mismatch() -> None:
    """Duplicate logs, dropped tail frame, unsettled reservations, leaked streams, and ID mismatch fail."""
    contract = UsageContract.standard_synthetic(frames=4, price_per_million="1")
    owners = [("alice", 8, "p")]
    req_ok = {
        "id": "r-1",
        "account": 0,
        "status": 200,
        "result": "ok",
        "frames_seen": 4,
        "saw_done": True,
    }
    log_ok = {
        "request_id": "srv-1",
        "user_id": "alice",
        "kid": "8",
        "client": "r-1",
        "status_code": 200,
        "amount": 20,
        "prompt_tokens": 16,
        "completion_tokens": 4,
        "estimated": False,
        "has_content": False,
    }
    after_ok = {
        ("user", "alice"): (1, 20),
        ("key", "8"): (1, 20),
        ("scope", "pd:"): (1, 20),
        ("scope", "pm:"): (1, 20),
    }
    samples_ok = {
        "charges": {"r-1": [_rich_charge("alice", 8, "p", 20, request_id="srv-1")]},
        "writes": {"srv-1": 200},
        "request_id_map": {"r-1": ["srv-1"]},
    }

    # Baseline clean pass with complete per-attempt upstream events and probe maps.
    upstream_ok = [_ok_attempt("r-1", prompt_tokens=16, completion_tokens=4, frames_sent=4)]
    clean = reconcile_trial(
        requests=[req_ok],
        logs=[log_ok],
        samples=samples_ok,
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=upstream_ok,
        drain_state=_clean_drain_state(),
    )
    assert clean["accounted"] is True and not clean["issues"]

    # 1. Dropped tail frame (frames_seen=3 instead of 4) or missing [DONE].
    dropped_tail = reconcile_trial(
        requests=[{**req_ok, "frames_seen": 3}],
        logs=[log_ok],
        samples=samples_ok,
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=upstream_ok,
        drain_state=_clean_drain_state(),
    )
    assert dropped_tail["accounted"] is False
    assert dropped_tail["issues"]["incomplete_stream_delivery"] == 1

    no_done = reconcile_trial(
        requests=[{**req_ok, "saw_done": False}],
        logs=[log_ok],
        samples=samples_ok,
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=upstream_ok,
        drain_state=_clean_drain_state(),
    )
    assert no_done["accounted"] is False and no_done["issues"]["missing_stream_done"] == 1

    # 2. Duplicate log row + server request_id mismatch.
    dup = reconcile_trial(
        requests=[req_ok],
        logs=[log_ok, {**log_ok, "request_id": "srv-wrong"}],
        samples=samples_ok,
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=upstream_ok,
        drain_state=_clean_drain_state(),
    )
    assert dup["accounted"] is False
    assert dup["issues"]["duplicate"] == 1
    assert dup["issues"]["request_id_mismatch"] == 1

    # 3. Unsettled reservations, leaked mock streams, unconfirmed ledger, log queue drops, drain timeout.
    for override, expected_key in [
        ({"reservations_after": 2}, "unsettled_reservations"),
        ({"progress_reserved": 1}, "unsettled_in_memory_reservations"),
        ({"mock_active_streams": 1}, "leaked_upstream_streams"),
        ({"upstream_http_acquired": 2}, "leaked_upstream_http_connections"),
        ({"request_pool_in_use": 1}, "leaked_db_pool_connections"),
        ({"ledgers": [{"confirmed": False, "finished": True}]}, "unconfirmed_ledger"),
        (
            {
                "log_queue": {
                    "qsize": 0,
                    "dropped_window": 1,
                    "failed_window": 0,
                    "post_drain_dropped_window": 0,
                    "post_drain_failed_window": 0,
                }
            },
            "log_queue_dropped",
        ),
        ({"backend_drain_timed_out": True}, "drain_timeout"),
    ]:
        bad_drain = reconcile_trial(
            requests=[req_ok],
            logs=[log_ok],
            samples=samples_ok,
            owners=owners,
            before_counters={},
            after_counters=after_ok,
            contract=contract,
            upstream=upstream_ok,
            drain_state=_clean_drain_state(**override),
        )
        assert bad_drain["accounted"] is False
        assert bad_drain["issues"][expected_key] >= 1


@pytest.mark.unit
def test_reconcile_client_exception_pre_upstream_refusal_and_missing_evidence() -> None:
    """Client exceptions are not assumed free; missing evidence never returns accounted=True."""
    contract = UsageContract.standard_synthetic(frames=0, price_per_million="1")
    owners = [("alice", 8, "p")]

    # 1. Client timed out after upstream completed -> missing log & missing charge MUST FAIL.
    timeout_row = {"id": "t-1", "account": 0, "status": 0, "result": "timeout"}
    timeout_missing = reconcile_trial(
        requests=[timeout_row],
        logs=[],
        samples={"charges": {}, "writes": {}, "busy": [], "cancelled": {}},
        owners=owners,
        before_counters={},
        after_counters={},
        contract=contract,
        upstream=[
            {
                "bench_id": "t-1",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
            }
        ],
        drain_state=_clean_drain_state(),
    )
    assert timeout_missing["accounted"] is False
    assert timeout_missing["issues"]["missing"] == 1
    assert timeout_missing["issues"]["charge"] == 1

    # 2. Confirmed pre-upstream 503 (busy + zero upstream attempts) vs 503 that reached upstream.
    busy_row = {"id": "b-1", "account": 0, "status": 503, "result": "service is busy"}
    pre_refusal_ok = reconcile_trial(
        requests=[busy_row],
        logs=[],
        samples={
            "charges": {},
            "writes": {},
            "request_id_map": {},
            "busy": ["b-1"],
            "cancelled": {},
        },
        owners=owners,
        before_counters={},
        after_counters={},
        contract=contract,
        upstream=[],
        drain_state=_clean_drain_state(mock_total_requests=0),
    )
    assert pre_refusal_ok["accounted"] is True and not pre_refusal_ok["issues"]

    post_upstream_503 = reconcile_trial(
        requests=[busy_row],
        logs=[],
        samples={"charges": {}, "writes": {}, "busy": ["b-1"], "cancelled": {}},
        owners=owners,
        before_counters={},
        after_counters={},
        contract=contract,
        upstream=[
            {
                "bench_id": "b-1",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 503,
                "outcome": "http_error",
            }
        ],
        drain_state=_clean_drain_state(),
    )
    assert post_upstream_503["accounted"] is False
    assert post_upstream_503["issues"]["unlogged_5xx"] == 1

    # 3. Missing required evidence (no-log or missing reservations/logs/counters) NEVER returns accounted=True.
    for kw in (
        {
            "request_probe": "no-log",
            "logs": [],
            "drain_state": _clean_drain_state(mock_total_requests=0),
        },
        {"logs": None, "drain_state": _clean_drain_state(mock_total_requests=0)},
        {"before_counters": None, "drain_state": _clean_drain_state(mock_total_requests=0)},
        {"drain_state": None},
        {"drain_state": _clean_drain_state(reservations_after=None, mock_total_requests=0)},
    ):
        res = reconcile_trial(
            requests=[],
            logs=kw.get("logs", []),
            samples={"charges": {}, "writes": {}, "busy": [], "cancelled": {}},
            owners=owners,
            before_counters=kw.get("before_counters", {}),
            after_counters={},
            contract=contract,
            request_probe=kw.get("request_probe", "detail"),
            upstream=[],
            drain_state=kw.get("drain_state"),
        )
        assert res["accounted"] is None
        assert res["missing_evidence"]


@pytest.mark.unit
def test_reconcile_cross_day_period_buckets_and_custom_pricing_contract() -> None:
    """Period-bucketed counters catch cross-day mis-bucketing and custom price contracts work."""
    contract = UsageContract(
        prompt_tokens=100,
        completion_tokens=50,
        price_per_million_prompt=Decimal("2"),
        price_per_million_completion=Decimal("5"),
        frames=0,
    )
    assert contract.expected_micro_usd(100, 50) == 450
    owners = [("alice", 8, "p")]
    requests = [
        {"id": "day1-0", "account": 0, "status": 200, "result": "ok"},
        {"id": "day2-0", "account": 0, "status": 200, "result": "ok"},
    ]
    logs = [
        {
            "request_id": "s1",
            "user_id": "alice",
            "kid": "8",
            "client": "day1-0",
            "status_code": 200,
            "amount": 450,
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "estimated": False,
            "has_content": False,
            "billing_day": "2026-12-24",
        },
        {
            "request_id": "s2",
            "user_id": "alice",
            "kid": "8",
            "client": "day2-0",
            "status_code": 200,
            "amount": 450,
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "estimated": False,
            "has_content": False,
            "billing_day": "2026-12-25",
        },
    ]
    samples = {
        "charges": {
            "day1-0": [_rich_charge("alice", 8, "p", 450, day="2026-12-24", request_id="s1")],
            "day2-0": [_rich_charge("alice", 8, "p", 450, day="2026-12-25", request_id="s2")],
        },
        "writes": {"s1": 100, "s2": 200},
        "request_id_map": {"day1-0": ["s1"], "day2-0": ["s2"]},
    }
    upstream = [
        _ok_attempt("day1-0", prompt_tokens=100, completion_tokens=50, frames_sent=0),
        _ok_attempt("day2-0", prompt_tokens=100, completion_tokens=50, frames_sent=0),
    ]
    good_after = {
        ("user", "alice", "2026-12-24"): (1, 450),
        ("user", "alice", "2026-12-25"): (1, 450),
        ("key", "8", "2026-12-24"): (1, 450),
        ("key", "8", "2026-12-25"): (1, 450),
        ("scope", "p", "d:2026-12-24"): (1, 450),
        ("scope", "p", "d:2026-12-25"): (1, 450),
        ("scope", "p", "m:2026-12"): (2, 900),
    }
    ok = reconcile_trial(
        requests=requests,
        logs=logs,
        samples=samples,
        owners=owners,
        before_counters={},
        after_counters=good_after,
        contract=contract,
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=2),
    )
    assert ok["accounted"] is True and ok["expected_micro_usd"] == 900

    # Wrong-day bucketing (both charges put in 2026-12-24) must fail even with same sum.
    wrong_day_after = {
        ("user", "alice", "2026-12-24"): (2, 900),
        ("key", "8", "2026-12-24"): (2, 900),
        ("scope", "p", "d:2026-12-24"): (2, 900),
        ("scope", "p", "m:2026-12"): (2, 900),
    }
    bad_day = reconcile_trial(
        requests=requests,
        logs=logs,
        samples=samples,
        owners=owners,
        before_counters={},
        after_counters=wrong_day_after,
        contract=contract,
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=2),
    )
    assert bad_day["accounted"] is False
    assert bad_day["issues"]["user_counter"] >= 1


@pytest.mark.unit
def test_strict_vs_legacy_verdict_counterexamples_and_negative_ttft(tmp_path: Path) -> None:
    """Verify legacy_pass vs strict #2118 target_pass, exact 0.1% boundary, duration, and negative TTFT."""
    zero_integrity = {
        "missing_frames": 0,
        "duplicate_frames": 0,
        "out_of_order_frames": 0,
        "truncated_streams": 0,
        "stream_read_errors": 0,
    }
    clean_audit = {
        "accounted": True,
        "issues": {},
        "missing_evidence": [],
        "rows": 5000,
        "expected_logs": 5000,
        "expected_micro_usd": 2_080_000,
        "charged_micro_usd": 2_080_000,
        "reservations_after": 0,
    }

    # 1. C=1000 slots, 980.5 avg active, 39,315 fps, 3600s -> legacy_pass=True, strict target_pass=False.
    slot_gap_load = {
        "concurrency": 1000,
        "duration_sec": 3600.0,
        "measured_window_sec": 3600.0,
        "target_frames_per_sec": 40_000.0,
        "delivered_frames_per_sec": 39_315.0,
        "requests_started": 5000,
        "streams_completed": 5000,
        "window_requests_started": 5000,
        "drain_timed_out": 0,
        "valid_run": True,
        "invalid_reasons": [],
        "avg_active_streams": 980.5,
        "exact_avg_active_streams": 980.5,
        "peak_active_streams": 1000,
        "error_count": 0,
        "window_error_count": 0,
        "error_rate": 0.0,
        "window_error_rate": 0.0,
        "error_reasons": {},
        "client_ttft_ms": {"count": 5000, "p50": 205.0, "p95": 210.0, "p99": 215.0, "max": 220.0},
        "added_ttft_ms": {"count": 5000, "p50": 5.0, "p95": 10.0, "p99": 12.0, "max": 20.0},
        "itl_ms": {"count": 100_000, "p50": 25.0, "p95": 26.0, "p99": 27.0, "max": 30.0},
        "integrity": zero_integrity,
    }
    rec_gap = build_streaming_trial_record(
        trial_id="c1000-r1",
        repeat_index=1,
        load=slot_gap_load,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss={"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_gap["verdict"]["valid"] is True
    assert rec_gap["verdict"]["accounted"] is True
    assert rec_gap["verdict"]["legacy_pass"] is True
    assert rec_gap["verdict"]["target_pass"] is False
    assert any("target_avg_active" in r for r in rec_gap["verdict"]["reasons"])
    assert any("target_delivered_fps" in r for r in rec_gap["verdict"]["reasons"])

    # 2. Exact 0.1% error rate (5 / 5000) does NOT satisfy strict `< 0.1%`.
    exact_err_load = {
        **slot_gap_load,
        "concurrency": 1024,
        "avg_active_streams": 1005.0,
        "delivered_frames_per_sec": 40_200.0,
        "error_count": 5,
        "window_error_count": 5,
        "error_rate": 5 / 5000,
        "window_error_rate": 5 / 5000,
    }
    rec_err = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=exact_err_load,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss={"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_err["verdict"]["delivery_pass"] is False
    assert rec_err["verdict"]["target_pass"] is False

    # 3. Actual measured duration insufficient (3595s < 3600s) fails strict target_pass.
    short_dur = {
        **slot_gap_load,
        "concurrency": 1024,
        "duration_sec": 3595.0,
        "measured_window_sec": 3595.0,
        "avg_active_streams": 1005.0,
        "delivered_frames_per_sec": 40_200.0,
    }
    rec_short = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=short_dur,
        telemetry=_stream_telemetry(wall_sec=3595.0),
        rss={"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3595.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_short["verdict"]["target_pass"] is False
    assert any("target_duration_s" in r for r in rec_short["verdict"]["reasons"])

    # 4. Negative Added TTFT invalidates the run instead of being silently clamped.
    neg_load = {
        **slot_gap_load,
        "negative_added_ttft_count": 2,
        "min_added_ttft_ms": -1.25,
    }
    rec_neg = build_streaming_trial_record(
        trial_id="c1000-r1",
        repeat_index=1,
        load=neg_load,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss={"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        check_mode="regression",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_neg["verdict"]["valid"] is False
    assert any("negative_added_ttft" in r for r in rec_neg["verdict"]["reasons"])

    # 5. Multi-attempt requests excluded from single-attempt Added TTFT remain valid when single-attempt pairs match.
    multi_load = {
        **slot_gap_load,
        "multi_attempt_count": 3,
        "added_ttft_ms": {"count": 4997, "p50": 5.0, "p95": 10.0, "p99": 12.0, "max": 20.0},
    }
    rec_multi = build_streaming_trial_record(
        trial_id="c1000-r1",
        repeat_index=1,
        load=multi_load,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss={"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        check_mode="regression",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_multi["verdict"]["valid"] is True

    # 6. Throughput acceptance mode distinguishes legacy_pass vs strict >=1000 complete_rps target_pass.
    # Positive case uses self-consistent 60s x 1005 target RPS = 60,300 scheduled, 1,002 complete RPS.
    tp_raw = {
        "target": 1000,
        "seconds": 60,
        "prefix": "run0",
        "drain_s": 0.05,
        "network_drain_s": 0.01,
        "backend_drain_s": 0.04,
        "pg_stats_flush_s": 1.1,
        "load": {
            "scheduled": 60000,
            "sent": 60000,
            "ok": 60000,
            "dropped": 0,
            "late_writes": 0,
            "scheduled_rps": 1000.0,
            "sent_rps": 1000.0,
            "complete_rps": 995.0,
            "cohort_rps": 1000.0,
            "goodput": 995.0,
            "measured_window_sec": 60.0,
            "has_window_time_evidence": True,
            "paired_ok_count": 60000,
            "unpaired_ok_count": 0,
            "peak": 12,
            "e2e_ms": {"n": 60000, "p50": 8.0, "p95": 15.0, "p99": 25.0, "max": 40.0},
            "added_ms": {"n": 60000, "p50": 2.0, "p95": 5.0, "p99": 8.0, "max": 12.0},
            "scheduler_ms": {"n": 60000, "p50": 0.1, "p95": 0.2, "p99": 0.3, "max": 0.5},
            "outcomes": {"200/ok": 60000},
        },
        "gateway": _stream_telemetry(wall_sec=60.0),
        "timeline": [
            {"elapsed_ms": 10000, "logs": {"queued": 0}, "persisted": 10000},
            {"elapsed_ms": 30000, "logs": {"queued": 2}, "persisted": 30000},
            {"elapsed_ms": 55000, "logs": {"queued": 1}, "persisted": 55000},
        ],
        "rss": {"avg_mb": 150.0, "peak_mb": 160.0, "end_mb": 155.0, "steady_sample_count": 120},
        "audit": {
            "accounted": True,
            "issues": {},
            "missing_evidence": [],
            "rows": 60000,
            "expected_logs": 60000,
            "expected_micro_usd": 1_020_000,
            "charged_micro_usd": 1_020_000,
        },
        "reservations": 0,
        "accounted": True,
        "complete": True,
    }
    tp_under = build_throughput_trial_record(
        trial_id="rps1000-r1",
        repeat_index=1,
        raw_report=tp_raw,
        warmup_idle_rss_mb=120.0,
        check_mode="acceptance",
    )
    assert tp_under["verdict"]["legacy_pass"] is True
    assert tp_under["verdict"]["target_pass"] is False
    assert any("target_complete_rps" in r for r in tp_under["verdict"]["reasons"])

    tp_pass_raw = {
        **tp_raw,
        "target": 1005,
        "load": {
            **tp_raw["load"],
            "scheduled": 60300,
            "sent": 60300,
            "ok": 60300,
            "scheduled_rps": 1005.0,
            "sent_rps": 1005.0,
            "complete_rps": 1002.0,
            "cohort_rps": 1005.0,
            "goodput": 1002.0,
            "paired_ok_count": 60300,
            "e2e_ms": {"n": 60300, "p50": 8.0, "p95": 15.0, "p99": 25.0, "max": 40.0},
            "added_ms": {"n": 60300, "p50": 2.0, "p95": 5.0, "p99": 8.0, "max": 12.0},
            "scheduler_ms": {"n": 60300, "p50": 0.1, "p95": 0.2, "p99": 0.3, "max": 0.5},
            "outcomes": {"200/ok": 60300},
        },
        "audit": {
            **tp_raw["audit"],
            "rows": 60300,
            "expected_logs": 60300,
            "expected_micro_usd": 1_025_100,
            "charged_micro_usd": 1_025_100,
        },
    }
    tp_pass = build_throughput_trial_record(
        trial_id="rps1005-r1",
        repeat_index=1,
        raw_report=tp_pass_raw,
        warmup_idle_rss_mb=120.0,
        check_mode="acceptance",
    )
    assert tp_pass["verdict"]["target_pass"] is True

    # Verify summary.md renders reconciliation audit totals and legacy_pass alongside target_pass.
    out_dir = tmp_path / "summary_bundle"
    spec = preset_run_spec("smoke", output_dir=out_dir)
    alloc = validate_run_spec(spec)
    manifest = build_manifest(
        spec=spec,
        allocation=alloc,
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
        disconnect_check={
            "requested": 16,
            "cancelled_after_frame_2": 16,
            "drain_elapsed_ms": 20.0,
            "upstream_released": True,
            "mock_stats": {"active_streams": 0, "client_disconnects": 16},
            "errors": [],
        },
    )
    write_run_bundle(out_dir, manifest, [rec_gap])
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "## Reconciliation Audit" in summary
    assert "leg=True" in summary and "tgt=False" in summary
    assert "logs=5000/5000" in summary


@pytest.mark.unit
def test_reconcile_upstream_attempts_probe_degradation_and_drain_negatives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings 1-3: upstream attempt checks, probe degradation, and drain leaks via unit & real entrypoints."""
    import asyncio
    from argparse import Namespace
    from unittest.mock import MagicMock

    from benchmark.streaming import run as streaming_run
    from benchmark.throughput import run as throughput_run

    contract = UsageContract.standard_synthetic(frames=4, price_per_million="1")
    owners = [("alice", 8, "p")]
    req_ok = {
        "id": "u-1",
        "account": 0,
        "status": 200,
        "result": "ok",
        "frames_seen": 4,
        "saw_done": True,
        "finish_unix_us": 100,
    }
    log_ok = {
        "request_id": "srv-1",
        "user_id": "alice",
        "kid": "8",
        "client": "u-1",
        "status_code": 200,
        "amount": 20,
        "prompt_tokens": 16,
        "completion_tokens": 4,
        "estimated": False,
        "has_content": False,
    }
    after_ok = {
        ("user", "alice"): (1, 20),
        ("key", "8"): (1, 20),
        ("scope", "pd:"): (1, 20),
        ("scope", "pm:"): (1, 20),
    }
    samples_ok = {
        "detail_enabled": True,
        "charges": {"u-1": [_rich_charge("alice", 8, "p", 20, request_id="srv-1")]},
        "writes": {"srv-1": 200},
        "request_id_map": {"u-1": ["srv-1"]},
        "busy": [],
        "cancelled": {},
        "unattributed_charges": 0,
    }
    attempt_ok = _ok_attempt("u-1", prompt_tokens=16, completion_tokens=4, frames_sent=4)

    # Finding 1a: Retry chain (attempt 1=503/http_error, attempt 2=200/ok) passes with multi_attempt=1.
    retry_pass = reconcile_trial(
        requests=[req_ok],
        logs=[log_ok],
        samples=samples_ok,
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=[
            _ok_attempt(
                "u-1",
                attempt_seq=1,
                endpoint_alias="primary",
                status=503,
                outcome="http_error",
                frames_sent=0,
                prompt_tokens=0,
                completion_tokens=0,
                usage_reported=False,
            ),
            _ok_attempt(
                "u-1",
                attempt_seq=2,
                endpoint_alias="fallback",
                status=200,
                outcome="ok",
                frames_sent=4,
                prompt_tokens=16,
                completion_tokens=4,
                usage_reported=True,
            ),
        ],
        drain_state=_clean_drain_state(mock_total_requests=2),
    )
    assert retry_pass["accounted"] is True
    assert retry_pass["upstream_attempts"] == 2
    assert retry_pass["multi_attempt_requests"] == 1

    # Finding 1b: Missing upstream event, final leg 500, wrong usage, duplicate seq, gapped seq, unknown id, None upstream.
    for label, bad_upstream, expected_accounted, expected_key in [
        ("missing_all", [], False, "missing_upstream"),
        (
            "final_500",
            [{**attempt_ok, "status": 500, "outcome": "http_error"}],
            False,
            "upstream_attempt_status",
        ),
        ("wrong_usage", [{**attempt_ok, "completion_tokens": 99}], False, "upstream_attempt_usage"),
        (
            "missing_usage",
            [{**attempt_ok, "usage_reported": False}],
            False,
            "upstream_attempt_usage",
        ),
        ("wrong_frames", [{**attempt_ok, "frames_sent": 3}], False, "upstream_attempt_frames"),
        ("dup_seq", [attempt_ok, attempt_ok], False, "duplicate_upstream_attempt"),
        ("gap_seq", [{**attempt_ok, "attempt_seq": 2}], False, "upstream_attempt_sequence"),
        (
            "unknown_id",
            [
                attempt_ok,
                _ok_attempt("ghost-99", prompt_tokens=16, completion_tokens=4, frames_sent=4),
            ],
            False,
            "unexpected_upstream_attempt",
        ),
        ("none_upstream", None, None, "missing_upstream_events"),
        ("legacy_dict_only", {"u-1": 50}, None, "missing_full_upstream_attempt_events"),
    ]:
        res = reconcile_trial(
            requests=[req_ok],
            logs=[log_ok],
            samples=samples_ok,
            owners=owners,
            before_counters={},
            after_counters=after_ok,
            contract=contract,
            upstream=bad_upstream,
            drain_state=_clean_drain_state(),
        )
        assert res["accounted"] is expected_accounted, label
        if expected_accounted is False:
            assert res["issues"][expected_key] >= 1, label
        else:
            assert expected_key in res["missing_evidence"], label

    # Finding 2: Degraded probe (deleted writes / deleted request_id_map / empty maps / light mode / unattributed charge).
    no_writes_key = {k: v for k, v in samples_ok.items() if k != "writes"}
    res_no_writes = reconcile_trial(
        requests=[req_ok],
        logs=[log_ok],
        samples=no_writes_key,
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=[attempt_ok],
        drain_state=_clean_drain_state(),
    )
    assert res_no_writes["accounted"] is None
    assert "missing_probe_writes" in res_no_writes["missing_evidence"]

    no_req_map_key = {k: v for k, v in samples_ok.items() if k != "request_id_map"}
    res_no_req_map = reconcile_trial(
        requests=[req_ok],
        logs=[log_ok],
        samples=no_req_map_key,
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=[attempt_ok],
        drain_state=_clean_drain_state(),
    )
    assert res_no_req_map["accounted"] is None
    assert "missing_probe_request_id_map" in res_no_req_map["missing_evidence"]

    empty_maps = {**samples_ok, "writes": {}, "request_id_map": {}}
    res_empty_maps = reconcile_trial(
        requests=[req_ok],
        logs=[log_ok],
        samples=empty_maps,
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=[attempt_ok],
        drain_state=_clean_drain_state(),
    )
    assert res_empty_maps["accounted"] is False
    assert res_empty_maps["issues"]["missing_write_ack"] == 1
    assert res_empty_maps["issues"]["missing_request_id_map"] == 1

    res_light_clean = reconcile_trial(
        requests=[req_ok],
        logs=[log_ok],
        samples={"detail_enabled": False, "charges": {}, "writes": {}, "request_id_map": {}},
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        request_probe="light",
        upstream=[attempt_ok],
        drain_state=_clean_drain_state(),
    )
    assert res_light_clean["accounted"] is None
    assert "light_probe_missing_per_request_charges" in res_light_clean["missing_evidence"]

    res_unattr = reconcile_trial(
        requests=[req_ok],
        logs=[log_ok],
        samples={**samples_ok, "unattributed_charges": 1},
        owners=owners,
        before_counters={},
        after_counters=after_ok,
        contract=contract,
        upstream=[attempt_ok],
        drain_state=_clean_drain_state(),
    )
    assert res_unattr["accounted"] is False
    assert res_unattr["issues"]["unattributed_charge"] == 1

    # Finding 3: Real-entrypoint negative tests through streaming_run._finish_streaming_trial_audit.
    records_file = tmp_path / "stream_records.json"
    events_file = tmp_path / "stream_mock_events.json"
    records_file.write_text(json.dumps([req_ok]), encoding="utf-8")
    events_file.write_text(json.dumps([attempt_ok]), encoding="utf-8")

    fake_db = MagicMock()
    good_post_tel = {
        "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
        "upstream_http": {"acquired": 0},
        "db_pools": {"request_pool": {"in_use": 0}},
    }
    good_win_tel = {"log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0}}
    good_progress = {
        "reserved": 0,
        "logs": {"finished": True},
        "ledgers": [{"confirmed": True, "finished": True}],
    }

    async def _fake_post_snap(
        _db: Any, _last_id: int
    ) -> tuple[dict[Any, Any], list[dict[str, Any]], int]:
        return after_ok, [log_ok], 0

    monkeypatch.setattr(streaming_run, "_snapshot_streaming_post_trial_async", _fake_post_snap)

    # 3a. Streaming entrypoint: leaked upstream_http.acquired=2 -> accounted=False.
    monkeypatch.setattr(
        streaming_run,
        "_wait_backend_drain",
        lambda _gw, _mock: (
            good_progress,
            {"active_streams": 0, "total_requests": 1},
            {**good_post_tel, "upstream_http": {"acquired": 2}},
            0.05,
            False,
        ),
    )
    monkeypatch.setattr(streaming_run.harness, "_http_json", lambda _url, **_kw: samples_ok)
    st_leak, _, _ = streaming_run._finish_streaming_trial_audit(
        db_handle=fake_db,
        gw_url="http://127.0.0.1:9999",
        mock_url="http://127.0.0.1:9998",
        last_log_id=0,
        before_counters={},
        owners=owners,
        records_path=records_file,
        mock_events_path=events_file,
        contract=contract,
        request_probe="detail",
        window_tel=good_win_tel,
    )
    assert st_leak["accounted"] is False
    assert st_leak["issues"]["leaked_upstream_http_connections"] == 2

    # 3b. Streaming entrypoint: missing log_queue fields -> accounted=None (NOT filled with 0!).
    monkeypatch.setattr(
        streaming_run,
        "_wait_backend_drain",
        lambda _gw, _mock: (
            good_progress,
            {"active_streams": 0, "total_requests": 1},
            {"upstream_http": {"acquired": 0}, "db_pools": {"request_pool": {"in_use": 0}}},
            0.05,
            False,
        ),
    )
    st_missing, _, _ = streaming_run._finish_streaming_trial_audit(
        db_handle=fake_db,
        gw_url="http://127.0.0.1:9999",
        mock_url="http://127.0.0.1:9998",
        last_log_id=0,
        before_counters={},
        owners=owners,
        records_path=records_file,
        mock_events_path=events_file,
        contract=contract,
        request_probe="detail",
        window_tel={},
    )
    assert st_missing["accounted"] is None
    assert "missing_log_queue_state" in st_missing["missing_evidence"]

    # Partial log_queue missing dropped_window -> also accounted=None, never zero-filled.
    monkeypatch.setattr(
        streaming_run,
        "_wait_backend_drain",
        lambda _gw, _mock: (
            good_progress,
            {"active_streams": 0, "total_requests": 1},
            {
                "log_queue": {"qsize": 0},
                "upstream_http": {"acquired": 0},
                "db_pools": {"request_pool": {"in_use": 0}},
            },
            0.05,
            False,
        ),
    )
    st_partial, _, _ = streaming_run._finish_streaming_trial_audit(
        db_handle=fake_db,
        gw_url="http://127.0.0.1:9999",
        mock_url="http://127.0.0.1:9998",
        last_log_id=0,
        before_counters={},
        owners=owners,
        records_path=records_file,
        mock_events_path=events_file,
        contract=contract,
        request_probe="detail",
        window_tel={"log_queue": {"qsize": 0}},
    )
    assert st_partial["accounted"] is None
    assert "missing_log_queue_dropped_window" in st_partial["missing_evidence"]

    # 3c. Streaming entrypoint: empty mock_events file (deleted upstream) -> accounted=False.
    events_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(
        streaming_run,
        "_wait_backend_drain",
        lambda _gw, _mock: (
            good_progress,
            {"active_streams": 0, "total_requests": 0},
            good_post_tel,
            0.05,
            False,
        ),
    )
    st_no_ev, _, _ = streaming_run._finish_streaming_trial_audit(
        db_handle=fake_db,
        gw_url="http://127.0.0.1:9999",
        mock_url="http://127.0.0.1:9998",
        last_log_id=0,
        before_counters={},
        owners=owners,
        records_path=records_file,
        mock_events_path=events_file,
        contract=contract,
        request_probe="detail",
        window_tel=good_win_tel,
    )
    assert st_no_ev["accounted"] is False
    assert st_no_ev["issues"]["missing_upstream"] == 1

    # 3d. Real-entrypoint negative test through throughput_run.trial (deleted mock, light probe, missing drain field).
    class _FakeProc:
        def __init__(self, stdout_file: Any, row_payload: list[dict[str, Any]]) -> None:
            self.returncode: int | None = None
            stdout_file.write(json.dumps(row_payload).encode("utf-8"))
            stdout_file.flush()

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.returncode = -9

    class _FakeDb:
        async def fetchval(self, sql: str, *_a: Any) -> int:
            return 0

        async def fetch(self, sql: str, *_a: Any) -> list[dict[str, Any]]:
            if "FROM api_logs" in sql:
                return [
                    {
                        "request_id": "srv-tp-1",
                        "user_id": "alice",
                        "kid": "8",
                        "client": "tp-0",
                        "status_code": 200,
                        "amount": 17,
                        "prompt_tokens": 16,
                        "completion_tokens": 1,
                        "estimated": False,
                        "has_content": False,
                        "billing_day": "2026-12-25",
                    }
                ]
            return []

    class _FakeRss:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self, **_kw: Any) -> dict[str, Any]:
            return {"steady_rss_mb": 100.0}

        def timeline(self) -> list[Any]:
            return []

    tp_rows = [
        {
            "ID": "tp-0",
            "Account": 0,
            "Result": "ok",
            "Status": 200,
            "Plan": 0,
            "Dispatch": 5,
            "Sent": 10,
            "End": 100,
            "Finish": 100,
            "Active": 1,
            "FramesSeen": 0,
            "SawDone": False,
        }
    ]

    async def _run_tp_entrypoint(
        *,
        post_tel: dict[str, Any],
        probe_samples: dict[str, Any],
        mock_events: list[dict[str, Any]],
        request_probe: str = "detail",
    ) -> dict[str, Any]:
        async def _fake_exec(*_cmd: str, **kw: Any) -> _FakeProc:
            return _FakeProc(kw["stdout"], tp_rows)

        tel_calls = 0

        async def _fake_get(url: str, method: str = "GET") -> dict[str, Any]:
            nonlocal tel_calls
            if url.endswith("/__bench__/begin"):
                return {"mode": "local"}
            if url.endswith("/__bench__/progress"):
                return {
                    "reserved": 0,
                    "scheduled": 1,
                    "logs": {"finished": True},
                    "ledgers": [{"confirmed": True, "finished": True}],
                }
            if url.endswith("/__bench__/telemetry"):
                tel_calls += 1
                if tel_calls == 1:
                    return good_win_tel
                return post_tel
            if url.endswith("/__bench__/samples"):
                return {
                    **probe_samples,
                    "timeline": [],
                    "us": {},
                }
            if url.endswith("/__mock__/drain"):
                return {
                    "active_streams": 0,
                    "total_requests": len(mock_events),
                    "dropped_timings": 0,
                    "dropped_events": 0,
                    "timings_us": {"tp-0": 50} if mock_events else {},
                    "events": mock_events,
                }
            return {}

        async def _fake_snapshot(_mon: Any, _db: str) -> dict[str, int]:
            return {"xact_commit": 1, "tup_inserted": 1, "tup_updated": 1, "wal": 0}

        async def _fake_counters(_db: Any, *, bucketed: bool = True) -> dict[Any, tuple[int, int]]:
            if not _fake_counters.called:  # type: ignore[attr-defined]
                _fake_counters.called = True  # type: ignore[attr-defined]
                return {}
            return {
                ("user", "alice", "2026-12-25"): (1, 17),
                ("key", "8", "2026-12-25"): (1, 17),
                ("scope", "p", "d:2026-12-25"): (1, 17),
                ("scope", "p", "m:2026-12"): (1, 17),
            }

        _fake_counters.called = False  # type: ignore[attr-defined]

        orig_sleep = asyncio.sleep

        async def _fast_sleep(_s: float, result: Any = None) -> Any:
            await orig_sleep(0)
            return result

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(throughput_run, "get", _fake_get)
        monkeypatch.setattr(throughput_run, "snapshot", _fake_snapshot)
        monkeypatch.setattr(throughput_run, "snapshot_counters", _fake_counters)
        monkeypatch.setattr(
            throughput_run,
            "db_stats",
            lambda *_a: {"xact_commit": 1, "tup_inserted": 1, "tup_updated": 1, "wal": 0},
        )
        monkeypatch.setattr(throughput_run.base, "_RssPoller", _FakeRss)
        monkeypatch.setattr(throughput_run.asyncio, "sleep", _fast_sleep)

        args = Namespace(
            frames=0,
            frame_interval_ms=0.0,
            size=64,
            store_full_content=False,
            price_per_million="1",
            request_probe=request_probe,
            slo_ms=200.0,
            mode="local",
            db="bench_test",
            analytics=0,
            limit=100,
            keys=tmp_path / "keys.txt",
            pid=1234,
            block=None,
            load_cpu="",
            shared_cpus=False,
            output=tmp_path,
        )
        return await throughput_run.trial(
            args,
            Path("/bin/true"),
            "http://127.0.0.1:9998",
            1.0,
            1.0,
            "tp",
            gw="http://127.0.0.1:9999",
            db=_FakeDb(),
            mon=_FakeDb(),
            owners=owners,
        )

    tp_attempt_ok = _ok_attempt("tp-0", prompt_tokens=16, completion_tokens=1, frames_sent=0)
    tp_samples_ok = {
        "detail_enabled": True,
        "charges": {
            "tp-0": [_rich_charge("alice", 8, "p", 17, day="2026-12-25", request_id="srv-tp-1")]
        },
        "writes": {"srv-tp-1": 150},
        "request_id_map": {"tp-0": ["srv-tp-1"]},
        "busy": [],
        "cancelled": {},
        "unattributed_charges": 0,
    }

    # Throughput entrypoint: clean run passes.
    tp_clean = asyncio.run(
        _run_tp_entrypoint(
            post_tel=good_post_tel, probe_samples=tp_samples_ok, mock_events=[tp_attempt_ok]
        )
    )
    assert tp_clean["accounted"] is True

    # Throughput entrypoint: deleted mock events -> accounted=False (Finding 1).
    tp_no_mock = asyncio.run(
        _run_tp_entrypoint(post_tel=good_post_tel, probe_samples=tp_samples_ok, mock_events=[])
    )
    assert tp_no_mock["accounted"] is False
    assert tp_no_mock["audit"]["issues"]["missing_upstream"] == 1

    # Throughput entrypoint: light mode -> accounted=None, never True (Finding 2).
    tp_light = asyncio.run(
        _run_tp_entrypoint(
            post_tel=good_post_tel,
            probe_samples={
                "detail_enabled": False,
                "charges": {},
                "writes": {},
                "request_id_map": {},
            },
            mock_events=[tp_attempt_ok],
            request_probe="light",
        )
    )
    assert tp_light["accounted"] is None

    # Throughput entrypoint: missing upstream_http field -> accounted=None (Finding 3).
    tp_missing_tel = asyncio.run(
        _run_tp_entrypoint(
            post_tel={
                "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
                "db_pools": {"request_pool": {"in_use": 0}},
            },
            probe_samples=tp_samples_ok,
            mock_events=[tp_attempt_ok],
        )
    )
    assert tp_missing_tel["accounted"] is None
    assert "missing_upstream_http_acquired" in tp_missing_tel["audit"]["missing_evidence"]


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain is required")
def test_go_engine_sse_reassembly_missing_usage_504_timeout_and_short_stream_timing(
    tmp_path: Path,
) -> None:
    """Findings 4, 5, 8, 9 + SSE coalesced/split marker reassembly against live HTTP servers."""
    from benchmark.throughput.run import load_stats

    binary = go_engine()

    # 1. Finding 4 & 9: 4-frame x 25ms short streaming separates FirstContent TTFT from E2E & emits Go meta.
    with _running_mock(binary, tmp_path, ttft_ms=10, interval_ms=25, frames=4) as mock_url:
        meta_file = tmp_path / "short_stream_meta.json"
        raw_out = subprocess.check_output(
            [
                str(binary),
                "requests",
                "--url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "ss4",
                "--rate",
                "4",
                "--seconds",
                "1",
                "--frames",
                "4",
                "--size",
                "128",
                "--meta-file",
                str(meta_file),
            ],
            text=True,
        )
        rows = json.loads(raw_out)
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        drained = _http_json(f"{mock_url}/__mock__/drain")
        assert len(rows) == 4 and all(r["Result"] == "ok" for r in rows)
        assert all(r["FramesSeen"] == 4 and r["SawDone"] and r["SawUsage"] for r in rows)
        # FirstContent (~10ms) must precede End (~85ms) by at least ~50ms on 4x25ms streams.
        assert all((r["End"] - r["FirstContent"]) >= 45_000 for r in rows)
        assert meta["measured_window_sec"] > 0.5 and meta["network_drain_sec"] >= 0.0

        stats = load_stats(rows, drained, 1, 500, meta=meta)
        assert stats["has_window_time_evidence"] is True
        assert stats["paired_ok_count"] == 4 and stats["unpaired_ok_count"] == 0
        assert stats["added_ttft_ms"]["n"] == 4 and stats["added_ttft_ms"]["p99"] < 30.0
        assert stats["added_e2e_ms"]["n"] == 4 and stats["added_e2e_ms"]["p99"] < 30.0
        # Legacy added_ms (End - Sent - first_content_us) still reflects ~75ms stream duration.
        assert stats["added_ms"]["p50"] >= 50.0

    # 2. SSE reassembly (coalesced two markers + split marker across chunks), missing usage, wrong usage, HTTP 504 timeout.
    mode = {"kind": "reassemble"}

    class _CustomHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            if (length := int(self.headers.get("Content-Length", "0"))) > 0:
                _ = self.rfile.read(length)
            kind = mode["kind"]
            if kind == "http504":
                body = json.dumps({"error": {"message": "upstream gateway timeout"}}).encode()
                self.send_response(504)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if kind == "reassemble":
                chunks = [
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000000][000001]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"002]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000003]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":4}}\n\n',
                    b"data: [DONE]\n\n",
                ]
            elif kind == "no_usage":
                chunks = [
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000000]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000001]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000002]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000003]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                    b"data: [DONE]\n\n",
                ]
            else:  # wrong_usage
                chunks = [
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000000]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000001]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000002]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{"content":"[000003]"}}]}\n\n',
                    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                    b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":99}}\n\n',
                    b"data: [DONE]\n\n",
                ]
            for c in chunks:
                self.wfile.write(c)
                self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _CustomHandler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # 2a. Coalesced + split marker SSE reassembly succeeds on BOTH load and requests!
        load_ok = json.loads(
            subprocess.check_output(
                [
                    str(binary),
                    "load",
                    "--url",
                    base_url,
                    "--model",
                    "bench-upstream",
                    "--concurrency",
                    "1",
                    "--frames",
                    "4",
                    "--frame-interval-ms",
                    "2",
                    "--ramp-sec",
                    "0",
                    "--duration-sec",
                    "0.25",
                    "--drain-timeout-sec",
                    "2",
                ],
                text=True,
            )
        )
        assert load_ok["streams_completed"] >= 1
        assert sum(load_ok["integrity"].values()) == 0
        assert load_ok["active_stream_seconds"] > 0 and load_ok["exact_avg_active_streams"] > 0

        req_ok = json.loads(
            subprocess.check_output(
                [
                    str(binary),
                    "requests",
                    "--url",
                    base_url,
                    "--model",
                    "bench-upstream",
                    "--prefix",
                    "reasm",
                    "--rate",
                    "2",
                    "--seconds",
                    "1",
                    "--frames",
                    "4",
                    "--size",
                    "128",
                ],
                text=True,
            )
        )
        assert len(req_ok) == 2 and all(
            r["Result"] == "ok" and r["FramesSeen"] == 4 and r["SawDone"] and r["SawUsage"]
            for r in req_ok
        )

        # 2b. Complete frames + [DONE] with MISSING usage fails BOTH load and requests (Finding 5).
        mode["kind"] = "no_usage"
        load_no_usage = json.loads(
            subprocess.check_output(
                [
                    str(binary),
                    "load",
                    "--url",
                    base_url,
                    "--model",
                    "bench-upstream",
                    "--concurrency",
                    "1",
                    "--frames",
                    "4",
                    "--frame-interval-ms",
                    "2",
                    "--ramp-sec",
                    "0",
                    "--duration-sec",
                    "0.15",
                    "--drain-timeout-sec",
                    "2",
                ],
                text=True,
            )
        )
        assert load_no_usage["streams_completed"] == 0
        assert load_no_usage["integrity"]["missing_usage_streams"] >= 1

        req_no_usage = json.loads(
            subprocess.check_output(
                [
                    str(binary),
                    "requests",
                    "--url",
                    base_url,
                    "--model",
                    "bench-upstream",
                    "--prefix",
                    "nousg",
                    "--rate",
                    "2",
                    "--seconds",
                    "1",
                    "--frames",
                    "4",
                    "--size",
                    "128",
                ],
                text=True,
            )
        )
        assert all(
            r["Result"] == "invalid_body"
            and r["FramesSeen"] == 4
            and r["SawDone"]
            and not r.get("SawUsage")
            for r in req_no_usage
        )

        # 2c. Complete frames + [DONE] with WRONG usage fails BOTH load and requests (Finding 5).
        mode["kind"] = "wrong_usage"
        load_wrong_usage = json.loads(
            subprocess.check_output(
                [
                    str(binary),
                    "load",
                    "--url",
                    base_url,
                    "--model",
                    "bench-upstream",
                    "--concurrency",
                    "1",
                    "--frames",
                    "4",
                    "--frame-interval-ms",
                    "2",
                    "--ramp-sec",
                    "0",
                    "--duration-sec",
                    "0.15",
                    "--drain-timeout-sec",
                    "2",
                ],
                text=True,
            )
        )
        assert load_wrong_usage["streams_completed"] == 0
        assert load_wrong_usage["integrity"]["usage_mismatch_streams"] >= 1

        # 2d. HTTP 504 containing "timeout" stays Result="http_timeout" (NOT "timeout") (Finding 8).
        mode["kind"] = "http504"
        rec_504 = tmp_path / "rec504.json"
        _ = json.loads(
            subprocess.check_output(
                [
                    str(binary),
                    "load",
                    "--url",
                    base_url,
                    "--model",
                    "bench-upstream",
                    "--concurrency",
                    "1",
                    "--frames",
                    "4",
                    "--frame-interval-ms",
                    "2",
                    "--ramp-sec",
                    "0",
                    "--duration-sec",
                    "0.12",
                    "--drain-timeout-sec",
                    "2",
                    "--records-file",
                    str(rec_504),
                ],
                text=True,
            )
        )
        load_504_recs = json.loads(rec_504.read_text(encoding="utf-8"))
        assert load_504_recs and all(
            r["status"] == 504 and r["result"] == "http_timeout" for r in load_504_recs
        )

        req_504 = json.loads(
            subprocess.check_output(
                [
                    str(binary),
                    "requests",
                    "--url",
                    base_url,
                    "--model",
                    "bench-upstream",
                    "--prefix",
                    "to504",
                    "--rate",
                    "2",
                    "--seconds",
                    "1",
                    "--frames",
                    "0",
                    "--size",
                    "128",
                ],
                text=True,
            )
        )
        assert req_504 and all(
            r["Status"] == 504 and r["Result"] == "http_timeout" for r in req_504
        )
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.unit
def test_reconcile_and_load_stats_negatives_for_findings_4_5_8_9() -> None:
    """Unit regressions for multi-attempt/drop/neg pairing, invalid_body 200 billing, 504 unlogged, half-open [T0,T1)."""
    from benchmark.throughput.run import load_stats

    # Finding 4 & 9: half-open [T0, T1) excludes Sent==T1 and End==T1; multi-attempt, dropped, and negative timings handled strictly.
    rows = [
        {
            "ID": "r-0",
            "Account": 0,
            "Plan": 0,
            "Dispatch": 1,
            "Sent": 100,
            "FirstContent": 15_000,
            "End": 90_000,
            "Finish": 90_000,
            "Status": 200,
            "Result": "ok",
            "Active": 1,
        },
        {
            "ID": "r-1",
            "Account": 0,
            "Plan": 100,
            "Dispatch": 101,
            "Sent": 200,
            "FirstContent": 20_000,
            "End": 100_000,
            "Finish": 100_000,
            "Status": 200,
            "Result": "ok",
            "Active": 1,
        },
        {
            "ID": "r-2",
            "Account": 0,
            "Plan": 200,
            "Dispatch": 201,
            "Sent": 300,
            "FirstContent": 12_000,
            "End": 80_000,
            "Finish": 80_000,
            "Status": 200,
            "Result": "ok",
            "Active": 1,
        },
        {
            "ID": "r-3",
            "Account": 0,
            "Plan": 300,
            "Dispatch": 301,
            "Sent": 1_000_000,
            "FirstContent": 1_010_000,
            "End": 1_020_000,
            "Finish": 1_020_000,
            "Status": 200,
            "Result": "ok",
            "Active": 1,
        },
        {
            "ID": "r-4",
            "Account": 0,
            "Plan": 400,
            "Dispatch": 401,
            "Sent": 500,
            "FirstContent": 5_000,
            "End": 1_000_000,
            "Finish": 1_000_000,
            "Status": 200,
            "Result": "ok",
            "Active": 1,
        },
    ]
    mock_payload = {
        "timings_us": {"r-0": 10_000, "r-1": 10_000, "r-2": 20_000, "r-3": 5_000, "r-4": 2_000},
        "dropped_events": 0,
        "dropped_timings": 0,
        "events": [
            # r-0: normal single-leg
            {
                "bench_id": "r-0",
                "attempt_seq": 1,
                "endpoint_alias": "primary",
                "status": 200,
                "outcome": "ok",
                "first_content_us": 10_000,
                "end_us": 85_000,
            },
            # r-1: dual-leg retry -> excluded from single-leg added latency!
            {
                "bench_id": "r-1",
                "attempt_seq": 1,
                "endpoint_alias": "primary",
                "status": 503,
                "outcome": "http_error",
                "first_content_us": -1,
                "end_us": 5_000,
            },
            {
                "bench_id": "r-1",
                "attempt_seq": 2,
                "endpoint_alias": "fallback",
                "status": 200,
                "outcome": "ok",
                "first_content_us": 10_000,
                "end_us": 85_000,
            },
            # r-2: negative added_ttft (client 11700 - mock 20000 = -8300)
            {
                "bench_id": "r-2",
                "attempt_seq": 1,
                "endpoint_alias": "primary",
                "status": 200,
                "outcome": "ok",
                "first_content_us": 20_000,
                "end_us": 75_000,
            },
            # r-3: missing (dropped) event!
            # r-4: normal single-leg, but End == T1 (1_000_000) -> NOT in complete_rps!
            {
                "bench_id": "r-4",
                "attempt_seq": 1,
                "endpoint_alias": "primary",
                "status": 200,
                "outcome": "ok",
                "first_content_us": 2_000,
                "end_us": 990_000,
            },
        ],
    }
    stats = load_stats(rows, mock_payload, 1, 500, meta={"measured_window_sec": 1.0})
    assert stats["late_writes"] == 1  # r-3 Sent == T1
    assert stats["sent_rps"] == 4.0  # r-0, r-1, r-2, r-4
    assert stats["complete_rps"] == 3.0  # r-0, r-1, r-2 (r-4 End == T1 excluded!)
    assert stats["multi_attempt_excluded"] == 1
    assert stats["unpaired_ok_count"] == 1
    assert stats["paired_ok_count"] == 3
    assert stats["negative_added_ttft_count"] == 1
    assert stats["added_ttft_ms"]["n"] == 2  # r-0 and r-4 only (negative r-2 excluded!)

    # Finding 5: short stream invalid_body on 200 when gateway completed & billed is NOT assumed free.
    contract = UsageContract.standard_synthetic(frames=4, price_per_million="1")
    owners = [("alice", 8, "p")]
    invalid_req = {
        "ID": "inv-1",
        "Account": 0,
        "Status": 200,
        "Result": "invalid_body",
        "FramesSeen": 4,
        "SawDone": True,
        "SawUsage": False,
        "Finish": 200,
    }
    attempt_200 = _ok_attempt("inv-1", prompt_tokens=16, completion_tokens=4, frames_sent=4)
    # 5a. Gateway completed 200 & billed, client saw missing usage -> expected_micro_usd=20 (not 0) AND missing_stream_usage fails!
    res_billed = reconcile_trial(
        requests=[invalid_req],
        logs=[
            {
                "request_id": "srv-inv",
                "user_id": "alice",
                "kid": "8",
                "client": "inv-1",
                "status_code": 200,
                "amount": 20,
                "prompt_tokens": 16,
                "completion_tokens": 4,
                "estimated": False,
                "has_content": False,
            }
        ],
        samples={
            "detail_enabled": True,
            "charges": {"inv-1": [[8, 20]]},
            "writes": {"srv-inv": 250},
            "request_id_map": {"inv-1": ["srv-inv"]},
            "busy": [],
            "cancelled": {},
        },
        owners=owners,
        before_counters={},
        after_counters={
            ("user", "alice"): (1, 20),
            ("key", "8"): (1, 20),
            ("scope", "pd:"): (1, 20),
            ("scope", "pm:"): (1, 20),
        },
        contract=contract,
        upstream=[attempt_200],
        drain_state=_clean_drain_state(),
    )
    assert res_billed["expected_micro_usd"] == 20
    assert res_billed["accounted"] is False
    assert res_billed["issues"]["missing_stream_usage"] == 1
    assert res_billed["issues"].get("charge", 0) == 0

    # 5b. Gateway completed 200 upstream, dropped usage, AND lost log/charge -> catches BOTH missing log/charge AND missing_stream_usage!
    res_lost = reconcile_trial(
        requests=[invalid_req],
        logs=[],
        samples={
            "detail_enabled": True,
            "charges": {},
            "writes": {},
            "request_id_map": {},
            "busy": [],
            "cancelled": {},
        },
        owners=owners,
        before_counters={},
        after_counters={},
        contract=contract,
        upstream=[attempt_200],
        drain_state=_clean_drain_state(),
    )
    assert res_lost["expected_micro_usd"] == 20
    assert res_lost["accounted"] is False
    assert res_lost["issues"]["missing"] == 1
    assert res_lost["issues"]["charge"] == 1
    assert res_lost["issues"]["missing_stream_usage"] == 1

    # Finding 8: HTTP 504 with no upstream event and no log -> MUST fail with unlogged_5xx (even if result=="timeout" or "http_timeout")!
    for res_label in ("http_timeout", "timeout"):
        res_504 = reconcile_trial(
            requests=[
                {"ID": "to-504", "Account": 0, "Status": 504, "Result": res_label, "Finish": 300}
            ],
            logs=[],
            samples={
                "detail_enabled": True,
                "charges": {},
                "writes": {},
                "request_id_map": {},
                "busy": [],
                "cancelled": {},
            },
            owners=owners,
            before_counters={},
            after_counters={},
            contract=UsageContract.standard_synthetic(frames=0, price_per_million="1"),
            upstream=[],
            drain_state=_clean_drain_state(),
        )
        assert res_504["accounted"] is False, res_label
        assert res_504["issues"]["unlogged_5xx"] == 1, res_label


@pytest.mark.unit
def test_midnight_attribution_per_request_swap_and_incremental_review_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings 6, 7 and incremental d278c84c7 edges A-D (midnight/month boundary, swapped user/project, timeout-200, mock total_requests, empty ledgers, explicit empty events)."""
    import asyncio
    from argparse import Namespace

    from benchmark.throughput import run as throughput_run

    contract = UsageContract.standard_synthetic(frames=0, price_per_million="1")
    owners = [("alice", 8, "proj-a"), ("bob", 9, "proj-b")]

    # --- Finding 6: Cross-midnight & cross-month late log write (charged 2026-12-31, logged 2027-01-01) ---
    req_ye = {"ID": "ye-1", "Account": 0, "Status": 200, "Result": "ok", "Finish": 500}
    log_ye_shared = {
        "request_id": "srv-ye",
        "user_id": "alice",
        "kid": "8",
        "project_id": "proj-a",
        "client": "ye-1",
        "status_code": 200,
        "amount": 17,
        "prompt_tokens": 16,
        "completion_tokens": 1,
        "estimated": False,
        "has_content": False,
        "spend_charged_days": json.dumps(
            [{"day": "2026-12-31", "amount": "0.000017", "usd": "0.000017", "requests": 1}]
        ),
        "logged_day": "2027-01-01",
    }
    samples_ye = {
        "detail_enabled": True,
        "charges": {
            "ye-1": [_rich_charge("alice", 8, "proj-a", 17, day="2026-12-31", request_id="srv-ye")]
        },
        "writes": {"srv-ye": 550},
        "request_id_map": {"ye-1": ["srv-ye"]},
        "busy": [],
        "cancelled": {},
    }
    attempt_ye = _ok_attempt("ye-1", prompt_tokens=16, completion_tokens=1, frames_sent=0)
    dec_counters = {
        ("user", "alice", "2026-12-31"): (1, 17),
        ("key", "8", "2026-12-31"): (1, 17),
        ("scope", "proj-a", "d:2026-12-31"): (1, 17),
        ("scope", "proj-a", "m:2026-12"): (1, 17),
    }
    jan_counters = {
        ("user", "alice", "2027-01-01"): (1, 17),
        ("key", "8", "2027-01-01"): (1, 17),
        ("scope", "proj-a", "d:2027-01-01"): (1, 17),
        ("scope", "proj-a", "m:2027-01"): (1, 17),
    }

    # Shared mode: charged 2026-12-31, logged 2027-01-01 -> Dec counters PASS, Jan counters FAIL!
    ye_shared_ok = reconcile_trial(
        requests=[req_ye],
        logs=[log_ye_shared],
        samples=samples_ye,
        owners=owners,
        before_counters={},
        after_counters=dec_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert ye_shared_ok["accounted"] is True and not ye_shared_ok["issues"]

    ye_wrong_month = reconcile_trial(
        requests=[req_ye],
        logs=[log_ye_shared],
        samples=samples_ye,
        owners=owners,
        before_counters={},
        after_counters=jan_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert ye_wrong_month["accounted"] is False
    assert ye_wrong_month["issues"]["user_counter"] >= 1
    assert ye_wrong_month["issues"]["scope_counter"] >= 1

    # Local mode (no spend_charged_days in api_logs, actual day captured by ledger probe) -> Dec counters PASS!
    log_ye_local = {**log_ye_shared, "spend_charged_days": None}
    ye_local_ok = reconcile_trial(
        requests=[req_ye],
        logs=[log_ye_local],
        samples=samples_ye,
        owners=owners,
        before_counters={},
        after_counters=dec_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert ye_local_ok["accounted"] is True

    # Missing actual charge day (no spend_charged_days AND legacy 2-tuple charge with only logged_day) -> NEVER guesses logged_day!
    ye_missing_day = reconcile_trial(
        requests=[req_ye],
        logs=[log_ye_local],
        samples={**samples_ye, "charges": {"ye-1": [[8, 17]]}},
        owners=owners,
        before_counters={},
        after_counters=jan_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert ye_missing_day["accounted"] is None
    assert "missing_charge_day" in ye_missing_day["missing_evidence"]
    assert "missing_charge_attribution" in ye_missing_day["missing_evidence"]

    # --- Finding 7: Two equal-cost requests swapping ONLY user_id or project_id in ledger MUST FAIL ---
    two_reqs = [
        {"ID": "sw-a", "Account": 0, "Status": 200, "Result": "ok", "Finish": 100},
        {"ID": "sw-b", "Account": 1, "Status": 200, "Result": "ok", "Finish": 100},
    ]
    two_logs = [
        {
            "request_id": "srv-a",
            "user_id": "alice",
            "kid": "8",
            "project_id": "proj-a",
            "client": "sw-a",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-b",
            "user_id": "bob",
            "kid": "9",
            "project_id": "proj-b",
            "client": "sw-b",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
    ]
    two_after = {
        ("user", "alice", "2026-12-25"): (1, 17),
        ("user", "bob", "2026-12-25"): (1, 17),
        ("key", "8", "2026-12-25"): (1, 17),
        ("key", "9", "2026-12-25"): (1, 17),
        ("scope", "proj-a", "d:2026-12-25"): (1, 17),
        ("scope", "proj-a", "m:2026-12"): (1, 17),
        ("scope", "proj-b", "d:2026-12-25"): (1, 17),
        ("scope", "proj-b", "m:2026-12"): (1, 17),
    }
    two_upstream = [
        _ok_attempt("sw-a", prompt_tokens=16, completion_tokens=1, frames_sent=0),
        _ok_attempt("sw-b", prompt_tokens=16, completion_tokens=1, frames_sent=0),
    ]
    # Swapped user_id (keeping key, project, logs, and totals identical!)
    swap_user = reconcile_trial(
        requests=two_reqs,
        logs=two_logs,
        samples={
            "detail_enabled": True,
            "charges": {
                "sw-a": [_rich_charge("bob", 8, "proj-a", 17, request_id="srv-a")],
                "sw-b": [_rich_charge("alice", 9, "proj-b", 17, request_id="srv-b")],
            },
            "writes": {"srv-a": 120, "srv-b": 120},
            "request_id_map": {"sw-a": ["srv-a"], "sw-b": ["srv-b"]},
        },
        owners=owners,
        before_counters={},
        after_counters=two_after,
        contract=contract,
        upstream=two_upstream,
        drain_state=_clean_drain_state(mock_total_requests=2),
    )
    assert swap_user["accounted"] is False
    assert swap_user["issues"]["charge_attribution"] == 2

    # Swapped project_id (keeping user, key, logs, and totals identical!)
    swap_project = reconcile_trial(
        requests=two_reqs,
        logs=two_logs,
        samples={
            "detail_enabled": True,
            "charges": {
                "sw-a": [_rich_charge("alice", 8, "proj-b", 17, request_id="srv-a")],
                "sw-b": [_rich_charge("bob", 9, "proj-a", 17, request_id="srv-b")],
            },
            "writes": {"srv-a": 120, "srv-b": 120},
            "request_id_map": {"sw-a": ["srv-a"], "sw-b": ["srv-b"]},
        },
        owners=owners,
        before_counters={},
        after_counters=two_after,
        contract=contract,
        upstream=two_upstream,
        drain_state=_clean_drain_state(mock_total_requests=2),
    )
    assert swap_project["accounted"] is False
    assert swap_project["issues"]["charge_attribution"] == 2

    # --- Incremental Edge A: client timeout (status=0, result="timeout") when gateway completed 200 & settled ---
    timeout_req = {"ID": "ye-1", "Account": 0, "Status": 0, "Result": "timeout", "Finish": 500}
    # A1: Complete evidence passes.
    to_ok = reconcile_trial(
        requests=[timeout_req],
        logs=[log_ye_local],
        samples=samples_ye,
        owners=owners,
        before_counters={},
        after_counters=dec_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert to_ok["accounted"] is True

    # A2: Mock only saw 503 while gateway logged/billed 200 -> MUST FAIL!
    to_mock_503 = reconcile_trial(
        requests=[timeout_req],
        logs=[log_ye_local],
        samples=samples_ye,
        owners=owners,
        before_counters={},
        after_counters=dec_counters,
        contract=contract,
        upstream=[
            _ok_attempt(
                "ye-1",
                status=503,
                outcome="http_error",
                prompt_tokens=0,
                completion_tokens=0,
                frames_sent=0,
                usage_reported=False,
            )
        ],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert to_mock_503["accounted"] is False
    assert to_mock_503["issues"]["upstream_attempt_status"] == 1
    assert to_mock_503["issues"]["upstream_attempt_usage"] == 1

    # A3: Removed write ack -> MUST FAIL!
    to_no_write = reconcile_trial(
        requests=[timeout_req],
        logs=[log_ye_local],
        samples={**samples_ye, "writes": {}},
        owners=owners,
        before_counters={},
        after_counters=dec_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert to_no_write["accounted"] is False
    assert to_no_write["issues"]["missing_write_ack"] == 1

    # A4: Removed request_id_map -> MUST FAIL!
    to_no_map = reconcile_trial(
        requests=[timeout_req],
        logs=[log_ye_local],
        samples={**samples_ye, "request_id_map": {}},
        owners=owners,
        before_counters={},
        after_counters=dec_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert to_no_map["accounted"] is False
    assert to_no_map["issues"]["missing_request_id_map"] == 1

    # --- Incremental Edge B: Mock total_requests=2 while only 1 valid event -> MUST FAIL ---
    mock_count_mismatch = reconcile_trial(
        requests=[req_ye],
        logs=[log_ye_local],
        samples=samples_ye,
        owners=owners,
        before_counters={},
        after_counters=dec_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(mock_total_requests=2),
    )
    assert mock_count_mismatch["accounted"] is False
    assert mock_count_mismatch["issues"]["mock_request_count_mismatch"] == 1

    # --- Incremental Edge C: ledgers=[] fails when charges occurred, passes when zero charges occurred ---
    empty_ledger_charged = reconcile_trial(
        requests=[req_ye],
        logs=[log_ye_local],
        samples=samples_ye,
        owners=owners,
        before_counters={},
        after_counters=dec_counters,
        contract=contract,
        upstream=[attempt_ye],
        drain_state=_clean_drain_state(ledgers=[], mock_total_requests=1),
    )
    assert empty_ledger_charged["accounted"] is False
    assert empty_ledger_charged["issues"]["missing_active_ledger"] == 1

    empty_ledger_zero = reconcile_trial(
        requests=[{"ID": "b-0", "Account": 0, "Status": 503, "Result": "service is busy"}],
        logs=[],
        samples={
            "detail_enabled": True,
            "charges": {},
            "writes": {},
            "request_id_map": {},
            "busy": ["b-0"],
            "cancelled": {},
        },
        owners=owners,
        before_counters={},
        after_counters={},
        contract=contract,
        upstream=[],
        drain_state=_clean_drain_state(ledgers=[], mock_total_requests=0),
    )
    assert empty_ledger_zero["accounted"] is True

    # --- Incremental Edge D: Real Go mock /__mock__/drain emits explicit `"events": []` on 0 attempts ---
    if shutil.which("go") is not None:
        binary = go_engine()
        with _running_mock(binary, tmp_path, ttft_ms=5, interval_ms=5, frames=2) as mock_url:
            drained_zero = _http_json(f"{mock_url}/__mock__/drain")
            assert "events" in drained_zero and drained_zero["events"] == []
            assert "dropped_events" in drained_zero and drained_zero["dropped_events"] == 0
            assert drained_zero["total_requests"] == 0

            # Also verify an unlabeled request increments total_requests without adding a bench_id event!
            _http_json(
                f"{mock_url}/v1/chat/completions",
                method="POST",
                body={
                    "model": "bench-upstream",
                    "stream": False,
                    "messages": [{"role": "user", "content": "unlabeled request"}],
                },
            )
            drained_unlabeled = _http_json(f"{mock_url}/__mock__/drain")
            assert drained_unlabeled["total_requests"] == 1
            assert drained_unlabeled["events"] == []

    # --- Finding 7 + Edge D through real throughput_run.trial: unlabeled extra DB row & explicit empty events ---
    class _FakeProc:
        def __init__(self, stdout_file: Any, payload: list[dict[str, Any]]) -> None:
            self.returncode: int | None = None
            stdout_file.write(json.dumps(payload).encode("utf-8"))
            stdout_file.flush()

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.returncode = -9

    class _FakeRss:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self, **_kw: Any) -> dict[str, Any]:
            return {"steady_rss_mb": 100.0}

        def timeline(self) -> list[Any]:
            return []

    seen_sql: list[str] = []

    class _FakeDbExtraRow:
        def __init__(self, extra_rows: list[dict[str, Any]]) -> None:
            self._rows = extra_rows

        async def fetchval(self, sql: str, *_a: Any) -> int:
            return 0

        async def fetch(self, sql: str, *_a: Any) -> list[dict[str, Any]]:
            if "FROM api_logs" in sql:
                seen_sql.append(sql)
                return self._rows
            return []

    async def _run_tp_edge(
        *,
        rows: list[dict[str, Any]],
        db_logs: list[dict[str, Any]],
        drained_resp: dict[str, Any],
        probe_samples: dict[str, Any],
        after_ctrs: dict[Any, tuple[int, int]],
    ) -> dict[str, Any]:
        async def _fake_exec(*_cmd: str, **kw: Any) -> _FakeProc:
            return _FakeProc(kw["stdout"], rows)

        async def _fake_get(url: str, method: str = "GET") -> dict[str, Any]:
            if url.endswith("/__bench__/begin"):
                return {"mode": "local"}
            if url.endswith("/__bench__/progress"):
                return {
                    "reserved": 0,
                    "scheduled": len(rows),
                    "logs": {"finished": True},
                    "ledgers": [{"confirmed": True, "finished": True}],
                }
            if url.endswith("/__bench__/telemetry"):
                return {
                    "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
                    "upstream_http": {"acquired": 0},
                    "db_pools": {"request_pool": {"in_use": 0}},
                }
            if url.endswith("/__bench__/samples"):
                return {**probe_samples, "timeline": [], "us": {}}
            if url.endswith("/__mock__/drain"):
                return drained_resp
            return {}

        called = {"n": 0}

        async def _fake_counters(_db: Any, *, bucketed: bool = True) -> dict[Any, tuple[int, int]]:
            called["n"] += 1
            return {} if called["n"] == 1 else after_ctrs

        async def _fake_snapshot(_mon: Any, _db: str) -> dict[str, int]:
            return {"xact_commit": 1, "tup_inserted": 1, "tup_updated": 1, "wal": 0}

        orig_sleep = asyncio.sleep

        async def _fast_sleep(_s: float, result: Any = None) -> Any:
            await orig_sleep(0)
            return result

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(throughput_run, "get", _fake_get)
        monkeypatch.setattr(throughput_run, "snapshot", _fake_snapshot)
        monkeypatch.setattr(throughput_run, "snapshot_counters", _fake_counters)
        monkeypatch.setattr(
            throughput_run,
            "db_stats",
            lambda *_a: {"xact_commit": 1, "tup_inserted": 1, "tup_updated": 1, "wal": 0},
        )
        monkeypatch.setattr(throughput_run.base, "_RssPoller", _FakeRss)
        monkeypatch.setattr(throughput_run.asyncio, "sleep", _fast_sleep)

        args = Namespace(
            frames=0,
            frame_interval_ms=0.0,
            size=64,
            store_full_content=False,
            price_per_million="1",
            request_probe="detail",
            slo_ms=200.0,
            mode="local",
            db="bench_test",
            analytics=0,
            limit=100,
            keys=tmp_path / "keys.txt",
            pid=1234,
            block=None,
            load_cpu="",
            shared_cpus=False,
            output=tmp_path,
        )
        fake_db = _FakeDbExtraRow(db_logs)
        return await throughput_run.trial(
            args,
            Path("/bin/true"),
            "http://127.0.0.1:9998",
            1.0,
            1.0,
            "tp",
            gw="http://127.0.0.1:9999",
            db=fake_db,
            mon=fake_db,
            owners=owners,
        )

    # Edge D in throughput_run.trial: explicit `"events": []` for confirmed pre-upstream 503 passes!
    tp_pre_refusal = asyncio.run(
        _run_tp_edge(
            rows=[
                {
                    "ID": "tp-0",
                    "Account": 0,
                    "Result": "service is busy",
                    "Status": 503,
                    "Plan": 0,
                    "Dispatch": 5,
                    "Sent": 10,
                    "End": 100,
                    "Finish": 100,
                    "Active": 1,
                }
            ],
            db_logs=[],
            drained_resp={
                "active_streams": 0,
                "total_requests": 0,
                "dropped_timings": 0,
                "dropped_events": 0,
                "timings_us": {},
                "events": [],
            },
            probe_samples={
                "detail_enabled": True,
                "charges": {},
                "writes": {},
                "request_id_map": {},
                "busy": ["tp-0"],
                "cancelled": {},
            },
            after_ctrs={},
        )
    )
    assert tp_pre_refusal["accounted"] is True

    # Finding 7 in throughput_run.trial: SQL has NO LIKE filter, and an unlabeled stray api_logs row fails as unexpected!
    assert seen_sql and "LIKE" not in seen_sql[-1]
    tp_stray = asyncio.run(
        _run_tp_edge(
            rows=[
                {
                    "ID": "tp-0",
                    "Account": 0,
                    "Result": "service is busy",
                    "Status": 503,
                    "Plan": 0,
                    "Dispatch": 5,
                    "Sent": 10,
                    "End": 100,
                    "Finish": 100,
                    "Active": 1,
                }
            ],
            db_logs=[
                {
                    "request_id": "srv-stray",
                    "user_id": "alice",
                    "kid": "8",
                    "project_id": "proj-a",
                    "client": None,
                    "status_code": 200,
                    "amount": 17,
                    "prompt_tokens": 16,
                    "completion_tokens": 1,
                    "estimated": False,
                    "has_content": False,
                    "spend_charged_days": None,
                    "logged_day": "2026-12-25",
                }
            ],
            drained_resp={
                "active_streams": 0,
                "total_requests": 0,
                "dropped_timings": 0,
                "dropped_events": 0,
                "timings_us": {},
                "events": [],
            },
            probe_samples={
                "detail_enabled": True,
                "charges": {},
                "writes": {},
                "request_id_map": {},
                "busy": ["tp-0"],
                "cancelled": {},
            },
            after_ctrs={},
        )
    )
    assert tp_stray["accounted"] is False
    assert tp_stray["audit"]["issues"]["unexpected"] == 1


@pytest.mark.unit
def test_strict_verdict_boundaries_raw_event_separation_and_warmup_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings 10, 11, 12: strict target verdict boundaries, compact manifest/report, and auditable warmup/drain."""
    import asyncio
    from argparse import Namespace

    from benchmark.streaming import run as streaming_run
    from benchmark.throughput import run as throughput_run

    zero_integrity = {
        "missing_frames": 0,
        "duplicate_frames": 0,
        "out_of_order_frames": 0,
        "truncated_streams": 0,
        "stream_read_errors": 0,
        "missing_usage_streams": 0,
        "usage_mismatch_streams": 0,
    }
    clean_audit = {
        "accounted": True,
        "issues": {},
        "missing_evidence": [],
        "rows": 1001,
        "expected_logs": 1001,
        "expected_micro_usd": 50_000,
        "charged_micro_usd": 50_000,
        "reservations_after": 0,
        "mock_active_after": 0,
    }
    base_load = {
        "concurrency": 1024,
        "duration_sec": 3600.0,
        "measured_window_sec": 3600.0,
        "avg_active_streams": 1005.0,
        "exact_avg_active_streams": 1005.0,
        "active_stream_seconds": 3_618_000.0,
        "peak_active_streams": 1024,
        "delivered_frames_per_sec": 40_200.0,
        "target_frames_per_sec": 40_960.0,
        "requests_started": 1001,
        "streams_completed": 1000,
        "window_requests_started": 1001,
        "window_streams_completed": 1000,
        "error_count": 1,
        "window_error_count": 1,
        # Go rounds 1/1001 = 0.000999... to 0.0010 — exact fraction MUST PASS (< 0.1%)!
        "error_rate": 0.001,
        "window_error_rate": 0.001,
        "client_ttft_ms": {"count": 1000, "p50": 15.0, "p95": 20.0, "p99": 25.0, "max": 30.0},
        "added_ttft_ms": {"count": 1000, "p50": 5.0, "p95": 10.0, "p99": 12.0, "max": 20.0},
        "itl_ms": {"count": 10000, "p50": 25.0, "p95": 26.0, "p99": 28.0, "max": 35.0},
        "integrity": zero_integrity,
        "drain_timed_out": 0,
        "valid_run": True,
        "invalid_reasons": [],
    }
    rss_ok = {"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "steady_sample_count": 10}

    # Finding 10a: 1/1001 passes (< 0.1% even though rounded error_rate=0.001); 1/1000 fails (>= 0.1%).
    rec_1001 = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=base_load,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
        queue_depth_samples=[0, 2, 1, 0],
    )
    assert rec_1001["verdict"]["delivery_pass"] is True
    assert rec_1001["verdict"]["target_pass"] is True

    rec_1000 = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load={**base_load, "requests_started": 1000, "window_requests_started": 1000},
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_1000["verdict"]["delivery_pass"] is False
    assert rec_1000["verdict"]["target_pass"] is False

    # Finding 10b: Zero paired TTFT samples (all multi-attempt) CANNOT pass P99 as 0.0ms!
    rec_zero_p99 = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load={
            **base_load,
            "multi_attempt_count": 1000,
            "added_ttft_ms": {"count": 0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0},
        },
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_zero_p99["verdict"]["target_pass"] is False
    assert "missing_valid_paired_ttft_p99" in rec_zero_p99["verdict"]["reasons"]

    # Finding 10c: Missing measured_window_sec and missing log_queue backlog evidence fail acceptance target_pass.
    no_meas = {k: v for k, v in base_load.items() if k != "measured_window_sec"}
    rec_no_meas = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=no_meas,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_no_meas["verdict"]["target_pass"] is False
    assert "missing_measured_window_duration" in rec_no_meas["verdict"]["reasons"]

    tel_no_lq = {k: v for k, v in _stream_telemetry(wall_sec=3600.0).items() if k != "log_queue"}
    rec_no_lq = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=base_load,
        telemetry=tel_no_lq,
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_no_lq["verdict"]["target_pass"] is False
    assert "missing_log_queue_evidence" in rec_no_lq["verdict"]["reasons"]

    # Finding 10d: Log drops fail accounted, legacy_pass, and target_pass while keeping client delivery_pass=True!
    tel_drop = {
        **_stream_telemetry(wall_sec=3600.0),
        "log_queue": {"qsize": 0, "dropped_window": 2, "failed_window": 0},
    }
    rec_log_drop = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=base_load,
        telemetry=tel_drop,
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
    )
    assert rec_log_drop["verdict"]["delivery_pass"] is True
    assert rec_log_drop["verdict"]["accounted"] is False
    assert rec_log_drop["verdict"]["legacy_pass"] is False
    assert rec_log_drop["verdict"]["target_pass"] is False

    # Finding 10e: Skipped direct calibration fails overall acceptance target_pass, while regression stays target_pass=None.
    out_uncal = tmp_path / "uncal_acceptance"
    spec_acc = preset_run_spec("smoke", output_dir=out_uncal)
    alloc = validate_run_spec(spec_acc)
    manifest_uncal = build_manifest(
        spec=spec_acc,
        allocation=alloc,
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
        calibration=None,
    )
    bundle_uncal = write_run_bundle(out_uncal, manifest_uncal, [rec_1001])
    assert bundle_uncal["verdict"]["target_pass"] is False
    assert "target_requires_direct_calibration" in bundle_uncal["verdict"]["reasons"]

    # Finding 11: Raw events stripped from load_stats["mock"] and manifest["calibration"].
    from benchmark.throughput.run import load_stats

    big_events = [
        {
            "bench_id": f"e-{i}",
            "attempt_seq": 1,
            "endpoint_alias": "primary",
            "status": 200,
            "outcome": "ok",
            "first_content_us": 5000,
            "end_us": 5000,
        }
        for i in range(50)
    ]
    rows_50 = [
        {
            "ID": f"e-{i}",
            "Account": 0,
            "Plan": i * 1000,
            "Dispatch": i * 1000 + 10,
            "Sent": i * 1000 + 20,
            "FirstContent": i * 1000 + 6000,
            "End": i * 1000 + 6000,
            "Finish": i * 1000 + 6000,
            "Status": 200,
            "Result": "ok",
            "Active": 1,
        }
        for i in range(50)
    ]
    ls = load_stats(
        rows_50,
        {
            "timings_us": {f"e-{i}": 5000 for i in range(50)},
            "events": big_events,
            "total_requests": 50,
        },
        1,
        500,
        meta={"measured_window_sec": 1.0},
    )
    assert "events" not in ls["mock"] and "timings_us" not in ls["mock"]
    assert ls["mock"]["events_count"] == 50

    # Defensively sanitized even if raw events are passed directly into build_manifest.
    manifest_san = build_manifest(
        spec=spec_acc,
        allocation=alloc,
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
        calibration={
            "ok": 50,
            "scheduled": 50,
            "mock": {"events": big_events, "total_requests": 50},
        },
    )
    assert "events" not in manifest_san["calibration"]["mock"]
    assert manifest_san["calibration"]["mock"]["events_count"] == 50

    # Finding 12a: streaming _wait_idle does NOT return idle when logs.finished=False or reserved>0 even if qsize=0;
    # _require_idle_or_record writes auditable warmup_drain_failure.json on timeout!
    def _fake_http_busy(url: str, **_kw: Any) -> dict[str, Any]:
        if url.endswith("/__mock__/stats"):
            return {"active_streams": 0}
        if url.endswith("/__bench__/progress"):
            return {"reserved": 2, "logs": {"finished": False}, "ledgers": [{"finished": False}]}
        return {
            "log_queue": {"qsize": 0},
            "db_pools": {"request_pool": {"in_use": 0}},
            "upstream_http": {"acquired": 0},
        }

    monkeypatch.setattr(streaming_run.harness, "_http_json", _fake_http_busy)
    warm_fail_dir = tmp_path / "warm_fail"
    with pytest.raises(RuntimeError, match="warmup failed to reach idle state"):
        streaming_run._require_idle_or_record(
            "http://127.0.0.1:9998",
            "http://127.0.0.1:9999",
            stage="warmup",
            output_dir=warm_fail_dir,
            timeout_sec=0.15,
        )
    fail_json = json.loads(
        (warm_fail_dir / "warmup_drain_failure.json").read_text(encoding="utf-8")
    )
    assert fail_json["idle"] is False and fail_json["timed_out"] is True
    assert fail_json["last_progress"]["reserved"] == 2

    # Finding 12b + 11b: throughput_run.trial writes standalone mock_events file AND preserves partial report on drain error!
    class _FakeProcOk:
        def __init__(self, stdout_file: Any) -> None:
            self.returncode: int | None = None
            stdout_file.write(json.dumps(rows_50[:1]).encode("utf-8"))
            stdout_file.flush()

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.returncode = -9

    class _FakeDbMinimal:
        async def fetchval(self, _sql: str, *_a: Any) -> int:
            return 0

        async def fetch(self, _sql: str, *_a: Any) -> list[Any]:
            return []

    class _FakeRssMinimal:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self, **_kw: Any) -> dict[str, Any]:
            return {"steady_rss_mb": 100.0}

        def timeline(self) -> list[Any]:
            return []

    async def _run_tp_drain_fail() -> dict[str, Any]:
        async def _fake_exec(*_cmd: str, **kw: Any) -> _FakeProcOk:
            return _FakeProcOk(kw["stdout"])

        async def _fake_get_fail(url: str, method: str = "GET") -> dict[str, Any]:
            if url.endswith("/__bench__/begin"):
                return {"mode": "local"}
            if url.endswith("/__bench__/progress"):
                raise OSError("gateway probe connection reset during drain")
            if url.endswith("/__bench__/telemetry"):
                return {"log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0}}
            if url.endswith("/__mock__/drain"):
                return {
                    "active_streams": 0,
                    "total_requests": 1,
                    "dropped_timings": 0,
                    "dropped_events": 0,
                    "timings_us": {"e-0": 5000},
                    "events": big_events[:1],
                }
            return {}

        orig_sleep = asyncio.sleep

        async def _fast_sleep(_s: float, result: Any = None) -> Any:
            await orig_sleep(0)
            return result

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        monkeypatch.setattr(throughput_run, "get", _fake_get_fail)
        monkeypatch.setattr(
            throughput_run,
            "snapshot",
            lambda *_a: asyncio.sleep(
                0, result={"xact_commit": 0, "tup_inserted": 0, "tup_updated": 0, "wal": 0}
            ),
        )
        monkeypatch.setattr(
            throughput_run, "snapshot_counters", lambda *_a, **_kw: asyncio.sleep(0, result={})
        )
        monkeypatch.setattr(
            throughput_run,
            "db_stats",
            lambda *_a: {"xact_commit": 0, "tup_inserted": 0, "tup_updated": 0, "wal": 0},
        )
        monkeypatch.setattr(throughput_run.base, "_RssPoller", _FakeRssMinimal)
        monkeypatch.setattr(throughput_run.asyncio, "sleep", _fast_sleep)

        tp_out = tmp_path / "tp_drain_fail"
        tp_out.mkdir()
        args = Namespace(
            frames=0,
            frame_interval_ms=0.0,
            size=64,
            store_full_content=False,
            price_per_million="1",
            request_probe="detail",
            slo_ms=200.0,
            mode="local",
            db="bench_test",
            analytics=0,
            limit=100,
            keys=tmp_path / "keys.txt",
            pid=1234,
            block=None,
            load_cpu="",
            shared_cpus=False,
            output=tp_out,
        )
        res = await throughput_run.trial(
            args,
            Path("/bin/true"),
            "http://127.0.0.1:9998",
            1.0,
            1.0,
            "run_fail",
            gw="http://127.0.0.1:9999",
            db=_FakeDbMinimal(),
            mon=_FakeDbMinimal(),
            owners=[("alice", 8, "p")],
        )
        assert (tp_out / "run_fail.json").is_file()
        assert (tp_out / "run_fail_mock_events.json").is_file()
        return res

    drain_fail_res = asyncio.run(_run_tp_drain_fail())
    assert "drain_error" in drain_fail_res
    assert drain_fail_res["accounted"] is False and drain_fail_res["complete"] is False
    assert "events" not in drain_fail_res["load"]["mock"]
    assert drain_fail_res["evidence"]["mock_events_file"] == "run_fail_mock_events.json"


@pytest.mark.unit
def test_probe_install_records_full_ledger_charge_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real probe.install hooks SpendLedger.record and captures user/key/project/day/amount/request_id."""
    import asyncio
    from decimal import Decimal

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from benchmark.common import probe
    from serving import spend_ledger
    from serving.servers import auth
    from serving.servers.routers.completions_cost import CostTracker
    from serving.servers.routers.completions_logging import CompletionsLogger
    from serving.shared_spend import ledger as shared_spend_ledger
    from serving.shared_spend.store import SharedSpendStore
    from serving.storage.pools import DatabaseBusyError
    from serving.storage.postgres_log import PostgresLogStore
    from serving.storage.postgres_operational import PostgresOperationalStore
    from serving.utils import context as req_ctx

    # Save & restore patched methods so test isolation stays spotless.
    originals = [
        (auth, "_authenticate_by_api_key", auth._authenticate_by_api_key),
        (auth, "_gate", auth._gate),
        (spend_ledger.SpendCheck, "reserve", spend_ledger.SpendCheck.reserve),
        (
            PostgresOperationalStore,
            "increment_user_costs",
            PostgresOperationalStore.increment_user_costs,
        ),
        (SharedSpendStore, "settle", SharedSpendStore.settle),
        (PostgresLogStore, "log_request", PostgresLogStore.log_request),
        (PostgresLogStore, "log_requests", PostgresLogStore.log_requests),
        (CostTracker, "charge", CostTracker.charge),
        (spend_ledger.SpendLedger, "record", spend_ledger.SpendLedger.record),
        (
            shared_spend_ledger.SharedSpendLedger,
            "record",
            shared_spend_ledger.SharedSpendLedger.record,
        ),
        (CompletionsLogger, "schedule_log", CompletionsLogger.schedule_log),
    ]
    for obj, attr, orig in originals:
        monkeypatch.setattr(obj, attr, orig)

    app = FastAPI()
    app.add_exception_handler(DatabaseBusyError, lambda _req, _exc: None)
    probe.install(app, detail=True, skip_log=False)

    class _DummyStore:
        async def increment_user_costs(self, _items: Any) -> None:
            return None

    ledger = spend_ledger.SpendLedger(_DummyStore())
    monkeypatch.setattr(ledger, "_start_write", lambda: None)

    with req_ctx.push(
        client_request_id="probe-cid-1",
        request_id="srv-probe-1",
        project_id="proj-live",
    ):
        ledger.record("alice", Decimal("0.000017"), api_key_id=42)

    client = TestClient(app)
    resp = client.get("/__bench__/samples")
    assert resp.status_code == 200
    body = resp.json()
    assert body["unattributed_charges"] == 0
    rec_list = body["charges"]["probe-cid-1"]
    assert len(rec_list) == 1
    entry = rec_list[0]
    assert entry["user_id"] == "alice"
    assert entry["api_key_id"] == 42
    assert entry["project_id"] == "proj-live"
    assert entry["amount"] == 17
    assert entry["request_id"] == "srv-probe-1"
    assert len(entry["day"]) == 10 and entry["day"][4] == "-" and entry["day"][7] == "-"
    assert asyncio.iscoroutinefunction(PostgresLogStore.log_request)


@pytest.mark.unit
def test_focused_review_items_1_to_7_precision_backlog_cancel_cols_done_midnight_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions for all 7 focused review items on 33cd8ac5e."""
    from decimal import Decimal

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from benchmark.common import probe
    from benchmark.common.reconcile import estimate_cancelled_usage
    from benchmark.streaming.run import _evaluate_trial as legacy_stream_eval
    from benchmark.throughput.run import load_stats
    from serving import spend_ledger
    from serving.servers import auth
    from serving.servers.routers.completions_cost import CostTracker
    from serving.servers.routers.completions_logging import CompletionsLogger
    from serving.shared_spend import ledger as shared_spend_ledger
    from serving.shared_spend.store import SharedSpendStore
    from serving.storage.pools import DatabaseBusyError
    from serving.storage.postgres_log import PostgresLogStore
    from serving.storage.postgres_operational import PostgresOperationalStore
    from serving.utils import context as req_ctx

    # --- Item 1a: Short request exact microsecond precision (1,000 ok in 1,000,040 us = 999.96 RPS < 1000) ---
    rows_1k = [
        {
            "ID": f"p-{i}",
            "Account": 0,
            "Plan": i * 1000,
            "Dispatch": i * 1000 + 5,
            "Sent": i * 1000 + 10,
            "FirstContent": i * 1000 + 20,
            "End": 1_000_020 if i == 999 else i * 1000 + 30,
            "Finish": 1_000_020,
            "Status": 200,
            "Result": "ok",
            "Active": 1,
        }
        for i in range(1000)
    ]
    mock_1k = {
        "timings_us": {f"p-{i}": 5 for i in range(1000)},
        "events": [
            {
                "bench_id": f"p-{i}",
                "attempt_seq": 1,
                "endpoint_alias": "primary",
                "status": 200,
                "outcome": "ok",
                "first_content_us": 5,
                "end_us": 5,
            }
            for i in range(1000)
        ],
        "total_requests": 1000,
        "dropped_events": 0,
        "dropped_timings": 0,
    }
    ls_1k = load_stats(
        rows_1k,
        mock_1k,
        1,
        200,
        meta={"measured_window_us": 1_000_040, "measured_window_sec": 1.00004},
    )
    # End=1,000,020 is inside [0, 1,000,040), and 1000 / 1.00004 = 999.9600... < 1000!
    assert ls_1k["completed_in_window"] == 1000
    assert ls_1k["measured_window_us"] == 1_000_040
    assert ls_1k["complete_rps"] < 1000.0
    tp_1k = build_throughput_trial_record(
        trial_id="rps1000-r1",
        repeat_index=1,
        raw_report={
            "target": 1000,
            "seconds": 1,
            "prefix": "run0",
            "load": ls_1k,
            "gateway": _stream_telemetry(wall_sec=1.00004),
            "timeline": [
                {"elapsed_ms": 200, "logs": {"queued": 0}},
                {"elapsed_ms": 800, "logs": {"queued": 0}},
            ],
            "rss": {"avg_mb": 120.0, "peak_mb": 125.0, "end_mb": 122.0, "steady_sample_count": 4},
            "audit": {
                "accounted": True,
                "issues": {},
                "missing_evidence": [],
                "rows": 1000,
                "expected_logs": 1000,
            },
            "reservations": 0,
            "accounted": True,
            "complete": True,
        },
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
    )
    assert tp_1k["verdict"]["target_pass"] is False
    assert any("target_complete_rps" in r for r in tp_1k["verdict"]["reasons"])

    # --- Item 1b: Long streaming exact integral 999.9996 fails target_pass; missing exact integral NEVER falls back to 100ms sampling ---
    zero_int = {
        "missing_frames": 0,
        "duplicate_frames": 0,
        "out_of_order_frames": 0,
        "truncated_streams": 0,
        "stream_read_errors": 0,
        "missing_usage_streams": 0,
        "usage_mismatch_streams": 0,
        "trailing_after_done_streams": 0,
    }
    clean_audit = {
        "accounted": True,
        "issues": {},
        "missing_evidence": [],
        "rows": 5000,
        "expected_logs": 5000,
        "reservations_after": 0,
        "mock_active_after": 0,
    }
    base_stream = {
        "concurrency": 1024,
        "duration_sec": 3600.0,
        "measured_window_sec": 3600.0,
        "measured_window_ns": 3_600_000_000_000,
        "active_stream_ns": 3_599_998_560_000_000,  # 999.9996 exact active streams (< 1000!)
        "avg_active_streams": 1005.0,
        "exact_avg_active_streams": 999.9996,
        "window_frames": 144_720_000,  # 40,200 fps
        "delivered_frames_per_sec": 40_200.0,
        "target_frames_per_sec": 40_960.0,
        "requests_started": 5000,
        "streams_completed": 5000,
        "window_requests_started": 5000,
        "window_streams_completed": 5000,
        "error_count": 0,
        "window_error_count": 0,
        "error_rate": 0.0,
        "window_error_rate": 0.0,
        "client_ttft_ms": {"count": 5000, "p50": 10.0, "p95": 15.0, "p99": 20.0, "max": 25.0},
        "added_ttft_ms": {"count": 5000, "p50": 4.0, "p95": 8.0, "p99": 12.0, "max": 18.0},
        "itl_ms": {"count": 10000, "p50": 25.0, "p95": 26.0, "p99": 27.0, "max": 30.0},
        "integrity": zero_int,
        "drain_timed_out": 0,
        "valid_run": True,
        "invalid_reasons": [],
    }
    rss_ok = {"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "steady_sample_count": 10}
    rec_999 = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=base_stream,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
        queue_depth_samples=[0, 1, 0, 1],
    )
    assert rec_999["verdict"]["target_pass"] is False
    assert any("target_avg_active" in r for r in rec_999["verdict"]["reasons"])

    no_exact = {
        k: v
        for k, v in base_stream.items()
        if k not in ("active_stream_ns", "exact_avg_active_streams")
    }
    rec_no_exact = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=no_exact,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
        queue_depth_samples=[0, 1, 0, 1],
    )
    assert rec_no_exact["verdict"]["target_pass"] is False
    assert "missing_exact_active_stream_integral" in rec_no_exact["verdict"]["reasons"]

    # --- Item 2: Zero drops/failures does NOT prove zero backlog ---
    good_stream = {
        **base_stream,
        "active_stream_ns": 3_618_000_000_000_000,  # 1005.0 exact
        "exact_avg_active_streams": 1005.0,
    }
    # 2a. Missing in-window queue depth samples -> FAILS target_pass.
    rec_no_q = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=good_stream,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
        queue_depth_samples=[],
    )
    assert rec_no_q["verdict"]["target_pass"] is False
    assert "missing_steady_queue_depth_evidence" in rec_no_q["verdict"]["reasons"]

    # 2b. Rising queue depth during window even with dropped=0, failed=0, post-drain qsize=0 -> FAILS target_pass!
    rec_rising = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=good_stream,
        telemetry={
            **_stream_telemetry(wall_sec=3600.0),
            "log_queue": {"qsize": 48, "dropped_window": 0, "failed_window": 0},
        },
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
        queue_depth_samples=[4, 12, 24, 36, 48],
    )
    assert rec_rising["verdict"]["target_pass"] is False
    assert any("steady_state_log_queue_backlog" in r for r in rec_rising["verdict"]["reasons"])

    # --- Item 3: Estimated cancellation (499, estimated=True, chars=8, usage=True) requires upstream attempt, writes, and request_id_map ---
    cancel_contract = UsageContract.standard_synthetic(frames=4, price_per_million="1")
    est_p, est_c = estimate_cancelled_usage("c-1", cancel_contract, 8)
    est_amt = cancel_contract.expected_micro_usd(est_p, est_c)
    cancel_req = {"ID": "c-1", "Account": 0, "Status": 499, "Result": "read", "Finish": 500}
    cancel_log = {
        "request_id": "srv-c1",
        "user_id": "alice",
        "col_key_id": 8,
        "col_project_id": "proj-a",
        "kid": "8",
        "project_id": "proj-a",
        "client": "c-1",
        "status_code": 499,
        "amount": est_amt,
        "prompt_tokens": est_p,
        "completion_tokens": est_c,
        "estimated": True,
        "has_content": False,
    }
    cancel_after = {
        ("user", "alice", "2026-12-25"): (1, est_amt),
        ("key", "8", "2026-12-25"): (1, est_amt),
        ("scope", "proj-a", "d:2026-12-25"): (1, est_amt),
        ("scope", "proj-a", "m:2026-12"): (1, est_amt),
    }
    cancel_owners = [("alice", 8, "proj-a"), ("bob", 9, "proj-b")]
    cancel_samples_missing = {
        "detail_enabled": True,
        "charges": {"c-1": [_rich_charge("alice", 8, "proj-a", est_amt, request_id="srv-c1")]},
        "writes": {},
        "request_id_map": {},
        "busy": [],
        "cancelled": {"c-1": {"status": 499, "estimated": True, "usage": True, "chars": 8}},
    }
    # 3a. Missing Mock events, missing writes, missing request_id_map -> MUST FAIL!
    res_cancel_bad = reconcile_trial(
        requests=[cancel_req],
        logs=[cancel_log],
        samples=cancel_samples_missing,
        owners=cancel_owners,
        before_counters={},
        after_counters=cancel_after,
        contract=cancel_contract,
        upstream=[],
        drain_state=_clean_drain_state(mock_total_requests=0),
    )
    assert res_cancel_bad["accounted"] is False
    assert res_cancel_bad["issues"]["missing_upstream"] == 1
    assert res_cancel_bad["issues"]["missing_write_ack"] == 1
    assert res_cancel_bad["issues"]["missing_request_id_map"] == 1

    # 3b. Real cancelled upstream attempt (outcome="cancelled", frames_sent=1, usage_reported=False) + writes + map -> PASSES!
    res_cancel_ok = reconcile_trial(
        requests=[cancel_req],
        logs=[cancel_log],
        samples={
            **cancel_samples_missing,
            "writes": {"srv-c1": 550},
            "request_id_map": {"c-1": ["srv-c1"]},
        },
        owners=cancel_owners,
        before_counters={},
        after_counters=cancel_after,
        contract=cancel_contract,
        upstream=[
            {
                "bench_id": "c-1",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "frames_sent": 1,
                "first_content_us": 5000,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "usage_reported": False,
            }
        ],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert res_cancel_ok["accounted"] is True and not res_cancel_ok["issues"]

    # --- Item 4: Swapping ONLY api_logs entity columns col_key_id or col_project_id fails ---
    col_contract = UsageContract.standard_synthetic(frames=0, price_per_million="1")
    two_reqs = [
        {"ID": "col-a", "Account": 0, "Status": 200, "Result": "ok", "Finish": 100},
        {"ID": "col-b", "Account": 1, "Status": 200, "Result": "ok", "Finish": 100},
    ]
    two_samples = {
        "detail_enabled": True,
        "charges": {
            "col-a": [_rich_charge("alice", 8, "proj-a", 17, request_id="srv-a")],
            "col-b": [_rich_charge("bob", 9, "proj-b", 17, request_id="srv-b")],
        },
        "writes": {"srv-a": 120, "srv-b": 120},
        "request_id_map": {"col-a": ["srv-a"], "col-b": ["srv-b"]},
    }
    two_after = {
        ("user", "alice", "2026-12-25"): (1, 17),
        ("user", "bob", "2026-12-25"): (1, 17),
        ("key", "8", "2026-12-25"): (1, 17),
        ("key", "9", "2026-12-25"): (1, 17),
        ("scope", "proj-a", "d:2026-12-25"): (1, 17),
        ("scope", "proj-a", "m:2026-12"): (1, 17),
        ("scope", "proj-b", "d:2026-12-25"): (1, 17),
        ("scope", "proj-b", "m:2026-12"): (1, 17),
    }
    two_up = [
        _ok_attempt("col-a", prompt_tokens=16, completion_tokens=1, frames_sent=0),
        _ok_attempt("col-b", prompt_tokens=16, completion_tokens=1, frames_sent=0),
    ]
    base_col_logs = [
        {
            "request_id": "srv-a",
            "user_id": "alice",
            "col_key_id": 8,
            "col_project_id": "proj-a",
            "kid": "8",
            "project_id": "proj-a",
            "client": "col-a",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-b",
            "user_id": "bob",
            "col_key_id": 9,
            "col_project_id": "proj-b",
            "kid": "9",
            "project_id": "proj-b",
            "client": "col-b",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
    ]
    # Swapped ONLY col_key_id while metadata kid/project_id stay right.
    swap_col_key = reconcile_trial(
        requests=two_reqs,
        logs=[
            {**base_col_logs[0], "col_key_id": 9},
            {**base_col_logs[1], "col_key_id": 8},
        ],
        samples=two_samples,
        owners=cancel_owners,
        before_counters={},
        after_counters=two_after,
        contract=col_contract,
        upstream=two_up,
        drain_state=_clean_drain_state(mock_total_requests=2),
    )
    assert swap_col_key["accounted"] is False and swap_col_key["issues"]["identity"] == 2

    # Swapped ONLY col_project_id while metadata kid/project_id stay right.
    swap_col_proj = reconcile_trial(
        requests=two_reqs,
        logs=[
            {**base_col_logs[0], "col_project_id": "proj-b"},
            {**base_col_logs[1], "col_project_id": "proj-a"},
        ],
        samples=two_samples,
        owners=cancel_owners,
        before_counters={},
        after_counters=two_after,
        contract=col_contract,
        upstream=two_up,
        drain_state=_clean_drain_state(mock_total_requests=2),
    )
    assert swap_col_proj["accounted"] is False and swap_col_proj["issues"]["identity"] == 2

    # --- Item 5: Early [DONE] followed by frame+usage AND wrong prompt_tokens (17/4 vs 16/4) fail Go engine ---
    if shutil.which("go") is not None:
        binary = go_engine()
        srv_mode = {"kind": "early_done"}

        class _ProtoFaultHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                if (length := int(self.headers.get("Content-Length", "0"))) > 0:
                    _ = self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if srv_mode["kind"] == "early_done":
                    chunks = [
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000000]"}}]}\n\n',
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000001]"}}]}\n\n',
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000002]"}}]}\n\n',
                        b"data: [DONE]\n\n",
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000003]"}}]}\n\n',
                        b'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":4}}\n\n',
                    ]
                else:  # wrong_prompt
                    chunks = [
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000000]"}}]}\n\n',
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000001]"}}]}\n\n',
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000002]"}}]}\n\n',
                        b'data: {"choices":[{"index":0,"delta":{"content":"[000003]"}}]}\n\n',
                        b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
                        b'data: {"choices":[],"usage":{"prompt_tokens":17,"completion_tokens":4}}\n\n',
                        b"data: [DONE]\n\n",
                    ]
                for c in chunks:
                    self.wfile.write(c)
                    self.wfile.flush()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _ProtoFaultHandler)
        threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            ld_early = json.loads(
                subprocess.check_output(
                    [
                        str(binary),
                        "load",
                        "--url",
                        base_url,
                        "--model",
                        "bench-upstream",
                        "--concurrency",
                        "1",
                        "--frames",
                        "4",
                        "--frame-interval-ms",
                        "2",
                        "--ramp-sec",
                        "0",
                        "--duration-sec",
                        "0.15",
                        "--drain-timeout-sec",
                        "2",
                    ],
                    text=True,
                )
            )
            assert ld_early["streams_completed"] == 0
            assert (
                ld_early["integrity"]["truncated_streams"] >= 1
                or ld_early["integrity"]["trailing_after_done_streams"] >= 1
            )

            rq_early = json.loads(
                subprocess.check_output(
                    [
                        str(binary),
                        "requests",
                        "--url",
                        base_url,
                        "--model",
                        "bench-upstream",
                        "--prefix",
                        "edone",
                        "--rate",
                        "2",
                        "--seconds",
                        "1",
                        "--frames",
                        "4",
                        "--size",
                        "128",
                    ],
                    text=True,
                )
            )
            assert rq_early and all(r["Result"] == "invalid_body" for r in rq_early)

            srv_mode["kind"] = "wrong_prompt"
            ld_wrong_p = json.loads(
                subprocess.check_output(
                    [
                        str(binary),
                        "load",
                        "--url",
                        base_url,
                        "--model",
                        "bench-upstream",
                        "--concurrency",
                        "1",
                        "--frames",
                        "4",
                        "--frame-interval-ms",
                        "2",
                        "--ramp-sec",
                        "0",
                        "--duration-sec",
                        "0.15",
                        "--drain-timeout-sec",
                        "2",
                    ],
                    text=True,
                )
            )
            assert ld_wrong_p["streams_completed"] == 0
            assert ld_wrong_p["integrity"]["usage_mismatch_streams"] >= 1
        finally:
            srv.shutdown()
            srv.server_close()

    # --- Item 6: Midnight boundary crossing between probe pre-call and SpendLedger.record ---
    originals = [
        (auth, "_authenticate_by_api_key", auth._authenticate_by_api_key),
        (auth, "_gate", auth._gate),
        (spend_ledger.SpendCheck, "reserve", spend_ledger.SpendCheck.reserve),
        (
            PostgresOperationalStore,
            "increment_user_costs",
            PostgresOperationalStore.increment_user_costs,
        ),
        (SharedSpendStore, "settle", SharedSpendStore.settle),
        (PostgresLogStore, "log_request", PostgresLogStore.log_request),
        (PostgresLogStore, "log_requests", PostgresLogStore.log_requests),
        (CostTracker, "charge", CostTracker.charge),
        (spend_ledger.SpendLedger, "record", spend_ledger.SpendLedger.record),
        (
            shared_spend_ledger.SharedSpendLedger,
            "record",
            shared_spend_ledger.SharedSpendLedger.record,
        ),
        (CompletionsLogger, "schedule_log", CompletionsLogger.schedule_log),
    ]
    for obj, attr, orig in originals:
        monkeypatch.setattr(obj, attr, orig)

    app = FastAPI()
    app.add_exception_handler(DatabaseBusyError, lambda _req, _exc: None)
    probe.install(app, detail=True, skip_log=False)

    class _DummyStore:
        async def increment_user_costs(self, _items: Any) -> None:
            return None

    ledger = spend_ledger.SpendLedger(_DummyStore())
    monkeypatch.setattr(ledger, "_start_write", lambda: None)
    # Tick midnight between probe's day_before ("2026-12-31") and SpendLedger.record ("2027-01-01")!
    day_seq = iter(["2026-12-31", "2027-01-01", "2027-01-01"])
    monkeypatch.setattr(spend_ledger, "utc_day", lambda *_a, **_kw: next(day_seq))
    with req_ctx.push(client_request_id="mid-1", request_id="srv-mid-1", project_id="proj-a"):
        ledger.record("alice", Decimal("0.000017"), api_key_id=8)
    samples_mid = TestClient(app).get("/__bench__/samples").json()
    assert samples_mid["charges"]["mid-1"][0]["day"] == "2027-01-01"
    assert not samples_mid["charges"]["mid-1"][0].get("day_ambiguous")

    # Ambiguous midnight boundary (no _pending disambiguation) -> accounted=None with ambiguous_charge_day_boundary!
    ambig_res = reconcile_trial(
        requests=[{"ID": "am-1", "Account": 0, "Status": 200, "Result": "ok", "Finish": 100}],
        logs=[
            {
                "request_id": "srv-am",
                "user_id": "alice",
                "col_key_id": 8,
                "col_project_id": "proj-a",
                "kid": "8",
                "project_id": "proj-a",
                "client": "am-1",
                "status_code": 200,
                "amount": 17,
                "prompt_tokens": 16,
                "completion_tokens": 1,
                "estimated": False,
                "has_content": False,
                "spend_charged_days": None,
                "logged_day": "2027-01-01",
            }
        ],
        samples={
            "detail_enabled": True,
            "charges": {
                "am-1": [
                    {
                        "user_id": "alice",
                        "api_key_id": 8,
                        "project_id": "proj-a",
                        "day": None,
                        "day_ambiguous": True,
                        "amount": 17,
                        "request_id": "srv-am",
                    }
                ]
            },
            "writes": {"srv-am": 150},
            "request_id_map": {"am-1": ["srv-am"]},
        },
        owners=cancel_owners,
        before_counters={},
        after_counters={
            ("user", "alice", "2027-01-01"): (1, 17),
            ("key", "8", "2027-01-01"): (1, 17),
            ("scope", "proj-a", "d:2027-01-01"): (1, 17),
            ("scope", "proj-a", "m:2027-01"): (1, 17),
        },
        contract=col_contract,
        upstream=[_ok_attempt("am-1", prompt_tokens=16, completion_tokens=1, frames_sent=0)],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert ambig_res["accounted"] is None
    assert "ambiguous_charge_day_boundary" in ambig_res["missing_evidence"]

    # --- Item 7: legacy_pass matches original streaming/run.py::_evaluate_trial exactly ---
    # 7a. All multi-attempt with ttft_cnt=0: legacy _evaluate_trial fails -> unified legacy_pass MUST also be False!
    all_multi_load = {
        **good_stream,
        "multi_attempt_count": 5000,
        "added_ttft_ms": {"count": 0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0},
    }
    legacy_reasons, _ = legacy_stream_eval(
        all_multi_load, _stream_telemetry(wall_sec=3600.0), 50.0, 0.001, 0.98, 0.98
    )
    assert len(legacy_reasons) > 0
    rec_all_multi = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=all_multi_load,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
        queue_depth_samples=[0, 0, 0],
    )
    assert rec_all_multi["verdict"]["legacy_pass"] is False
    assert rec_all_multi["verdict"]["target_pass"] is False

    # 7b. Post-drain log failure (window clean, post_drain failed=1): legacy_pass stays True, strict accounted/target_pass FAIL!
    legacy_win_reasons, _ = legacy_stream_eval(
        good_stream, _stream_telemetry(wall_sec=3600.0), 50.0, 0.001, 0.98, 0.98
    )
    assert legacy_win_reasons == []
    rec_post_fail = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=good_stream,
        telemetry=_stream_telemetry(wall_sec=3600.0),
        post_drain_telemetry={
            "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 1},
        },
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
        queue_depth_samples=[0, 1, 0],
    )
    assert rec_post_fail["verdict"]["legacy_pass"] is True
    assert rec_post_fail["verdict"]["delivery_pass"] is True
    assert rec_post_fail["verdict"]["accounted"] is False
    assert rec_post_fail["verdict"]["target_pass"] is False

    # --- Incremental convergence regressions (estimated cancel prefix frames, cumulative log drops, fallback secondary port) ---
    # 1. Estimated cancellation with chars=8 (1 frame) MUST FAIL when Mock only recorded frames_sent=0, first_content_us=-1 (frame-0 write fail)
    #    and chars=16 (2 frames) MUST FAIL when Mock only sent 1 frame, while frames_sent=2 passes!
    res_cancel_zero_frames = reconcile_trial(
        requests=[cancel_req],
        logs=[cancel_log],
        samples={
            **cancel_samples_missing,
            "writes": {"srv-c1": 550},
            "request_id_map": {"c-1": ["srv-c1"]},
        },
        owners=cancel_owners,
        before_counters={},
        after_counters=cancel_after,
        contract=cancel_contract,
        upstream=[
            {
                "bench_id": "c-1",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "frames_sent": 0,
                "first_content_us": -1,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "usage_reported": False,
            }
        ],
        drain_state=_clean_drain_state(mock_total_requests=1),
    )
    assert res_cancel_zero_frames["accounted"] is False
    assert res_cancel_zero_frames["issues"]["upstream_attempt_frames"] == 1

    est_p2, est_c2 = estimate_cancelled_usage("c-2", cancel_contract, 16)
    est_amt2 = cancel_contract.expected_micro_usd(est_p2, est_c2)
    cancel2_kwargs: dict[str, Any] = {
        "requests": [{"ID": "c-2", "Account": 0, "Status": 499, "Result": "read", "Finish": 500}],
        "logs": [
            {
                **cancel_log,
                "request_id": "srv-c2",
                "client": "c-2",
                "amount": est_amt2,
                "prompt_tokens": est_p2,
                "completion_tokens": est_c2,
            }
        ],
        "samples": {
            "detail_enabled": True,
            "charges": {"c-2": [_rich_charge("alice", 8, "proj-a", est_amt2, request_id="srv-c2")]},
            "writes": {"srv-c2": 550},
            "request_id_map": {"c-2": ["srv-c2"]},
            "busy": [],
            "cancelled": {"c-2": {"status": 499, "estimated": True, "usage": True, "chars": 16}},
        },
        "owners": cancel_owners,
        "before_counters": {},
        "after_counters": {
            ("user", "alice", "2026-12-25"): (1, est_amt2),
            ("key", "8", "2026-12-25"): (1, est_amt2),
            ("scope", "proj-a", "d:2026-12-25"): (1, est_amt2),
            ("scope", "proj-a", "m:2026-12"): (1, est_amt2),
        },
        "contract": cancel_contract,
        "drain_state": _clean_drain_state(mock_total_requests=1),
    }
    res_cancel2_short = reconcile_trial(
        **cancel2_kwargs,
        upstream=[
            {
                "bench_id": "c-2",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "frames_sent": 1,
                "first_content_us": 5000,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "usage_reported": False,
            }
        ],
    )
    assert res_cancel2_short["accounted"] is False
    assert res_cancel2_short["issues"]["upstream_attempt_frames"] == 1

    res_cancel2_ok = reconcile_trial(
        **cancel2_kwargs,
        upstream=[
            {
                "bench_id": "c-2",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "cancelled",
                "frames_sent": 2,
                "first_content_us": 5000,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "usage_reported": False,
            }
        ],
    )
    assert res_cancel2_ok["accounted"] is True and not res_cancel2_ok["issues"]

    # 2. P2: Cumulative dropped_window / failed_window snapshots from same reset baseline use max (not sum!).
    rec_drop_once = build_streaming_trial_record(
        trial_id="c1024-r1",
        repeat_index=1,
        load=good_stream,
        telemetry={
            **_stream_telemetry(wall_sec=3600.0),
            "log_queue": {"qsize": 0, "dropped_window": 1, "failed_window": 0},
        },
        post_drain_telemetry={
            "log_queue": {"qsize": 0, "dropped_window": 1, "failed_window": 0},
        },
        rss=rss_ok,
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
        configured_window_s=3600.0,
        audit=clean_audit,
        request_probe="detail",
        queue_depth_samples=[0, 1, 0],
    )
    assert "log_drops=1" in rec_drop_once["verdict"]["reasons"]
    assert "log_drops=2" not in rec_drop_once["verdict"]["reasons"]

    # 3. Mock secondary loopback listener gives bench-fallback two distinct endpoint_ids and shares counters/events.
    if shutil.which("go") is not None:
        from serving.servers.registry import _make_provider_id

        binary = go_engine()
        p_addr = tmp_path / "m_pri.addr"
        s_addr = tmp_path / "m_sec.addr"
        m_proc = subprocess.Popen(
            [
                str(binary),
                "mock",
                "--addr",
                "127.0.0.1:0",
                "--addr-file",
                str(p_addr),
                "--secondary-addr",
                "127.0.0.1:0",
                "--secondary-addr-file",
                str(s_addr),
                "--ttft-ms",
                "5",
                "--frame-interval-ms",
                "5",
                "--frames",
                "2",
                "--expected-model",
                "bench-upstream",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 10.0
            while (
                not p_addr.exists()
                or not p_addr.read_text(encoding="utf-8").strip()
                or not s_addr.exists()
                or not s_addr.read_text(encoding="utf-8").strip()
            ):
                assert m_proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            pri_url = f"http://{p_addr.read_text(encoding='utf-8').strip()}"
            sec_url = f"http://{s_addr.read_text(encoding='utf-8').strip()}"
            assert pri_url != sec_url
            assert _make_provider_id(
                "bench-fallback", "openai_compat", pri_url
            ) != _make_provider_id("bench-fallback", "openai_compat", sec_url)
            # Hit primary with fault-fallback-0 (503) then secondary (200) -> 2 attempts in shared mock events!
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                _http_json(
                    f"{pri_url}/v1/chat/completions",
                    method="POST",
                    body={
                        "model": "bench-primary",
                        "stream": False,
                        "messages": [
                            {"role": "user", "content": "[bench_id:fault-fallback-0] test"}
                        ],
                    },
                )
            assert exc_info.value.code == 503
            sec_resp = _http_json(
                f"{sec_url}/v1/chat/completions",
                method="POST",
                body={
                    "model": "bench-secondary",
                    "stream": False,
                    "messages": [{"role": "user", "content": "[bench_id:fault-fallback-0] test"}],
                },
            )
            assert sec_resp["choices"][0]["message"]["content"] == "[000000]"
            drained_fb = _http_json(f"{pri_url}/__mock__/drain")
            assert drained_fb["total_requests"] == 2
            assert [
                (e["endpoint_alias"], e["status"], e["attempt_seq"]) for e in drained_fb["events"]
            ] == [
                ("primary", 503, 1),
                ("secondary", 200, 2),
            ]
        finally:
            m_proc.terminate()
            m_proc.wait(timeout=5)


@pytest.mark.unit
def test_pr2543_review_fixes_post_drain_events_probe_isolation_and_dropped_events_hwm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify PR #2543 review fixes:
    1. _finish_streaming_trial_audit fetches trailing post-drain mock events after mock_active==0.
    2. probe.install avoids double-calling side-effecting isolation.breach / capped_cost and
       snapshots adjacent day _pending counts across UTC midnight.
    3. Go load pollMockOnce treats mock dropped_events as a cumulative high-water mark (not summed).
    """
    from unittest.mock import MagicMock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from benchmark.common import probe
    from benchmark.streaming import run as streaming_run
    from serving import spend_ledger
    from serving.experiments import isolation
    from serving.servers import auth
    from serving.servers.routers.completions_cost import CostTracker
    from serving.servers.routers.completions_logging import CompletionsLogger
    from serving.shared_spend import ledger as shared_spend_ledger
    from serving.shared_spend.store import SharedSpendStore
    from serving.storage.pools import DatabaseBusyError
    from serving.storage.postgres_log import PostgresLogStore
    from serving.storage.postgres_operational import PostgresOperationalStore
    from serving.utils import context as req_ctx

    # 1. Streaming post-drain mock events catch-up: records file has 2 requests, pre-drain
    # mock_events_path only captured seq=1, while seq=2 finished during backend drain.
    owners = [("u0", 10, "p0")]
    contract = UsageContract.standard_synthetic(frames=2, price_per_million="1")
    req1 = {
        "id": "trail-1",
        "account": 0,
        "phase": "window",
        "status": 200,
        "result": "ok",
        "finish_unix_us": 1_000_000,
        "frames_seen": 2,
        "expected_frames": 2,
        "saw_done": True,
        "saw_usage": True,
        "usage_prompt": 16,
        "usage_completion": 2,
    }
    req2 = {**req1, "id": "trail-2"}
    ev1 = {
        "seq": 1,
        "bench_id": "trail-1",
        "endpoint_alias": "primary",
        "attempt_seq": 1,
        "status": 200,
        "outcome": "ok",
        "first_content_us": 1000,
        "end_us": 2000,
        "frames_sent": 2,
        "prompt_tokens": 16,
        "completion_tokens": 2,
        "usage_reported": True,
    }
    ev2 = {**ev1, "seq": 2, "bench_id": "trail-2"}
    log1 = {
        "request_id": "srv-1",
        "user_id": "u0",
        "kid": "10",
        "col_key_id": 10,
        "project_id": "p0",
        "col_project_id": "p0",
        "client": "trail-1",
        "status_code": 200,
        "amount": 18,
        "prompt_tokens": 16,
        "completion_tokens": 2,
        "estimated": False,
        "has_content": False,
    }
    log2 = {**log1, "request_id": "srv-2", "client": "trail-2"}
    after_2 = {
        ("user", "u0", "2026-12-25"): (2, 36),
        ("key", "10", "2026-12-25"): (2, 36),
        ("scope", "p0", "d:2026-12-25"): (2, 36),
        ("scope", "p0", "m:2026-12"): (2, 36),
    }
    samples_2 = {
        "detail_enabled": True,
        "skip_log": False,
        "charges": {
            "trail-1": [
                {
                    "user_id": "u0",
                    "api_key_id": 10,
                    "project_id": "p0",
                    "day": "2026-12-25",
                    "amount": 18,
                    "request_id": "srv-1",
                }
            ],
            "trail-2": [
                {
                    "user_id": "u0",
                    "api_key_id": 10,
                    "project_id": "p0",
                    "day": "2026-12-25",
                    "amount": 18,
                    "request_id": "srv-2",
                }
            ],
        },
        "writes": {"srv-1": 2_000_000, "srv-2": 2_000_000},
        "request_id_map": {"trail-1": ["srv-1"], "trail-2": ["srv-2"]},
        "unattributed_charges": 0,
        "busy": [],
        "cancelled": {},
    }
    records_file = tmp_path / "trail_records.json"
    events_file = tmp_path / "trail_events.json"
    records_file.write_text(json.dumps([req1, req2]), encoding="utf-8")
    events_file.write_text(json.dumps([ev1]), encoding="utf-8")

    good_post_tel = {
        "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
        "upstream_http": {"acquired": 0},
        "db_pools": {"request_pool": {"in_use": 0}},
    }
    good_win_tel = {"log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0}}
    good_progress = {
        "reserved": 0,
        "logs": {"finished": True},
        "ledgers": [{"confirmed": True, "finished": True}],
    }
    fetched_urls: list[str] = []

    def _fake_http(url: str, **_kw: Any) -> dict[str, Any]:
        fetched_urls.append(url)
        if "/__bench__/samples" in url:
            return samples_2
        if "/__mock__/events?after=1" in url:
            # Return duplicate seq=1 plus trailing seq=2 to verify dedup + append.
            return {"events": [ev1, ev2], "next_cursor": 2, "dropped_events": 0}
        raise AssertionError(f"unexpected url: {url}")

    async def _fake_post_snap(
        _db: Any, _last_id: int
    ) -> tuple[dict[Any, Any], list[dict[str, Any]], int]:
        return after_2, [log1, log2], 0

    monkeypatch.setattr(streaming_run, "_snapshot_streaming_post_trial_async", _fake_post_snap)
    monkeypatch.setattr(
        streaming_run,
        "_wait_backend_drain",
        lambda _gw, _mock: (
            good_progress,
            {"active_streams": 0, "total_requests": 2},
            good_post_tel,
            0.05,
            False,
        ),
    )
    monkeypatch.setattr(streaming_run.harness, "_http_json", _fake_http)

    audit_ok, _, _ = streaming_run._finish_streaming_trial_audit(
        db_handle=MagicMock(),
        gw_url="http://127.0.0.1:9999",
        mock_url="http://127.0.0.1:9998",
        last_log_id=0,
        before_counters={},
        owners=owners,
        records_path=records_file,
        mock_events_path=events_file,
        contract=contract,
        request_probe="detail",
        window_tel=good_win_tel,
    )
    assert audit_ok["accounted"] is True
    assert audit_ok["upstream_attempts"] == 2
    assert audit_ok["upstream_unique_requests"] == 2
    assert any("/__mock__/events?after=1" in u for u in fetched_urls)

    # 2. probe.install shadow isolation does not double-count breaches, does not double-call
    # capped_cost, and disambiguates UTC midnight even when next-day _pending already exists.
    originals = [
        (auth, "_authenticate_by_api_key", auth._authenticate_by_api_key),
        (auth, "_gate", auth._gate),
        (spend_ledger.SpendCheck, "reserve", spend_ledger.SpendCheck.reserve),
        (
            PostgresOperationalStore,
            "increment_user_costs",
            PostgresOperationalStore.increment_user_costs,
        ),
        (SharedSpendStore, "settle", SharedSpendStore.settle),
        (PostgresLogStore, "log_request", PostgresLogStore.log_request),
        (PostgresLogStore, "log_requests", PostgresLogStore.log_requests),
        (CostTracker, "charge", CostTracker.charge),
        (spend_ledger.SpendLedger, "record", spend_ledger.SpendLedger.record),
        (
            shared_spend_ledger.SharedSpendLedger,
            "record",
            shared_spend_ledger.SharedSpendLedger.record,
        ),
        (CompletionsLogger, "schedule_log", CompletionsLogger.schedule_log),
    ]
    for obj, attr, orig in originals:
        monkeypatch.setattr(obj, attr, orig)

    app = FastAPI()
    app.add_exception_handler(DatabaseBusyError, lambda _req, _exc: None)
    probe.install(app, detail=True, skip_log=False)

    class _DummyStore:
        async def increment_user_costs(self, _items: Any) -> None:
            return None

    ledger = spend_ledger.SpendLedger(_DummyStore())
    monkeypatch.setattr(ledger, "_start_write", lambda: None)

    exp_id = "exp-pr2543-shadow-test"
    before_breaches = isolation.breaches(exp_id).get(isolation.SPEND, 0)
    with req_ctx.push(
        client_request_id="shadow-cid-1",
        request_id="srv-shadow-1",
        project_id="proj-s",
        **{req_ctx.SHADOW_RUN: exp_id},
    ):
        ledger.record("alice", Decimal("0.000017"), api_key_id=42)
    after_breaches = isolation.breaches(exp_id).get(isolation.SPEND, 0)
    assert after_breaches - before_breaches == 1

    # Verify capped_cost is called once (by SpendLedger.record), not twice.
    cap_calls = 0
    orig_cap = spend_ledger.capped_cost

    def _counting_cap(*a: Any, **kw: Any) -> Any:
        nonlocal cap_calls
        cap_calls += 1
        return orig_cap(*a, **kw)

    monkeypatch.setattr(spend_ledger, "capped_cost", _counting_cap)
    # Pre-seed next-day pending bucket so naive `req_after_next > 0` would misclassify as ambiguous.
    ledger._pending[("alice", 42, "2026-12-26", "proj-mid")] = spend_ledger._Amount(
        cost=Decimal("0.000010"),
        counted=Decimal("0.000010"),
        requests=1,
        project_id="proj-mid",
    )
    days = iter(["2026-12-25", "2026-12-25", "2026-12-26"])
    monkeypatch.setattr(spend_ledger, "utc_day", lambda: next(days))
    with req_ctx.push(
        client_request_id="mid-cid-1",
        request_id="srv-mid-1",
        project_id="proj-mid",
    ):
        ledger.record("alice", Decimal("0.000017"), api_key_id=42)
    assert cap_calls == 1

    client = TestClient(app)
    snap = client.get("/__bench__/samples").json()
    assert "shadow-cid-1" not in snap["charges"]
    mid_entry = snap["charges"]["mid-cid-1"][0]
    assert mid_entry["day"] == "2026-12-25"
    assert not mid_entry.get("day_ambiguous")

    # 3. Go runLoad pollMockOnce treats dropped_events as a cumulative high-water mark.
    if shutil.which("go"):
        binary = go_engine()
        events_polls = 0
        lock = threading.Lock()
        recorded: list[dict[str, Any]] = []

        class _StubHandler(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path == "/__mock__/reset":
                    payload = json.dumps({"ok": True}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/v1/chat/completions":
                    cid = self.headers.get("X-Request-ID", "")
                    with lock:
                        seq = len(recorded) + 1
                        recorded.append(
                            {
                                "seq": seq,
                                "bench_id": cid,
                                "endpoint_alias": "primary",
                                "attempt_seq": 1,
                                "status": 200,
                                "outcome": "ok",
                                "first_content_us": 100,
                                "end_us": 200,
                                "frames_sent": 1,
                                "prompt_tokens": 16,
                                "completion_tokens": 1,
                                "usage_reported": True,
                            }
                        )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    chunks = (
                        'data: {"choices":[{"delta":{"content":"[000000]"},"finish_reason":null}]}\n\n'
                        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                        'data: {"choices":[],"usage":{"prompt_tokens":16,"completion_tokens":1}}\n\n'
                        "data: [DONE]\n\n"
                    )
                    self.wfile.write(chunks.encode())
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self) -> None:
                nonlocal events_polls
                if self.path.startswith("/__mock__/events"):
                    after = 0
                    if "after=" in self.path:
                        after = int(self.path.split("after=")[1].split("&")[0])
                    with lock:
                        events_polls += 1
                        evs = [e for e in recorded if e["seq"] > after]
                        nxt = recorded[-1]["seq"] if recorded else 0
                    body = json.dumps(
                        {
                            "events": evs,
                            "next_cursor": nxt,
                            "dropped_events": 3,
                            "active_streams": 0,
                            "total_requests": nxt,
                            "completed_streams": nxt,
                            "client_disconnects": 0,
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/__mock__/stats":
                    with lock:
                        n = len(recorded)
                    body = json.dumps(
                        {
                            "active_streams": 0,
                            "total_requests": n,
                            "completed_streams": n,
                            "client_disconnects": 0,
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            proc = subprocess.run(
                [
                    str(binary),
                    "load",
                    "--url",
                    base,
                    "--mock-url",
                    base,
                    "--concurrency",
                    "1",
                    "--frames",
                    "1",
                    "--frame-interval-ms",
                    "200",
                    "--ramp-sec",
                    "0",
                    "--duration-sec",
                    "2.5",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
            )
            report = json.loads(proc.stdout)
            assert events_polls >= 2
            assert report["mock_dropped_events"] == 3
            assert report["valid_run"] is False
            assert "mock_dropped_events=3" in report["invalid_reasons"]
        finally:
            srv.shutdown()
            srv.server_close()
