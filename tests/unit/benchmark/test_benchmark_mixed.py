"""Unit, Go-engine, and counterexample tests for PR 4 mixed long-stream + short-request benchmarks."""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from benchmark.cli import main as bench_cli_main, parse_args_to_run_spec
from benchmark.common.cluster import EngineInfo
from benchmark.common.config import (
    ConfigError,
    DataSpec,
    ExperimentSpec,
    MixedSpec,
    RunSpec,
    ShortStageSpec,
    TrafficSpec,
    build_bidirectional_sweep_grid,
    expand_mixed_combinations,
    mixed_calibration_window,
    parse_short_stages_spec,
    preset_run_spec,
    validate_run_spec,
)
from benchmark.common.harness import compile_go_engine
from benchmark.common.reconcile import UsageContract, reconcile_mixed_trial
from benchmark.common.report import (
    attach_mixed_baselines,
    build_manifest,
    build_mixed_trial_record,
    build_reproduce_command,
    build_smooth_burst_comparisons,
    compute_mixed_degradation,
    compute_recovery_summary,
    write_run_bundle,
)
from benchmark.compare import compare_runs
from benchmark.mixed.run import (
    _ClusterQueueDepthPoller,
    catchup_mock_events_after_drain,
    rebase_mixed_timelines,
    verify_account_contention_owners,
)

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
    binary: Path,
    tmp_path: Path,
    *,
    ttft_ms: float = 50.0,
    interval_ms: float = 15.0,
    frames: int = 8,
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


def _clean_drain_state(*, mock_total_requests: int = 4) -> dict[str, Any]:
    return {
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
        "mock_total_requests": mock_total_requests,
        "upstream_http_acquired": 0,
        "request_pool_in_use": 0,
        "logs_finished": True,
        "backend_drain_timed_out": False,
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }


def _sample_mixed_load(
    *,
    streams: int = 4,
    rate: int = 20,
    pattern: str = "smooth",
    itl_p99: float = 26.5,
    short_p99: float = 18.0,
    max_silence_ms: float | None = 30.0,
    timeline_silence_ms: float = 28.0,
    expected_scheduled: int | None = None,
    scheduled: int | None = None,
    sent: int | None = None,
    dropped: int = 0,
    schedule_miss_count: int = 0,
    plan_mismatches: int = 0,
    per_stage: list[dict[str, Any]] | None = None,
    stages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    dur = 4.0
    long_active = streams > 0
    short_active = rate > 0 or bool(per_stage)
    exp_s = (
        expected_scheduled
        if expected_scheduled is not None
        else (round(rate * dur) if short_active else 0)
    )
    act_s = scheduled if scheduled is not None else exp_s
    act_sent = sent if sent is not None else max(0, act_s - dropped)
    long_dict: dict[str, Any] = {
        "active": long_active,
        "concurrency": streams,
        "pattern": pattern,
        "target_ttft_ms": 200.0,
        "target_frames": 40,
        "target_frame_interval_ms": 25.0,
        "target_frames_per_sec": float(streams * 40) if long_active else 0.0,
        "requests_started": streams * 2 if long_active else 0,
        "streams_completed": streams * 2 if long_active else 0,
        "drain_timed_out": 0,
        "error_count": 0,
        "error_rate": 0.0,
        "window_requests_started": streams if long_active else 0,
        "window_streams_completed": streams if long_active else 0,
        "window_completions_in_window": streams if long_active else 0,
        "peak_completions_per_sec": streams if pattern == "burst" else max(1, streams // 2),
        "window_error_count": 0,
        "window_error_rate": 0.0,
        "policy_rejects": 0,
        "resource_errors": 0,
        "avg_active_streams": float(streams) * 0.98 if long_active else 0.0,
        "exact_avg_active_streams": float(streams) * 0.98 if long_active else 0.0,
        "peak_active_streams": streams if long_active else 0,
        "window_frames": int(streams * 40 * dur) if long_active else 0,
        "delivered_frames_per_sec": float(streams * 39.5) if long_active else 0.0,
        "client_ttft_ms": {
            "count": streams if long_active else 0,
            "p50": 204.0,
            "p95": 208.0,
            "p99": 210.0,
            "max": 212.0,
        },
        "added_ttft_ms": {
            "count": streams if long_active else 0,
            "p50": 3.0,
            "p95": 6.0,
            "p99": 8.0,
            "max": 10.0,
        },
        "itl_ms": {
            "count": 100 if long_active else 0,
            "p50": 25.0,
            "p95": 26.0,
            "p99": itl_p99,
            "p999": itl_p99 + 2.0,
            "max": itl_p99 + 4.0,
        },
        "per_stream_max_stall_ms": {
            "count": streams if long_active else 0,
            "p50": 26.0,
            "p95": 28.0,
            "p99": 30.0,
            "p999": 30.0,
            "max": 30.0,
        },
        "max_stall_ms": 28.0 if long_active else 0.0,
        "integrity": {
            "missing_frames": 0,
            "duplicate_frames": 0,
            "out_of_order_frames": 0,
            "truncated_streams": 0,
            "stream_read_errors": 0,
            "missing_usage_streams": 0,
            "usage_mismatch_streams": 0,
            "trailing_after_done_streams": 0,
        },
        "negative_added_ttft_count": 0,
        "multi_attempt_count": 0,
    }
    if max_silence_ms is not None:
        long_dict["max_silence_ms"] = max_silence_ms if long_active else 0.0
    short_dict: dict[str, Any] = {
        "active": short_active,
        "configured_rate": rate,
        "target_ttft_ms": 10.0,
        "target_frames": 0,
        "target_frame_interval_ms": 0.0,
        "slo_ms": 250,
        "in_flight_limit": 128,
        "stages": stages
        or ([{"name": "steady", "rate": rate, "duration_sec": dur}] if short_active else []),
        "expected_scheduled": exp_s,
        "scheduled": act_s,
        "sent": act_sent,
        "sent_in_window": act_sent,
        "completed_in_window": act_sent,
        "ok": act_sent,
        "dropped": dropped,
        "late_writes": 0,
        "schedule_miss_count": schedule_miss_count,
        "policy_rejects": 0,
        "resource_errors": 0,
        "scheduled_rps": act_s / dur if short_active else 0.0,
        "sent_rps": act_sent / dur if short_active else 0.0,
        "complete_rps": act_sent / dur if short_active else 0.0,
        "cohort_rps": act_sent / dur if short_active else 0.0,
        "goodput": act_sent / dur if short_active else 0.0,
        "peak_in_flight": 4 if short_active else 0,
        "outcomes": {"200/ok": act_sent} if short_active else {},
        "scheduler_ms": {"n": act_sent, "p50": 0.2, "p95": 0.5, "p99": 0.8, "p999": 1.0, "max": 1.2}
        if short_active
        else {"n": 0},
        "e2e_ms": {
            "n": act_sent,
            "p50": 12.0,
            "p95": 15.0,
            "p99": short_p99,
            "p999": short_p99 + 2.0,
            "max": short_p99 + 4.0,
        }
        if short_active
        else {"n": 0},
        "added_ttft_ms": {
            "n": act_sent,
            "p50": 2.0,
            "p95": 4.0,
            "p99": 5.0,
            "p999": 6.0,
            "max": 7.0,
        }
        if short_active
        else {"n": 0},
        "added_e2e_ms": {"n": act_sent, "p50": 2.0, "p95": 4.0, "p99": 5.0, "p999": 6.0, "max": 7.0}
        if short_active
        else {"n": 0},
        "paired_ok_count": act_sent,
        "unpaired_ok_count": 0,
        "invalid_pairing_count": 0,
        "negative_added_ttft_count": 0,
        "negative_added_e2e_count": 0,
        "per_stage": per_stage or [],
    }
    return {
        "prefix": "mtest",
        "configured_window_sec": dur,
        "measured_window_sec": dur,
        "measured_window_ns": int(dur * 1e9),
        "ramp_sec": 1.0,
        "actual_drain_sec": 0.2,
        "valid_run": True,
        "invalid_reasons": [],
        "long": long_dict,
        "short": short_dict,
        "response_plan_audit": {
            "long_events": streams * 2 if long_active else 0,
            "short_events": act_sent,
            "long_plan_counts": {"long": streams * 2} if long_active else {},
            "short_plan_counts": {"short": act_sent} if short_active else {},
            "plan_mismatches": plan_mismatches,
        },
        "timeline": [
            {
                "elapsed_s": 1.0,
                "short_stage": "steady",
                "long_active_streams": streams,
                "long_max_silence_ms": timeline_silence_ms if long_active else 0.0,
                "short_in_flight": 2 if short_active else 0,
                "short_errors": 0,
                "short_dropped": 0,
            }
        ],
        "mock_dropped_timings": 0,
        "mock_dropped_events": 0,
    }


def _sample_tel(wall_sec: float = 4.0) -> dict[str, Any]:
    return {
        "rusage": {"cpu_percent": 32.0, "user_sec": 1.0, "sys_sec": 0.28, "wall_sec": wall_sec},
        "event_loop_lag_ms": {"count": 400, "p50": 0.2, "p95": 0.6, "p99": 1.2, "max": 2.0},
        "db_pools": {
            "database_busy_errors": 0,
            "request_pool_timings": {"acquire_wait_ms": {"count": 100, "p99": 0.8}},
        },
        "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
    }


@pytest.mark.unit
def test_mixed_cli_plan_only_bidirectional_burst_recovery_and_validation(capsys: Any) -> None:
    """Validate mixed presets, bidirectional grid, burst-compare, recovery, reproduce cmd, and rejections."""
    # 1. --suite mixed-smoke --plan-only works with W=2 ports and auto single-side controls.
    rc = bench_cli_main(["--suite", "mixed-smoke", "--plan-only"])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["run_spec"]["experiment"]["scenario"] == "mixed"
    assert plan["run_spec"]["deployment"]["workers"] == 2
    assert plan["run_spec"]["deployment"]["topology"] == "ports"
    roles = [c["role"] for c in plan["combinations"] if c["phase"] == "gateway_mixed"]
    assert roles == ["single_long_control", "single_short_control", "grid"]

    # 2. Bidirectional grid helper freezes exact baseline-scaled absolute (C, R) pairs with single controls.
    grid = build_bidirectional_sweep_grid(100, 200)
    pairs = {(g["streams"], g["rate"]) for g in grid}
    assert (50, 0) in pairs and (80, 0) in pairs  # long-only controls
    assert (0, 100) in pairs and (0, 160) in pairs  # short-only controls
    assert (50, 50) in pairs and (80, 200) in pairs and (100, 160) in pairs

    # 3. Bidirectional CLI expansion + reproduce command round-trip.
    spec, plan_only = parse_args_to_run_spec(
        [
            "--scenario",
            "mixed",
            "--workers",
            "2",
            "--topology",
            "ports",
            "--streams",
            "4,8",
            "--rates",
            "0,10,20",
            "--sweep-direction",
            "bidirectional",
            "--long-ttft-ms",
            "200",
            "--short-ttft-ms",
            "10",
            "--accounting",
            "shared",
            "--duration-sec",
            "5",
            "--plan-only",
        ]
    )
    assert plan_only is True
    validate_run_spec(spec)
    combos = expand_mixed_combinations(spec)
    cr_set = {(c["streams"], c["rate"]) for c in combos}
    assert {(4, 0), (8, 0), (0, 10), (0, 20), (4, 10), (4, 20), (8, 10), (8, 20)} <= cr_set
    repro = build_reproduce_command(spec)
    assert (
        "--scenario mixed" in repro
        and "--long-ttft-ms 200.0" in repro
        and "--short-ttft-ms 10.0" in repro
    )

    # 4. Burst-compare expands both smooth and burst for identical workload.
    spec_bc, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "mixed",
            "--mixed-mode",
            "burst-compare",
            "--streams",
            "4",
            "--rates",
            "10",
            "--duration-sec",
            "5",
            "--plan-only",
        ]
    )
    validate_run_spec(spec_bc)
    bc_combos = expand_mixed_combinations(spec_bc)
    assert any(c["role"] == "smooth_compare" and c["long_pattern"] == "smooth" for c in bc_combos)
    assert any(c["role"] == "burst_compare" and c["long_pattern"] == "burst" for c in bc_combos)

    # 5. Recovery validates 3-stage rise-and-fall and rejects monotonic/incomplete stages.
    stages = parse_short_stages_spec("low:10:4,overload:50:4,recovery:10:4")
    assert len(stages) == 3
    spec_rec, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "mixed",
            "--mixed-mode",
            "recovery",
            "--streams",
            "4",
            "--short-stages",
            "low:10:4,overload:50:4,recovery:10:4",
            "--plan-only",
        ]
    )
    validate_run_spec(spec_rec)
    assert spec_rec.experiment.duration_sec == 12.0

    bad_rec = RunSpec(
        experiment=ExperimentSpec(scenario="mixed", duration_sec=8.0),
        traffic=TrafficSpec(
            mixed=MixedSpec(
                mode="recovery",
                streams=(4,),
                short_stages=(
                    ShortStageSpec("low", 10, 4.0),
                    ShortStageSpec("high", 50, 4.0),
                    ShortStageSpec("still_high", 50, 4.0),
                ),
            )
        ),
        data=DataSpec(db_mode="private-tmpfs", accounts=8),
    )
    with pytest.raises(ConfigError, match="fall back below peak"):
        validate_run_spec(bad_rec)

    # 6. Invalid mixed configurations fail fast.
    for bad_argv, match in [
        (["--scenario", "mixed", "--db", "shared-local", "--plan-only"], "private PostgreSQL"),
        (
            [
                "--scenario",
                "mixed",
                "--streams",
                "2",
                "--rates",
                "10",
                "--accounts",
                "1",
                "--plan-only",
            ],
            "accounts >= 2",
        ),
        (
            ["--scenario", "mixed", "--short-frames", "5", "--plan-only"],
            "short_frames must be in 0..4",
        ),
        (["--scenario", "mixed", "--cases", "--plan-only"], "does not support --cases"),
    ]:
        bad_spec, _ = parse_args_to_run_spec(bad_argv)
        with pytest.raises(ConfigError, match=match):
            validate_run_spec(bad_spec)


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain required")
def test_go_mixed_independent_response_plans_controls_burst_recovery_and_negatives(
    tmp_path: Path,
) -> None:
    """Exercise Go mixed on real loopback Mock: independent TTFTs, single controls, burst, recovery, silence, and reset interference."""
    binary = compile_go_engine(tmp_path)
    with _running_mock(binary, tmp_path, ttft_ms=50.0, interval_ms=15.0, frames=8) as mock_url:
        # 1. Mixed run with distinct long TTFT (120ms) vs short TTFT (5ms) on ONE Mock.
        long_rec_f = tmp_path / "m1-long.json"
        short_rec_f = tmp_path / "m1-short.json"
        mock_ev_f = tmp_path / "m1-mock.json"
        out = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mx1",
                "--long-records-file",
                str(long_rec_f),
                "--short-records-file",
                str(short_rec_f),
                "--mock-events-file",
                str(mock_ev_f),
                "--ramp-sec",
                "0.2",
                "--duration-sec",
                "1.2",
                "--long-concurrency",
                "2",
                "--long-frames",
                "8",
                "--long-ttft-ms",
                "120",
                "--long-frame-interval-ms",
                "15",
                "--short-rate",
                "15",
                "--short-frames",
                "0",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep = json.loads(out)
        assert rep["valid_run"] is True, rep["invalid_reasons"]
        assert rep["long"]["active"] is True and rep["short"]["active"] is True
        assert rep["long"]["added_ttft_ms"]["count"] > 0
        assert rep["short"]["ok"] == rep["short"]["expected_scheduled"] == 18
        assert rep["short"]["schedule_miss_count"] == 0
        assert rep["short"]["unpaired_ok_count"] == 0
        # Verify independent upstream TTFT separation on the SAME Mock!
        pa = rep["response_plan_audit"]
        assert pa["plan_mismatches"] == 0
        assert pa["long_plan_counts"].get("long", 0) == pa["long_events"] > 0
        assert pa["short_plan_counts"].get("short", 0) == pa["short_events"] == 18
        assert pa["long_upstream_ttft_ms"]["p50"] >= 100.0
        assert pa["short_upstream_ttft_ms"]["p50"] <= 40.0
        long_recs = json.loads(long_rec_f.read_text(encoding="utf-8"))
        short_recs = json.loads(short_rec_f.read_text(encoding="utf-8"))
        mock_evs = json.loads(mock_ev_f.read_text(encoding="utf-8"))
        assert all(r["id"].startswith("mx1-L-") for r in long_recs)
        assert all(r["ID"].startswith("mx1-S-") for r in short_recs)
        assert len(mock_evs) == len(long_recs) + len(short_recs)

        # 2. Single-side zero-load controls (C=0 and R=0) are valid without forcing samples on the empty side.
        out_long_only = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxl",
                "--ramp-sec",
                "0.1",
                "--duration-sec",
                "0.8",
                "--long-concurrency",
                "2",
                "--long-frames",
                "6",
                "--long-ttft-ms",
                "30",
                "--long-frame-interval-ms",
                "15",
                "--short-rate",
                "0",
            ],
            text=True,
        )
        rep_l = json.loads(out_long_only)
        assert rep_l["valid_run"] is True and rep_l["long"]["active"] is True
        assert rep_l["short"]["active"] is False and rep_l["short"]["scheduled"] == 0

        out_short_only = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxs",
                "--ramp-sec",
                "0.0",
                "--duration-sec",
                "0.8",
                "--long-concurrency",
                "0",
                "--short-rate",
                "10",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep_s = json.loads(out_short_only)
        assert rep_s["valid_run"] is True and rep_s["short"]["active"] is True
        assert rep_s["long"]["active"] is False and rep_s["long"]["requests_started"] == 0

        # 3. Burst pattern runs cleanly with synchronized cohort completions.
        out_burst = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxb",
                "--ramp-sec",
                "0.2",
                "--duration-sec",
                "1.1",
                "--long-concurrency",
                "3",
                "--long-frames",
                "6",
                "--long-ttft-ms",
                "20",
                "--long-frame-interval-ms",
                "15",
                "--long-pattern",
                "burst",
                "--short-rate",
                "10",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep_b = json.loads(out_burst)
        assert rep_b["valid_run"] is True and rep_b["long"]["pattern"] == "burst"
        assert rep_b["long"]["window_completions_in_window"] >= 3

        # 4. Segmented recovery stages (low -> overload -> recovery) produce distinct per-stage stats.
        out_rec = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxr",
                "--ramp-sec",
                "0.1",
                "--duration-sec",
                "3.0",
                "--long-concurrency",
                "2",
                "--long-frames",
                "6",
                "--long-ttft-ms",
                "30",
                "--long-frame-interval-ms",
                "15",
                "--short-stages",
                "low:5:1,overload:20:1,recovery:5:1",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep_r = json.loads(out_rec)
        assert rep_r["valid_run"] is True
        stage_names = [s["name"] for s in rep_r["short"]["per_stage"]]
        assert stage_names == ["low", "overload", "recovery"]
        assert [s["scheduled"] for s in rep_r["short"]["per_stage"]] == [5, 20, 5]
        rec_sum = compute_recovery_summary(
            per_stage=rep_r["short"]["per_stage"],
            timeline=rep_r["timeline"],
            long_interval_ms=15.0,
        )
        assert rec_sum is not None and rec_sum["overload_stage"] == "overload"

        # 5. Silence detection: injected 350ms mid-stream stall MUST be caught in max_silence_ms even near T1!
        out_sil = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxsil",
                "--ramp-sec",
                "0.0",
                "--duration-sec",
                "0.5",
                "--long-concurrency",
                "1",
                "--long-frames",
                "4",
                "--long-ttft-ms",
                "10",
                "--long-frame-interval-ms",
                "15",
                "--long-stall-spec",
                "1:350",
                "--short-rate",
                "4",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep_sil = json.loads(out_sil)
        assert rep_sil["valid_run"] is True
        assert rep_sil["long"]["max_silence_ms"] >= 300.0

        # 6. Counterexample: rogue external /__mock__/reset mid-trial wipes timings -> MUST fail valid_run!
        proc = subprocess.Popen(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxrst",
                "--ramp-sec",
                "0.1",
                "--duration-sec",
                "0.9",
                "--long-concurrency",
                "1",
                "--long-frames",
                "4",
                "--long-ttft-ms",
                "20",
                "--long-frame-interval-ms",
                "15",
                "--short-rate",
                "10",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Wait until mid-window (before the 1s poll fires) and fire a destructive reset from a rogue caller.
        time.sleep(0.55)
        _http_json(f"{mock_url}/__mock__/reset", method="POST")
        stdout_rst, stderr_rst = proc.communicate(timeout=15)
        assert proc.returncode == 0, stderr_rst
        rep_rst = json.loads(stdout_rst)
        assert rep_rst["valid_run"] is False
        assert any("unpaired_ok_requests" in r for r in rep_rst["invalid_reasons"])


@pytest.mark.unit
def test_reconcile_mixed_independent_combined_shared_and_counterexamples() -> None:
    """Reconcile disjoint & shared-account mixed trials and catch plan swaps, drops, and missing evidence."""
    long_contract = UsageContract.standard_synthetic(
        frames=40, price_per_million="1", padding_style="streaming"
    )
    short_contract = UsageContract.standard_synthetic(
        frames=0, price_per_million="1", padding_style="throughput"
    )
    # Long: 16 + 40 = 56 micro-USD; Short: 16 + 1 = 17 micro-USD
    owners = [("u-long", 101, "p-long"), ("u-short", 102, "p-short")]
    day = "2026-12-26"
    month = "2026-12"

    long_reqs = [
        {
            "id": "m1-L-w0-s1",
            "account": 0,
            "worker_index": 0,
            "phase": "window",
            "status": 200,
            "result": "ok",
            "finish_unix_us": 2_000_000,
            "frames_seen": 40,
            "expected_frames": 40,
            "saw_done": True,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 40,
        },
        {
            "id": "m1-L-w1-s1",
            "account": 0,
            "worker_index": 1,
            "phase": "window",
            "status": 200,
            "result": "ok",
            "finish_unix_us": 2_100_000,
            "frames_seen": 40,
            "expected_frames": 40,
            "saw_done": True,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 40,
        },
    ]
    short_reqs = [
        {
            "ID": "m1-S-0-0",
            "Account": 1,
            "WorkerIndex": 0,
            "Phase": "window",
            "Status": 200,
            "Result": "ok",
            "Finish": 2_050_000,
            "SawUsage": True,
            "UsagePrompt": 16,
            "UsageCompletion": 1,
        },
        {
            "ID": "m1-S-0-1",
            "Account": 1,
            "WorkerIndex": 1,
            "Phase": "window",
            "Status": 200,
            "Result": "ok",
            "Finish": 2_150_000,
            "SawUsage": True,
            "UsagePrompt": 16,
            "UsageCompletion": 1,
        },
    ]
    logs = [
        {
            "request_id": "srv-l0",
            "user_id": "u-long",
            "col_key_id": 101,
            "col_project_id": "p-long",
            "kid": "101",
            "project_id": "p-long",
            "client": "m1-L-w0-s1",
            "status_code": 200,
            "amount": 56,
            "prompt_tokens": 16,
            "completion_tokens": 40,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-l1",
            "user_id": "u-long",
            "col_key_id": 101,
            "col_project_id": "p-long",
            "kid": "101",
            "project_id": "p-long",
            "client": "m1-L-w1-s1",
            "status_code": 200,
            "amount": 56,
            "prompt_tokens": 16,
            "completion_tokens": 40,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-s0",
            "user_id": "u-short",
            "col_key_id": 102,
            "col_project_id": "p-short",
            "kid": "102",
            "project_id": "p-short",
            "client": "m1-S-0-0",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-s1",
            "user_id": "u-short",
            "col_key_id": 102,
            "col_project_id": "p-short",
            "kid": "102",
            "project_id": "p-short",
            "client": "m1-S-0-1",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
    ]
    samples = {
        "detail_enabled": True,
        "skip_log": False,
        "unattributed_charges": 0,
        "writes": {
            "srv-l0": 2_001_000,
            "srv-l1": 2_101_000,
            "srv-s0": 2_051_000,
            "srv-s1": 2_151_000,
        },
        "request_id_map": {
            "m1-L-w0-s1": ["srv-l0"],
            "m1-L-w1-s1": ["srv-l1"],
            "m1-S-0-0": ["srv-s0"],
            "m1-S-0-1": ["srv-s1"],
        },
        "charges": {
            "m1-L-w0-s1": [
                {
                    "user_id": "u-long",
                    "api_key_id": 101,
                    "project_id": "p-long",
                    "day": day,
                    "amount": 56,
                    "request_id": "srv-l0",
                }
            ],
            "m1-L-w1-s1": [
                {
                    "user_id": "u-long",
                    "api_key_id": 101,
                    "project_id": "p-long",
                    "day": day,
                    "amount": 56,
                    "request_id": "srv-l1",
                }
            ],
            "m1-S-0-0": [
                {
                    "user_id": "u-short",
                    "api_key_id": 102,
                    "project_id": "p-short",
                    "day": day,
                    "amount": 17,
                    "request_id": "srv-s0",
                }
            ],
            "m1-S-0-1": [
                {
                    "user_id": "u-short",
                    "api_key_id": 102,
                    "project_id": "p-short",
                    "day": day,
                    "amount": 17,
                    "request_id": "srv-s1",
                }
            ],
        },
        "busy": [],
        "cancelled": {},
        "per_worker": {"w0": {"pid": 1001}, "w1": {"pid": 1002}},
        "worker_attribution": {
            "write_worker_by_rid": {"srv-l0": "w0", "srv-l1": "w1", "srv-s0": "w0", "srv-s1": "w1"},
            "map_workers_by_cid": {
                "m1-L-w0-s1": ["w0"],
                "m1-L-w1-s1": ["w1"],
                "m1-S-0-0": ["w0"],
                "m1-S-0-1": ["w1"],
            },
            "charge_workers_by_cid": {
                "m1-L-w0-s1": ["w0"],
                "m1-L-w1-s1": ["w1"],
                "m1-S-0-0": ["w0"],
                "m1-S-0-1": ["w1"],
            },
            "busy_workers_by_cid": {},
            "cancel_workers_by_cid": {},
            "duplicate_worker_writes": [],
            "duplicate_worker_cancels": [],
            "expected_worker_ids": ["w0", "w1"],
        },
    }
    upstream = [
        {
            "seq": 1,
            "bench_id": "m1-L-w0-s1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "stream": True,
            "response_plan": "long",
            "target_ttft_ms": 200.0,
            "first_content_us": 200_000,
            "end_us": 1_200_000,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 40,
            "prompt_tokens": 16,
            "completion_tokens": 40,
            "usage_reported": True,
        },
        {
            "seq": 2,
            "bench_id": "m1-L-w1-s1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "stream": True,
            "response_plan": "long",
            "target_ttft_ms": 200.0,
            "first_content_us": 201_000,
            "end_us": 1_201_000,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 40,
            "prompt_tokens": 16,
            "completion_tokens": 40,
            "usage_reported": True,
        },
        {
            "seq": 3,
            "bench_id": "m1-S-0-0",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "stream": False,
            "response_plan": "short",
            "target_ttft_ms": 10.0,
            "first_content_us": 10_000,
            "end_us": 10_500,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 1,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "usage_reported": True,
        },
        {
            "seq": 4,
            "bench_id": "m1-S-0-1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "stream": False,
            "response_plan": "short",
            "target_ttft_ms": 10.0,
            "first_content_us": 10_500,
            "end_us": 11_000,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 1,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "usage_reported": True,
        },
    ]
    before_c: dict[tuple[str, ...], tuple[int, int]] = {}
    after_c = {
        ("user", "u-long", day): (2, 112),
        ("key", "101", day): (2, 112),
        ("scope", "p-long", f"d:{day}"): (2, 112),
        ("scope", "p-long", f"m:{month}"): (2, 112),
        ("user", "u-short", day): (2, 34),
        ("key", "102", day): (2, 34),
        ("scope", "p-short", f"d:{day}"): (2, 34),
        ("scope", "p-short", f"m:{month}"): (2, 34),
    }

    # 1. Clean disjoint mixed reconciliation passes independently AND combined.
    res = reconcile_mixed_trial(
        long_requests=long_reqs,
        short_requests=short_reqs,
        logs=logs,
        samples=samples,
        owners=owners,
        before_counters=before_c,
        after_counters=after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m1-L-",
        short_prefixes=("m1-S-", "m1-SW-"),
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=4),
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res["accounted"] is True and res["issues"] == {}
    assert res["counters_disjoint"] is True
    assert res["long"]["accounted"] is True and res["long"]["expected_micro_usd"] == 112
    assert res["short"]["accounted"] is True and res["short"]["expected_micro_usd"] == 34
    assert res["expected_micro_usd"] == res["charged_micro_usd"] == 146
    assert res["worker_coverage"]["all_expected_active"] is True

    # 2. Counterexample: response plan cross-contamination (short events received 200ms TTFT!).
    swapped_upstream = [
        {**ev, "first_content_us": 200_000} if ev["bench_id"].startswith("m1-S-") else ev
        for ev in upstream
    ]
    res_swap = reconcile_mixed_trial(
        long_requests=long_reqs,
        short_requests=short_reqs,
        logs=logs,
        samples=samples,
        owners=owners,
        before_counters=before_c,
        after_counters=after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m1-L-",
        short_prefixes=("m1-S-", "m1-SW-"),
        upstream=swapped_upstream,
        drain_state=_clean_drain_state(mock_total_requests=4),
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res_swap["accounted"] is False
    assert "short:ttft_plan_cross_contamination" in res_swap["issues"]

    # 3. Counterexample: short response plan tag mismatched ("long" on short request).
    bad_tag_upstream = [
        {**ev, "response_plan": "long"} if ev["bench_id"] == "m1-S-0-0" else ev for ev in upstream
    ]
    res_tag = reconcile_mixed_trial(
        long_requests=long_reqs,
        short_requests=short_reqs,
        logs=logs,
        samples=samples,
        owners=owners,
        before_counters=before_c,
        after_counters=after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m1-L-",
        short_prefixes=("m1-S-", "m1-SW-"),
        upstream=bad_tag_upstream,
        drain_state=_clean_drain_state(mock_total_requests=4),
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res_tag["accounted"] is False
    assert res_tag["issues"].get("short:response_plan_mismatch") == 1

    # 4. Counterexample: missing 1 short log -> long stays accounted=True, short & combined fail!
    res_miss = reconcile_mixed_trial(
        long_requests=long_reqs,
        short_requests=short_reqs,
        logs=logs[:-1],
        samples=samples,
        owners=owners,
        before_counters=before_c,
        after_counters=after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m1-L-",
        short_prefixes=("m1-S-", "m1-SW-"),
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=4),
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res_miss["long"]["accounted"] is True
    assert res_miss["short"]["accounted"] is False
    assert res_miss["accounted"] is False

    # 5. Shared-account (same user/key/project for both long and short): counters_disjoint=False,
    #    per-request long & short reconcile cleanly AND combined bucketed DB counters match 112 + 34 = 146!
    shared_owners = [("u-shared", 201, "p-shared")]
    shared_long = [{**r, "account": 0} for r in long_reqs]
    shared_short = [{**r, "Account": 0} for r in short_reqs]
    shared_logs = [
        {
            **row,
            "user_id": "u-shared",
            "col_key_id": 201,
            "col_project_id": "p-shared",
            "kid": "201",
            "project_id": "p-shared",
        }
        for row in logs
    ]
    shared_charges = {
        cid: [
            {**e, "user_id": "u-shared", "api_key_id": 201, "project_id": "p-shared"}
            for e in entries
        ]
        for cid, entries in samples["charges"].items()
    }
    shared_samples = {**samples, "charges": shared_charges}
    shared_after_c = {
        ("user", "u-shared", day): (4, 146),
        ("key", "201", day): (4, 146),
        ("scope", "p-shared", f"d:{day}"): (4, 146),
        ("scope", "p-shared", f"m:{month}"): (4, 146),
    }
    res_shared = reconcile_mixed_trial(
        long_requests=shared_long,
        short_requests=shared_short,
        logs=shared_logs,
        samples=shared_samples,
        owners=shared_owners,
        before_counters={},
        after_counters=shared_after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m1-L-",
        short_prefixes=("m1-S-", "m1-SW-"),
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=4),
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res_shared["accounted"] is True and res_shared["issues"] == {}
    assert res_shared["counters_disjoint"] is False
    assert res_shared["expected_micro_usd"] == res_shared["charged_micro_usd"] == 146


@pytest.mark.unit
def test_mixed_trial_negatives_missed_dispatch_silence_omission_and_catchup_dropped_events() -> (
    None
):
    """Catch short missed dispatch, omitted long silence, and post-drain late/dropped Mock events."""
    clean_audit = {
        "accounted": True,
        "issues": {},
        "missing_evidence": [],
        "long": {"accounted": True},
        "short": {"accounted": True},
    }

    # 1. Negative: short missed dispatch (scheduled=75 < expected=80 or schedule_miss_count=3).
    missed_load = _sample_mixed_load(expected_scheduled=80, scheduled=75, schedule_miss_count=5)
    t_miss = build_mixed_trial_record(
        trial_id="c4-rps20-r1",
        repeat_index=1,
        role="grid",
        mixed_load=missed_load,
        telemetry=_sample_tel(),
        rss={"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 4},
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    assert t_miss["verdict"]["valid"] is False
    assert any("short_missed_dispatch" in r for r in t_miss["verdict"]["reasons"])

    # 2. Negative: long silence omitted (timeline observed 450ms silence, max_silence_ms reported 25ms).
    sil_load = _sample_mixed_load(max_silence_ms=25.0, timeline_silence_ms=450.0)
    t_sil = build_mixed_trial_record(
        trial_id="c4-rps20-r1",
        repeat_index=1,
        role="grid",
        mixed_load=sil_load,
        telemetry=_sample_tel(),
        rss={"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 4},
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    assert t_sil["verdict"]["valid"] is False
    assert any("long_silence_omitted" in r for r in t_sil["verdict"]["reasons"])

    # 3. Post-drain late Mock event catch-up deduplicates by seq and propagates dropped_events!
    class _LateMockHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            payload = {
                "events": [
                    {
                        "seq": 2,
                        "bench_id": "m1-S-0-0",
                        "status": 200,
                    },  # duplicate of already-seen seq 2
                    {"seq": 3, "bench_id": "m1-S-0-1", "status": 200},  # late-arriving event!
                ],
                "next_cursor": 3,
                "dropped_events": 2,
            }
            self.wfile.write(json.dumps(payload).encode("utf-8"))

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _LateMockHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        mock_url = f"http://127.0.0.1:{srv.server_address[1]}"
        initial = [
            {"seq": 1, "bench_id": "m1-L-w0-s1", "status": 200},
            {"seq": 2, "bench_id": "m1-S-0-0", "status": 200},
        ]
        merged_evs, eff_dropped = catchup_mock_events_after_drain(
            mock_url, initial, initial_dropped_events=0
        )
    finally:
        srv.shutdown()
        srv.server_close()

    assert merged_evs is not None and [e["seq"] for e in merged_evs] == [1, 2, 3]
    assert eff_dropped == 2

    t_drop = build_mixed_trial_record(
        trial_id="c4-rps20-r1",
        repeat_index=1,
        role="grid",
        mixed_load=_sample_mixed_load(),
        telemetry=_sample_tel(),
        rss={"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 4},
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
        mock_dropped_events_override=eff_dropped,
    )
    assert t_drop["verdict"]["valid"] is False
    assert "mock_dropped_events=2" in t_drop["verdict"]["reasons"]


@pytest.mark.unit
def test_mixed_baselines_degradation_zero_denominator_report_bundle_and_compare(
    tmp_path: Path,
) -> None:
    """Verify exact same-config baseline matching, zero-denominator degradation, Section 6.2 report, and compare."""
    clean_audit = {
        "accounted": True,
        "issues": {},
        "missing_evidence": [],
        "rows": 40,
        "expected_logs": 40,
        "expected_micro_usd": 1000,
        "charged_micro_usd": 1000,
        "reservations_after": 0,
        "long": {"accounted": True, "rows": 8, "expected_logs": 8, "expected_micro_usd": 448},
        "short": {"accounted": True, "rows": 32, "expected_logs": 32, "expected_micro_usd": 552},
    }
    rss = {"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 4}

    t_long_ctrl = build_mixed_trial_record(
        trial_id="c4-rps0-r1",
        repeat_index=1,
        role="single_long_control",
        mixed_load=_sample_mixed_load(streams=4, rate=0, itl_p99=25.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_short_ctrl = build_mixed_trial_record(
        trial_id="c0-rps20-r1",
        repeat_index=1,
        role="single_short_control",
        mixed_load=_sample_mixed_load(streams=0, rate=20, short_p99=15.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_mixed = build_mixed_trial_record(
        trial_id="c4-rps20-r1",
        repeat_index=1,
        role="grid",
        mixed_load=_sample_mixed_load(streams=4, rate=20, itl_p99=30.0, short_p99=21.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_mixed_burst = build_mixed_trial_record(
        trial_id="c4-rps20-burst-r1",
        repeat_index=1,
        role="burst_compare",
        mixed_load=_sample_mixed_load(
            streams=4, rate=20, pattern="burst", itl_p99=32.0, short_p99=24.0
        ),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    # Zero-denominator degradation check: policy_rejects=0 in baseline -> ratio/pct must be None, abs_diff preserved.
    deg = compute_mixed_degradation(t_mixed, long_baseline=t_long_ctrl, short_baseline=t_short_ctrl)
    assert deg["long"]["itl_p99_ms"]["degradation_pct"] == 20.0
    assert deg["long"]["itl_p99_ms"]["direction"] == "lower_is_better"
    assert deg["short"]["e2e_p99_ms"]["degradation_pct"] == 40.0
    assert deg["short"]["policy_rejects"]["baseline"] == 0.0
    assert deg["short"]["policy_rejects"]["ratio"] is None
    assert deg["short"]["policy_rejects"]["degradation_pct"] is None
    assert deg["short"]["policy_rejects"]["abs_diff"] == 0.0

    trials = [t_long_ctrl, t_short_ctrl, t_mixed, t_mixed_burst]
    attach_mixed_baselines(trials)
    assert t_mixed["degradation"]["long"]["baseline_trial_id"] == "c4-rps0-r1"
    assert t_mixed["degradation"]["short"]["baseline_trial_id"] == "c0-rps20-r1"
    # Burst trial must NOT silently match smooth long control!
    assert t_mixed_burst["degradation"]["long"]["baseline_trial_id"] is None

    spec = preset_run_spec("mixed-smoke")
    alloc = validate_run_spec(spec)
    cal = _sample_mixed_load(streams=2, rate=10)
    out_base = tmp_path / "base"
    out_cand = tmp_path / "cand"
    out_diff = tmp_path / "diff_ttft"

    for out_dir, commit, run_spec in [
        (out_base, "aaaa111", spec),
        (out_cand, "bbbb222", spec),
        (
            out_diff,
            "cccc333",
            RunSpec(
                experiment=spec.experiment,
                deployment=spec.deployment,
                traffic=TrafficSpec(
                    **{
                        **spec.traffic.__dict__,
                        "mixed": MixedSpec(
                            **{**spec.traffic.mixed.__dict__, "short_ttft_ms": 25.0}
                        ),  # type: ignore[union-attr]
                    }
                ),
                data=spec.data,
                routing=spec.routing,
                observability=spec.observability,
            ),
        ),
    ]:
        manifest = build_manifest(
            spec=run_spec,
            allocation=alloc,
            engine=_fake_engine_info(),
            database={"mode": "private-tmpfs", "io_available": False, "sampled_device": None},
            calibration=cal,
            git_info={"commit": commit, "full_sha": commit, "dirty": False},
        )
        write_run_bundle(out_dir, manifest, trials)

    summary_md = (out_base / "summary.md").read_text(encoding="utf-8")
    assert "## Mixed Capacity Table (Section 6.2)" in summary_md
    assert (
        "| W / Router / 协议 | 长流 C / 平均活跃 | 短请求计划 / 完成 RPS | ITL P99 变化 | 短请求 P99 变化 | 对账 | 首个失败条件 |"
        in summary_md
    )
    assert "## Smooth vs Burst Completion Comparison" in summary_md
    assert "combined_accounted=`True`" in summary_md
    # Unbudgeted run must leave target_pass=None (never claim production pass).
    assert t_mixed["verdict"]["target_pass"] is None

    cmp_ok = compare_runs(out_base, out_cand)
    assert cmp_ok["compatible"] is True
    assert any(p["key"] == "C=4,R=20,smooth,grid" for p in cmp_ok["pairs"])

    # A worker sweep reports a throughput ratio for each side the workload runs.
    cand_manifest = json.loads((out_cand / "manifest.json").read_text(encoding="utf-8"))
    cand_manifest["run_spec"]["deployment"]["workers"] *= 2
    (out_cand / "manifest.json").write_text(json.dumps(cand_manifest), encoding="utf-8")
    scaling = compare_runs(out_base, out_cand, allow_diff={"git.commit", "workers"})["scaling"]
    short, long = "short_complete_rps", "long_delivered_frames_per_sec"
    assert scaling["throughput_metric"] == short
    assert scaling["fixed_workload_throughput_ratios"] == {
        short: {p["key"]: 1.0 for p in cmp_ok["pairs"] if short in p["metrics"]},
        long: {p["key"]: 1.0 for p in cmp_ok["pairs"] if long in p["metrics"]},
    }
    assert scaling["fixed_workload_throughput_ratio_by_key"]["C=4,R=20,smooth,grid"] == 1.0

    cmp_bad = compare_runs(out_base, out_diff)
    assert cmp_bad["compatible"] is False
    assert any(m["field"] == "mixed" for m in cmp_bad["mismatches"])


@pytest.mark.unit
def test_review_findings_1_to_3_budgets_contention_t1_cutoff_and_recovery_convergence() -> None:
    """Counterexamples for review findings #1, #2, and #3 (budgets, errors, T1 cutoff, recovery)."""
    clean_audit = {
        "accounted": True,
        "issues": {},
        "missing_evidence": [],
        "long": {"accounted": True},
        "short": {"accounted": True},
    }
    rss = {"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 4}
    q_samples = [0, 1, 0, 0]

    # Finding #1a: Passing ONLY --long-itl-p99-budget-ms must fail mixed target_pass (short unbudgeted)
    # and keep short-only control target_pass=None (never True!).
    long_only_budget = {"long_itl_p99_budget_ms": 100.0}
    t_mixed_partial = build_mixed_trial_record(
        trial_id="c4-rps20-r1",
        repeat_index=1,
        role="grid",
        mixed_load=_sample_mixed_load(streams=4, rate=20, itl_p99=26.0, short_p99=18.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
        queue_depth_samples=q_samples,
        mixed_budgets=long_only_budget,
    )
    assert t_mixed_partial["verdict"]["target_pass"] is False
    assert "missing_budget_for_active_side:short" in t_mixed_partial["verdict"]["reasons"]
    assert t_mixed_partial["verdict"]["steady_queue_pass"] is True

    t_short_ctrl_unbudgeted = build_mixed_trial_record(
        trial_id="c0-rps20-r1",
        repeat_index=1,
        role="single_short_control",
        mixed_load=_sample_mixed_load(streams=0, rate=20, short_p99=18.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
        queue_depth_samples=q_samples,
        mixed_budgets=long_only_budget,
    )
    assert t_short_ctrl_unbudgeted["verdict"]["target_pass"] is None

    # Passing budgets for BOTH active sides allows target_pass=True when all checks pass.
    both_budgets = {"long_itl_p99_budget_ms": 100.0, "short_e2e_p99_budget_ms": 100.0}
    t_mixed_ok = build_mixed_trial_record(
        trial_id="c4-rps20-r1",
        repeat_index=1,
        role="grid",
        mixed_load=_sample_mixed_load(streams=4, rate=20, itl_p99=26.0, short_p99=18.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
        queue_depth_samples=q_samples,
        mixed_budgets=both_budgets,
    )
    assert t_mixed_ok["verdict"]["target_pass"] is True

    # Finding #1b: Under contention, 5xx resource_errors and client dropped MUST fail delivery_pass,
    # whereas pure policy_rejects (429/401) are permitted when ok + policy_rejects == scheduled.
    load_res_err = _sample_mixed_load(streams=4, rate=20)
    load_res_err["short"]["ok"] = 78
    load_res_err["short"]["resource_errors"] = 2
    t_res_err = build_mixed_trial_record(
        trial_id="c4-rps20-cont-err",
        repeat_index=1,
        role="grid",
        mixed_load=load_res_err,
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        account_contention="same-account",
        audit=clean_audit,
    )
    assert t_res_err["verdict"]["delivery_pass"] is False
    assert "short:resource_errors=2" in t_res_err["verdict"]["reasons"]

    load_pol_only = _sample_mixed_load(streams=4, rate=20)
    load_pol_only["short"]["ok"] = 75
    load_pol_only["short"]["policy_rejects"] = 5
    t_pol_only = build_mixed_trial_record(
        trial_id="c4-rps20-cont-pol",
        repeat_index=1,
        role="grid",
        mixed_load=load_pol_only,
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        account_contention="same-account",
        audit=clean_audit,
    )
    assert t_pol_only["verdict"]["delivery_pass"] is True

    # Finding #2: late_cutoff invalidates trial; late_writes forbids target_pass=True.
    load_cutoff = _sample_mixed_load(streams=4, rate=20, sent=78)
    load_cutoff["short"]["late_cutoff"] = 2
    t_cutoff = build_mixed_trial_record(
        trial_id="c4-rps20-cutoff",
        repeat_index=1,
        role="grid",
        mixed_load=load_cutoff,
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
        queue_depth_samples=q_samples,
        mixed_budgets=both_budgets,
    )
    assert t_cutoff["verdict"]["valid"] is False
    assert t_cutoff["verdict"]["target_pass"] is False
    assert "short:late_cutoff=2" in t_cutoff["verdict"]["reasons"]

    load_late_wr = _sample_mixed_load(streams=4, rate=20)
    load_late_wr["short"]["late_writes"] = 3
    t_late_wr = build_mixed_trial_record(
        trial_id="c4-rps20-latewr",
        repeat_index=1,
        role="grid",
        mixed_load=load_late_wr,
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
        queue_depth_samples=q_samples,
        mixed_budgets=both_budgets,
    )
    assert t_late_wr["verdict"]["target_pass"] is False
    assert "short:late_writes=3" in t_late_wr["verdict"]["reasons"]

    # Finding #3: Sustained recovery check — continuous errors or late relapse MUST yield recovered=False
    # AND fail delivery_pass + target_pass!
    per_stage = [
        {
            "name": "low",
            "target_rps": 10,
            "duration_sec": 2.0,
            "scheduled": 20,
            "ok": 20,
            "dropped": 0,
            "resource_errors": 0,
            "policy_rejects": 0,
            "e2e_ms": {"n": 20, "p99": 15.0},
            "goodput": 10.0,
        },
        {
            "name": "overload",
            "target_rps": 60,
            "duration_sec": 2.0,
            "scheduled": 120,
            "ok": 90,
            "dropped": 30,
            "resource_errors": 0,
            "policy_rejects": 0,
            "e2e_ms": {"n": 90, "p99": 180.0},
            "goodput": 35.0,
        },
        {
            "name": "recovery",
            "target_rps": 10,
            "duration_sec": 2.0,
            "scheduled": 20,
            "ok": 14,
            "dropped": 0,
            "resource_errors": 6,
            "policy_rejects": 0,
            "e2e_ms": {"n": 14, "p99": 40.0},
            "goodput": 7.0,
        },
    ]
    # Even if tick 0 of recovery had no errors, tick 1 relapsing MUST fail sustained convergence!
    tl_relapse = [
        {
            "bucket_start_s": 0.0,
            "elapsed_s": 1.0,
            "short_stage": "low",
            "short_in_flight": 1,
            "short_errors": 0,
            "short_dropped": 0,
            "short_errors_sec": 0,
            "short_dropped_sec": 0,
            "long_max_silence_ms": 25.0,
        },
        {
            "bucket_start_s": 2.0,
            "elapsed_s": 3.0,
            "short_stage": "overload",
            "short_in_flight": 20,
            "short_errors": 10,
            "short_dropped": 30,
            "short_errors_sec": 10,
            "short_dropped_sec": 30,
            "long_max_silence_ms": 90.0,
        },
        {
            "bucket_start_s": 4.0,
            "elapsed_s": 5.0,
            "short_stage": "recovery",
            "short_in_flight": 2,
            "short_errors": 10,
            "short_dropped": 30,
            "short_errors_sec": 0,
            "short_dropped_sec": 0,
            "long_max_silence_ms": 25.0,
        },
        {
            "bucket_start_s": 5.0,
            "elapsed_s": 6.0,
            "short_stage": "recovery",
            "short_in_flight": 2,
            "short_errors": 16,
            "short_dropped": 30,
            "short_errors_sec": 6,
            "short_dropped_sec": 0,
            "long_max_silence_ms": 25.0,
        },
    ]
    rec_bad = compute_recovery_summary(per_stage=per_stage, timeline=tl_relapse)
    assert rec_bad is not None and rec_bad["recovered"] is False
    assert rec_bad["recovery_time_sec"] is None

    # Non-recovered trial fails BOTH delivery_pass and target_pass!
    load_rec_bad = _sample_mixed_load(
        streams=4,
        rate=0,
        per_stage=per_stage,
        stages=[
            {"name": "low", "rate": 10, "duration_sec": 2.0},
            {"name": "overload", "rate": 60, "duration_sec": 2.0},
            {"name": "recovery", "rate": 10, "duration_sec": 2.0},
        ],
        expected_scheduled=160,
        scheduled=160,
        sent=130,
        dropped=30,
    )
    load_rec_bad["configured_window_sec"] = 6.0
    load_rec_bad["measured_window_sec"] = 6.0
    load_rec_bad["timeline"] = tl_relapse
    t_rec_bad = build_mixed_trial_record(
        trial_id="c4-recovery-r1",
        repeat_index=1,
        role="recovery",
        mixed_load=load_rec_bad,
        telemetry=_sample_tel(wall_sec=6.0),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
        queue_depth_samples=q_samples,
        mixed_budgets=both_budgets,
    )
    assert t_rec_bad["verdict"]["delivery_pass"] is False
    assert t_rec_bad["verdict"]["target_pass"] is False
    assert "recovery_not_converged" in t_rec_bad["verdict"]["reasons"]

    # Sustained recovery after brief spillover at tick 0 -> recovered=True with recovery_time_sec=1.0s!
    tl_sustained = [
        *tl_relapse[:2],
        {
            "bucket_start_s": 4.0,
            "elapsed_s": 5.0,
            "short_stage": "recovery",
            "short_in_flight": 12,
            "short_errors": 11,
            "short_dropped": 30,
            "short_errors_sec": 1,
            "short_dropped_sec": 0,
            "long_max_silence_ms": 25.0,
        },
        {
            "bucket_start_s": 5.0,
            "elapsed_s": 6.0,
            "short_stage": "recovery",
            "short_in_flight": 2,
            "short_errors": 11,
            "short_dropped": 30,
            "short_errors_sec": 0,
            "short_dropped_sec": 0,
            "long_max_silence_ms": 25.0,
        },
    ]
    rec_good = compute_recovery_summary(per_stage=per_stage, timeline=tl_sustained)
    assert rec_good is not None and rec_good["recovered"] is True
    assert rec_good["recovery_time_sec"] == 1.0


@pytest.mark.unit
def test_review_findings_4_to_7_and_13_calibration_baselines_owners_timelines_and_burst_comp(
    tmp_path: Path,
) -> None:
    """Counterexamples for review findings #4, #5, #6, #7, and #13."""
    # Finding #4: Default 400-frame long stream (10.175s) calibration window guarantees replacement starts;
    # impossible ramp+dur <= long_nom_sec rejected at preflight.
    spec_400, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "mixed",
            "--streams",
            "4",
            "--rates",
            "10",
            "--long-frames",
            "400",
            "--long-ttft-ms",
            "200",
            "--long-frame-interval-ms",
            "25",
            "--ramp-sec",
            "6",
            "--duration-sec",
            "15",
            "--plan-only",
        ]
    )
    validate_run_spec(spec_400)
    cal_ramp, cal_dur = mixed_calibration_window(spec_400)
    assert cal_ramp + cal_dur > 10.175

    bad_short_win, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "mixed",
            "--streams",
            "4",
            "--rates",
            "10",
            "--long-frames",
            "400",
            "--long-ttft-ms",
            "200",
            "--long-frame-interval-ms",
            "25",
            "--ramp-sec",
            "1",
            "--duration-sec",
            "3",
            "--plan-only",
        ]
    )
    with pytest.raises(ConfigError, match="must exceed one long stream cycle"):
        validate_run_spec(bad_short_win)

    # Finding #5: Recovery single-side short control uses identical stages & window; invalid repeat 1 ignored!
    spec_rec, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "mixed",
            "--mixed-mode",
            "recovery",
            "--streams",
            "4",
            "--short-stages",
            "low:10:4,overload:60:4,recovery:10:4",
            "--plan-only",
        ]
    )
    validate_run_spec(spec_rec)
    rec_combos = expand_mixed_combinations(spec_rec)
    short_ctrl_c = next(c for c in rec_combos if c["role"] == "single_short_control")
    long_ctrl_c = next(c for c in rec_combos if c["role"] == "single_long_control")
    assert [s["rate"] for s in short_ctrl_c["short_stages"]] == [10, 60, 10]
    assert short_ctrl_c["duration_sec"] == 12.0 and long_ctrl_c["duration_sec"] == 12.0

    clean_audit = {
        "accounted": True,
        "issues": {},
        "missing_evidence": [],
        "long": {"accounted": True},
        "short": {"accounted": True},
    }
    rss = {"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 4}
    # Repeat 1 long control is INVALID, repeat 2 long control is VALID -> mixed trial MUST skip invalid r1!
    bad_ctrl_load = _sample_mixed_load(streams=4, rate=0, itl_p99=99.0)
    bad_ctrl_load["valid_run"] = False
    bad_ctrl_load["invalid_reasons"] = ["injected_invalid_control"]
    t_l_r1_invalid = build_mixed_trial_record(
        trial_id="c4-rps0-r1",
        repeat_index=1,
        role="single_long_control",
        mixed_load=bad_ctrl_load,
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_l_r2_valid = build_mixed_trial_record(
        trial_id="c4-rps0-r2",
        repeat_index=2,
        role="single_long_control",
        mixed_load=_sample_mixed_load(streams=4, rate=0, itl_p99=25.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_m_r1 = build_mixed_trial_record(
        trial_id="c4-rps20-r1",
        repeat_index=1,
        role="grid",
        mixed_load=_sample_mixed_load(streams=4, rate=20, itl_p99=30.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_m_r2 = build_mixed_trial_record(
        trial_id="c4-rps20-r2",
        repeat_index=2,
        role="grid",
        mixed_load=_sample_mixed_load(streams=4, rate=20, itl_p99=30.0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    attach_mixed_baselines([t_l_r1_invalid, t_l_r2_valid, t_m_r1, t_m_r2])
    # Strict same-repeat contract: invalid repeat 1 control leaves repeat 1 baseline empty (no cross-repeat borrow!),
    # while repeat 2 matches its own valid repeat 2 control.
    assert t_m_r1["degradation"]["long"]["baseline_trial_id"] is None
    assert t_m_r2["degradation"]["long"]["baseline_trial_id"] == "c4-rps0-r2"
    assert t_m_r2["degradation"]["long"]["itl_p99_ms"]["baseline"] == 25.0

    # Finding #6: --single-project + disjoint rejected; same-project + accounts=1 rejected; owners verified!
    for bad_argv, pat in [
        (
            [
                "--scenario",
                "mixed",
                "--single-project",
                "--account-contention",
                "disjoint",
                "--plan-only",
            ],
            "cannot be combined with account_contention='disjoint'",
        ),
        (
            [
                "--scenario",
                "mixed",
                "--account-contention",
                "same-project",
                "--accounts",
                "1",
                "--plan-only",
            ],
            "requires accounts >= 2",
        ),
    ]:
        bad_sp, _ = parse_args_to_run_spec(bad_argv)
        with pytest.raises(ConfigError, match=pat):
            validate_run_spec(bad_sp)

    same_proj_owners = [("u0", 1, "proj-shared"), ("u0", 2, "proj-shared")]
    with pytest.raises(ConfigError, match="disjoint"):
        verify_account_contention_owners(same_proj_owners, [0], [1], "disjoint")
    with pytest.raises(ConfigError, match="disjoint API keys"):
        verify_account_contention_owners([("u0", 1, "proj-shared")], [0], [0], "same-project")
    sp_meta = verify_account_contention_owners(same_proj_owners, [0], [1], "same-project")
    assert sp_meta["effective_scope"] == "distinct_keys_same_project_and_owner"
    assert sp_meta["keys_disjoint"] is True and sp_meta["users_disjoint"] is False

    # Finding #7: Shared T0 rebasing for rss/probe and accurate ramp/steady/drain queue poller phases!
    t0_s = 1_700_000_015.0
    t1_s = 1_700_000_020.0
    rebased, rss_off, win_d = rebase_mixed_timelines(
        load_timeline=[{"elapsed_s": 1.0, "short_stage": "steady"}],
        rss_timeline=[
            {"elapsed_s": 1.0, "worker_id": "w0", "rss_mb": 100.0},  # ramp (-14.0s)
            {"elapsed_s": 16.0, "worker_id": "w0", "rss_mb": 110.0},  # steady (+1.0s)
            {"elapsed_s": 21.0, "worker_id": "w0", "rss_mb": 105.0},  # drain (+6.0s)
        ],
        probe_timeline=[
            {"elapsed_ms": 16500, "phase": "steady", "queued": 0},  # steady (+1.5s)
        ],
        window_start_unix_us=int(t0_s * 1_000_000),
        window_end_unix_us=int(t1_s * 1_000_000),
        poller_start_unix_s=1_700_000_000.0,
        begin_unix_s=1_700_000_000.0,
        fallback_ramp_sec=15.0,
        fallback_duration_sec=5.0,
    )
    assert rss_off == 15.0 and win_d == 5.0
    rss_rows = [r for r in rebased if r["stage"] == "rss"]
    assert [(r["elapsed_s"], r["phase"]) for r in rss_rows] == [
        (-14.0, "ramp"),
        (1.0, "steady"),
        (6.0, "drain"),
    ]
    probe_rows = [r for r in rebased if r["stage"] == "probe"]
    assert probe_rows[0]["elapsed_s"] == 1.5 and probe_rows[0]["phase"] == "steady"

    class _DummyCluster:
        workers = ()

    qp = _ClusterQueueDepthPoller(_DummyCluster(), ramp_sec=15.0, duration_sec=5.0)  # type: ignore[arg-type]
    assert qp._phase_for_elapsed(1.0) == "ramp"
    assert qp._phase_for_elapsed(16.0) == "steady"
    assert qp._phase_for_elapsed(20.5) == "drain"

    # Finding #13: Smooth vs burst preserves every repeat and flags non-comparable total workload!
    t_s_r1 = build_mixed_trial_record(
        trial_id="c4-rps20-smooth-r1",
        repeat_index=1,
        role="smooth_compare",
        mixed_load=_sample_mixed_load(streams=4, rate=20, pattern="smooth"),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    b_load_r1 = _sample_mixed_load(streams=4, rate=20, pattern="burst")
    b_load_r1["long"]["window_frames"] = 200  # hugely different total frames vs 640!
    t_b_r1 = build_mixed_trial_record(
        trial_id="c4-rps20-burst-r1",
        repeat_index=1,
        role="burst_compare",
        mixed_load=b_load_r1,
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_s_r2 = build_mixed_trial_record(
        trial_id="c4-rps20-smooth-r2",
        repeat_index=2,
        role="smooth_compare",
        mixed_load=_sample_mixed_load(streams=4, rate=20, pattern="smooth"),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_b_r2 = build_mixed_trial_record(
        trial_id="c4-rps20-burst-r2",
        repeat_index=2,
        role="burst_compare",
        mixed_load=_sample_mixed_load(streams=4, rate=20, pattern="burst"),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    comps = build_smooth_burst_comparisons([t_s_r1, t_b_r1, t_s_r2, t_b_r2])
    assert len(comps) == 2
    assert comps[0]["repeat_index"] == 1 and comps[0]["workload_comparable"] is False
    assert comps[1]["repeat_index"] == 2 and comps[1]["workload_comparable"] is True


@pytest.mark.unit
def test_review_findings_9_to_12_reconcile_counterexamples() -> None:
    """Counterexamples for review findings #9, #10, #11, and #12 in reconcile_mixed_trial."""
    long_contract = UsageContract.standard_synthetic(
        frames=40, price_per_million="1", padding_style="streaming"
    )
    short_contract = UsageContract.standard_synthetic(
        frames=0, price_per_million="1", padding_style="throughput"
    )
    day, month = "2026-12-26", "2026-12"
    owners = [("u-long", 101, "p-long"), ("u-short", 102, "p-short")]
    long_reqs = [
        {
            "id": "m2-L-w0-s1",
            "account": 0,
            "worker_index": 0,
            "phase": "window",
            "status": 200,
            "result": "ok",
            "finish_unix_us": 2_000_000,
            "frames_seen": 40,
            "expected_frames": 40,
            "saw_done": True,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 40,
        },
        {
            "id": "m2-L-w1-s1",
            "account": 0,
            "worker_index": 1,
            "phase": "window",
            "status": 200,
            "result": "ok",
            "finish_unix_us": 2_100_000,
            "frames_seen": 40,
            "expected_frames": 40,
            "saw_done": True,
            "saw_usage": True,
            "usage_prompt": 16,
            "usage_completion": 40,
        },
    ]
    short_reqs = [
        {
            "ID": "m2-S-0-0",
            "Account": 1,
            "WorkerIndex": 0,
            "Phase": "window",
            "Status": 200,
            "Result": "ok",
            "Finish": 2_050_000,
            "SawUsage": True,
            "UsagePrompt": 16,
            "UsageCompletion": 1,
        },
        {
            "ID": "m2-S-0-1",
            "Account": 1,
            "WorkerIndex": 1,
            "Phase": "window",
            "Status": 200,
            "Result": "ok",
            "Finish": 2_150_000,
            "SawUsage": True,
            "UsagePrompt": 16,
            "UsageCompletion": 1,
        },
    ]
    base_logs = [
        {
            "request_id": "srv-l0",
            "user_id": "u-long",
            "col_key_id": 101,
            "col_project_id": "p-long",
            "kid": "101",
            "project_id": "p-long",
            "client": "m2-L-w0-s1",
            "status_code": 200,
            "amount": 56,
            "prompt_tokens": 16,
            "completion_tokens": 40,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-l1",
            "user_id": "u-long",
            "col_key_id": 101,
            "col_project_id": "p-long",
            "kid": "101",
            "project_id": "p-long",
            "client": "m2-L-w1-s1",
            "status_code": 200,
            "amount": 56,
            "prompt_tokens": 16,
            "completion_tokens": 40,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-s0",
            "user_id": "u-short",
            "col_key_id": 102,
            "col_project_id": "p-short",
            "kid": "102",
            "project_id": "p-short",
            "client": "m2-S-0-0",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-s1",
            "user_id": "u-short",
            "col_key_id": 102,
            "col_project_id": "p-short",
            "kid": "102",
            "project_id": "p-short",
            "client": "m2-S-0-1",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
    ]
    base_samples = {
        "detail_enabled": True,
        "skip_log": False,
        "unattributed_charges": 0,
        "writes": {
            "srv-l0": 2_001_000,
            "srv-l1": 2_101_000,
            "srv-s0": 2_051_000,
            "srv-s1": 2_151_000,
        },
        "request_id_map": {
            "m2-L-w0-s1": ["srv-l0"],
            "m2-L-w1-s1": ["srv-l1"],
            "m2-S-0-0": ["srv-s0"],
            "m2-S-0-1": ["srv-s1"],
        },
        "charges": {
            "m2-L-w0-s1": [
                {
                    "user_id": "u-long",
                    "api_key_id": 101,
                    "project_id": "p-long",
                    "day": day,
                    "amount": 56,
                    "request_id": "srv-l0",
                }
            ],
            "m2-L-w1-s1": [
                {
                    "user_id": "u-long",
                    "api_key_id": 101,
                    "project_id": "p-long",
                    "day": day,
                    "amount": 56,
                    "request_id": "srv-l1",
                }
            ],
            "m2-S-0-0": [
                {
                    "user_id": "u-short",
                    "api_key_id": 102,
                    "project_id": "p-short",
                    "day": day,
                    "amount": 17,
                    "request_id": "srv-s0",
                }
            ],
            "m2-S-0-1": [
                {
                    "user_id": "u-short",
                    "api_key_id": 102,
                    "project_id": "p-short",
                    "day": day,
                    "amount": 17,
                    "request_id": "srv-s1",
                }
            ],
        },
        "busy": [],
        "cancelled": {},
        "per_worker": {"w0": {"pid": 1001}, "w1": {"pid": 1002}},
        "worker_attribution": {
            "write_worker_by_rid": {"srv-l0": "w0", "srv-l1": "w1", "srv-s0": "w0", "srv-s1": "w1"},
            "map_workers_by_cid": {
                "m2-L-w0-s1": ["w0"],
                "m2-L-w1-s1": ["w1"],
                "m2-S-0-0": ["w0"],
                "m2-S-0-1": ["w1"],
            },
            "charge_workers_by_cid": {
                "m2-L-w0-s1": ["w0"],
                "m2-L-w1-s1": ["w1"],
                "m2-S-0-0": ["w0"],
                "m2-S-0-1": ["w1"],
            },
            "busy_workers_by_cid": {},
            "cancel_workers_by_cid": {},
            "duplicate_worker_writes": [],
            "duplicate_worker_cancels": [],
            "expected_worker_ids": ["w0", "w1"],
        },
    }
    upstream = [
        {
            "seq": 1,
            "bench_id": "m2-L-w0-s1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "stream": True,
            "response_plan": "long",
            "target_ttft_ms": 200.0,
            "first_content_us": 200_000,
            "end_us": 1_200_000,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 40,
            "prompt_tokens": 16,
            "completion_tokens": 40,
            "usage_reported": True,
        },
        {
            "seq": 2,
            "bench_id": "m2-L-w1-s1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "stream": True,
            "response_plan": "long",
            "target_ttft_ms": 200.0,
            "first_content_us": 200_000,
            "end_us": 1_200_000,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 40,
            "prompt_tokens": 16,
            "completion_tokens": 40,
            "usage_reported": True,
        },
        {
            "seq": 3,
            "bench_id": "m2-S-0-0",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "stream": False,
            "response_plan": "short",
            "target_ttft_ms": 10.0,
            "first_content_us": 10_000,
            "end_us": 10_500,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 1,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "usage_reported": True,
        },
        {
            "seq": 4,
            "bench_id": "m2-S-0-1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "stream": False,
            "response_plan": "short",
            "target_ttft_ms": 10.0,
            "first_content_us": 10_000,
            "end_us": 10_500,
            "status": 200,
            "outcome": "ok",
            "frames_sent": 1,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "usage_reported": True,
        },
    ]
    after_c = {
        ("user", "u-long", day): (2, 112),
        ("key", "101", day): (2, 112),
        ("scope", "p-long", f"d:{day}"): (2, 112),
        ("scope", "p-long", f"m:{month}"): (2, 112),
        ("user", "u-short", day): (2, 34),
        ("key", "102", day): (2, 34),
        ("scope", "p-short", f"d:{day}"): (2, 34),
        ("scope", "p-short", f"m:{month}"): (2, 34),
    }

    # Finding #9: Cross-class duplicate server request_id (srv-s0 replaced by srv-l0 sharing 1 write ack).
    dup_logs = [
        {**r, "request_id": "srv-l0"} if r["request_id"] == "srv-s0" else r for r in base_logs
    ]
    dup_samples = {
        **base_samples,
        "writes": {k: v for k, v in base_samples["writes"].items() if k != "srv-s0"},
        "request_id_map": {**base_samples["request_id_map"], "m2-S-0-0": ["srv-l0"]},
        "charges": {
            **base_samples["charges"],
            "m2-S-0-0": [{**base_samples["charges"]["m2-S-0-0"][0], "request_id": "srv-l0"}],
        },
    }
    res_dup = reconcile_mixed_trial(
        long_requests=long_reqs,
        short_requests=short_reqs,
        logs=dup_logs,
        samples=dup_samples,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m2-L-",
        short_prefixes=("m2-S-", "m2-SW-"),
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=4),
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res_dup["accounted"] is False
    assert res_dup["issues"].get("duplicate_server_request_id", 0) >= 1
    assert res_dup["issues"].get("cross_class_server_request_id_collision", 0) >= 1

    # Finding #10: --request-probe light does NOT crash on int(None); preserves unknown worker execution state!
    light_samples = {
        "detail_enabled": False,
        "skip_log": False,
        "unattributed_charges": 0,
        "writes": {},
        "request_id_map": {},
        "charges": {},
        "busy": [],
        "cancelled": {},
        "per_worker": {"w0": {"pid": 1001}, "w1": {"pid": 1002}},
        "worker_attribution": {
            "write_worker_by_rid": {},
            "map_workers_by_cid": {},
            "charge_workers_by_cid": {},
            "busy_workers_by_cid": {},
            "cancel_workers_by_cid": {},
            "duplicate_worker_writes": [],
            "duplicate_worker_cancels": [],
            "expected_worker_ids": ["w0", "w1"],
        },
    }
    res_light = reconcile_mixed_trial(
        long_requests=long_reqs,
        short_requests=short_reqs,
        logs=base_logs,
        samples=light_samples,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m2-L-",
        short_prefixes=("m2-S-", "m2-SW-"),
        request_probe="light",
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=4),
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res_light["accounted"] is None
    assert res_light["worker_coverage"]["all_expected_active"] is None
    assert res_light["per_worker_evidence"]["w0"]["handled_requests"] is None

    # Finding #11: Empty ledgers_by_worker on billed workers triggers missing_active_ledger!
    empty_ledger_drain = {
        **_clean_drain_state(mock_total_requests=4),
        "ledgers": [],
        "ledgers_by_worker": {"w0": [], "w1": []},
    }
    res_no_ledger = reconcile_mixed_trial(
        long_requests=long_reqs,
        short_requests=short_reqs,
        logs=base_logs,
        samples=base_samples,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m2-L-",
        short_prefixes=("m2-S-", "m2-SW-"),
        upstream=upstream,
        drain_state=empty_ledger_drain,
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res_no_ledger["accounted"] is False
    assert res_no_ledger["issues"].get("missing_active_ledger", 0) >= 1

    # Finding #12: Shared-account mixed trial leaves per-class charged_micro_usd as None (not 146 each)
    # while combined charged_micro_usd == 146!
    shared_owners = [("u-shared", 201, "p-shared")]
    shared_long = [{**r, "account": 0} for r in long_reqs]
    shared_short = [{**r, "Account": 0} for r in short_reqs]
    shared_logs = [
        {
            **row,
            "user_id": "u-shared",
            "col_key_id": 201,
            "col_project_id": "p-shared",
            "kid": "201",
            "project_id": "p-shared",
        }
        for row in base_logs
    ]
    shared_charges = {
        cid: [
            {**e, "user_id": "u-shared", "api_key_id": 201, "project_id": "p-shared"}
            for e in entries
        ]
        for cid, entries in base_samples["charges"].items()
    }
    shared_after_c = {
        ("user", "u-shared", day): (4, 146),
        ("key", "201", day): (4, 146),
        ("scope", "p-shared", f"d:{day}"): (4, 146),
        ("scope", "p-shared", f"m:{month}"): (4, 146),
    }
    res_shared = reconcile_mixed_trial(
        long_requests=shared_long,
        short_requests=shared_short,
        logs=shared_logs,
        samples={**base_samples, "charges": shared_charges},
        owners=shared_owners,
        before_counters={},
        after_counters=shared_after_c,
        long_contract=long_contract,
        short_contract=short_contract,
        long_prefix="m2-L-",
        short_prefixes=("m2-S-", "m2-SW-"),
        upstream=upstream,
        drain_state=_clean_drain_state(mock_total_requests=4),
        long_target_ttft_ms=200.0,
        short_target_ttft_ms=10.0,
    )
    assert res_shared["accounted"] is True
    assert res_shared["counters_disjoint"] is False
    assert res_shared["long"]["charged_micro_usd"] is None
    assert res_shared["short"]["charged_micro_usd"] is None
    assert res_shared["long"]["key_delta_micro_usd"] is None
    assert res_shared["short"]["key_delta_micro_usd"] is None
    assert res_shared["expected_micro_usd"] == 146
    assert res_shared["charged_micro_usd"] == 146


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="Go toolchain required")
def test_review_findings_3_and_8_go_engine_tail_bucket_and_short_drain_timeout(
    tmp_path: Path,
) -> None:
    """Real Go mixed counterexamples for finding #3 (1s/1s/1s tail bucket) and #8 (short drainCtx)."""
    binary = compile_go_engine(tmp_path)
    with _running_mock(binary, tmp_path, ttft_ms=10.0, interval_ms=15.0, frames=6) as mock_url:
        # Finding #3: low:1s, overload:1s, recovery:1s emits 3 midpoint-attributed stage buckets incl. tail!
        out_rec = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mx3",
                "--ramp-sec",
                "0.0",
                "--duration-sec",
                "3.0",
                "--long-concurrency",
                "1",
                "--long-frames",
                "6",
                "--long-ttft-ms",
                "20",
                "--long-frame-interval-ms",
                "15",
                "--short-stages",
                "low:5:1,overload:15:1,recovery:5:1",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep_rec = json.loads(out_rec)
        assert rep_rec["valid_run"] is True, rep_rec["invalid_reasons"]
        tl_stages = [p["short_stage"] for p in rep_rec["timeline"]]
        assert "low" in tl_stages and "overload" in tl_stages and "recovery" in tl_stages
        assert "short_errors_sec" in rep_rec["timeline"][-1]
        assert rep_rec["timeline"][-1]["elapsed_s"] >= 2.9

        # Finding #8: short request bound to drainCtx (--drain-timeout-sec 0.1, --short-ttft-ms 800)!
        t0 = time.monotonic()
        out_dto = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mx8",
                "--ramp-sec",
                "0.0",
                "--duration-sec",
                "0.2",
                "--drain-timeout-sec",
                "0.1",
                "--long-concurrency",
                "0",
                "--short-rate",
                "5",
                "--short-ttft-ms",
                "800",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        elapsed_dto = time.monotonic() - t0
        rep_dto = json.loads(out_dto)
        assert rep_dto["valid_run"] is False
        assert rep_dto["short"]["drain_timed_out"] >= 1
        assert any("short:drain_timed_out" in r for r in rep_dto["invalid_reasons"])
        # Confirm it aborted cleanly near 0.3s (dur 0.2s + drain 0.1s) rather than waiting full 0.8s+!
        assert elapsed_dto < 0.75

        # V2 Finding #1: short streaming request receives frame 0 before T1, then stalls 2000ms before frame 1;
        # drainCtx (0.1s) MUST classify the body-read timeout as drain_timeout (not plain "read")!
        out_body_dto = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxv21",
                "--ramp-sec",
                "0.0",
                "--duration-sec",
                "1.0",
                "--drain-timeout-sec",
                "0.1",
                "--long-concurrency",
                "0",
                "--short-rate",
                "1",
                "--short-frames",
                "2",
                "--short-ttft-ms",
                "10",
                "--short-frame-interval-ms",
                "2000",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep_body_dto = json.loads(out_body_dto)
        assert rep_body_dto["valid_run"] is False
        assert rep_body_dto["short"]["drain_timed_out"] >= 1
        assert any("short:drain_timed_out" in r for r in rep_body_dto["invalid_reasons"])

        # V2 Finding #3: fractional-second stages (low:10:1,overload:60:1.6,recovery:10:0.4) MUST cut at
        # exact stage boundaries (2.6s, 3.0s) so recovery gets a dedicated non-empty timeline bucket!
        out_frac = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxv23",
                "--ramp-sec",
                "0.0",
                "--duration-sec",
                "3.0",
                "--long-concurrency",
                "1",
                "--long-frames",
                "6",
                "--long-ttft-ms",
                "20",
                "--long-frame-interval-ms",
                "15",
                "--short-stages",
                "low:10:1,overload:30:1.6,recovery:10:0.4",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep_frac = json.loads(out_frac)
        assert rep_frac["valid_run"] is True, rep_frac["invalid_reasons"]
        frac_rec_pts = [p for p in rep_frac["timeline"] if p["short_stage"] == "recovery"]
        assert len(frac_rec_pts) >= 1
        assert frac_rec_pts[0]["bucket_start_s"] == pytest.approx(2.6, abs=0.01)
        assert frac_rec_pts[-1]["elapsed_s"] == pytest.approx(3.0, abs=0.05)
        rec_frac_sum = compute_recovery_summary(
            per_stage=rep_frac["short"]["per_stage"],
            timeline=rep_frac["timeline"],
            long_interval_ms=15.0,
        )
        assert rec_frac_sum is not None and rec_frac_sum["recovery_buckets_checked"] >= 1

        # V3 Finding: sub-100ms final stage (low:10:1, overload:200:1.98, recovery:100:0.02, 5ms TTFT)
        # MUST attribute recovery events to the recovery bucket by exact microsecond event timestamp
        # (never alias onto overload or leave recovery bucket with 0 activity!).
        out_sub100 = subprocess.check_output(
            [
                str(binary),
                "mixed",
                "--url",
                mock_url,
                "--mock-url",
                mock_url,
                "--model",
                "bench-upstream",
                "--prefix",
                "mxv3sub",
                "--ramp-sec",
                "0.0",
                "--duration-sec",
                "3.0",
                "--long-concurrency",
                "1",
                "--long-frames",
                "6",
                "--long-ttft-ms",
                "20",
                "--long-frame-interval-ms",
                "15",
                "--short-stages",
                "low:10:1,overload:200:1.98,recovery:100:0.02",
                "--short-ttft-ms",
                "5",
                "--short-prompt-bytes",
                "256",
            ],
            text=True,
        )
        rep_sub = json.loads(out_sub100)
        assert rep_sub["valid_run"] is True, rep_sub["invalid_reasons"]
        sub_tl = rep_sub["timeline"]
        sub_rec_pts = [p for p in sub_tl if p["short_stage"] == "recovery"]
        assert len(sub_rec_pts) == 1
        rec_b = sub_rec_pts[0]
        assert rec_b["bucket_start_s"] == pytest.approx(2.98, abs=0.005)
        assert rec_b["elapsed_s"] == pytest.approx(3.0, abs=0.005)
        assert rec_b["short_scheduled_sec"] == 2
        assert rec_b["short_sent_sec"] == 2
        assert rec_b["short_ok_sec"] >= 1
        assert (rec_b["short_ok_sec"] + rec_b["short_errors_sec"] + rec_b["short_in_flight"]) >= 2
        # Exact event conservation across timeline buckets vs summary!
        assert sum(p["short_scheduled_sec"] for p in sub_tl) == rep_sub["short"]["scheduled"]
        assert sum(p["short_sent_sec"] for p in sub_tl) == rep_sub["short"]["sent_in_window"]
        assert sum(p["short_ok_sec"] for p in sub_tl) == rep_sub["short"]["completed_in_window"]


@pytest.mark.unit
def test_review_v2_findings_2_5_6_drain_timeout_nan_budgets_and_completions_comparability(
    tmp_path: Path,
) -> None:
    """Counterexamples for v2 findings #2 (drain timeout + abort compare), #5 (NaN/range budgets), and #6 (completions)."""
    from benchmark.mixed.run import _wait_cluster_drain

    # V2 Finding #2a: Valid worker identity snapshots with persistent non-zero qsize -> drain_timed_out=True
    # AND explicit non-empty drain_errs (never empty!).
    class _StuckQueueCluster:
        class _W:
            def __init__(self, wid: str, pid: int) -> None:
                self.worker_id = wid
                self.pid = pid

        def __init__(self) -> None:
            self.workers = [self._W("w0", 1111)]

        def expected_roster(self) -> list[dict[str, Any]]:
            return [
                {
                    "worker_id": "w0",
                    "pid": 1111,
                    "generation": 1,
                    "accounting_mode": "shared",
                    "config_version": "v1",
                }
            ]

        def progress_all(self, *, phase: str = "drain") -> tuple[Any, Any, float]:
            return (
                {
                    "w0": {
                        "worker": {
                            "worker_id": "w0",
                            "pid": 1111,
                            "generation": 1,
                            "accounting_mode": "shared",
                            "config_version": "v1",
                        },
                        "logs": {"finished": False, "queued": 5},
                        "reserved": 0,
                        "ledgers": [{"confirmed": True, "finished": True}],
                    }
                },
                {},
                1.0,
            )

        def telemetry_all(self) -> tuple[Any, Any, float]:
            return (
                {
                    "w0": {
                        "worker": {
                            "worker_id": "w0",
                            "pid": 1111,
                            "generation": 1,
                            "accounting_mode": "shared",
                            "config_version": "v1",
                        },
                        "log_queue": {"qsize": 5},
                        "db_pools": {"request_pool": {"in_use": 0}},
                        "upstream_http": {"acquired": 0},
                    }
                },
                {},
                1.0,
            )

    class _IdleMockHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"active_streams": 0, "in_flight": 0}).encode("utf-8"))

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _IdleMockHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        mock_url = f"http://127.0.0.1:{srv.server_address[1]}"
        _, _, _, _, timed_out, drain_errs = _wait_cluster_drain(
            _StuckQueueCluster(),  # type: ignore[arg-type]
            mock_url,
            expected_accounting_mode="shared",
            expected_config_version="v1",
            timeout_sec=0.12,
        )
    finally:
        srv.shutdown()
        srv.server_close()

    assert timed_out is True
    assert any("backend_drain_timed_out" in e and "logs_queued=5" in e for e in drain_errs)

    # V2 Finding #2b: Even if worker_validation_errors=[], audit backend_drain_timed_out makes valid=False,
    # and aborted run bundle fails overall verdict AND compare_runs!
    rss = {"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 4}
    t_drain_fail = build_mixed_trial_record(
        trial_id="c4-rps20-r1",
        repeat_index=1,
        role="grid",
        mixed_load=_sample_mixed_load(streams=4, rate=20),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit={
            "accounted": False,
            "issues": {"backend_drain_timed_out": 1},
            "missing_evidence": [],
        },
    )
    assert t_drain_fail["verdict"]["valid"] is False
    assert "audit:backend_drain_timed_out=1" in t_drain_fail["verdict"]["reasons"]

    spec = preset_run_spec("mixed-smoke")
    alloc = validate_run_spec(spec)
    cal = _sample_mixed_load(streams=2, rate=10)
    clean_audit = {
        "accounted": True,
        "issues": {},
        "missing_evidence": [],
        "long": {"accounted": True},
        "short": {"accounted": True},
    }
    t_ok_1 = build_mixed_trial_record(
        trial_id="c2-rps0-r1",
        repeat_index=1,
        role="single_long_control",
        mixed_load=_sample_mixed_load(streams=2, rate=0),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_ok_2 = build_mixed_trial_record(
        trial_id="c2-rps10-r1",
        repeat_index=1,
        role="grid",
        mixed_load=_sample_mixed_load(streams=2, rate=10),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    dir_full = tmp_path / "full_bundle"
    dir_abort = tmp_path / "aborted_bundle"
    write_run_bundle(
        dir_full,
        build_manifest(
            spec=spec,
            allocation=alloc,
            engine=_fake_engine_info(),
            database={"mode": "private-tmpfs", "io_available": False, "sampled_device": None},
            calibration=cal,
            git_info={"commit": "aaa", "full_sha": "aaa", "dirty": False},
        ),
        [t_ok_1, t_ok_2],
    )
    abort_doc = write_run_bundle(
        dir_abort,
        build_manifest(
            spec=spec,
            allocation=alloc,
            engine=_fake_engine_info(),
            database={"mode": "private-tmpfs", "io_available": False, "sampled_device": None},
            runtime={
                "abort_reason": "drain_timeout_after_trial:c2-rps0-r1",
                "aborted_remaining_trials": True,
            },
            calibration=cal,
            git_info={"commit": "bbb", "full_sha": "bbb", "dirty": False},
        ),
        [t_ok_1],
    )
    assert abort_doc["verdict"]["valid"] is False
    assert any("run_aborted:" in r for r in abort_doc["verdict"]["reasons"])
    cmp_abort = compare_runs(dir_full, dir_abort)
    assert cmp_abort["compatible"] is False
    assert any("abort_reason" in m["field"] for m in cmp_abort["mismatches"])

    # V2 Finding #5: CLI rejects nan/inf budgets; config rejects nan/<=0/ratio>1; report rejects nan budgets!
    with pytest.raises(SystemExit):
        parse_args_to_run_spec(
            ["--scenario", "mixed", "--long-itl-p99-budget-ms", "nan", "--plan-only"]
        )
    for bad_kw, match in [
        ({"long_itl_p99_budget_ms": float("nan")}, "finite number > 0"),
        ({"short_e2e_p99_budget_ms": 0.0}, "finite number > 0"),
        ({"short_goodput_ratio_budget": 1.5}, r"finite in \(0, 1\]"),
    ]:
        bad_spec = RunSpec(
            experiment=ExperimentSpec(scenario="mixed", ramp_sec=1.0, duration_sec=4.0),
            traffic=TrafficSpec(
                mixed=MixedSpec(
                    streams=(2,),
                    rates=(10,),
                    long_frames=20,
                    long_ttft_ms=20.0,
                    long_frame_interval_ms=20.0,
                    **bad_kw,  # type: ignore[arg-type]
                )
            ),
            data=DataSpec(db_mode="private-tmpfs", accounts=8),
        )
        with pytest.raises(ConfigError, match=match):
            validate_run_spec(bad_spec)

    t_nan_budget = build_mixed_trial_record(
        trial_id="c4-rps20-nan",
        repeat_index=1,
        role="grid",
        mixed_load=_sample_mixed_load(streams=4, rate=20),
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
        queue_depth_samples=[0, 0, 0],
        mixed_budgets={
            "long_itl_p99_budget_ms": float("nan"),
            "short_e2e_p99_budget_ms": float("nan"),
        },
    )
    assert t_nan_budget["verdict"]["target_pass"] is False
    assert any(r.startswith("invalid_budget:") for r in t_nan_budget["verdict"]["reasons"])

    # V2 Finding #6: Smooth vs burst MUST compare long window_completions (12 vs 8 -> incomparable!).
    s_load_comp = _sample_mixed_load(streams=4, rate=20, pattern="smooth")
    s_load_comp["long"]["window_completions_in_window"] = 12
    b_load_comp = _sample_mixed_load(streams=4, rate=20, pattern="burst")
    b_load_comp["long"]["window_completions_in_window"] = 8
    t_sc = build_mixed_trial_record(
        trial_id="c4-rps20-smooth-r1",
        repeat_index=1,
        role="smooth_compare",
        mixed_load=s_load_comp,
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    t_bc = build_mixed_trial_record(
        trial_id="c4-rps20-burst-r1",
        repeat_index=1,
        role="burst_compare",
        mixed_load=b_load_comp,
        telemetry=_sample_tel(),
        rss=rss,
        warmup_idle_rss_mb=100.0,
        audit=clean_audit,
    )
    sb_comp = build_smooth_burst_comparisons([t_sc, t_bc])
    assert len(sb_comp) == 1
    assert sb_comp[0]["workload_comparable"] is False
    assert sb_comp[0]["window_completions_diff_pct"] == pytest.approx(33.33, abs=0.05)
    assert any("window_completions_diff" in r for r in sb_comp[0]["incomparable_reasons"])

    # V3 Guard: recovery timeline bucket with zero short activity MUST NOT falsely report recovered=True!
    zero_act_stages = [
        {"name": "low", "target_rps": 10, "duration_sec": 1.0, "scheduled": 10, "ok": 10},
        {"name": "overload", "target_rps": 200, "duration_sec": 1.98, "scheduled": 396, "ok": 396},
        {"name": "recovery", "target_rps": 100, "duration_sec": 0.02, "scheduled": 2, "ok": 2},
    ]
    zero_act_tl = [
        {
            "bucket_start_s": 0.0,
            "elapsed_s": 1.0,
            "short_stage": "low",
            "short_in_flight": 1,
            "short_sent_sec": 10,
            "short_ok_sec": 10,
            "short_errors_sec": 0,
            "short_dropped_sec": 0,
            "long_max_silence_ms": 20.0,
        },
        {
            "bucket_start_s": 1.0,
            "elapsed_s": 2.98,
            "short_stage": "overload",
            "short_in_flight": 2,
            "short_sent_sec": 398,
            "short_ok_sec": 398,
            "short_errors_sec": 0,
            "short_dropped_sec": 0,
            "long_max_silence_ms": 20.0,
        },
        {
            "bucket_start_s": 2.98,
            "elapsed_s": 3.0,
            "short_stage": "recovery",
            "short_in_flight": 0,
            "short_sent_sec": 0,
            "short_ok_sec": 0,
            "short_errors_sec": 0,
            "short_dropped_sec": 0,
            "long_max_silence_ms": 20.0,
        },
    ]
    rec_zero = compute_recovery_summary(per_stage=zero_act_stages, timeline=zero_act_tl)
    assert rec_zero is not None and rec_zero["recovered"] is False
    assert "recovery_timeline_no_short_activity" in rec_zero["failure_reasons"]
