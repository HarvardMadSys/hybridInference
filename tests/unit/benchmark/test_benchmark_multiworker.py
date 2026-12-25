"""Unit and negative tests for multi-worker ports topology, aggregation, and contention checks."""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

from benchmark.cli import main as bench_cli_main, parse_args_to_run_spec, parse_args_to_run_specs
from benchmark.common.cluster import (
    RSS_SHARED_PAGES_NOTE,
    EngineInfo,
    aggregate_concurrent_peaks,
    aggregate_worker_telemetry,
    merge_piecewise_histograms,
    merge_worker_probe_samples,
    validate_worker_snapshots,
)
from benchmark.common.config import (
    ConfigError,
    CpuPlan,
    DataSpec,
    DeploymentSpec,
    ExperimentSpec,
    ObservabilitySpec,
    RunSpec,
    TrafficSpec,
    validate_cpu_plan,
    validate_run_spec,
)
from benchmark.common.contention import (
    compute_interval_overlap,
    evaluate_process_local_concurrency_case,
    evaluate_shared_budget_case,
)
from benchmark.common.gateway_runner import _LatencyHistogram
from benchmark.common.harness import compile_go_engine
from benchmark.common.reconcile import build_cluster_drain_state
from benchmark.common.report import (
    build_manifest,
    build_reproduce_command,
    build_streaming_trial_record,
    build_throughput_trial_record,
    write_run_bundle,
)
from benchmark.compare import compare_runs

if TYPE_CHECKING:
    from pathlib import Path


def _make_worker_telemetry(
    *,
    worker_id: str,
    pid: int,
    generation: int = 1,
    accounting_mode: str = "shared",
    config_version: str = "v1",
    cpu_pct: float = 25.0,
    user_sec: float = 1.0,
    sys_sec: float = 0.25,
    wall_sec: float = 5.0,
    lag_samples_ms: list[float] | None = None,
    pool_wait_samples_ms: list[float] | None = None,
    qsize: int = 0,
    dropped_window: int = 0,
    failed_window: int = 0,
    include_raw_hist: bool = True,
) -> dict[str, Any]:
    lag_h = _LatencyHistogram()
    for val in lag_samples_ms or [1.0]:
        lag_h.record(val)
    pw_h = _LatencyHistogram()
    for val in pool_wait_samples_ms or [0.5]:
        pw_h.record(val)
    tel: dict[str, Any] = {
        "worker": {
            "worker_id": worker_id,
            "pid": pid,
            "generation": generation,
            "config_version": config_version,
            "accounting_mode": accounting_mode,
            "ready_at_unix_ms": 1700000000000,
            "allowed_cpus": [0],
        },
        "runtime": {
            "event_loop_class": "uvloop.Loop",
            "configured_loop": "uvloop",
            "configured_http": "httptools",
            "gc_enabled": True,
        },
        "rusage": {
            "user_sec": user_sec,
            "sys_sec": sys_sec,
            "wall_sec": wall_sec,
            "cpu_percent": cpu_pct,
        },
        "event_loop_lag_ms": lag_h.summary(),
        "gc": {
            "enabled": True,
            "pause_ms_total": 1.0,
            "pause_ms_max": 0.5,
            "gen2": {"runs": 0, "pause_ms_max": 0.0},
        },
        "db_pools": {
            "request_pool": {"in_use": 0, "max_size": 4},
            "general_pool": {"in_use": 0, "max_size": 4},
            "peak_request_in_use": 2,
            "peak_general_in_use": 1,
            "database_busy_errors": 0,
            "request_pool_timings": {
                "acquire_wait_ms": pw_h.summary(),
                "hold_time_ms": pw_h.summary(),
                "sql_exec_ms": pw_h.summary(),
                "acquire_errors": 0,
            },
            "general_pool_timings": {
                "acquire_wait_ms": pw_h.summary(),
                "hold_time_ms": pw_h.summary(),
                "sql_exec_ms": pw_h.summary(),
                "acquire_errors": 0,
            },
        },
        "log_queue": {
            "qsize": qsize,
            "peak_qsize": qsize,
            "dropped_window": dropped_window,
            "failed_window": failed_window,
            "dropped_total": dropped_window,
            "failed_total": failed_window,
        },
        "upstream_http": {"acquired": 0, "peak_acquired": 2, "limit": 100},
    }
    if include_raw_hist:
        tel["event_loop_lag_histogram"] = lag_h.sparse_histogram()
        tel["db_pools"]["request_pool_timings"]["histograms"] = {
            "acquire_wait_ms": pw_h.sparse_histogram(),
            "hold_time_ms": pw_h.sparse_histogram(),
            "sql_exec_ms": pw_h.sparse_histogram(),
        }
        tel["db_pools"]["general_pool_timings"]["histograms"] = {
            "acquire_wait_ms": pw_h.sparse_histogram(),
            "hold_time_ms": pw_h.sparse_histogram(),
            "sql_exec_ms": pw_h.sparse_histogram(),
        }
    return tel


def _fake_engine_info() -> EngineInfo:
    from pathlib import Path

    return EngineInfo(
        mode="prebuilt",
        binary_path=Path("/tmp/gateway_bench_engine"),
        binary_sha256="a" * 64,
        build_version="test+1234",
        built_source_sha256="b" * 64,
        built_git_commit="abc1234",
        current_source_sha256="b" * 64,
        current_git_commit="abc1234",
        source_matches=True,
        go_version="go1.24.6",
        goos="linux",
        goarch="amd64",
    )


@pytest.mark.unit
def test_multiworker_config_topology_and_cpu_plan_validation(tmp_path: Path) -> None:
    """Validate ports topology, W>=1 CPU budgets, sweeps, and rejected invalid combinations."""
    plan = CpuPlan(gateway=(0, 2, 4, 6), load=(8, 10), mock=(12,), postgres=(14,))
    sibs = {c: f"{c},{c + 1}" for c in range(0, 32, 2)}

    # W=1 single and W=1 ports both validate cleanly; unused gateway cores stay unused.
    for topo in ("single", "ports"):
        spec = RunSpec(
            experiment=ExperimentSpec(scenario="streaming", duration_sec=5.0, ramp_sec=1.0),
            deployment=DeploymentSpec(workers=1, topology=topo, cpu_plan=plan),  # type: ignore[arg-type]
            data=DataSpec(db_mode="private-tmpfs", accounting_mode="shared"),
        )
        alloc = validate_run_spec(spec, allowed_cpus=tuple(range(32)), sibling_reader=sibs.get)
        assert alloc.active_roles["gateway"] == (0,)
        assert alloc.unused_gateway_cpus == (2, 4, 6)

    # W=2 ports allocates the first 2 gateway cores only.
    spec_w2 = RunSpec(
        experiment=ExperimentSpec(scenario="streaming", duration_sec=5.0, ramp_sec=1.0),
        deployment=DeploymentSpec(workers=2, topology="ports", cpu_plan=plan),
        data=DataSpec(db_mode="private-tmpfs", accounting_mode="shared"),
    )
    alloc_w2 = validate_run_spec(spec_w2, allowed_cpus=tuple(range(32)), sibling_reader=sibs.get)
    assert alloc_w2.active_roles["gateway"] == (0, 2)
    assert alloc_w2.unused_gateway_cpus == (4, 6)

    # Comma-separated worker sweep parses cleanly with --topology ports and --plan-only.
    specs, plan_only, run_cont = parse_args_to_run_specs(
        [
            "--scenario",
            "streaming",
            "--workers",
            "1,2",
            "--topology",
            "ports",
            "--accounting",
            "shared",
            "--concurrencies",
            "4",
            "--duration-sec",
            "5",
            "--output",
            str(tmp_path / "sweep"),
            "--plan-only",
        ]
    )
    assert plan_only is True
    assert run_cont is False
    assert [s.deployment.workers for s in specs] == [1, 2]
    assert specs[0].observability.output_dir == tmp_path / "sweep" / "w1"
    assert specs[1].observability.output_dir == tmp_path / "sweep" / "w2"

    # Rejections: W>1 without ports, proxy, duplicate workers, --cases with W>1,
    # --contention-checks with W=1, insufficient gateway CPUs, SMT sibling collision.
    for argv, match in [
        (["--scenario", "streaming", "--workers", "2", "--plan-only"], "requires topology='ports'"),
        (
            ["--scenario", "streaming", "--workers", "2", "--topology", "proxy", "--plan-only"],
            "not supported yet",
        ),
        (
            [
                "--scenario",
                "throughput",
                "--workers",
                "2",
                "--topology",
                "ports",
                "--cases",
                "--plan-only",
            ],
            "single-worker only",
        ),
    ]:
        bad_spec, _ = parse_args_to_run_spec(argv)
        with pytest.raises(ConfigError, match=match):
            validate_run_spec(bad_spec)

    with pytest.raises(ConfigError, match="duplicate"):
        parse_args_to_run_specs(
            ["--scenario", "streaming", "--workers", "2,2", "--topology", "ports", "--plan-only"]
        )

    assert (
        bench_cli_main(
            [
                "--scenario",
                "streaming",
                "--workers",
                "1",
                "--topology",
                "ports",
                "--contention-checks",
                "--plan-only",
            ]
        )
        == 2
    )

    with pytest.raises(ConfigError, match="fewer than workers=5"):
        validate_cpu_plan(
            plan,
            workers=5,
            db_mode="private-tmpfs",
            topology="ports",
            allowed_cpus=tuple(range(32)),
            sibling_reader=sibs.get,
        )

    smt_bad = CpuPlan(gateway=(0, 1), load=(4,), mock=(6,), postgres=(8,))
    with pytest.raises(ConfigError, match="SMT siblings"):
        validate_cpu_plan(
            smt_bad,
            workers=2,
            db_mode="private-tmpfs",
            topology="ports",
            allowed_cpus=tuple(range(32)),
            sibling_reader=lambda c: f"{c - (c % 2)},{c - (c % 2) + 1}",
        )


@pytest.mark.unit
def test_raw_histogram_merging_rejects_averaged_p99_counterexample() -> None:
    """Design Doc 9.1 counterexample: 1000x 1ms + 1x 500ms must yield ~1ms P99, never 250.5ms."""
    h_a = _LatencyHistogram()
    for _ in range(1000):
        h_a.record(1.0)
    h_b = _LatencyHistogram()
    h_b.record(500.0)

    merged = merge_piecewise_histograms(
        [h_a.sparse_histogram(), h_b.sparse_histogram()],
        fallback_summaries=[h_a.summary(), h_b.summary()],
    )
    assert merged["merged_from_raw_buckets"] is True
    assert merged["count"] == 1001
    # Nearest-rank 99th percentile of 1001 items is rank ceil(990.99)=991, which lies in the 1.0ms bucket.
    assert merged["p99"] == pytest.approx(1.05, abs=0.1)
    assert merged["p99"] != pytest.approx(250.5, abs=10.0)
    assert merged["max"] == pytest.approx(500.0, abs=0.01)

    # Without raw histograms, NEVER fabricate an averaged P99; emit None + worst_p99.
    summary_only = merge_piecewise_histograms(
        [None, None],
        fallback_summaries=[h_a.summary(), h_b.summary()],
    )
    assert summary_only["merged_from_raw_buckets"] is False
    assert summary_only["p99"] is None
    assert summary_only["worst_p99"] == pytest.approx(500.0, abs=0.5)
    assert summary_only["reason"] == "summary_only_no_merged_p99"


@pytest.mark.unit
def test_aligned_concurrent_peak_rejects_naive_sum_counterexample() -> None:
    """Design Doc 9.1 counterexample: non-simultaneous peaks of 10 must give cluster peak 10, not 20."""
    # Worker A peaks at t=2s (10), Worker B peaks at t=5s (10) while the other is 0.
    non_simultaneous = {
        "w0": [(1.0, 0), (2.0, 10), (3.0, 0), (5.0, 0)],
        "w1": [(1.0, 0), (2.0, 0), (3.0, 0), (5.0, 10)],
    }
    res = aggregate_concurrent_peaks(non_simultaneous, bucket_sec=1.0)
    assert res["cluster_peak"] == 10.0
    assert res["per_worker_peaks"] == {"w0": 10.0, "w1": 10.0}

    # Simultaneous overlap at t=3s (8 + 7 = 15) IS summed accurately.
    simultaneous = {
        "w0": [(2.0, 10), (3.0, 8), (5.0, 0)],
        "w1": [(2.0, 0), (3.0, 7), (5.0, 10)],
    }
    res_sim = aggregate_concurrent_peaks(simultaneous, bucket_sec=1.0)
    assert res_sim["cluster_peak"] == 15.0

    # Full telemetry aggregation uses aligned peaks and attaches RSS shared-pages caveat.
    t0 = _make_worker_telemetry(worker_id="w0", pid=1001, cpu_pct=40.0, lag_samples_ms=[1.0] * 1000)
    t1 = _make_worker_telemetry(worker_id="w1", pid=1002, cpu_pct=35.0, lag_samples_ms=[500.0])
    agg = aggregate_worker_telemetry(
        per_worker_telemetry={"w0": t0, "w1": t1},
        per_worker_rss_timelines={
            "w0": [(1.0, 120.0), (2.0, 150.0)],
            "w1": [(1.0, 110.0), (2.0, 140.0)],
        },
        per_worker_queue_timelines=non_simultaneous,
        per_worker_warmup_idle_rss={"w0": 100.0, "w1": 95.0},
    )
    assert agg["cluster"]["cluster_cpu_percent"] == 75.0
    assert agg["cluster"]["cluster_peak_log_qsize"] == 10
    assert agg["cluster"]["merged_event_loop_lag_ms"]["p99"] == pytest.approx(1.05, abs=0.1)
    assert agg["cluster"]["cluster_rss"]["peak_mb"] == 290.0
    assert agg["cluster"]["cluster_warmup_idle_rss_mb"] == 195.0
    assert agg["cluster"]["rss_shared_pages_note"] == RSS_SHARED_PAGES_NOTE


@pytest.mark.unit
def test_worker_snapshot_validation_catches_duplicate_pid_missing_wrong_gen_and_mode() -> None:
    """Duplicate PID, missing worker, generation mismatch, and accounting mismatch invalidate trials."""
    roster = [
        {
            "worker_id": "w0",
            "pid": 1001,
            "generation": 1,
            "accounting_mode": "shared",
            "config_version": "v1",
        },
        {
            "worker_id": "w1",
            "pid": 1002,
            "generation": 1,
            "accounting_mode": "shared",
            "config_version": "v1",
        },
    ]
    good_t0 = _make_worker_telemetry(
        worker_id="w0", pid=1001, generation=1, accounting_mode="shared"
    )
    good_t1 = _make_worker_telemetry(
        worker_id="w1", pid=1002, generation=1, accounting_mode="shared"
    )

    ok = validate_worker_snapshots(
        expected_workers=roster,
        snapshots_by_worker={"w0": good_t0, "w1": good_t1},
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert ok["valid"] is True
    assert ok["distinct_pids"] == [1001, 1002]

    # 1. Duplicate PID (same process answered both worker queries).
    dup_t1 = _make_worker_telemetry(
        worker_id="w1", pid=1001, generation=1, accounting_mode="shared"
    )
    v_dup = validate_worker_snapshots(
        expected_workers=roster,
        snapshots_by_worker={"w0": good_t0, "w1": dup_t1},
        expected_accounting_mode="shared",
    )
    assert v_dup["valid"] is False
    assert any("duplicate_worker_pid:1001" in r for r in v_dup["reasons"])

    # 2. Missing worker telemetry (w1 dropped).
    v_miss = validate_worker_snapshots(
        expected_workers=roster,
        snapshots_by_worker={"w0": good_t0},
        expected_accounting_mode="shared",
    )
    assert v_miss["valid"] is False
    assert "missing_worker_telemetry:w1" in v_miss["reasons"]

    # 3. Wrong generation (w1 restarted unexpectedly to gen=2).
    gen_t1 = _make_worker_telemetry(
        worker_id="w1", pid=1002, generation=2, accounting_mode="shared"
    )
    v_gen = validate_worker_snapshots(
        expected_workers=roster,
        snapshots_by_worker={"w0": good_t0, "w1": gen_t1},
        expected_accounting_mode="shared",
    )
    assert v_gen["valid"] is False
    assert any("worker_generation_mismatch:w1" in r for r in v_gen["reasons"])

    # 4. Wrong accounting mode (w0 running local when shared was expected).
    mode_t0 = _make_worker_telemetry(
        worker_id="w0", pid=1001, generation=1, accounting_mode="local"
    )
    v_mode = validate_worker_snapshots(
        expected_workers=roster,
        snapshots_by_worker={"w0": mode_t0, "w1": good_t1},
        expected_accounting_mode="shared",
    )
    assert v_mode["valid"] is False
    assert any("worker_accounting_mode_mismatch:w0" in r for r in v_mode["reasons"])

    # 5. Trial builders propagate these failures to verdict.valid=False & delivery_pass=False.
    stream_load = {
        "concurrency": 4,
        "avg_active_streams": 4.0,
        "exact_avg_active_streams": 4.0,
        "active_stream_seconds": 20.0,
        "peak_active_streams": 4,
        "delivered_frames_per_sec": 160.0,
        "target_frames_per_sec": 160.0,
        "duration_sec": 5.0,
        "measured_window_sec": 5.0,
        "measured_window_ns": 5_000_000_000,
        "active_stream_ns": 20_000_000_000,
        "window_frames": 800,
        "requests_started": 8,
        "window_requests_started": 8,
        "streams_completed": 8,
        "error_count": 0,
        "window_error_count": 0,
        "error_rate": 0.0,
        "window_error_rate": 0.0,
        "drain_timed_out": 0,
        "valid_run": True,
        "client_ttft_ms": {"count": 8, "p50": 5.0, "p95": 6.0, "p99": 7.0, "max": 8.0},
        "added_ttft_ms": {"count": 8, "p50": 3.0, "p95": 4.0, "p99": 5.0, "max": 6.0},
        "itl_ms": {"count": 792, "p50": 25.0, "p95": 26.0, "p99": 27.0, "max": 28.0},
        "integrity": {
            "missing_frames": 0,
            "duplicate_frames": 0,
            "out_of_order_frames": 0,
            "truncated_streams": 0,
            "stream_read_errors": 0,
        },
    }
    bad_stream_trial = build_streaming_trial_record(
        trial_id="c4-r1",
        repeat_index=1,
        load=stream_load,
        telemetry=good_t0,
        rss={
            "avg_mb": 120.0,
            "peak_mb": 130.0,
            "end_mb": 125.0,
            "all_peak_mb": 130.0,
            "steady_sample_count": 5,
            "sample_count": 5,
        },
        warmup_idle_rss_mb=100.0,
        workers_telemetry={"w0": good_t0, "w1": dup_t1},
        expected_workers=roster,
        expected_accounting_mode="shared",
    )
    assert bad_stream_trial["verdict"]["valid"] is False
    assert bad_stream_trial["verdict"]["delivery_pass"] is False
    assert any("duplicate_worker_pid:1001" in r for r in bad_stream_trial["verdict"]["reasons"])

    tp_raw = {
        "target": 20,
        "seconds": 5,
        "prefix": "run0",
        "load": {
            "scheduled": 100,
            "sent": 100,
            "ok": 100,
            "dropped": 0,
            "complete_rps": 20.0,
            "cohort_rps": 20.0,
            "goodput": 20.0,
            "added_ms": {"n": 100, "p50": 2.0, "p99": 5.0},
            "e2e_ms": {"n": 100, "p50": 12.0, "p99": 15.0},
            "paired_ok_count": 100,
            "unpaired_ok_count": 0,
            "measured_window_us": 5_000_000,
            "measured_window_sec": 5.0,
            "has_window_time_evidence": True,
        },
        "gateway": good_t0,
        "gateway_by_worker": {"w0": good_t0},  # w1 missing!
        "audit": {"accounted": True, "issues": {}, "missing_evidence": [], "rows": 100},
        "reservations": 0,
        "complete": True,
    }
    bad_tp_trial = build_throughput_trial_record(
        trial_id="rps20-r1",
        repeat_index=1,
        raw_report=tp_raw,
        warmup_idle_rss_mb=100.0,
        expected_workers=roster,
        expected_accounting_mode="shared",
    )
    assert bad_tp_trial["verdict"]["valid"] is False
    assert bad_tp_trial["verdict"]["delivery_pass"] is False
    assert "missing_worker_telemetry:w1" in bad_tp_trial["verdict"]["reasons"]


@pytest.mark.unit
def test_cluster_drain_state_and_probe_merge_preserve_single_shared_db() -> None:
    """Cluster probe merge & drain state sum worker counters while keeping shared DB count once."""
    roster = [
        {"worker_id": "w0", "pid": 2001, "generation": 1, "accounting_mode": "shared"},
        {"worker_id": "w1", "pid": 2002, "generation": 1, "accounting_mode": "shared"},
    ]
    s0 = {
        "worker_id": "w0",
        "pid": 2001,
        "generation": 1,
        "mode": "shared",
        "detail_enabled": True,
        "skip_log": False,
        "us": {"auth": [100, 120]},
        "writes": {"srv-0": 1000},
        "charges": {
            "c-0": [
                {
                    "user_id": "u0",
                    "api_key_id": 1,
                    "project_id": "p0",
                    "day": "2026-12-25",
                    "amount": 17,
                    "request_id": "srv-0",
                }
            ]
        },
        "unattributed_charges": 0,
        "request_id_map": {"c-0": ["srv-0"]},
        "timeline": [
            {
                "elapsed_ms": 1000,
                "persisted": 1,
                "scheduled": 1,
                "logs": {"queued": 3},
                "reserved": 0,
            }
        ],
        "busy": [],
        "cancelled": {},
    }
    s1 = {
        "worker_id": "w1",
        "pid": 2002,
        "generation": 1,
        "mode": "shared",
        "detail_enabled": True,
        "skip_log": False,
        "us": {"auth": [130]},
        "writes": {"srv-1": 1050},
        "charges": {
            "c-1": [
                {
                    "user_id": "u1",
                    "api_key_id": 2,
                    "project_id": "p1",
                    "day": "2026-12-25",
                    "amount": 17,
                    "request_id": "srv-1",
                }
            ]
        },
        "unattributed_charges": 0,
        "request_id_map": {"c-1": ["srv-1"]},
        "timeline": [
            {
                "elapsed_ms": 1000,
                "persisted": 1,
                "scheduled": 1,
                "logs": {"queued": 4},
                "reserved": 0,
            }
        ],
        "busy": [],
        "cancelled": {},
    }
    merged, errs = merge_worker_probe_samples(
        {"w0": s0, "w1": s1}, expected_workers=roster, expected_accounting_mode="shared"
    )
    assert errs == []
    assert set(merged["writes"]) == {"srv-0", "srv-1"}
    assert merged["timeline"][0]["logs"]["queued"] == 7  # simultaneous t=1s sum across w0 + w1
    assert merged["per_worker"]["w0"]["pid"] == 2001
    assert merged["per_worker"]["w1"]["pid"] == 2002

    # Missing worker in build_cluster_drain_state leaves aggregate fields None (never silently 0).
    t0 = _make_worker_telemetry(worker_id="w0", pid=2001)
    p0 = {
        "reserved": 0,
        "logs": {"finished": True},
        "ledgers": [{"finished": True, "confirmed": True}],
    }
    incomplete = build_cluster_drain_state(
        expected_worker_ids=["w0", "w1"],
        window_telemetry_by_worker={"w0": t0},
        post_drain_telemetry_by_worker={"w0": t0},
        progress_by_worker={"w0": p0},
        mock_stats={"active_streams": 0, "total_requests": 2},
        reservations_after=0,
    )
    assert incomplete["logs_finished"] is None
    assert incomplete["progress_reserved"] is None
    assert incomplete["upstream_http_acquired"] is None
    assert incomplete["reservations_after"] == 0  # single shared DB snapshot


@pytest.mark.unit
def test_contention_overlap_analyzer_and_evaluators_positive_and_negative() -> None:
    """Overlap analyzer and contention evaluators catch oversell, single-PID pinning, and slot leaks."""
    # Overlapping across 2 distinct PIDs.
    ev_cross_pid = [
        {"bench_id": "r0", "received_unix_us": 1000, "end_us": 3000},
        {"bench_id": "r1", "received_unix_us": 2000, "end_us": 3000},
        {"bench_id": "r2", "received_unix_us": 2500, "end_us": 3000},
    ]
    req_map_cross = {"r0": ("w0", 1001), "r1": ("w1", 1002), "r2": ("w0", 1001)}
    ov = compute_interval_overlap(ev_cross_pid, req_map_cross)
    assert ov["max_overlap_count"] == 3
    assert ov["max_overlap_distinct_pids"] == 2
    assert ov["admitted_distinct_pids"] == [1001, 1002]

    # Touching sequential intervals must NOT count as overlapping.
    ev_serial = [
        {"bench_id": "r0", "received_unix_us": 1000, "end_us": 1000},
        {"bench_id": "r1", "received_unix_us": 2000, "end_us": 1000},
    ]
    ov_serial = compute_interval_overlap(ev_serial, {"r0": ("w0", 1001), "r1": ("w1", 1002)})
    assert ov_serial["max_overlap_count"] == 1
    assert ov_serial["max_overlap_distinct_pids"] == 1

    # Single-PID pinning (same PID overlaps with itself, distinct PIDs == 1) MUST fail cross-PID check.
    ov_pinned = compute_interval_overlap(ev_cross_pid[:2], {"r0": ("w0", 1001), "r1": ("w0", 1001)})
    assert ov_pinned["max_overlap_count"] == 2
    assert ov_pinned["max_overlap_distinct_pids"] == 1

    # Shared budget: positive pass.
    replies_ok = [{"status": 200}] * 3 + [{"status": 429}] * 9
    reacq_ok = [{"worker_id": "w0", "status": 200}, {"worker_id": "w1", "status": 200}]
    res_ok = evaluate_shared_budget_case(
        name="user_daily_quota",
        accounting_mode="shared",
        expected_global_cap=3,
        limit_micro_usd=30_000,
        replies=replies_ok,
        overlap=ov,
        spent_delta_micro_usd=51,
        reservations_after=0,
        reacquire_results=reacq_ok,
        worker_count=2,
    )
    assert res_ok["passed"] is True
    assert res_ok["enforcement_scope"] == "global_shared_reservation"

    # Shared budget: killer negative — oversell (4 admitted > cap 3).
    res_oversell = evaluate_shared_budget_case(
        name="user_daily_quota",
        accounting_mode="shared",
        expected_global_cap=3,
        limit_micro_usd=30_000,
        replies=[{"status": 200}] * 4 + [{"status": 429}] * 8,
        overlap=ov,
        spent_delta_micro_usd=68,
        reservations_after=0,
        reacquire_results=reacq_ok,
        worker_count=2,
    )
    assert res_oversell["passed"] is False
    assert "budget_oversell_admissions" in res_oversell["issues"]

    # Shared budget: killer negative — single-PID pinning fails cross-PID overlap proof.
    res_pinned = evaluate_shared_budget_case(
        name="user_daily_quota",
        accounting_mode="shared",
        expected_global_cap=3,
        limit_micro_usd=30_000,
        replies=replies_ok,
        overlap=ov_pinned,
        spent_delta_micro_usd=51,
        reservations_after=0,
        reacquire_results=reacq_ok,
        worker_count=2,
    )
    assert res_pinned["passed"] is False
    assert "no_cross_pid_overlap" in res_pinned["issues"]

    # Local accounting explicitly reports process_local scope (never global).
    res_local = evaluate_shared_budget_case(
        name="user_daily_quota",
        accounting_mode="local",
        expected_global_cap=3,
        limit_micro_usd=30_000,
        replies=[{"status": 200}] * 6 + [{"status": 429}] * 6,
        overlap=ov,
        spent_delta_micro_usd=102,
        reservations_after=0,
        reacquire_results=reacq_ok,
        worker_count=2,
    )
    assert res_local["passed"] is True
    assert res_local["enforcement_scope"] == "process_local"
    assert res_local["expected_global_cap"] is None

    # Process-local concurrency cap: positive pass & failed re-acquire / cap breach.
    conc_replies = [
        {"worker_id": "w0", "status": 200},
        {"worker_id": "w0", "status": 200},
        {"worker_id": "w0", "status": 429},
        {"worker_id": "w1", "status": 200},
        {"worker_id": "w1", "status": 200},
        {"worker_id": "w1", "status": 429},
    ]
    c_ok = evaluate_process_local_concurrency_case(
        name="project_concurrency",
        dimension="project",
        per_worker_cap=2,
        replies=conc_replies,
        overlap=ov,
        reservations_after=0,
        reacquire_results=reacq_ok,
        expected_worker_ids=["w0", "w1"],
    )
    assert c_ok["passed"] is True
    assert c_ok["enforcement_scope"] == "process_local"

    c_leak = evaluate_process_local_concurrency_case(
        name="project_concurrency",
        dimension="project",
        per_worker_cap=2,
        replies=conc_replies,
        overlap=ov,
        reservations_after=0,
        reacquire_results=[{"worker_id": "w0", "status": 429}, {"worker_id": "w1", "status": 200}],
        expected_worker_ids=["w0", "w1"],
    )
    assert c_leak["passed"] is False
    assert "post_release_reacquire_failed" in c_leak["issues"]


@pytest.mark.unit
def test_compare_multiworker_scaling_efficiency_and_cluster_cpu(tmp_path: Path) -> None:
    """compare_runs sums cluster CPU across workers and reports scaling efficiency when allowed."""

    def _write_bundle(
        out: Path, *, workers: int, topology: str, fps: float, per_worker_cpu: float
    ) -> None:
        plan = CpuPlan(gateway=(0, 2), load=(4,), mock=(6,), postgres=(8,))
        spec = RunSpec(
            experiment=ExperimentSpec(scenario="streaming", duration_sec=5.0, ramp_sec=1.0),
            deployment=DeploymentSpec(workers=workers, topology=topology, cpu_plan=plan),  # type: ignore[arg-type]
            traffic=TrafficSpec(
                concurrencies=(4,),
                frames=10,
                ttft_ms=10.0,
                frame_interval_ms=20.0,
                skip_direct=True,
                skip_disconnect=True,
            ),
            data=DataSpec(db_mode="private-tmpfs", accounting_mode="shared"),
            observability=ObservabilitySpec(request_probe="detail", output_dir=out),
        )
        sibs = {c: f"{c},{c + 1}" for c in range(0, 16, 2)}
        alloc = validate_cpu_plan(
            plan,
            workers=workers,
            db_mode="private-tmpfs",
            topology=topology,
            allowed_cpus=tuple(range(16)),
            sibling_reader=sibs.get,
        )  # type: ignore[arg-type]
        roster = [
            {
                "worker_id": f"w{i}",
                "pid": 3000 + i,
                "generation": 1,
                "accounting_mode": "shared",
                "config_version": "v1",
            }
            for i in range(workers)
        ]
        tels = {
            f"w{i}": _make_worker_telemetry(
                worker_id=f"w{i}", pid=3000 + i, cpu_pct=per_worker_cpu, wall_sec=5.0
            )
            for i in range(workers)
        }
        load = {
            "concurrency": 4,
            "avg_active_streams": 4.0,
            "exact_avg_active_streams": 4.0,
            "active_stream_seconds": 20.0,
            "peak_active_streams": 4,
            "delivered_frames_per_sec": fps,
            "target_frames_per_sec": fps,
            "duration_sec": 5.0,
            "measured_window_sec": 5.0,
            "measured_window_ns": 5_000_000_000,
            "active_stream_ns": 20_000_000_000,
            "window_frames": int(fps * 5),
            "requests_started": 8,
            "window_requests_started": 8,
            "streams_completed": 8,
            "error_count": 0,
            "window_error_count": 0,
            "error_rate": 0.0,
            "window_error_rate": 0.0,
            "drain_timed_out": 0,
            "valid_run": True,
            "client_ttft_ms": {"count": 8, "p50": 5.0, "p95": 6.0, "p99": 7.0, "max": 8.0},
            "added_ttft_ms": {"count": 8, "p50": 3.0, "p95": 4.0, "p99": 5.0, "max": 6.0},
            "itl_ms": {"count": 72, "p50": 20.0, "p95": 21.0, "p99": 22.0, "max": 23.0},
            "integrity": {
                "missing_frames": 0,
                "duplicate_frames": 0,
                "out_of_order_frames": 0,
                "truncated_streams": 0,
                "stream_read_errors": 0,
            },
        }
        trial = build_streaming_trial_record(
            trial_id="c4-r1",
            repeat_index=1,
            load=load,
            telemetry=tels["w0"],
            rss={
                "avg_mb": 120.0,
                "peak_mb": 130.0,
                "end_mb": 125.0,
                "all_peak_mb": 130.0,
                "steady_sample_count": 5,
                "sample_count": 5,
            },
            warmup_idle_rss_mb=100.0 * workers,
            workers_telemetry=tels,
            expected_workers=roster,
            expected_accounting_mode="shared",
            audit={
                "accounted": True,
                "issues": {},
                "missing_evidence": [],
                "rows": 8,
                "expected_logs": 8,
            },
            request_probe="detail",
        )
        manifest = build_manifest(
            spec=spec,
            allocation=alloc,
            engine=_fake_engine_info(),
            database={"mode": "private-tmpfs", "durability": {"fsync": "on"}},
            runtime={
                "event_loop_class": "uvloop.Loop",
                "configured_http": "httptools",
                "gc_enabled": True,
            },
            workers_roster=roster,
        )
        write_run_bundle(out, manifest, [trial])

    w1_dir, w2_dir = tmp_path / "w1", tmp_path / "w2"
    _write_bundle(w1_dir, workers=1, topology="ports", fps=100.0, per_worker_cpu=50.0)
    _write_bundle(w2_dir, workers=2, topology="ports", fps=180.0, per_worker_cpu=45.0)

    # Default compare rejects differing worker counts.
    rejected = compare_runs(w1_dir, w2_dir)
    assert rejected["compatible"] is False
    assert any(m["field"] == "workers" for m in rejected["mismatches"])

    # Explicitly allowing workers & cpu_active_roles computes scaling efficiency and cluster CPU.
    allowed = compare_runs(
        w1_dir, w2_dir, allow_diff=frozenset({"git.commit", "workers", "cpu_active_roles"})
    )
    assert allowed["compatible"] is True
    assert allowed["scaling"]["efficiency_by_key"]["C=4"] == pytest.approx(0.9, abs=0.001)
    # Cluster CPU is 50% (W=1) vs 90% (2 * 45% for W=2), NOT 50% vs 45%.
    cpu_diff = allowed["pairs"][0]["metrics"]["cpu_percent"]
    assert cpu_diff["base"]["median"] == 50.0
    assert cpu_diff["candidate"]["median"] == 90.0
    assert cpu_diff["abs_diff"] == 40.0

    # Reproduce command preserves --workers 2 --topology ports --accounting shared.
    repro = build_reproduce_command(
        RunSpec(
            experiment=ExperimentSpec(scenario="streaming", duration_sec=5.0, ramp_sec=1.0),
            deployment=DeploymentSpec(workers=2, topology="ports"),
            data=DataSpec(accounting_mode="shared"),
        )
    )
    assert "--workers 2" in repro
    assert "--topology ports" in repro
    assert "--accounting shared" in repro


@pytest.mark.unit
def test_go_engine_multiworker_anti_aliasing_barrier_and_disconnect_reacquire(
    tmp_path: Path,
) -> None:
    """Live Go engine test: anti-aliased multi-target routing, mock barrier overlap, and disconnect re-acquire."""
    if shutil.which("go") is None:
        pytest.skip("go toolchain not installed")

    engine_bin = compile_go_engine(tmp_path)

    # Start Go mock with primary + secondary ports so we have TWO distinct loopback targets.
    addr_file = tmp_path / "mock.addr"
    sec_addr_file = tmp_path / "mock_sec.addr"
    mock_proc = subprocess.Popen(
        [
            str(engine_bin),
            "mock",
            "--addr",
            "127.0.0.1:0",
            "--addr-file",
            str(addr_file),
            "--secondary-addr",
            "127.0.0.1:0",
            "--secondary-addr-file",
            str(sec_addr_file),
            "--ttft-ms",
            "5",
            "--frame-interval-ms",
            "5",
            "--frames",
            "4",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    # Start two lightweight HTTP stub telemetry servers with distinct synthetic PIDs.
    def _make_tel_server(wid: str, fake_pid: int) -> tuple[ThreadingHTTPServer, str]:
        tel_payload = _make_worker_telemetry(worker_id=wid, pid=fake_pid, wall_sec=1.0)

        class _H(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.dumps({"ok": True, "worker": tel_payload["worker"]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                body = json.dumps(tel_payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args: Any) -> None:
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    tel_s0, tel_u0 = _make_tel_server("w0", 41001)
    tel_s1, tel_u1 = _make_tel_server("w1", 41002)

    try:
        deadline = time.monotonic() + 10.0
        while not (addr_file.exists() and sec_addr_file.exists()):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        u0 = f"http://{addr_file.read_text().strip()}"
        u1 = f"http://{sec_addr_file.read_text().strip()}"

        keys_path = tmp_path / "keys.txt"
        keys_path.write_text("k0\nk1\nk2\nk3\n", encoding="utf-8")

        # 1. Open-loop requests across W=2 targets with K=4 keys (gcd(2,4)=2):
        #    every account MUST hit BOTH workers (anti-aliasing)!
        meta_path = tmp_path / "req_meta.json"
        proc_req = subprocess.run(
            [
                str(engine_bin),
                "requests",
                "--urls",
                f"{u0},{u1}",
                "--model",
                "bench-upstream",
                "--keys",
                str(keys_path),
                "--prefix",
                "mwreq",
                "--rate",
                "16",
                "--seconds",
                "1",
                "--frames",
                "0",
                "--size",
                "128",
                "--meta-file",
                str(meta_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        rows = json.loads(proc_req.stdout)
        meta = json.loads(meta_path.read_text())
        assert len(rows) == 16
        assert all(r["Result"] == "ok" for r in rows)
        assert meta["per_worker_counts"] == {"w0": 8, "w1": 8}
        workers_per_account: dict[int, set[int]] = {}
        for r in rows:
            workers_per_account.setdefault(r["Account"], set()).add(r["WorkerIndex"])
        assert workers_per_account == {0: {0, 1}, 1: {0, 1}, 2: {0, 1}, 3: {0, 1}}

        # 2. Closed-loop load across W=2 targets + W=2 telemetry URLs:
        #    returns both workers' window_telemetry_by_worker and per_worker stats.
        records_path = tmp_path / "load_records.json"
        proc_load = subprocess.run(
            [
                str(engine_bin),
                "load",
                "--urls",
                f"{u0},{u1}",
                "--mock-url",
                u0,
                "--telemetry-urls",
                f"{tel_u0},{tel_u1}",
                "--model",
                "bench-upstream",
                "--keys-file",
                str(keys_path),
                "--prefix",
                "mwload",
                "--records-file",
                str(records_path),
                "--concurrency",
                "4",
                "--frames",
                "4",
                "--frame-interval-ms",
                "5",
                "--ramp-sec",
                "0",
                "--duration-sec",
                "1",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        ld = json.loads(proc_load.stdout)
        assert ld["valid_run"] is True
        assert set(ld["window_telemetry_by_worker"]) == {"w0", "w1"}
        assert ld["window_telemetry_by_worker"]["w0"]["worker"]["pid"] == 41001
        assert ld["window_telemetry_by_worker"]["w1"]["worker"]["pid"] == 41002
        assert ld["per_worker"]["w0"]["streams_completed"] > 0
        assert ld["per_worker"]["w1"]["streams_completed"] > 0
        recs = json.loads(records_path.read_text())
        assert {r["worker_index"] for r in recs} == {0, 1}

        # 3. Disconnect check across W=2 targets verifies upstream release AND same-account re-acquire per worker.
        proc_disc = subprocess.run(
            [
                str(engine_bin),
                "load",
                "--urls",
                f"{u0},{u1}",
                "--mock-url",
                u0,
                "--model",
                "bench-upstream",
                "--keys-file",
                str(keys_path),
                "--frames",
                "40",
                "--frame-interval-ms",
                "10",
                "--disconnect-count",
                "4",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        dc = json.loads(proc_disc.stdout)
        assert dc["upstream_released"] is True
        assert dc["reacquire_all_ok"] is True
        assert len(dc["reacquire_checks"]) == 2
        assert all(c["ok"] is True and c["status"] == 200 for c in dc["reacquire_checks"])

        # 4. Mock [barrier:...] + [hold_ms:...] enforces true simultaneous overlap at Mock.
        urllib.request.urlopen(
            urllib.request.Request(f"{u0}/__mock__/reset", method="POST"), timeout=5
        ).read()

        def _hit(idx: int, base_url: str) -> int:
            payload = json.dumps(
                {
                    "model": "bench-upstream",
                    "stream": False,
                    "messages": [
                        {
                            "role": "user",
                            "content": f"[bench_id:ov-{idx}][barrier:testb:2:1500][hold_ms:150] hi",
                        }
                    ],
                }
            ).encode()
            req = urllib.request.Request(
                f"{base_url}/v1/chat/completions",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
                return resp.status

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f0 = pool.submit(_hit, 0, u0)
            f1 = pool.submit(_hit, 1, u1)
            assert f0.result() == 200
            assert f1.result() == 200

        drained = json.loads(urllib.request.urlopen(f"{u0}/__mock__/drain", timeout=5).read())
        assert drained["peak_in_flight"] >= 2
        ov = compute_interval_overlap(
            drained["events"], {"ov-0": ("w0", 41001), "ov-1": ("w1", 41002)}
        )
        assert ov["max_overlap_count"] == 2
        assert ov["max_overlap_distinct_pids"] == 2
    finally:
        tel_s0.shutdown()
        tel_s1.shutdown()
        mock_proc.terminate()
        mock_proc.wait(timeout=5)
