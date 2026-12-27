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
    MultiRssPoller,
    aggregate_concurrent_peaks,
    aggregate_synchronized_peaks,
    aggregate_worker_telemetry,
    merge_piecewise_histograms,
    merge_worker_probe_samples,
    validate_post_drain_snapshot_progression,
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
    _wait_cluster_settled,
    audit_contention_wave,
    audit_disconnect_wave,
    compute_interval_overlap,
    estimate_disconnect_usage_and_cost,
    evaluate_disconnect_slot_release_case,
    evaluate_process_local_concurrency_case,
    evaluate_shared_budget_case,
    matches_expected_429,
    parse_429_reason,
)
from benchmark.common.database import managed_database
from benchmark.common.gateway_runner import _LatencyHistogram
from benchmark.common.harness import compile_go_engine
from benchmark.common.reconcile import UsageContract, build_cluster_drain_state, reconcile_trial
from benchmark.common.report import (
    build_manifest,
    build_reproduce_command,
    build_streaming_trial_record,
    build_throughput_trial_record,
    write_run_bundle,
)
from benchmark.compare import compare_runs
from benchmark.streaming.run import (
    _evaluate_trial as streaming_evaluate_trial,
    format_markdown_report as streaming_format_markdown_report,
)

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
    qsize: int | None = 0,
    dropped_window: int | None = 0,
    failed_window: int | None = 0,
    include_raw_hist: bool = True,
    reset_seq: int = 1,
    snapshot_seq: int | None = 1,
) -> dict[str, Any]:
    lag_h = _LatencyHistogram()
    for val in lag_samples_ms or [1.0]:
        lag_h.record(val)
    pw_h = _LatencyHistogram()
    for val in pool_wait_samples_ms or [0.5]:
        pw_h.record(val)
    worker_ident: dict[str, Any] = {
        "worker_id": worker_id,
        "pid": pid,
        "generation": generation,
        "config_version": config_version,
        "accounting_mode": accounting_mode,
        "ready_at_unix_ms": 1700000000000,
        "allowed_cpus": [0],
        "reset_seq": reset_seq,
    }
    if snapshot_seq is not None:
        worker_ident["snapshot_seq"] = snapshot_seq
    tel: dict[str, Any] = {
        "worker": worker_ident,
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

    for sweep in ("1,2", "2,1", "2,3,1"):
        args = [
            "--scenario",
            "streaming",
            "--workers",
            sweep,
            "--topology",
            "ports",
            "--contention-checks",
            "--plan-only",
        ]
        specs, _, requested = parse_args_to_run_specs(args)
        assert requested and bench_cli_main(args) == 0
        maximum = max(spec.deployment.workers for spec in specs)
        for spec in specs:
            expected = spec.deployment.workers == maximum
            assert spec.data.contention_checks is expected
            assert ("--contention-checks" in build_reproduce_command(spec)) is expected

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
    assert any("missing_worker_telemetry:w1" in r for r in bad_tp_trial["verdict"]["reasons"])
    assert "missing_worker_window_duration:w1" in bad_tp_trial["verdict"]["reasons"]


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

    # Shared budget: positive pass (exact 429 reason + consistent mock/admitted counts + settled).
    budget_429 = {"code": "budget_exceeded", "scope": "account", "window": "day"}
    replies_ok = [
        {"bench_id": "r0", "worker_id": "w0", "worker_pid": 1001, "status": 200},
        {"bench_id": "r1", "worker_id": "w1", "worker_pid": 1002, "status": 200},
        {"bench_id": "r2", "worker_id": "w0", "worker_pid": 1001, "status": 200},
    ] + [
        {
            "bench_id": f"c{i}",
            "worker_id": f"w{i % 2}",
            "worker_pid": 1001 + (i % 2),
            "status": 429,
            "parsed_429": budget_429,
        }
        for i in range(6)
    ]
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
        expected_429_scope="account",
        expected_worker_ids=["w0", "w1"],
    )
    assert res_ok["passed"] is True
    assert res_ok["enforcement_scope"] == "global_shared_reservation"

    # Shared budget: killer negative — wrong-reason 429 (concurrency 429 during budget test) MUST FAIL!
    wrong_429_replies = replies_ok[:3] + [
        {
            "bench_id": f"c{i}",
            "worker_id": f"w{i % 2}",
            "status": 429,
            "parsed_429": {"code": "concurrency_limit_exceeded", "scope": "user", "window": None},
        }
        for i in range(6)
    ]
    res_wrong_429 = evaluate_shared_budget_case(
        name="user_daily_quota",
        accounting_mode="shared",
        expected_global_cap=3,
        limit_micro_usd=30_000,
        replies=wrong_429_replies,
        overlap=ov,
        spent_delta_micro_usd=51,
        reservations_after=0,
        reacquire_results=reacq_ok,
        worker_count=2,
        expected_429_scope="account",
        expected_worker_ids=["w0", "w1"],
    )
    assert res_wrong_429["passed"] is False
    assert "wrong_429_reason" in res_wrong_429["issues"]

    # Shared budget: killer negative — settle timeout MUST FAIL (never ignored).
    res_unsettled = evaluate_shared_budget_case(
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
        expected_429_scope="account",
        settled_ok=False,
        expected_worker_ids=["w0", "w1"],
    )
    assert res_unsettled["passed"] is False
    assert "main_wave_settle_failed" in res_unsettled["issues"]

    # Shared budget: killer negative — oversell (4 admitted > cap 3).
    res_oversell = evaluate_shared_budget_case(
        name="user_daily_quota",
        accounting_mode="shared",
        expected_global_cap=3,
        limit_micro_usd=30_000,
        replies=[{"bench_id": f"r{i}", "worker_id": f"w{i % 2}", "status": 200} for i in range(4)]
        + [
            {
                "bench_id": f"c{i}",
                "worker_id": f"w{i % 2}",
                "status": 429,
                "parsed_429": budget_429,
            }
            for i in range(4)
        ],
        overlap=ov,
        spent_delta_micro_usd=68,
        reservations_after=0,
        reacquire_results=reacq_ok,
        worker_count=2,
        expected_429_scope="account",
        expected_worker_ids=["w0", "w1"],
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
        expected_429_scope="account",
        expected_worker_ids=["w0", "w1"],
    )
    assert res_pinned["passed"] is False
    assert "no_cross_pid_overlap" in res_pinned["issues"]

    # Local accounting explicitly reports process_local scope AND verifies per-PID cap + 429 + consistent mock events.
    ev_local = [
        {"bench_id": f"l{i}", "received_unix_us": 1000 + i * 100, "end_us": 3000} for i in range(6)
    ]
    req_map_local = {f"l{i}": (f"w{i // 3}", 1001 + (i // 3)) for i in range(6)}
    ov_local = compute_interval_overlap(ev_local, req_map_local)
    local_replies = [
        {"bench_id": f"l{i}", "worker_id": f"w{i // 3}", "status": 200} for i in range(6)
    ] + [
        {"bench_id": "lc0", "worker_id": "w0", "status": 429, "parsed_429": budget_429},
        {"bench_id": "lc1", "worker_id": "w1", "status": 429, "parsed_429": budget_429},
    ]
    res_local = evaluate_shared_budget_case(
        name="user_daily_quota",
        accounting_mode="local",
        expected_global_cap=3,
        limit_micro_usd=30_000,
        replies=local_replies,
        overlap=ov_local,
        spent_delta_micro_usd=102,
        reservations_after=0,
        reacquire_results=reacq_ok,
        worker_count=2,
        expected_429_scope="account",
        expected_worker_ids=["w0", "w1"],
    )
    assert res_local["passed"] is True
    assert res_local["enforcement_scope"] == "process_local"
    assert res_local["expected_global_cap"] is None

    # Local negative: only 1 admitted on w0 (0 on w1) MUST FAIL (old code passed on >= 1 200!).
    res_local_weak = evaluate_shared_budget_case(
        name="user_daily_quota",
        accounting_mode="local",
        expected_global_cap=3,
        limit_micro_usd=30_000,
        replies=[{"bench_id": "l0", "worker_id": "w0", "status": 200}],
        overlap=compute_interval_overlap(ev_local[:1], {"l0": ("w0", 1001)}),
        spent_delta_micro_usd=17,
        reservations_after=0,
        reacquire_results=reacq_ok,
        worker_count=2,
        expected_429_scope="account",
        expected_worker_ids=["w0", "w1"],
    )
    assert res_local_weak["passed"] is False
    assert "local_per_worker_admitted_mismatch:w1" in res_local_weak["issues"]

    # Process-local concurrency cap: consistent 4 Mock events for 4 admitted + exact project 429.
    proj_429 = {"code": "concurrency_limit_exceeded", "scope": "project", "window": None}
    ev_conc = [
        {"bench_id": f"pc{i}", "received_unix_us": 1000 + i * 100, "end_us": 3000} for i in range(4)
    ]
    ov_conc = compute_interval_overlap(
        ev_conc,
        {
            "pc0": ("w0", 1001),
            "pc1": ("w0", 1001),
            "pc2": ("w1", 1002),
            "pc3": ("w1", 1002),
        },
    )
    conc_replies = [
        {"bench_id": "pc0", "worker_id": "w0", "status": 200},
        {"bench_id": "pc1", "worker_id": "w0", "status": 200},
        {"bench_id": "pcx0", "worker_id": "w0", "status": 429, "parsed_429": proj_429},
        {"bench_id": "pc2", "worker_id": "w1", "status": 200},
        {"bench_id": "pc3", "worker_id": "w1", "status": 200},
        {"bench_id": "pcx1", "worker_id": "w1", "status": 429, "parsed_429": proj_429},
    ]
    c_ok = evaluate_process_local_concurrency_case(
        name="project_concurrency",
        dimension="project",
        per_worker_cap=2,
        replies=conc_replies,
        overlap=ov_conc,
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
        overlap=ov_conc,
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

    # Explicitly allowing workers & cpu_active_roles computes fixed-workload ratio without
    # fabricating sustainable capacity scaling efficiency on uncalibrated/non-boundary runs.
    allowed = compare_runs(
        w1_dir, w2_dir, allow_diff=frozenset({"git.commit", "workers", "cpu_active_roles"})
    )
    assert allowed["compatible"] is True
    assert allowed["scaling"]["comparison_kind"] == "fixed_workload_ratio_not_capacity_boundary"
    assert allowed["scaling"]["fixed_workload_throughput_ratio_by_key"]["C=4"] == pytest.approx(
        1.8, abs=0.001
    )
    assert allowed["scaling"]["sustainable_capacity_scaling_efficiency"] is None
    assert "uncalibrated_run" in allowed["scaling"]["capacity_boundary_unavailable_reason"]
    # Cluster CPU is 50% (W=1) vs 90% (2 * 45% for W=2), NOT 50% vs 45%.
    cpu_diff = allowed["pairs"][0]["metrics"]["cpu_percent"]
    assert cpu_diff["base"]["median"] == 50.0
    assert cpu_diff["candidate"]["median"] == 90.0
    assert cpu_diff["abs_diff"] == 40.0

    # Reproduce command preserves --workers 2 --topology ports --accounting shared --contention-checks.
    repro = build_reproduce_command(
        RunSpec(
            experiment=ExperimentSpec(scenario="streaming", duration_sec=5.0, ramp_sec=1.0),
            deployment=DeploymentSpec(workers=2, topology="ports"),
            data=DataSpec(accounting_mode="shared", contention_checks=True),
        )
    )
    assert "--workers 2" in repro
    assert "--topology ports" in repro
    assert "--accounting shared" in repro
    assert "--contention-checks" in repro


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


@pytest.mark.unit
def test_contention_wave_audit_429_parser_and_disconnect_slot_proof_negatives() -> None:
    """Items 1-3: official schema, strict 429 parsing, wave audit negatives, and cap=1 disconnect proof."""
    # Item 1 guard: contention.py must never reference non-existent users.quota_daily_cost_usd.
    from pathlib import Path

    cont_src = (
        Path(__file__).resolve().parents[3] / "benchmark" / "common" / "contention.py"
    ).read_text(encoding="utf-8")
    assert "UPDATE users SET" not in cont_src
    assert "update_user_fields" in cont_src
    assert "update_key_settings" in cont_src
    assert "get_auth_context_with_spend" in cont_src

    # Item 2: exact 429 JSON parsing.
    p_acct = parse_429_reason(
        json.dumps({"detail": {"code": "budget_exceeded", "scope": "account", "window": "day"}})
    )
    assert p_acct == {
        "code": "budget_exceeded",
        "scope": "account",
        "window": "day",
        "raw_valid_json": True,
    }
    p_proj = parse_429_reason(
        json.dumps({"detail": {"code": "budget_exceeded", "scope": "project", "window": "day"}})
    )
    assert p_proj["scope"] == "project"
    p_uconc = parse_429_reason(
        json.dumps({"detail": {"error": {"code": "concurrency_limit_exceeded", "limit": 2}}})
    )
    assert p_uconc == {
        "code": "concurrency_limit_exceeded",
        "scope": "user",
        "window": None,
        "raw_valid_json": True,
    }
    p_pconc = parse_429_reason(
        json.dumps(
            {
                "detail": {
                    "error": {"code": "concurrency_limit_exceeded", "scope": "project", "limit": 2}
                }
            }
        )
    )
    assert p_pconc["scope"] == "project"
    assert not matches_expected_429(
        {"status": 429, "parsed_429": p_uconc},
        expected_code="budget_exceeded",
        expected_scope="account",
        expected_window="day",
    )

    # Item 2: audit_contention_wave positive & killer negatives (zero charge, missing log,
    # rejected hitting upstream, wrong 429 reason, wrong worker PID).
    replies = [
        {"bench_id": "b0", "worker_id": "w0", "worker_pid": 1001, "status": 200},
        {
            "bench_id": "b1",
            "worker_id": "w1",
            "worker_pid": 1002,
            "status": 429,
            "parsed_429": p_acct,
        },
    ]
    mock_events = [
        {"bench_id": "b0", "status": 200, "outcome": "ok", "received_unix_us": 1000, "end_us": 100}
    ]
    logs = [
        {
            "request_id": "srv-0",
            "user_id": "u0",
            "kid": "1",
            "project_id": "p0",
            "client": "b0",
            "status_code": 200,
            "amount": 17,
        }
    ]
    samples = {
        "writes": {"srv-0": 2000},
        "request_id_map": {"b0": ["srv-0"]},
        "charges": {
            "b0": [
                {
                    "user_id": "u0",
                    "api_key_id": 1,
                    "project_id": "p0",
                    "amount": 17,
                    "worker_id": "w0",
                    "worker_pid": 1001,
                }
            ]
        },
        "worker_attribution": {
            "write_worker_by_rid": {"srv-0": "w0"},
            "map_workers_by_cid": {"b0": ["w0"]},
            "charge_workers_by_cid": {"b0": ["w0"]},
            "duplicate_worker_writes": [],
            "duplicate_worker_cancels": [],
        },
    }
    before_c: dict[tuple[str, ...], tuple[int, int]] = {}
    after_c = {
        ("user", "u0"): (1, 17),
        ("key", "1"): (1, 17),
        ("scope", "p0d:"): (1, 17),
        ("scope", "p0m:"): (1, 17),
    }
    entity_map = {"b0": ("u0", 1, "p0"), "b1": ("u0", 1, "p0")}

    ok_audit = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=logs,
        samples=samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert ok_audit["passed"] is True

    # Negative: zero charge on DB counters.
    zero_charge_audit = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=logs,
        samples=samples,
        before_counters=before_c,
        after_counters={},
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert zero_charge_audit["passed"] is False
    assert "user_counter_mismatch" in zero_charge_audit["issues"]

    # Negative: missing api_logs row.
    missing_log_audit = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=[],
        samples=samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert missing_log_audit["passed"] is False
    assert "admitted_missing_or_dup_log" in missing_log_audit["issues"]

    # Negative: rejected 429 actually hit Mock upstream!
    leaked_upstream_audit = audit_contention_wave(
        replies=replies,
        mock_events=[
            *mock_events,
            {
                "bench_id": "b1",
                "status": 200,
                "outcome": "ok",
                "received_unix_us": 1200,
                "end_us": 50,
            },
        ],
        logs=logs,
        samples=samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert leaked_upstream_audit["passed"] is False
    assert "rejected_reached_upstream" in leaked_upstream_audit["issues"]

    # Negative: extra unknown charge, unattributed_charges=1, extra write, dup rejection log,
    # col_key_id/col_project_id mismatch, and charge.request_id mismatch!
    extra_charge_samples = {
        **samples,
        "charges": {
            **samples["charges"],
            "ghost-bid": [
                {
                    "user_id": "u0",
                    "api_key_id": 1,
                    "project_id": "p0",
                    "amount": 17,
                    "worker_id": "w0",
                    "worker_pid": 1001,
                }
            ],
        },
    }
    res_extra_ch = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=logs,
        samples=extra_charge_samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert res_extra_ch["passed"] is False
    assert "unexpected_charge" in res_extra_ch["issues"]

    unattr_samples = {**samples, "unattributed_charges": 1}
    res_unattr = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=logs,
        samples=unattr_samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert res_unattr["passed"] is False
    assert "unattributed_charges" in res_unattr["issues"]

    extra_write_samples = {**samples, "writes": {**samples["writes"], "srv-ghost": 3000}}
    res_extra_w = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=logs,
        samples=extra_write_samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert res_extra_w["passed"] is False
    assert "unexpected_write" in res_extra_w["issues"]

    dup_rej_logs = [
        *logs,
        {
            "request_id": "srv-r1",
            "user_id": "u0",
            "col_key_id": 1,
            "col_project_id": "p0",
            "kid": "1",
            "project_id": "p0",
            "client": "b1",
            "status_code": 429,
            "amount": 0,
        },
        {
            "request_id": "srv-r2",
            "user_id": "u0",
            "col_key_id": 1,
            "col_project_id": "p0",
            "kid": "1",
            "project_id": "p0",
            "client": "b1",
            "status_code": 429,
            "amount": 0,
        },
    ]
    res_dup_rej = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=dup_rej_logs,
        samples=samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert res_dup_rej["passed"] is False
    assert "duplicate_rejection_log" in res_dup_rej["issues"]

    bad_col_logs = [{**logs[0], "col_key_id": 999, "col_project_id": "p0"}]
    res_bad_col = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=bad_col_logs,
        samples=samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert res_bad_col["passed"] is False
    assert "admitted_log_identity_mismatch" in res_bad_col["issues"]

    bad_ch_rid_samples = {
        **samples,
        "charges": {"b0": [{**samples["charges"]["b0"][0], "request_id": "srv-other"}]},
    }
    res_bad_rid = audit_contention_wave(
        replies=replies,
        mock_events=mock_events,
        logs=logs,
        samples=bad_ch_rid_samples,
        before_counters=before_c,
        after_counters=after_c,
        entity_by_bid=entity_map,
        expected_429_code="budget_exceeded",
        expected_429_scope="account",
        expected_429_window="day",
    )
    assert res_bad_rid["passed"] is False
    assert "admitted_charge_request_id_mismatch" in res_bad_rid["issues"]

    # Item 3: disconnect slot-release via REAL audit_disconnect_wave data path (no pre-filled bool).
    def _mk_disc_audit(
        wid: str, wpid: int, *, overrides: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        ov = overrides or {}
        hold_bid = f"hold-{wid}"
        blk_bid = f"blk-{wid}"
        rid = f"srv-disc-{wid}"
        prompt_text = f"[bench_id:{hold_bid}] disconnect cap1 slot test"
        chars_n = 24  # 3 synthetic frames of "[000000]" (8 chars each)
        exp_pt, exp_ct, exp_amt = estimate_disconnect_usage_and_cost(prompt_text, chars_n)
        mock_drained = ov.get(
            "mock_drained",
            {
                "active_streams": 0,
                "client_disconnects": 1,
                "events": [
                    {
                        "bench_id": hold_bid,
                        "stream": True,
                        "status": 200,
                        "outcome": "cancelled",
                        "frames_sent": 3,
                        "first_content_us": 4500,
                    }
                ],
            },
        )
        disc_logs = ov.get(
            "logs",
            [
                {
                    "request_id": rid,
                    "user_id": "u0",
                    "col_key_id": 1,
                    "col_project_id": "p0",
                    "kid": "1",
                    "project_id": "p0",
                    "client": hold_bid,
                    "status_code": 499,
                    "prompt_tokens": exp_pt,
                    "completion_tokens": exp_ct,
                    "amount": exp_amt,
                    "estimated": True,
                }
            ],
        )
        disc_samples = ov.get(
            "samples",
            {
                "writes": {rid: 1500},
                "request_id_map": {hold_bid: [rid]},
                "cancelled": {
                    hold_bid: {
                        "status": 499,
                        "estimated": True,
                        "usage": True,
                        "chars": chars_n,
                        "worker_id": wid,
                        "worker_pid": wpid,
                    }
                },
                "charges": {
                    hold_bid: [
                        {
                            "user_id": "u0",
                            "api_key_id": 1,
                            "project_id": "p0",
                            "request_id": rid,
                            "amount": exp_amt,
                            "worker_id": wid,
                            "worker_pid": wpid,
                        }
                    ]
                },
                "unattributed_charges": 0,
                "worker_attribution": {
                    "write_worker_by_rid": {rid: wid},
                    "map_workers_by_cid": {hold_bid: [wid]},
                    "charge_workers_by_cid": {hold_bid: [wid]},
                    "cancel_workers_by_cid": {hold_bid: [wid]},
                    "duplicate_worker_writes": [],
                    "duplicate_worker_cancels": [],
                },
            },
        )
        disc_after = ov.get(
            "after_counters",
            {
                ("user", "u0"): (1, exp_amt),
                ("key", "1"): (1, exp_amt),
                ("scope", "p0d:"): (1, exp_amt),
                ("scope", "p0m:"): (1, exp_amt),
            },
        )
        return audit_disconnect_wave(
            worker_id=wid,
            worker_pid=wpid,
            hold_bench_id=hold_bid,
            blocked_bench_id=blk_bid,
            entity=("u0", 1, "p0"),
            inflight_block_reply=ov.get(
                "inflight_block_reply",
                {"worker_id": wid, "worker_pid": wpid, "status": 429, "parsed_429": p_uconc},
            ),
            frames_before_cancel=2,
            mock_drained=mock_drained,
            logs=disc_logs,
            samples=disc_samples,
            before_counters={},
            after_counters=disc_after,
            reservations_after=ov.get("reservations_after", 0),
            settled_ok=ov.get("settled_ok", True),
            hold_prompt_content=prompt_text,
        )

    disc_a0 = _mk_disc_audit("w0", 1001)
    disc_a1 = _mk_disc_audit("w1", 1002)
    assert disc_a0["passed"] is True
    assert disc_a1["passed"] is True

    # Disconnect counterexamples: missing cancel evidence, wrong PID, wrong project, blocked side effect.
    assert (
        _mk_disc_audit(
            "w0",
            1001,
            overrides={
                "samples": {
                    "writes": {},
                    "request_id_map": {},
                    "cancelled": {},
                    "charges": {},
                    "worker_attribution": {},
                }
            },
        )["passed"]
        is False
    )
    bad_pid_s = {
        "writes": {"srv-disc-w0": 1500},
        "request_id_map": {"hold-w0": ["srv-disc-w0"]},
        "cancelled": {
            "hold-w0": {"status": 499, "estimated": True, "worker_id": "w0", "worker_pid": 9999}
        },
        "charges": {
            "hold-w0": [
                {
                    "user_id": "u0",
                    "api_key_id": 1,
                    "project_id": "p0",
                    "request_id": "srv-disc-w0",
                    "amount": 19,
                    "worker_id": "w0",
                    "worker_pid": 9999,
                }
            ]
        },
        "worker_attribution": {
            "write_worker_by_rid": {"srv-disc-w0": "w0"},
            "map_workers_by_cid": {"hold-w0": ["w0"]},
            "charge_workers_by_cid": {"hold-w0": ["w0"]},
            "cancel_workers_by_cid": {"hold-w0": ["w0"]},
        },
    }
    bad_pid_res = _mk_disc_audit("w0", 1001, overrides={"samples": bad_pid_s})
    assert bad_pid_res["passed"] is False
    assert "cancel_pid_mismatch" in bad_pid_res["issues"]
    assert "hold_charge_pid_mismatch" in bad_pid_res["issues"]

    bad_proj_after = {
        ("user", "u0"): (1, 19),
        ("key", "1"): (1, 19),
        ("scope", "pWRONGd:"): (1, 19),
        ("scope", "p0m:"): (1, 19),
    }
    bad_proj_res = _mk_disc_audit("w0", 1001, overrides={"after_counters": bad_proj_after})
    assert bad_proj_res["passed"] is False
    assert "scope_counter_mismatch" in bad_proj_res["issues"]

    blocked_upstream_res = _mk_disc_audit(
        "w0",
        1001,
        overrides={
            "mock_drained": {
                "active_streams": 0,
                "client_disconnects": 1,
                "events": [
                    {
                        "bench_id": "hold-w0",
                        "status": 200,
                        "outcome": "client_disconnect",
                        "frames_sent": 3,
                    },
                    {"bench_id": "blk-w0", "status": 200, "outcome": "ok", "frames_sent": 1},
                ],
            }
        },
    )
    assert blocked_upstream_res["passed"] is False
    assert "blocked_reached_upstream" in blocked_upstream_res["issues"]

    good_disc_w0 = {
        "worker_id": "w0",
        "worker_pid": 1001,
        "frames_before_cancel": 2,
        "inflight_block_reply": {
            "worker_id": "w0",
            "worker_pid": 1001,
            "status": 429,
            "parsed_429": p_uconc,
        },
        "inflight_block_upstream_events": 0,
        "inflight_block_charges": 0,
        "disconnect_settled_ok": True,
        "mock_disconnects": 1,
        "mock_active_after": 0,
        "disconnect_reservations_after": 0,
        "disconnect_audit": disc_a0,
        "reacquire_reply": {"status": 200},
        "reacquire_settled_ok": True,
        "reacquire_reservations_after": 0,
        "reacquire_audit": {"passed": True},
        "post_reacquire_probe_reply": {"status": 200},
        "post_reacquire_settled_ok": True,
        "post_reacquire_reservations_after": 0,
        "post_reacquire_audit": {"passed": True},
    }
    good_disc_w1 = {
        **good_disc_w0,
        "worker_id": "w1",
        "worker_pid": 1002,
        "inflight_block_reply": {
            "worker_id": "w1",
            "worker_pid": 1002,
            "status": 429,
            "parsed_429": p_uconc,
        },
        "disconnect_audit": disc_a1,
    }
    assert (
        evaluate_disconnect_slot_release_case(
            per_worker_results=[good_disc_w0, good_disc_w1], expected_worker_ids=["w0", "w1"]
        )["passed"]
        is True
    )

    # Pre-filled boolean without real disconnect_audit MUST NOT pass.
    bool_only = {k: v for k, v in good_disc_w1.items() if k != "disconnect_audit"}
    bool_only["disconnect_log_verified"] = True
    res_bool_only = evaluate_disconnect_slot_release_case(
        per_worker_results=[good_disc_w0, bool_only], expected_worker_ids=["w0", "w1"]
    )
    assert res_bool_only["passed"] is False
    assert "missing_disconnect_audit" in res_bool_only["issues"]["w1"]

    # Killer negative: disabled limiter lets in-flight challenger through with 200.
    disabled_cap = {**good_disc_w1, "inflight_block_reply": {"status": 200}}
    res_disabled = evaluate_disconnect_slot_release_case(
        per_worker_results=[good_disc_w0, disabled_cap], expected_worker_ids=["w0", "w1"]
    )
    assert res_disabled["passed"] is False
    assert any("inflight_cap1_not_enforced" in msg for msg in res_disabled["issues"]["w1"])

    # Killer negative: re-acquire leaked the cap=1 slot so post_reacquire probe gets 429.
    leaked_slot = {
        **good_disc_w1,
        "post_reacquire_probe_reply": {"status": 429, "parsed_429": p_uconc},
    }
    res_leaked = evaluate_disconnect_slot_release_case(
        per_worker_results=[good_disc_w0, leaked_slot], expected_worker_ids=["w0", "w1"]
    )
    assert res_leaked["passed"] is False
    assert any("post_reacquire_slot_leaked" in msg for msg in res_leaked["issues"]["w1"])


@pytest.mark.unit
def test_all_missing_telemetry_and_multistage_identity_and_window_drift(tmp_path: Path) -> None:
    """Items 5, 6, 7: all-missing telemetry never crashes; post-drain wrong PID and 58s/62s drift fail."""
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
    # Item 5: empty aggregation keeps complete schema (no KeyError).
    empty_agg = aggregate_worker_telemetry(
        per_worker_telemetry={}, expected_worker_ids=["w0", "w1"]
    )
    assert "cluster_rss" in empty_agg
    assert "cluster_warmup_idle_rss_mb" in empty_agg
    assert empty_agg["cluster"]["cluster_cpu_percent"] is None

    stream_load = {
        "concurrency": 4,
        "avg_active_streams": 4.0,
        "exact_avg_active_streams": 4.0,
        "active_stream_seconds": 240.0,
        "peak_active_streams": 4,
        "delivered_frames_per_sec": 160.0,
        "target_frames_per_sec": 160.0,
        "duration_sec": 60.0,
        "measured_window_sec": 60.0,
        "measured_window_ns": 60_000_000_000,
        "active_stream_ns": 240_000_000_000,
        "window_frames": 9600,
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
    # All workers missing telemetry -> valid=False, full bundle & summary.md render cleanly.
    all_miss_trial = build_streaming_trial_record(
        trial_id="c4-r1",
        repeat_index=1,
        load=stream_load,
        telemetry={},
        rss={},
        warmup_idle_rss_mb=None,
        configured_window_s=60.0,
        workers_telemetry={"w0": None, "w1": None},  # type: ignore[dict-item]
        expected_workers=roster,
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert all_miss_trial["verdict"]["valid"] is False
    assert any(
        "window:missing_worker_telemetry:w0" in r for r in all_miss_trial["verdict"]["reasons"]
    )
    assert any(
        "window:missing_worker_telemetry:w1" in r for r in all_miss_trial["verdict"]["reasons"]
    )
    spec = RunSpec(
        experiment=ExperimentSpec(scenario="streaming", duration_sec=60.0, ramp_sec=1.0),
        deployment=DeploymentSpec(workers=2, topology="ports"),
        traffic=TrafficSpec(concurrencies=(4,), skip_direct=True, skip_disconnect=True),
        data=DataSpec(accounting_mode="shared"),
    )
    manifest = build_manifest(
        spec=spec,
        allocation=validate_run_spec(spec),
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
        workers_roster=roster,
    )
    bundle = write_run_bundle(tmp_path / "all_miss", manifest, [all_miss_trial])
    assert bundle["verdict"]["valid"] is False
    assert "null" in (tmp_path / "all_miss" / "summary.md").read_text(encoding="utf-8")

    # Item 6: w1 post-drain returning w0's PID MUST fail even if window telemetry was clean!
    t0_ok = _make_worker_telemetry(worker_id="w0", pid=1001, wall_sec=60.0)
    t1_ok = _make_worker_telemetry(worker_id="w1", pid=1002, wall_sec=60.0)
    t0_ok["worker"]["reset_seq"] = 1
    t1_ok["worker"]["reset_seq"] = 1
    post_bad_w1 = _make_worker_telemetry(worker_id="w0", pid=1001, wall_sec=60.0)
    post_bad_w1["worker"]["reset_seq"] = 1
    bad_post = build_streaming_trial_record(
        trial_id="c4-r1",
        repeat_index=1,
        load=stream_load,
        telemetry=t0_ok,
        rss={"avg_mb": 120.0, "peak_mb": 130.0, "end_mb": 125.0, "steady_sample_count": 5},
        warmup_idle_rss_mb=100.0,
        configured_window_s=60.0,
        workers_telemetry={"w0": t0_ok, "w1": t1_ok},
        post_drain_workers_telemetry={"w0": t0_ok, "w1": post_bad_w1},
        expected_reset_seqs={"w0": 1, "w1": 1},
        expected_workers=roster,
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert bad_post["verdict"]["valid"] is False
    assert any("post_drain:worker_pid_mismatch:w1" in r for r in bad_post["verdict"]["reasons"])

    # Item 7: 58s / 62s averages to 60.0s, MUST STILL BE REJECTED!
    t0_58 = _make_worker_telemetry(worker_id="w0", pid=1001, wall_sec=58.0)
    t1_62 = _make_worker_telemetry(worker_id="w1", pid=1002, wall_sec=62.0)
    drift_trial = build_streaming_trial_record(
        trial_id="c4-r1",
        repeat_index=1,
        load=stream_load,
        telemetry=t0_58,
        rss={"avg_mb": 120.0, "peak_mb": 130.0, "end_mb": 125.0, "steady_sample_count": 5},
        warmup_idle_rss_mb=100.0,
        configured_window_s=60.0,
        workers_telemetry={"w0": t0_58, "w1": t1_62},
        expected_workers=roster,
        expected_accounting_mode="shared",
        expected_config_version="v1",
        telemetry_barrier_skew_ms=900.0,
    )
    assert drift_trial["verdict"]["valid"] is False
    assert any("window_duration_drift_worker_w0" in r for r in drift_trial["verdict"]["reasons"])
    assert any("window_duration_drift_worker_w1" in r for r in drift_trial["verdict"]["reasons"])
    assert any("worker_window_spread" in r for r in drift_trial["verdict"]["reasons"])
    assert any("telemetry_barrier_skew" in r for r in drift_trial["verdict"]["reasons"])


@pytest.mark.unit
def test_synchronized_peaks_no_intra_bucket_sum_no_zero_fill_and_rss_bounds() -> None:
    """Items 8 & 15: staggered intra-second spikes do not sum; missing worker is not zero-filled; RSS end/all_peak match harness."""
    # Item 8a: Intra-second staggered spikes at t=1.1s (w0=10) and t=1.8s (w1=10) must NEVER sum to 20!
    staggered = {
        "w0": [(1.1, 10.0), (1.8, 0.0)],
        "w1": [(1.1, 0.0), (1.8, 10.0)],
    }
    res_stag = aggregate_concurrent_peaks(
        staggered, bucket_sec=1.0, expected_worker_ids=["w0", "w1"]
    )
    assert res_stag["cluster_peak"] == 10.0

    # Item 8b: Missing worker at every tick must NEVER zero-fill -> cluster_peak is None.
    res_missing = aggregate_synchronized_peaks(
        [(1.0, {"w0": 10.0, "w1": None}), (2.0, {"w0": 8.0, "w1": None})],
        expected_worker_ids=["w0", "w1"],
    )
    assert res_missing["cluster_peak"] is None
    assert res_missing["reason"] == "no_synchronized_complete_samples"
    assert res_missing["per_worker_peaks"] == {"w0": 10.0, "w1": None}

    # Item 8c: Independent per-worker DB pool peaks are NOT summed when W > 1.
    t0 = _make_worker_telemetry(worker_id="w0", pid=1001)
    t1 = _make_worker_telemetry(worker_id="w1", pid=1002)
    agg = aggregate_worker_telemetry(
        per_worker_telemetry={"w0": t0, "w1": t1},
        expected_worker_ids=["w0", "w1"],
    )
    assert agg["combined_telemetry"]["db_pools"]["peak_request_in_use"] is None
    assert agg["combined_telemetry"]["db_pools"]["per_worker_peak_request_in_use"] == {
        "w0": 2,
        "w1": 2,
    }

    # Item 8d: MultiRssPoller respects configurable sample_interval_sec.
    mp = MultiRssPoller({"w0": 1}, interval_sec=0.1)
    assert mp._interval == pytest.approx(0.1)

    # Item 15: Warmup peak 1000 (t=0.5), steady 200 (t=2..4), drain end 400 (t=6) with window [1, 5].
    sync_rss = [
        (0.5, {"w0": 500.0, "w1": 500.0}),  # warmup spike = 1000
        (2.0, {"w0": 100.0, "w1": 100.0}),  # steady = 200
        (4.0, {"w0": 100.0, "w1": 100.0}),  # steady = 200
        (6.0, {"w0": 200.0, "w1": 200.0}),  # drain end = 400
    ]
    agg_rss = aggregate_worker_telemetry(
        per_worker_telemetry={"w0": t0, "w1": t1},
        synchronized_rss_snapshots=sync_rss,
        expected_worker_ids=["w0", "w1"],
        win_start=1.0,
        win_end=5.0,
    )["cluster_rss"]
    assert agg_rss["avg_mb"] == 200.0
    assert agg_rss["peak_mb"] == 200.0
    assert agg_rss["all_peak_mb"] == 1000.0
    assert agg_rss["end_mb"] == 400.0


@pytest.mark.unit
def test_reconcile_real_pid_attribution_duplicate_writes_and_phase_timeline() -> None:
    """Items 9, 10, 16: per-PID execution proof, split-brain/duplicate writes fail accounted, drain never overwrites steady."""
    roster = [
        {"worker_id": "w0", "pid": 2001, "generation": 1, "accounting_mode": "shared"},
        {"worker_id": "w1", "pid": 2002, "generation": 1, "accounting_mode": "shared"},
    ]
    contract = UsageContract.standard_synthetic(
        frames=0, price_per_million="1", store_full_content=False
    )
    owners = [("u0", 1, "p0"), ("u1", 2, "p1")]
    reqs = [
        {"ID": "r0", "Account": 0, "Result": "ok", "Status": 200, "Finish": 1000, "WorkerIndex": 0},
        {"ID": "r1", "Account": 1, "Result": "ok", "Status": 200, "Finish": 1100, "WorkerIndex": 1},
    ]
    logs = [
        {
            "request_id": "srv-0",
            "user_id": "u0",
            "col_key_id": 1,
            "col_project_id": "p0",
            "kid": "1",
            "project_id": "p0",
            "client": "r0",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
        {
            "request_id": "srv-1",
            "user_id": "u1",
            "col_key_id": 2,
            "col_project_id": "p1",
            "kid": "2",
            "project_id": "p1",
            "client": "r1",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
        },
    ]
    upstream = [
        {
            "bench_id": "r0",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "status": 200,
            "outcome": "ok",
            "usage_reported": True,
            "prompt_tokens": 16,
            "completion_tokens": 1,
        },
        {
            "bench_id": "r1",
            "endpoint_alias": "primary",
            "attempt_seq": 1,
            "status": 200,
            "outcome": "ok",
            "usage_reported": True,
            "prompt_tokens": 16,
            "completion_tokens": 1,
        },
    ]
    after_c = {
        ("user", "u0"): (1, 17),
        ("key", "1"): (1, 17),
        ("scope", "p0d:"): (1, 17),
        ("scope", "p0m:"): (1, 17),
        ("user", "u1"): (1, 17),
        ("key", "2"): (1, 17),
        ("scope", "p1d:"): (1, 17),
        ("scope", "p1m:"): (1, 17),
    }

    # Item 10: steady point at 2950ms (queued=25) + drain point at 3080ms (queued=0) stay distinct!
    def _mk_sample(
        wid: str, pid: int, cid: str | None, rid: str | None, uid: str, kid: int, proj: str
    ) -> dict[str, Any]:
        return {
            "worker_id": wid,
            "pid": pid,
            "generation": 1,
            "mode": "shared",
            "detail_enabled": True,
            "skip_log": False,
            "us": {},
            "writes": {rid: 1200} if rid else {},
            "request_id_map": {cid: [rid]} if cid and rid else {},
            "charges": {
                cid: [
                    {
                        "user_id": uid,
                        "api_key_id": kid,
                        "project_id": proj,
                        "day": "2026-12-25",
                        "amount": 17,
                        "request_id": rid,
                    }
                ]
            }
            if cid
            else {},
            "unattributed_charges": 0,
            "timeline": [
                {
                    "elapsed_ms": 2950,
                    "phase": "steady",
                    "persisted": 1,
                    "scheduled": 1,
                    "logs": {"queued": 25},
                    "reserved": 0,
                },
                {
                    "elapsed_ms": 3080,
                    "phase": "drain",
                    "persisted": 1,
                    "scheduled": 1,
                    "logs": {"queued": 0},
                    "reserved": 0,
                },
            ],
            "busy": [],
            "cancelled": {},
        }

    s0 = _mk_sample("w0", 2001, "r0", "srv-0", "u0", 1, "p0")
    s1 = _mk_sample("w1", 2002, "r1", "srv-1", "u1", 2, "p1")
    merged_ok, errs_ok = merge_worker_probe_samples(
        {"w0": s0, "w1": s1},
        expected_workers=roster,
        expected_accounting_mode="shared",
        window_ms=3000.0,
    )
    assert errs_ok == []
    assert len(merged_ok["timeline"]) == 2
    assert merged_ok["timeline"][0]["phase"] == "steady"
    assert merged_ok["timeline"][0]["logs"]["queued"] == 50  # 25 + 25 NOT overwritten by drain!
    assert merged_ok["timeline"][1]["phase"] == "drain"
    assert merged_ok["timeline"][1]["logs"]["queued"] == 0

    rec_ok = reconcile_trial(
        requests=reqs,
        logs=logs,
        samples=merged_ok,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        contract=contract,
        request_probe="detail",
        upstream=upstream,
        require_drain_evidence=False,
    )
    assert rec_ok["accounted"] is True
    assert rec_ok["worker_coverage"]["all_expected_active"] is True
    assert rec_ok["per_worker_evidence"]["w0"]["writes"] == 1
    assert rec_ok["per_worker_evidence"]["w1"]["writes"] == 1

    # Item 9 negative 1: ALL requests actually ran on w0 while Go planned r1 on w1 -> accounted=False!
    s0_all = _mk_sample("w0", 2001, "r0", "srv-0", "u0", 1, "p0")
    s0_all["writes"]["srv-1"] = 1250
    s0_all["request_id_map"]["r1"] = ["srv-1"]
    s0_all["charges"]["r1"] = s1["charges"]["r1"]
    s1_empty = _mk_sample("w1", 2002, None, None, "u1", 2, "p1")
    merged_pinned, _ = merge_worker_probe_samples(
        {"w0": s0_all, "w1": s1_empty}, expected_workers=roster, expected_accounting_mode="shared"
    )
    rec_pinned = reconcile_trial(
        requests=reqs,
        logs=logs,
        samples=merged_pinned,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        contract=contract,
        request_probe="detail",
        upstream=upstream,
        require_drain_evidence=False,
    )
    assert rec_pinned["accounted"] is False
    assert "worker_attribution_mismatch" in rec_pinned["issues"]
    assert "planned_worker_unobserved" in rec_pinned["issues"]
    assert rec_pinned["worker_coverage"]["idle_workers"] == ["w1"]

    # Item 9 negative 2: Split-brain — w0 wrote srv-0, w1 charged r0 -> accounted=False!
    s0_split = _mk_sample("w0", 2001, "r0", "srv-0", "u0", 1, "p0")
    s1_split = _mk_sample("w1", 2002, "r1", "srv-1", "u1", 2, "p1")
    s1_split["charges"]["r0"] = s0_split["charges"].pop("r0")
    merged_split, _ = merge_worker_probe_samples(
        {"w0": s0_split, "w1": s1_split}, expected_workers=roster, expected_accounting_mode="shared"
    )
    rec_split = reconcile_trial(
        requests=reqs,
        logs=logs,
        samples=merged_split,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        contract=contract,
        request_probe="detail",
        upstream=upstream,
        require_drain_evidence=False,
    )
    assert rec_split["accounted"] is False
    assert "cross_worker_attribution_mismatch" in rec_split["issues"]

    # Item 16: Duplicate write across w0 & w1 for same request_id MUST set accounted=False!
    s1_dup = _mk_sample("w1", 2002, "r1", "srv-1", "u1", 2, "p1")
    s1_dup["writes"]["srv-0"] = 1205
    merged_dup, errs_dup = merge_worker_probe_samples(
        {"w0": s0, "w1": s1_dup}, expected_workers=roster, expected_accounting_mode="shared"
    )
    assert any("duplicate_worker_write:srv-0" in e for e in errs_dup)
    rec_dup = reconcile_trial(
        requests=reqs,
        logs=logs,
        samples=merged_dup,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        contract=contract,
        request_probe="detail",
        upstream=upstream,
        require_drain_evidence=False,
    )
    assert rec_dup["accounted"] is False
    assert "duplicate_worker_write" in rec_dup["issues"]


@pytest.mark.unit
def test_invalid_raw_histogram_degraded_none_full_report_and_item17_polish(tmp_path: Path) -> None:
    """Items 14 & 17: bad histograms rejected (no fabricated 0), p99=None renders cleanly, CPU hint & contention verdict work."""
    # Item 14a: corrupted raw histograms (bad unit, valid-shaped list count mismatch, missing max_ms).
    bad_unit = {
        "version": "piecewise-v1",
        "unit": "us",
        "count": 1,
        "max_ms": 1.0,
        "buckets": [[10, 1]],
    }
    bad_count = {
        "version": "piecewise-v1",
        "unit": "ms",
        "count": 5,
        "max_ms": 1.0,
        "buckets": [[10, 1]],
    }
    missing_max = {"version": "piecewise-v1", "unit": "ms", "count": 1, "buckets": [[10, 1]]}
    res_bad = merge_piecewise_histograms(
        [bad_unit, bad_count, missing_max], fallback_summaries=[None, None, None]
    )
    assert res_bad["merged_from_raw_buckets"] is False
    assert res_bad["p99"] is None
    assert res_bad["max"] is None
    assert len(res_bad["invalid_histogram_reasons"]) == 3
    assert any(
        "histogram_count_mismatch(declared=5,sum=1)" in r
        for r in res_bad["invalid_histogram_reasons"]
    )

    # Item 14b: degraded summary-only p99=None passes through streaming _evaluate_trial + format_markdown_report without TypeError!
    t0 = _make_worker_telemetry(worker_id="w0", pid=1001, cpu_pct=60.0, include_raw_hist=False)
    t1 = _make_worker_telemetry(worker_id="w1", pid=1002, cpu_pct=60.0, include_raw_hist=False)
    agg = aggregate_worker_telemetry(
        per_worker_telemetry={"w0": t0, "w1": t1}, expected_worker_ids=["w0", "w1"]
    )
    assert agg["combined_telemetry"]["event_loop_lag_ms"]["p99"] is None
    load_fail = {
        "concurrency": 4,
        "avg_active_streams": 2.0,
        "peak_active_streams": 4,
        "streams_completed": 4,
        "requests_started": 4,
        "target_frames_per_sec": 100.0,
        "delivered_frames_per_sec": 50.0,
        "error_rate": 0.0,
        "added_ttft_ms": {"count": 4, "p50": 3.0, "p99": 5.0},
        "itl_ms": {"count": 10, "p99": 20.0},
        "integrity": {
            "missing_frames": 0,
            "duplicate_frames": 0,
            "out_of_order_frames": 0,
            "truncated_streams": 0,
            "stream_read_errors": 0,
        },
    }
    reasons, hints = streaming_evaluate_trial(
        load_fail, agg["combined_telemetry"], 50.0, 0.001, 0.95, 0.95
    )
    assert reasons  # low active & fps
    # Item 17: 120% across 2 workers (60% each) must NOT say "single-worker CPU saturated"!
    assert not any("single-worker CPU saturated" in h for h in hints)
    md = streaming_format_markdown_report(
        {
            "meta": {
                "git_commit": "abc",
                "python_version": "3.12",
                "cpu_count": 4,
                "config": {},
                "runtime": {},
            },
            "rungs": [
                {
                    "load": load_fail,
                    "telemetry": agg["combined_telemetry"],
                    "rss": {"peak_mb": 200.0},
                }
            ],
        }
    )
    assert "| 4 |" in md

    # Item 17: contention_checks failure surfaces in manifest.json, trial.json verdict, and summary.md.
    spec = RunSpec(
        experiment=ExperimentSpec(scenario="streaming", duration_sec=5.0, ramp_sec=1.0),
        deployment=DeploymentSpec(workers=2, topology="ports"),
        traffic=TrafficSpec(concurrencies=(4,), skip_direct=True, skip_disconnect=True),
        data=DataSpec(accounting_mode="shared", contention_checks=True),
    )
    manifest = build_manifest(
        spec=spec,
        allocation=validate_run_spec(spec),
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
        contention_checks={
            "all_passed": False,
            "workers": 2,
            "accounting_mode": "shared",
            "cases": {"user_daily_quota": {"passed": False}},
        },
    )
    assert "--contention-checks" in manifest["reproduce_command"]
    root_doc = write_run_bundle(tmp_path / "cont_fail", manifest, [])
    assert root_doc["verdict"]["contention_pass"] is False
    assert any(
        "contention_checks:failed(user_daily_quota)" in r for r in root_doc["verdict"]["reasons"]
    )
    assert "Contention Checks" in (tmp_path / "cont_fail" / "summary.md").read_text(
        encoding="utf-8"
    )


@pytest.mark.unit
def test_go_engine_finite_window_account_parity_across_workers(tmp_path: Path) -> None:
    """Item 13: W=1 and W=2 produce identical per-request account sequences on finite windows while rotating ports."""
    if shutil.which("go") is None:
        pytest.skip("go toolchain not installed")

    engine_bin = compile_go_engine(tmp_path)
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
            "1",
            "--frame-interval-ms",
            "1",
            "--frames",
            "2",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10.0
        while not (addr_file.exists() and sec_addr_file.exists()):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        u0 = f"http://{addr_file.read_text().strip()}"
        u1 = f"http://{sec_addr_file.read_text().strip()}"
        keys_path = tmp_path / "keys8.txt"
        keys_path.write_text("\n".join(f"k{i}" for i in range(8)) + "\n", encoding="utf-8")

        def _run_reqs(urls: str, rate: int) -> list[dict[str, Any]]:
            p = subprocess.run(
                [
                    str(engine_bin),
                    "requests",
                    "--urls",
                    urls,
                    "--model",
                    "bench-upstream",
                    "--keys",
                    str(keys_path),
                    "--prefix",
                    "fin",
                    "--rate",
                    str(rate),
                    "--seconds",
                    "1",
                    "--frames",
                    "0",
                    "--size",
                    "128",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(p.stdout)

        # Finite single cycle (N=8, K=8): W=2 account sequence MUST equal W=1 [0,1,2,3,4,5,6,7]!
        rows_w1 = _run_reqs(u0, 8)
        rows_w2 = _run_reqs(f"{u0},{u1}", 8)
        assert [r["Account"] for r in rows_w1] == list(range(8))
        assert [r["Account"] for r in rows_w2] == list(range(8))
        assert sum(1 for r in rows_w2 if r["WorkerIndex"] == 0) == 4
        assert sum(1 for r in rows_w2 if r["WorkerIndex"] == 1) == 4

        # Two cycles (N=16, K=8, gcd(2,8)=2): account sequence still equals W=1 AND every account hits BOTH workers!
        rows_w2_16 = _run_reqs(f"{u0},{u1}", 16)
        assert [r["Account"] for r in rows_w2_16] == list(range(8)) * 2
        per_acc_workers: dict[int, set[int]] = {}
        for r in rows_w2_16:
            per_acc_workers.setdefault(r["Account"], set()).add(r["WorkerIndex"])
        assert per_acc_workers == {i: {0, 1} for i in range(8)}
    finally:
        mock_proc.terminate()
        mock_proc.wait(timeout=5)


@pytest.mark.unit
def test_review3_missing_docker_fails_cleanly_without_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review3 DB item: missing docker raises clear ConfigError with zero processes, signals, or dir ops."""
    import benchmark.common.database as db_mod

    side_effects: list[str] = []
    monkeypatch.setattr(db_mod.shutil, "which", lambda _cmd: None)
    monkeypatch.setattr(
        db_mod.subprocess,
        "run",
        lambda *a, **kw: side_effects.append(f"subprocess.run:{a}"),
    )
    monkeypatch.setattr(
        db_mod.subprocess,
        "check_output",
        lambda *a, **kw: side_effects.append(f"subprocess.check_output:{a}"),
    )
    monkeypatch.setattr(
        db_mod.subprocess,
        "Popen",
        lambda *a, **kw: side_effects.append(f"subprocess.Popen:{a}"),
    )
    monkeypatch.setattr(
        db_mod.os,
        "kill",
        lambda *a, **kw: side_effects.append(f"os.kill:{a}"),
    )
    monkeypatch.setattr(
        db_mod.shutil,
        "rmtree",
        lambda *a, **kw: side_effects.append(f"shutil.rmtree:{a}"),
    )
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    before_entries = set(tmp_path.iterdir())

    for mode in ("private-tmpfs", "private-disk"):
        with (
            pytest.raises(ConfigError, match="docker"),
            managed_database(mode, db_name="hi_test_nodocker"),
        ):
            raise AssertionError("should not yield without docker")

    assert side_effects == []
    assert set(tmp_path.iterdir()) == before_entries
    assert not hasattr(db_mod, "_managed_native_postgres")


@pytest.mark.unit
def test_review2_contention_barrier_nway_overlap_and_missing_settle_fields() -> None:
    """Review2 contention items: barrier failure, pairwise-only cap=3, outside-hold challenge, and missing settle fields."""
    import asyncio

    p_acct = parse_429_reason(
        json.dumps({"detail": {"code": "budget_exceeded", "scope": "account", "window": "day"}})
    )
    replies = [
        {"bench_id": "h0", "worker_id": "w0", "worker_pid": 1001, "status": 200},
        {"bench_id": "h1", "worker_id": "w1", "worker_pid": 1002, "status": 200},
        {"bench_id": "h2", "worker_id": "w0", "worker_pid": 1001, "status": 200},
        {
            "bench_id": "c0",
            "worker_id": "w1",
            "worker_pid": 1002,
            "status": 429,
            "parsed_429": p_acct,
        },
    ]
    req_map = {"h0": ("w0", 1001), "h1": ("w1", 1002), "h2": ("w0", 1001), "c0": ("w1", 1002)}
    reacq = [
        {"bench_id": "r0", "worker_id": "w0", "status": 200},
        {"bench_id": "r1", "worker_id": "w1", "status": 200},
    ]

    # Pairwise-only overlap for cap=3 (h0=[0,500], h1=[400,900], h2=[800,1300]): max_overlap=2 < 3!
    pairwise_evs = [
        {"bench_id": "h0", "received_unix_us": 1000, "end_us": 500},
        {"bench_id": "h1", "received_unix_us": 1400, "end_us": 500},
        {"bench_id": "h2", "received_unix_us": 1800, "end_us": 500},
    ]
    ov_pair = compute_interval_overlap(
        pairwise_evs, req_map, holder_bids=["h0", "h1", "h2"], challenge_sent_unix_us=[1450]
    )
    assert ov_pair["max_overlap_count"] == 2
    assert ov_pair["all_holders_simultaneous"] is False
    res_pair = evaluate_shared_budget_case(
        name="cap3_pairwise",
        accounting_mode="shared",
        expected_global_cap=3,
        limit_micro_usd=30000,
        replies=replies,
        overlap=ov_pair,
        spent_delta_micro_usd=51,
        reservations_after=0,
        reacquire_results=reacq,
        worker_count=2,
        expected_worker_ids=["w0", "w1"],
        barrier={"reached": True, "observed_db_reservations": 3},
    )
    assert res_pair["passed"] is False
    assert "insufficient_in_flight_overlap" in res_pair["issues"]
    assert "holders_not_simultaneously_overlapping" in res_pair["issues"]

    # True 3-way simultaneous overlap, but challenge sent AFTER hold ended -> rejected!
    true_3way_evs = [
        {"bench_id": "h0", "received_unix_us": 1000, "end_us": 1000},
        {"bench_id": "h1", "received_unix_us": 1100, "end_us": 1000},
        {"bench_id": "h2", "received_unix_us": 1200, "end_us": 1000},
    ]
    ov_late_c = compute_interval_overlap(
        true_3way_evs, req_map, holder_bids=["h0", "h1", "h2"], challenge_sent_unix_us=[2500]
    )
    assert ov_late_c["all_holders_simultaneous"] is True
    assert ov_late_c["challenges_during_hold_overlap"] is False
    res_late = evaluate_shared_budget_case(
        name="cap3_late_challenge",
        accounting_mode="shared",
        expected_global_cap=3,
        limit_micro_usd=30000,
        replies=replies,
        overlap=ov_late_c,
        spent_delta_micro_usd=51,
        reservations_after=0,
        reacquire_results=reacq,
        worker_count=2,
        expected_worker_ids=["w0", "w1"],
        barrier={"reached": True, "observed_db_reservations": 3},
    )
    assert res_late["passed"] is False
    assert "challenge_outside_hold_overlap" in res_late["issues"]

    # Barrier timeout (reached=False) MUST fail even with valid overlap!
    ov_ok = compute_interval_overlap(
        true_3way_evs, req_map, holder_bids=["h0", "h1", "h2"], challenge_sent_unix_us=[1500]
    )
    assert ov_ok["all_holders_simultaneous"] is True
    assert ov_ok["challenges_during_hold_overlap"] is True
    res_bar_fail = evaluate_shared_budget_case(
        name="cap3_barrier_timeout",
        accounting_mode="shared",
        expected_global_cap=3,
        limit_micro_usd=30000,
        replies=replies,
        overlap=ov_ok,
        spent_delta_micro_usd=51,
        reservations_after=0,
        reacquire_results=reacq,
        worker_count=2,
        expected_worker_ids=["w0", "w1"],
        barrier={"reached": False, "observed_db_reservations": 1},
    )
    assert res_bar_fail["passed"] is False
    assert "holder_barrier_not_reached" in res_bar_fail["issues"]
    assert "shared_barrier_db_reservations_insufficient" in res_bar_fail["issues"]

    # _wait_cluster_settled MUST NOT treat missing mock fields / upstream_http / request_pool as 0,
    # and MUST reject w1.ledgers=[] when w1 is an active billing worker!
    class _FakeWorker:
        def __init__(self, wid: str, pid: int) -> None:
            self.worker_id = wid
            self.pid = pid

    class _FakeCluster:
        def __init__(self, progs: dict[str, Any], tels: dict[str, Any]) -> None:
            self.workers = [_FakeWorker("w0", 1001), _FakeWorker("w1", 1002)]
            self._progs = progs
            self._tels = tels

        def expected_roster(self) -> list[dict[str, Any]]:
            return [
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

        def progress_all(
            self, phase: str = "drain"
        ) -> tuple[dict[str, Any], dict[str, str], float]:
            return self._progs, {}, 0.1

        def telemetry_all(self) -> tuple[dict[str, Any], dict[str, str], float]:
            return self._tels, {}, 0.1

    import benchmark.common.contention as cont_mod

    orig_http = cont_mod.harness._http_json
    try:
        # Case A: Missing mock active_streams -> not settled!
        cont_mod.harness._http_json = lambda _u, **kw: {"in_flight": 0}
        fc_a = _FakeCluster({}, {})
        st_a = asyncio.run(
            _wait_cluster_settled(
                fc_a, "http://127.0.0.1:1", expected_accounting_mode="shared", timeout_s=0.12
            )
        )
        assert st_a["settled"] is False
        assert "mock_missing_active_streams" in st_a["errors"]

        # Case B: w1 billed requests but w1.ledgers == [] (while w0.ledgers is valid) -> fails!
        cont_mod.harness._http_json = lambda _u, **kw: {"active_streams": 0, "in_flight": 0}
        progs_w1_empty = {
            "w0": {
                "worker_id": "w0",
                "pid": 1001,
                "generation": 1,
                "accounting_mode": "shared",
                "reserved": 0,
                "logs": {"finished": True},
                "ledgers": [{"finished": True, "confirmed": True}],
            },
            "w1": {
                "worker_id": "w1",
                "pid": 1002,
                "generation": 1,
                "accounting_mode": "shared",
                "reserved": 0,
                "logs": {"finished": True},
                "ledgers": [],
            },
        }
        fc_b = _FakeCluster(progs_w1_empty, {})
        st_b = asyncio.run(
            _wait_cluster_settled(
                fc_b,
                "http://127.0.0.1:1",
                expected_accounting_mode="shared",
                active_billing_worker_ids=["w0", "w1"],
                timeout_s=0.12,
            )
        )
        assert st_b["settled"] is False
        assert "missing_active_ledger:w1" in st_b["errors"]

        # Case C: Missing upstream_http.acquired / request_pool.in_use -> fails (never treated as 0)!
        progs_ok = {
            "w0": {
                "worker_id": "w0",
                "pid": 1001,
                "generation": 1,
                "accounting_mode": "shared",
                "reserved": 0,
                "logs": {"finished": True},
                "ledgers": [{"finished": True, "confirmed": True}],
            },
            "w1": {
                "worker_id": "w1",
                "pid": 1002,
                "generation": 1,
                "accounting_mode": "shared",
                "reserved": 0,
                "logs": {"finished": True},
                "ledgers": [{"finished": True, "confirmed": True}],
            },
        }
        tels_missing = {
            "w0": {
                "worker": {
                    "worker_id": "w0",
                    "pid": 1001,
                    "generation": 1,
                    "accounting_mode": "shared",
                    "config_version": "v1",
                },
                "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
                "upstream_http": {},
                "db_pools": {"request_pool": {}},
            },
            "w1": {
                "worker": {
                    "worker_id": "w1",
                    "pid": 1002,
                    "generation": 1,
                    "accounting_mode": "shared",
                    "config_version": "v1",
                },
                "log_queue": {"qsize": 0, "dropped_window": 0, "failed_window": 0},
                "upstream_http": {"acquired": 0},
                "db_pools": {"request_pool": {"in_use": 0}},
            },
        }
        fc_c = _FakeCluster(progs_ok, tels_missing)
        st_c = asyncio.run(
            _wait_cluster_settled(
                fc_c,
                "http://127.0.0.1:1",
                expected_accounting_mode="shared",
                active_billing_worker_ids=["w0", "w1"],
                timeout_s=0.12,
            )
        )
        assert st_c["settled"] is False
        assert "missing_upstream_http_acquired:w0" in st_c["errors"]
        assert "missing_request_pool_in_use:w0" in st_c["errors"]
    finally:
        cont_mod.harness._http_json = orig_http


@pytest.mark.unit
def test_review2_throughput_ports_acceptance_empty_telemetry_and_compare_boundaries(
    tmp_path: Path,
) -> None:
    """Review2 report & compare items: throughput ports 60s acceptance, full-path empty tel, and strict capacity boundary."""
    # 1. Throughput ports (W=1) 60s acceptance MUST match single-worker throughput semantics (NO 3600s streaming rule!).
    t0 = _make_worker_telemetry(
        worker_id="w0", pid=1001, wall_sec=60.0, reset_seq=1, snapshot_seq=7
    )
    t0_post = _make_worker_telemetry(
        worker_id="w0", pid=1001, wall_sec=60.5, reset_seq=1, snapshot_seq=10
    )
    raw_tp_ports = {
        "target": 1000,
        "seconds": 60,
        "complete": True,
        "accounted": True,
        "reservations": 0,
        "load": {
            "scheduled": 60000,
            "sent": 60000,
            "ok": 60000,
            "dropped": 0,
            "complete_rps": 1000.0,
            "completed_in_window": 60000,
            "measured_window_us": 60_000_000,
            "measured_window_sec": 60.0,
            "has_window_time_evidence": True,
            "goodput": 1000.0,
            "paired_ok_count": 60000,
            "unpaired_ok_count": 0,
            "invalid_pairing_count": 0,
            "multi_attempt_excluded": 0,
            "negative_added_ttft_count": 0,
            "negative_added_e2e_count": 0,
            "mock_dropped_events": 0,
            "mock_dropped_timings": 0,
            "added_ms": {"n": 60000, "p50": 5.0, "p99": 12.0},
            "e2e_ms": {"n": 60000, "p50": 15.0, "p99": 22.0},
        },
        "gateway": t0,
        "gateway_by_worker": {"w0": t0},
        "post_drain_gateway": t0_post,
        "post_drain_gateway_by_worker": {"w0": t0_post},
        "rss": {"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "sample_count": 10},
        "rss_by_worker": {
            "w0": {"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "sample_count": 10}
        },
        "synchronized_queue_snapshots": [(10.0, {"w0": 0}), (30.0, {"w0": 0}), (50.0, {"w0": 0})],
        "audit": {"accounted": True, "issues": {}, "reservations_after": 0},
    }
    rec_tp = build_throughput_trial_record(
        trial_id="rps1000-r1",
        repeat_index=1,
        raw_report=raw_tp_ports,
        warmup_idle_rss_mb=180.0,
        worker_pid=1001,
        request_probe="detail",
        check_mode="acceptance",
        expected_workers=[
            {
                "worker_id": "w0",
                "pid": 1001,
                "generation": 1,
                "accounting_mode": "shared",
                "config_version": "v1",
            }
        ],
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert rec_tp["verdict"]["valid"] is True
    assert rec_tp["verdict"]["target_pass"] is True
    assert rec_tp["verdict"]["steady_queue_pass"] is True
    assert not any("target_worker_duration_s" in r for r in rec_tp["verdict"]["reasons"])

    # The queue can grow through the measurement window even if all logs drain later.
    rising = dict(raw_tp_ports)
    rising["synchronized_queue_snapshots"] = [
        (10.0, {"w0": 0}),
        (30.0, {"w0": 20}),
        (50.0, {"w0": 40}),
    ]
    reg = build_throughput_trial_record(
        trial_id="rps1000-r2",
        repeat_index=2,
        raw_report=rising,
        warmup_idle_rss_mb=180.0,
        worker_pid=1001,
        request_probe="detail",
        check_mode="regression",
        expected_workers=[t0["worker"]],
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert reg["verdict"]["delivery_pass"] is True
    assert reg["verdict"]["target_pass"] is None
    assert reg["verdict"]["steady_queue_pass"] is False

    # 2. Full-path empty telemetry (all workers failed, combined_telemetry == {}) NEVER crashes through report writing!
    agg_empty = aggregate_worker_telemetry(
        per_worker_telemetry={}, expected_worker_ids=["w0", "w1"]
    )
    assert agg_empty["combined_telemetry"] == {}
    load_empty_tel = {
        "concurrency": 4,
        "avg_active_streams": 4.0,
        "peak_active_streams": 4,
        "streams_completed": 4,
        "requests_started": 4,
        "target_frames_per_sec": 100.0,
        "delivered_frames_per_sec": 100.0,
        "error_rate": 0.0,
        "error_count": 0,
        "valid_run": False,
        "invalid_reasons": ["telemetry_snapshot_missing"],
        "measured_window_sec": 10.0,
        "duration_sec": 10.0,
        "added_ttft_ms": {"count": 4, "p50": 3.0, "p99": 5.0},
        "client_ttft_ms": {"count": 4, "p50": 203.0, "p99": 205.0},
        "itl_ms": {"count": 10, "p99": 20.0},
        "integrity": {
            "missing_frames": 0,
            "duplicate_frames": 0,
            "out_of_order_frames": 0,
            "truncated_streams": 0,
            "stream_read_errors": 0,
        },
    }
    rec_empty = build_streaming_trial_record(
        trial_id="c4-r1",
        repeat_index=1,
        load=load_empty_tel,
        telemetry=agg_empty["combined_telemetry"],
        rss=agg_empty["cluster_rss"],
        warmup_idle_rss_mb=None,
        configured_window_s=10.0,
        workers_telemetry={},
        expected_workers=[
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
        ],
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert rec_empty["verdict"]["valid"] is False
    assert any("missing_worker_telemetry:w0" in r for r in rec_empty["verdict"]["reasons"])
    spec_s = RunSpec(
        experiment=ExperimentSpec(scenario="streaming", duration_sec=10.0, ramp_sec=2.0),
        deployment=DeploymentSpec(workers=2, topology="ports"),
        traffic=TrafficSpec(concurrencies=(4,), skip_direct=True, skip_disconnect=True),
        data=DataSpec(accounting_mode="shared"),
    )
    manifest_s = build_manifest(
        spec=spec_s,
        allocation=validate_run_spec(spec_s),
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
    )
    out_empty = write_run_bundle(tmp_path / "empty_tel_bundle", manifest_s, [rec_empty])
    assert out_empty["verdict"]["valid"] is False
    md_empty = streaming_format_markdown_report(
        {
            "meta": {
                "git_commit": "abc",
                "python_version": "3.13",
                "cpu_count": 4,
                "config": {},
                "runtime": {},
            },
            "rungs": [{"load": load_empty_tel, "telemetry": {}, "rss": agg_empty["cluster_rss"]}],
        }
    )
    assert "n/a" in md_empty

    # 3. compare.py rejects inconsistent same-rung pass/fail, non-monotone rungs, and contention_pass=False!
    def _write_cmp_bundle(
        sub: str,
        workers: int,
        trials_spec: list[tuple[int, bool, float, bool | None]],
        *,
        contention_ok: bool | None = None,
    ) -> Path:
        bdir = tmp_path / sub
        spec_c = RunSpec(
            experiment=ExperimentSpec(scenario="streaming", duration_sec=10.0, ramp_sec=2.0),
            deployment=DeploymentSpec(workers=workers, topology="ports"),
            traffic=TrafficSpec(concurrencies=tuple(sorted({c for c, _, _, _ in trials_spec}))),
            data=DataSpec(accounting_mode="shared"),
        )
        man = build_manifest(
            spec=spec_c,
            allocation=validate_run_spec(spec_c),
            engine=_fake_engine_info(),
            database={"mode": "private-tmpfs"},
            calibration={"passed": True, "valid_run": True},
            contention_checks={"all_passed": contention_ok, "cases": {}}
            if contention_ok is not None
            else None,
        )
        t_recs = []
        for idx, (conc, dpass, fps, tpass) in enumerate(trials_spec):
            t_recs.append(
                {
                    "trial_id": f"c{conc}-r{idx + 1}",
                    "repeat_index": idx + 1,
                    "scenario": "streaming",
                    "streaming": {
                        "concurrency": conc,
                        "delivered_frames_per_sec": fps,
                        "added_ttft_ms": {"p99": 10.0},
                        "itl_ms": {"p99": 25.0},
                        "error_rate": 0.0,
                    },
                    "gateway": {"cpu_percent": 40.0, "event_loop_lag_ms": {"p99": 2.0}},
                    "memory": {"steady_rss_peak_mb": 200.0},
                    "verdict": {
                        "valid": True,
                        "delivery_pass": dpass,
                        "steady_queue_pass": True,
                        "accounted": True,
                        "target_pass": tpass,
                        "reasons": [] if dpass else ["breach"],
                    },
                }
            )
        write_run_bundle(bdir, man, t_recs)
        return bdir

    # Inconsistent same-rung pass/fail (c=32 passes once and fails once) -> efficiency MUST be None!
    b_inc = _write_cmp_bundle("cmp_b_inc", 1, [(32, True, 1200.0, None), (32, False, 900.0, None)])
    c_ok = _write_cmp_bundle("cmp_c_ok", 2, [(32, True, 1280.0, None), (64, False, 1800.0, None)])
    cmp_inc = compare_runs(b_inc, c_ok, allow_diff={"workers"})
    assert cmp_inc["scaling"]["sustainable_capacity_scaling_efficiency"] is None
    assert (
        "inconsistent_rung_pass_fail" in cmp_inc["scaling"]["capacity_boundary_unavailable_reason"]
    )

    # Non-monotone (c=16 fails, c=32 passes, c=64 fails) -> efficiency MUST be None!
    b_nonmono = _write_cmp_bundle(
        "cmp_b_nm",
        1,
        [(16, False, 500.0, None), (32, True, 1200.0, None), (64, False, 1500.0, None)],
    )
    c_ok_3r = _write_cmp_bundle(
        "cmp_c_ok3",
        2,
        [(16, True, 640.0, None), (32, True, 1280.0, None), (64, False, 1800.0, None)],
    )
    cmp_nm = compare_runs(b_nonmono, c_ok_3r, allow_diff={"workers"})
    assert cmp_nm["compatible"] is True
    assert cmp_nm["scaling"]["sustainable_capacity_scaling_efficiency"] is None
    assert (
        "non_monotone_capacity_rungs" in cmp_nm["scaling"]["capacity_boundary_unavailable_reason"]
    )

    # contention_pass=False -> efficiency MUST be None!
    b_valid = _write_cmp_bundle(
        "cmp_b_val", 1, [(32, True, 1200.0, None), (64, False, 1500.0, None)]
    )
    c_cont_fail = _write_cmp_bundle(
        "cmp_c_cf", 2, [(32, True, 1280.0, None), (64, False, 1800.0, None)], contention_ok=False
    )
    cmp_cf = compare_runs(b_valid, c_cont_fail, allow_diff={"workers"})
    assert cmp_cf["scaling"]["sustainable_capacity_scaling_efficiency"] is None
    assert "contention_failed" in cmp_cf["scaling"]["capacity_boundary_unavailable_reason"]

    # target_pass=False on passing delivery rung -> treated as breach, no passing rung -> efficiency None!
    c_tp_fail = _write_cmp_bundle(
        "cmp_c_tpf", 2, [(32, True, 1280.0, False), (64, False, 1800.0, False)]
    )
    cmp_tpf = compare_runs(b_valid, c_tp_fail, allow_diff={"workers"})
    assert cmp_tpf["scaling"]["sustainable_capacity_scaling_efficiency"] is None


@pytest.mark.unit
def test_review2_worker_index_idle_coverage_per_pid_ledger_and_queue_clock_sticky_errors() -> None:
    """Review2 reconcile & queue-clock items: missing WorkerIndex, idle W=2 coverage, per-PID ledger, queue timestamps, sticky PID errors."""
    roster = [
        {
            "worker_id": "w0",
            "pid": 2001,
            "generation": 1,
            "accounting_mode": "shared",
            "config_version": "v1",
        },
        {
            "worker_id": "w1",
            "pid": 2002,
            "generation": 1,
            "accounting_mode": "shared",
            "config_version": "v1",
        },
    ]
    owners = [("u0", 1, "p0"), ("u1", 2, "p1")]
    contract = UsageContract.standard_synthetic(
        frames=0, prompt_bytes=1024, padding_style="throughput"
    )

    def _mk_s(wid: str, pid: int, items: list[tuple[str, str, str, int, str]]) -> dict[str, Any]:
        return {
            "worker_id": wid,
            "pid": pid,
            "generation": 1,
            "mode": "shared",
            "detail_enabled": True,
            "skip_log": False,
            "writes": {rid: 1200 for _, rid, _, _, _ in items},
            "request_id_map": {cid: [rid] for cid, rid, _, _, _ in items},
            "charges": {
                cid: [
                    {
                        "user_id": u,
                        "api_key_id": k,
                        "project_id": p,
                        "amount": 17,
                        "day": "2026-12-25",
                        "worker_id": wid,
                        "worker_pid": pid,
                    }
                ]
                for cid, _, u, k, p in items
            },
            "busy": [],
            "cancelled": {},
            "us": {},
            "timeline": [],
        }

    # 1. Missing WorkerIndex in W=2 MUST fail accounted=False (missing_worker_index)!
    s0 = _mk_s("w0", 2001, [("r0", "srv-0", "u0", 1, "p0")])
    s1 = _mk_s("w1", 2002, [("r1", "srv-1", "u1", 2, "p1")])
    merged, errs = merge_worker_probe_samples(
        {"w0": s0, "w1": s1}, expected_workers=roster, expected_accounting_mode="shared"
    )
    assert errs == []
    reqs_no_widx = [
        {"ID": "r0", "Account": 0, "Status": 200, "Result": "ok", "Sent": 100, "End": 1000},
        {
            "ID": "r1",
            "Account": 1,
            "Status": 200,
            "Result": "ok",
            "Sent": 200,
            "End": 1100,
            "WorkerIndex": 1,
        },
    ]
    logs = [
        {
            "request_id": "srv-0",
            "user_id": "u0",
            "col_key_id": 1,
            "col_project_id": "p0",
            "kid": "1",
            "project_id": "p0",
            "client": "r0",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
            "spend_charged_days": [{"day": "2026-12-25", "requests": 1, "amount": "0.000017"}],
            "logged_day": "2026-12-25",
        },
        {
            "request_id": "srv-1",
            "user_id": "u1",
            "col_key_id": 2,
            "col_project_id": "p1",
            "kid": "2",
            "project_id": "p1",
            "client": "r1",
            "status_code": 200,
            "amount": 17,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "estimated": False,
            "has_content": False,
            "spend_charged_days": [{"day": "2026-12-25", "requests": 1, "amount": "0.000017"}],
            "logged_day": "2026-12-25",
        },
    ]
    upstream = [
        {
            "bench_id": "r0",
            "status": 200,
            "attempt_seq": 1,
            "endpoint_alias": "primary",
            "usage_reported": True,
            "outcome": "ok",
            "prompt_tokens": 16,
            "completion_tokens": 1,
        },
        {
            "bench_id": "r1",
            "status": 200,
            "attempt_seq": 1,
            "endpoint_alias": "primary",
            "usage_reported": True,
            "outcome": "ok",
            "prompt_tokens": 16,
            "completion_tokens": 1,
        },
    ]
    after_c = {
        ("user", "u0", "2026-12-25"): (1, 17),
        ("key", "1", "2026-12-25"): (1, 17),
        ("scope", "p0", "d:2026-12-25"): (1, 17),
        ("scope", "p0", "m:2026-12"): (1, 17),
        ("user", "u1", "2026-12-25"): (1, 17),
        ("key", "2", "2026-12-25"): (1, 17),
        ("scope", "p1", "d:2026-12-25"): (1, 17),
        ("scope", "p1", "m:2026-12"): (1, 17),
    }
    rec_no_widx = reconcile_trial(
        requests=reqs_no_widx,
        logs=logs,
        samples=merged,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        contract=contract,
        request_probe="detail",
        upstream=upstream,
        require_drain_evidence=False,
    )
    assert rec_no_widx["accounted"] is False
    assert "missing_worker_index" in rec_no_widx["issues"]

    # 2. Per-PID ledger check: w1 billed requests with w1.ledgers == [] while w0.ledgers is valid -> MUST fail!
    reqs_ok = [
        {
            "ID": "r0",
            "Account": 0,
            "Status": 200,
            "Result": "ok",
            "Sent": 100,
            "End": 1000,
            "WorkerIndex": 0,
        },
        {
            "ID": "r1",
            "Account": 1,
            "Status": 200,
            "Result": "ok",
            "Sent": 200,
            "End": 1100,
            "WorkerIndex": 1,
        },
    ]
    t0 = _make_worker_telemetry(worker_id="w0", pid=2001, wall_sec=10.0)
    t1 = _make_worker_telemetry(worker_id="w1", pid=2002, wall_sec=10.0)
    drain_w1_no_ledger = build_cluster_drain_state(
        expected_worker_ids=["w0", "w1"],
        window_telemetry_by_worker={"w0": t0, "w1": t1},
        post_drain_telemetry_by_worker={"w0": t0, "w1": t1},
        progress_by_worker={
            "w0": {
                "reserved": 0,
                "logs": {"finished": True},
                "ledgers": [{"confirmed": True, "finished": True}],
            },
            "w1": {"reserved": 0, "logs": {"finished": True}, "ledgers": []},
        },
        mock_stats={"active_streams": 0, "total_requests": 2},
        reservations_after=0,
        backend_drain_timed_out=False,
    )
    rec_no_w1_ledger = reconcile_trial(
        requests=reqs_ok,
        logs=logs,
        samples=merged,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        contract=contract,
        request_probe="detail",
        upstream=upstream,
        drain_state=drain_w1_no_ledger,
        require_drain_evidence=True,
    )
    assert rec_no_w1_ledger["accounted"] is False
    assert "missing_active_ledger" in rec_no_w1_ledger["issues"]

    # 3. All traffic routed to w0 only (w1 has 0 planned & 0 actual) -> skew includes full roster [2, 0] & trial invalid!
    s0_all = _mk_s("w0", 2001, [("r0", "srv-0", "u0", 1, "p0"), ("r1", "srv-1", "u1", 2, "p1")])
    s1_empty = _mk_s("w1", 2002, [])
    merged_all0, _ = merge_worker_probe_samples(
        {"w0": s0_all, "w1": s1_empty}, expected_workers=roster, expected_accounting_mode="shared"
    )
    reqs_all0 = [
        {
            "ID": "r0",
            "Account": 0,
            "Status": 200,
            "Result": "ok",
            "Sent": 100,
            "End": 1000,
            "WorkerIndex": 0,
        },
        {
            "ID": "r1",
            "Account": 1,
            "Status": 200,
            "Result": "ok",
            "Sent": 200,
            "End": 1100,
            "WorkerIndex": 0,
        },
    ]
    rec_all0 = reconcile_trial(
        requests=reqs_all0,
        logs=logs,
        samples=merged_all0,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        contract=contract,
        request_probe="detail",
        upstream=upstream,
        require_drain_evidence=False,
    )
    assert rec_all0["worker_coverage"]["idle_workers"] == ["w1"]
    assert rec_all0["worker_coverage"]["all_expected_active"] is False
    # Build unified streaming record -> skew has {"w0": 2, "w1": 0} and valid=False!
    trial_args: dict[str, Any] = {
        "trial_id": "c2-r1",
        "repeat_index": 1,
        "load": {
            "concurrency": 2,
            "avg_active_streams": 2.0,
            "peak_active_streams": 2,
            "streams_completed": 2,
            "requests_started": 2,
            "target_frames_per_sec": 80.0,
            "delivered_frames_per_sec": 80.0,
            "error_rate": 0.0,
            "valid_run": True,
            "measured_window_sec": 10.0,
            "duration_sec": 10.0,
            "added_ttft_ms": {"count": 2, "p50": 3.0, "p99": 5.0},
            "client_ttft_ms": {"count": 2, "p50": 203.0, "p99": 205.0},
            "itl_ms": {"count": 10, "p99": 25.0},
            "integrity": {
                "missing_frames": 0,
                "duplicate_frames": 0,
                "out_of_order_frames": 0,
                "truncated_streams": 0,
                "stream_read_errors": 0,
            },
        },
        "telemetry": {},
        "rss": {},
        "warmup_idle_rss_mb": None,
        "configured_window_s": 10.0,
        "workers_telemetry": {"w0": t0, "w1": t1},
        "expected_workers": roster,
        "expected_accounting_mode": "shared",
        "expected_config_version": "v1",
    }
    tr_idle = build_streaming_trial_record(**trial_args, audit=rec_all0, request_probe="detail")
    assert tr_idle["cluster"]["worker_skew"]["per_worker_requests"] == {"w0": 2, "w1": 0}
    assert tr_idle["cluster"]["worker_skew"]["min"] == 0
    assert tr_idle["cluster"]["worker_skew"]["max"] == 2
    assert tr_idle["verdict"]["valid"] is False
    assert any("multi_worker_incomplete_coverage" in r for r in tr_idle["verdict"]["reasons"])

    # A light probe has dispatch records but no per-request PID evidence.
    light_samples, errors = merge_worker_probe_samples(
        {
            wid: dict(_mk_s(wid, pid, []), detail_enabled=False)
            for wid, pid in (("w0", 2001), ("w1", 2002))
        },
        expected_workers=roster,
        expected_accounting_mode="shared",
    )
    assert not errors
    light = reconcile_trial(
        requests=reqs_ok,
        logs=logs,
        samples=light_samples,
        owners=owners,
        before_counters={},
        after_counters=after_c,
        contract=contract,
        request_probe="light",
        upstream=upstream,
        require_drain_evidence=False,
        require_probe_evidence=True,
    )
    tr_light = build_streaming_trial_record(
        **trial_args,
        audit=light,
        request_probe="light",
        per_worker_load={"w0": 1, "w1": 1},
    )
    assert tr_light["verdict"]["valid"] is True, tr_light["verdict"]
    assert tr_light["verdict"]["accounted"] is None
    assert light["worker_coverage"]["all_expected_active"] is None
    assert light["worker_coverage"]["idle_workers"] == []
    assert tr_light["cluster"]["worker_skew"]["per_worker_requests"] == {"w0": None, "w1": None}

    assert tr_light["verdict"]["steady_queue_pass"] is None
    rising = build_streaming_trial_record(
        **trial_args, audit=light, request_probe="light", queue_depth_samples=[0, 20, 40]
    )
    assert rising["verdict"]["steady_queue_pass"] is False

    # 4. Queue clock alignment: w0 at t=1s:10, t=2s:0 and w1 ONLY at t=2s:10 -> NEVER sums to 20!
    s0_q = {
        **s0,
        "timeline": [
            {"elapsed_ms": 1000, "phase": "steady", "logs": {"queued": 10}},
            {"elapsed_ms": 2000, "phase": "steady", "logs": {"queued": 0}},
        ],
    }
    s1_q = {**s1, "timeline": [{"elapsed_ms": 2000, "phase": "steady", "logs": {"queued": 10}}]}
    merged_q, _ = merge_worker_probe_samples(
        {"w0": s0_q, "w1": s1_q},
        expected_workers=roster,
        expected_accounting_mode="shared",
        window_ms=5000.0,
    )
    steady_qs = [pt["logs"]["queued"] for pt in merged_q["timeline"] if pt["phase"] == "steady"]
    # Tick at 1000ms has missing w1 -> None (not 10+10=20!); tick at 2000ms has w0=0 + w1=10 -> 10!
    assert steady_qs == [None, 10]

    # Missing steady RSS samples in [T0, T1) MUST stay None (never fall back to full-run peak)!
    agg_no_steady = aggregate_worker_telemetry(
        per_worker_telemetry={"w0": t0, "w1": t1},
        synchronized_rss_snapshots=[
            (0.5, {"w0": 100.0, "w1": 100.0}),
            (15.0, {"w0": 120.0, "w1": 120.0}),
        ],
        expected_worker_ids=["w0", "w1"],
        win_start=2.0,
        win_end=10.0,
    )
    assert agg_no_steady["cluster_rss"]["steady_sample_count"] == 0
    assert agg_no_steady["cluster_rss"]["peak_mb"] is None
    assert agg_no_steady["cluster_rss"]["avg_mb"] is None
    assert agg_no_steady["cluster_rss"]["all_peak_mb"] == 240.0

    # Strict half-open [win_start, win_end) boundary: sample at ts == win_end excluded!
    sync_bnd = aggregate_synchronized_peaks(
        [(1.0, {"w0": 1, "w1": 2}), (10.0, {"w0": 99, "w1": 99})],
        expected_worker_ids=["w0", "w1"],
        win_start=0.0,
        win_end=10.0,
    )
    assert sync_bnd["complete_ticks"] == 1
    assert sync_bnd["cluster_peak"] == 3.0

    # 5. Missing expected_reset_seqs entry MUST NOT skip reset_seq check!
    val_missing_seq = validate_worker_snapshots(
        expected_workers=roster,
        snapshots_by_worker={"w0": t0, "w1": t1},
        expected_accounting_mode="shared",
        expected_reset_seqs={"w0": 1},
        stage="window",
    )
    assert val_missing_seq["valid"] is False
    assert "window:missing_expected_reset_seq:w1" in val_missing_seq["reasons"]

    # 6. Sticky identity error in _wait_backend_drain_cluster: earlier wrong PID NOT masked by later clean poll!
    from benchmark.streaming.run import _wait_backend_drain_cluster

    t0_drain = {
        **t0,
        "worker": {**t0["worker"], "reset_seq": 1},
        "upstream_http": {"acquired": 0},
    }
    t1_drain = {
        **t1,
        "worker": {**t1["worker"], "reset_seq": 1},
        "upstream_http": {"acquired": 0},
    }

    class _FlakyPidCluster:
        def __init__(self) -> None:
            self.workers = [
                type("W", (), {"worker_id": "w0", "pid": 2001})(),
                type("W", (), {"worker_id": "w1", "pid": 2002})(),
            ]
            self.calls = 0

        def expected_roster(self) -> list[dict[str, Any]]:
            return roster

        def progress_all(
            self, phase: str = "drain"
        ) -> tuple[dict[str, Any], dict[str, str], float]:
            self.calls += 1
            bad_pid = 9999 if self.calls == 1 else 2002
            return (
                {
                    "w0": {
                        "worker_id": "w0",
                        "pid": 2001,
                        "generation": 1,
                        "accounting_mode": "shared",
                        "reserved": 0,
                        "logs": {"finished": True},
                        "ledgers": [{"finished": True, "confirmed": True}],
                    },
                    "w1": {
                        "worker_id": "w1",
                        "pid": bad_pid,
                        "generation": 1,
                        "accounting_mode": "shared",
                        "reserved": 0,
                        "logs": {"finished": True},
                        "ledgers": [{"finished": True, "confirmed": True}],
                    },
                },
                {},
                0.1,
            )

        def telemetry_all(self) -> tuple[dict[str, Any], dict[str, str], float]:
            return ({"w0": t0_drain, "w1": t1_drain}, {}, 0.1)

    import benchmark.streaming.run as st_mod

    orig_st_http = st_mod.harness._http_json
    try:
        st_mod.harness._http_json = lambda _u, **kw: {"active_streams": 0}
        _, _, _, _, timed_out, drain_errs = _wait_backend_drain_cluster(
            _FlakyPidCluster(),
            "http://127.0.0.1:1",
            expected_accounting_mode="shared",
            expected_config_version="v1",
            expected_reset_seqs={"w0": 1, "w1": 1},
            timeout_sec=2.0,
        )
        assert timed_out is False
        assert any("worker_pid_mismatch:w1(expected=2002,got=9999)" in e for e in drain_errs)
    finally:
        st_mod.harness._http_json = orig_st_http


@pytest.mark.unit
def test_review3_compare_requires_three_passing_repeats_for_capacity_boundary(
    tmp_path: Path,
) -> None:
    """Review3 compare item: 1/1 passing+failing rung must NOT claim capacity boundary; 3/3 monotone+breach may."""

    def _write_cmp(sub: str, workers: int, trials_spec: list[tuple[int, bool, float]]) -> Path:
        bdir = tmp_path / sub
        spec_c = RunSpec(
            experiment=ExperimentSpec(scenario="streaming", duration_sec=10.0, ramp_sec=2.0),
            deployment=DeploymentSpec(workers=workers, topology="ports"),
            traffic=TrafficSpec(concurrencies=tuple(sorted({c for c, _, _ in trials_spec}))),
            data=DataSpec(accounting_mode="shared"),
        )
        man = build_manifest(
            spec=spec_c,
            allocation=validate_run_spec(spec_c),
            engine=_fake_engine_info(),
            database={"mode": "private-tmpfs"},
            calibration={"passed": True, "valid_run": True},
        )
        t_recs = []
        rep_by_c: dict[int, int] = {}
        for conc, dpass, fps in trials_spec:
            rep_by_c[conc] = rep_by_c.get(conc, 0) + 1
            r = rep_by_c[conc]
            t_recs.append(
                {
                    "trial_id": f"c{conc}-r{r}",
                    "repeat_index": r,
                    "scenario": "streaming",
                    "streaming": {
                        "concurrency": conc,
                        "delivered_frames_per_sec": fps,
                        "added_ttft_ms": {"p99": 10.0},
                        "itl_ms": {"p99": 25.0},
                        "error_rate": 0.0,
                    },
                    "gateway": {"cpu_percent": 40.0, "event_loop_lag_ms": {"p99": 2.0}},
                    "memory": {"steady_rss_peak_mb": 200.0},
                    "verdict": {
                        "valid": True,
                        "delivery_pass": dpass,
                        "steady_queue_pass": True,
                        "accounted": True,
                        "target_pass": None,
                        "reasons": [] if dpass else ["breach"],
                    },
                }
            )
        write_run_bundle(bdir, man, t_recs)
        return bdir

    # Negative: 1/1 passing + 1 failing rung (exact b_valid vs c_ok shape) MUST NOT claim capacity boundary.
    b_1x = _write_cmp("r3_b_1x", 1, [(32, True, 1200.0), (64, False, 1500.0)])
    c_1x = _write_cmp("r3_c_1x", 2, [(32, True, 1280.0), (64, False, 1800.0)])
    cmp_1x = compare_runs(b_1x, c_1x, allow_diff={"workers"})
    assert cmp_1x["compatible"] is True
    assert cmp_1x["scaling"]["comparison_kind"] == "fixed_workload_ratio_not_capacity_boundary"
    assert cmp_1x["scaling"]["sustainable_capacity_scaling_efficiency"] is None
    assert (
        "insufficient_passing_repeats_for_capacity_boundary(1<3)"
        in cmp_1x["scaling"]["capacity_boundary_unavailable_reason"]
    )
    assert cmp_1x["scaling"]["fixed_workload_throughput_ratio_by_key"]

    # Positive: 3/3 monotone passing ceiling + higher cleanly breaching rung -> valid scaling efficiency.
    b_3x = _write_cmp(
        "r3_b_3x",
        1,
        [
            (32, True, 1180.0),
            (32, True, 1200.0),
            (32, True, 1220.0),
            (64, False, 1500.0),
        ],
    )
    c_3x = _write_cmp(
        "r3_c_3x",
        2,
        [
            (32, True, 1280.0),
            (32, True, 1280.0),
            (32, True, 1280.0),
            (64, True, 2100.0),
            (64, True, 2160.0),
            (64, True, 2220.0),
            (128, False, 2400.0),
        ],
    )
    cmp_3x = compare_runs(b_3x, c_3x, allow_diff={"workers"})
    assert cmp_3x["compatible"] is True
    assert cmp_3x["scaling"]["comparison_kind"] == "qualified_sustainable_capacity_boundary"
    assert cmp_3x["scaling"]["base_qualified_capacity"] == 1200.0
    assert cmp_3x["scaling"]["candidate_qualified_capacity"] == 2160.0
    assert cmp_3x["scaling"]["sustainable_capacity_scaling_efficiency"] == pytest.approx(
        0.9, rel=1e-4
    )
    assert cmp_3x["scaling"]["capacity_boundary_unavailable_reason"] is None

    # Older bundles, rising queues and failed disconnect checks cannot certify capacity.
    trial_path = c_3x / "trial.json"
    original = trial_path.read_text()
    for case in ("missing", "backlog", "disconnect"):
        doc = json.loads(original)
        verdict = doc["trials"][3]["verdict"]
        if case == "missing":
            verdict.pop("steady_queue_pass")
        elif case == "backlog":
            verdict["steady_queue_pass"] = False
        else:
            doc["verdict"]["disconnect_pass"] = False
        trial_path.write_text(json.dumps(doc))
        result = compare_runs(b_3x, c_3x, allow_diff={"workers"})["scaling"]
        assert result["sustainable_capacity_scaling_efficiency"] is None, case
        assert result["fixed_workload_throughput_ratio_by_key"]
        assert case in result["capacity_boundary_unavailable_reason"]


@pytest.mark.unit
def test_review3_throughput_rates_and_report_preserve_unknown_on_incomplete_tail_timeline(
    tmp_path: Path,
) -> None:
    """Review3 throughput item: incomplete W=2 last steady tick (w0@2990ms, w1@3010ms, 3s window) must not TypeError."""
    from benchmark.throughput.run import _compute_throughput_rates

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
    s0 = {
        "worker_id": "w0",
        "pid": 1001,
        "generation": 1,
        "mode": "shared",
        "detail_enabled": True,
        "skip_log": False,
        "us": {},
        "writes": {},
        "charges": {},
        "request_id_map": {},
        "busy": [],
        "cancelled": {},
        "timeline": [
            {
                "elapsed_ms": 1000,
                "phase": "steady",
                "round_index": 0,
                "persisted": 10,
                "scheduled": 10,
                "logs": {"queued": 0},
                "reserved": 0,
            },
            {
                "elapsed_ms": 2990,
                "phase": "steady",
                "round_index": 1,
                "persisted": 20,
                "scheduled": 20,
                "logs": {"queued": 1},
                "reserved": 0,
            },
        ],
    }
    s1 = {
        "worker_id": "w1",
        "pid": 1002,
        "generation": 1,
        "mode": "shared",
        "detail_enabled": True,
        "skip_log": False,
        "us": {},
        "writes": {},
        "charges": {},
        "request_id_map": {},
        "busy": [],
        "cancelled": {},
        "timeline": [
            {
                "elapsed_ms": 1000,
                "phase": "steady",
                "round_index": 0,
                "persisted": 10,
                "scheduled": 10,
                "logs": {"queued": 0},
                "reserved": 0,
            },
            {
                "elapsed_ms": 3010,
                "phase": "steady",
                "round_index": 1,
                "persisted": 20,
                "scheduled": 20,
                "logs": {"queued": 0},
                "reserved": 0,
            },
        ],
    }
    merged, errs = merge_worker_probe_samples(
        {"w0": s0, "w1": s1}, expected_workers=roster, expected_accounting_mode="shared"
    )
    assert errs == []
    # Force an incomplete last steady tick before 3000ms (e.g. w0@2990ms only, w1 missing before 3000ms).
    merged_tail_miss, _ = merge_worker_probe_samples(
        {"w0": s0, "w1": {**s1, "timeline": s1["timeline"][:1]}},
        expected_workers=roster,
        expected_accounting_mode="shared",
    )
    for sample_case in (merged, merged_tail_miss):
        rates = _compute_throughput_rates(
            db_stats={"xact_commit": 30, "tup_inserted": 60, "tup_updated": 10, "wal": 1024},
            seconds=3.0,
            logs_count=60,
            progress={"scheduled": 60},
            samples=sample_case,
            request_probe="detail",
        )
        # In the w0@2990/w1@3010 case with max_tick_skew_ms=250 they align at elapsed_ms=3010 (>=3000ms),
        # while in merged_tail_miss the last point before 3000ms is w0@2990 with queued=None/persisted=None!
        assert isinstance(rates["persisted"], float)

    rates_miss = _compute_throughput_rates(
        db_stats={"xact_commit": 30, "tup_inserted": 60, "tup_updated": 10, "wal": 1024},
        seconds=3.0,
        logs_count=60,
        progress={"scheduled": 60},
        samples=merged_tail_miss,
        request_probe="detail",
    )
    assert rates_miss["queue_growth"] is None
    assert rates_miss["persisted_in_window"] is None
    assert "incomplete_steady_timeline_tail" in rates_miss["steady_timeline_missing_reasons"]

    # Must write an invalid report cleanly without raising TypeError!
    t0 = _make_worker_telemetry(worker_id="w0", pid=1001, wall_sec=3.0, snapshot_seq=1)
    t1 = _make_worker_telemetry(worker_id="w1", pid=1002, wall_sec=3.0, snapshot_seq=1)
    t0_p = _make_worker_telemetry(worker_id="w0", pid=1001, wall_sec=3.2, snapshot_seq=2)
    t1_p = _make_worker_telemetry(worker_id="w1", pid=1002, wall_sec=3.2, snapshot_seq=2)
    raw_tp = {
        "target": 20,
        "seconds": 3,
        "complete": False,
        "accounted": True,
        "reservations": 0,
        "rates": rates_miss,
        "timeline": merged_tail_miss["timeline"],
        "load": {
            "scheduled": 60,
            "sent": 60,
            "ok": 60,
            "dropped": 0,
            "complete_rps": 20.0,
            "completed_in_window": 60,
            "measured_window_us": 3_000_000,
            "measured_window_sec": 3.0,
            "has_window_time_evidence": True,
            "goodput": 20.0,
            "paired_ok_count": 60,
            "unpaired_ok_count": 0,
            "invalid_pairing_count": 0,
            "multi_attempt_excluded": 0,
            "negative_added_ttft_count": 0,
            "negative_added_e2e_count": 0,
            "mock_dropped_events": 0,
            "mock_dropped_timings": 0,
            "added_ms": {"n": 60, "p50": 4.0, "p99": 9.0},
            "e2e_ms": {"n": 60, "p50": 14.0, "p99": 19.0},
        },
        "gateway": t0,
        "gateway_by_worker": {"w0": t0, "w1": t1},
        "post_drain_gateway": t0_p,
        "post_drain_gateway_by_worker": {"w0": t0_p, "w1": t1_p},
        "rss": {"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "sample_count": 3},
        "audit": {"accounted": True, "issues": {}, "reservations_after": 0},
    }
    rec = build_throughput_trial_record(
        trial_id="rps20-r1",
        repeat_index=1,
        raw_report=raw_tp,
        warmup_idle_rss_mb=180.0,
        request_probe="detail",
        expected_workers=roster,
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert rec["verdict"]["valid"] is False
    assert "incomplete_steady_timeline_tail" in rec["verdict"]["reasons"]
    assert "incomplete_steady_timeline_tail" in rec["missing_reasons"]
    # Also test w0@2990ms (steady) with w1@3010ms (drain) where steady round_index=1 only has w0.
    merged_phase_split, _ = merge_worker_probe_samples(
        {
            "w0": s0,
            "w1": {
                **s1,
                "timeline": [
                    s1["timeline"][0],
                    {**s1["timeline"][1], "phase": "drain"},
                ],
            },
        },
        expected_workers=roster,
        expected_accounting_mode="shared",
    )
    rates_split = _compute_throughput_rates(
        db_stats={"xact_commit": 30, "tup_inserted": 60, "tup_updated": 10, "wal": 1024},
        seconds=3.0,
        logs_count=60,
        progress={"scheduled": 60},
        samples=merged_phase_split,
        request_probe="detail",
    )
    assert rates_split["queue_growth"] is None
    assert rates_split["persisted_in_window"] is None
    assert "incomplete_steady_timeline_tail" in rates_split["steady_timeline_missing_reasons"]

    spec_t = RunSpec(
        experiment=ExperimentSpec(scenario="throughput", duration_sec=3.0, warm_sec=1.0),
        deployment=DeploymentSpec(workers=2, topology="ports"),
        traffic=TrafficSpec(rates=(20,), frames=0),
        data=DataSpec(accounting_mode="shared"),
    )
    man_t = build_manifest(
        spec=spec_t,
        allocation=validate_run_spec(spec_t),
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
        workers_roster=roster,
    )
    bundle_t = write_run_bundle(tmp_path / "tp_incomplete_tail", man_t, [rec])
    assert bundle_t["verdict"]["valid"] is False


@pytest.mark.unit
def test_review3_disconnect_strict_mock_protocol_and_independent_billing_audit() -> None:
    """Review3 disconnect items: strict Go Mock cancel protocol and independent 499 usage/cost verification."""
    p_uconc = parse_429_reason(
        json.dumps(
            {
                "error": {
                    "code": "concurrency_limit_exceeded",
                    "message": "Concurrent request limit exceeded",
                    "type": "rate_limit_error",
                }
            }
        )
    )
    hold_bid = "cont-disc-hold-w0"
    blk_bid = "cont-disc-block-w0"
    rid = "srv-disc-r3"
    prompt_text = f"[bench_id:{hold_bid}] disconnect cap1 slot test"
    chars_n = 24
    exp_pt, exp_ct, exp_amt = estimate_disconnect_usage_and_cost(prompt_text, chars_n)
    assert exp_amt > 0

    def _run(
        *,
        hold_ev: dict[str, Any] | None = None,
        amount_override: int | None = None,
        cancel_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        amt = exp_amt if amount_override is None else amount_override
        ev = (
            hold_ev
            if hold_ev is not None
            else {
                "bench_id": hold_bid,
                "stream": True,
                "status": 200,
                "outcome": "cancelled",
                "frames_sent": 3,
                "first_content_us": 4100,
            }
        )
        cancel_rec = (
            cancel_override
            if cancel_override is not None
            else {
                "status": 499,
                "estimated": True,
                "usage": True,
                "chars": chars_n,
                "worker_id": "w0",
                "worker_pid": 1001,
            }
        )
        return audit_disconnect_wave(
            worker_id="w0",
            worker_pid=1001,
            hold_bench_id=hold_bid,
            blocked_bench_id=blk_bid,
            entity=("u0", 1, "p0"),
            inflight_block_reply={
                "worker_id": "w0",
                "worker_pid": 1001,
                "status": 429,
                "parsed_429": p_uconc,
            },
            frames_before_cancel=2,
            mock_drained={"active_streams": 0, "client_disconnects": 1, "events": [ev]},
            logs=[
                {
                    "request_id": rid,
                    "user_id": "u0",
                    "col_key_id": 1,
                    "col_project_id": "p0",
                    "kid": "1",
                    "project_id": "p0",
                    "client": hold_bid,
                    "status_code": 499,
                    "prompt_tokens": exp_pt,
                    "completion_tokens": exp_ct,
                    "amount": amt,
                    "estimated": True,
                }
            ],
            samples={
                "writes": {rid: 1500},
                "request_id_map": {hold_bid: [rid]},
                "cancelled": {hold_bid: cancel_rec},
                "charges": {
                    hold_bid: [
                        {
                            "user_id": "u0",
                            "api_key_id": 1,
                            "project_id": "p0",
                            "request_id": rid,
                            "amount": amt,
                            "worker_id": "w0",
                            "worker_pid": 1001,
                        }
                    ]
                },
                "unattributed_charges": 0,
                "worker_attribution": {
                    "write_worker_by_rid": {rid: "w0"},
                    "map_workers_by_cid": {hold_bid: ["w0"]},
                    "charge_workers_by_cid": {hold_bid: ["w0"]},
                    "cancel_workers_by_cid": {hold_bid: ["w0"]},
                    "duplicate_worker_writes": [],
                    "duplicate_worker_cancels": [],
                },
            },
            before_counters={},
            after_counters={
                ("user", "u0"): (1, amt),
                ("key", "1"): (1, amt),
                ("scope", "p0d:"): (1, amt),
                ("scope", "p0m:"): (1, amt),
            },
            reservations_after=0,
            settled_ok=True,
            hold_prompt_content=prompt_text,
        )

    # 1. Genuine engine.go cancelled event + independent expected amount -> PASSES.
    ok_res = _run()
    assert ok_res["passed"] is True
    assert ok_res["billing_verification_status"] == "verified"
    assert ok_res["expected_billed_micro_usd"] == exp_amt

    # 2. Mock event with bench_id only (still has global client_disconnects=1) -> FAILS.
    bare_ev = _run(hold_ev={"bench_id": hold_bid})
    assert bare_ev["passed"] is False
    assert "hold_upstream_wrong_status" in bare_ev["issues"]
    assert "hold_upstream_not_cancelled" in bare_ev["issues"]
    assert "hold_upstream_not_stream" in bare_ev["issues"]
    assert "hold_upstream_missing_or_zero_frames" in bare_ev["issues"]
    assert "hold_upstream_missing_first_content" in bare_ev["issues"]

    # 3. Mock event with status=500, outcome=http_error -> FAILS.
    err_ev = _run(hold_ev={"bench_id": hold_bid, "status": 500, "outcome": "http_error"})
    assert err_ev["passed"] is False
    assert "hold_upstream_wrong_status" in err_ev["issues"]
    assert "hold_upstream_not_cancelled" in err_ev["issues"]

    # 4. Coordinated tampering: change log, charge, AND all 4 DB counters from exp_amt to 999 -> FAILS!
    tampered = _run(amount_override=999)
    assert tampered["passed"] is False
    assert tampered["billing_verification_status"] == "mismatch"
    assert "hold_log_amount_mismatch" in tampered["issues"]
    assert "hold_charge_amount_mismatch" in tampered["issues"]
    assert "user_counter_mismatch" in tampered["issues"]
    assert "key_counter_mismatch" in tampered["issues"]
    assert "scope_counter_mismatch" in tampered["issues"]

    # 5. Missing chars in cancelled probe record -> billing_verification_status == 'unknown' & FAILS!
    no_chars = _run(
        cancel_override={
            "status": 499,
            "estimated": True,
            "usage": True,
            "worker_id": "w0",
            "worker_pid": 1001,
        }
    )
    assert no_chars["passed"] is False
    assert no_chars["billing_verification_status"] == "unknown"
    assert no_chars["expected_billed_micro_usd"] is None
    assert "missing_cancel_chars" in no_chars["issues"]
    assert "billing_expected_amount_unknown" in no_chars["issues"]

    # 6. chars exceeding mock frames_sent * 8 -> FAILS and billing is unknown!
    too_many_chars = _run(
        cancel_override={
            "status": 499,
            "estimated": True,
            "usage": True,
            "chars": 40,
            "worker_id": "w0",
            "worker_pid": 1001,
        }
    )
    assert too_many_chars["passed"] is False
    assert "cancel_chars_exceed_mock_frames" in too_many_chars["issues"]

    # 7. Missing / duplicate / unattributable billing evidence MUST NOT show verified (must be unknown),
    #    while unrelated non-billing failures MUST NOT pollute billing_verification_status.
    base_samples_full = {
        "writes": {rid: 1500},
        "request_id_map": {hold_bid: [rid]},
        "cancelled": {
            hold_bid: {
                "status": 499,
                "estimated": True,
                "usage": True,
                "chars": chars_n,
                "worker_id": "w0",
                "worker_pid": 1001,
            }
        },
        "charges": {
            hold_bid: [
                {
                    "user_id": "u0",
                    "api_key_id": 1,
                    "project_id": "p0",
                    "request_id": rid,
                    "amount": exp_amt,
                    "worker_id": "w0",
                    "worker_pid": 1001,
                }
            ]
        },
        "unattributed_charges": 0,
        "worker_attribution": {
            "write_worker_by_rid": {rid: "w0"},
            "map_workers_by_cid": {hold_bid: ["w0"]},
            "charge_workers_by_cid": {hold_bid: ["w0"]},
            "cancel_workers_by_cid": {hold_bid: ["w0"]},
            "duplicate_worker_writes": [],
            "duplicate_worker_cancels": [],
        },
    }
    base_logs_full = [
        {
            "request_id": rid,
            "user_id": "u0",
            "col_key_id": 1,
            "col_project_id": "p0",
            "kid": "1",
            "project_id": "p0",
            "client": hold_bid,
            "status_code": 499,
            "prompt_tokens": exp_pt,
            "completion_tokens": exp_ct,
            "amount": exp_amt,
            "estimated": True,
        }
    ]
    base_after_full = {
        ("user", "u0"): (1, exp_amt),
        ("key", "1"): (1, exp_amt),
        ("scope", "p0d:"): (1, exp_amt),
        ("scope", "p0m:"): (1, exp_amt),
    }
    base_mock_full = {
        "active_streams": 0,
        "client_disconnects": 1,
        "events": [
            {
                "bench_id": hold_bid,
                "stream": True,
                "status": 200,
                "outcome": "cancelled",
                "frames_sent": 3,
                "first_content_us": 4100,
            }
        ],
    }

    # 7a. Remove ONLY hold charge while log and counters still match -> passed=False & status="unknown".
    missing_charge = audit_disconnect_wave(
        worker_id="w0",
        worker_pid=1001,
        hold_bench_id=hold_bid,
        blocked_bench_id=blk_bid,
        entity=("u0", 1, "p0"),
        inflight_block_reply={
            "worker_id": "w0",
            "worker_pid": 1001,
            "status": 429,
            "parsed_429": p_uconc,
        },
        frames_before_cancel=2,
        mock_drained=base_mock_full,
        logs=base_logs_full,
        samples={
            **base_samples_full,
            "charges": {},
            "worker_attribution": {
                **base_samples_full["worker_attribution"],
                "charge_workers_by_cid": {},
            },
        },
        before_counters={},
        after_counters=base_after_full,
        reservations_after=0,
        settled_ok=True,
        hold_prompt_content=prompt_text,
    )
    assert missing_charge["passed"] is False
    assert "hold_missing_or_dup_charge" in missing_charge["issues"]
    assert missing_charge["billing_verification_status"] == "unknown"

    # 7b. Duplicate hold charge -> passed=False & status="unknown".
    dup_charge = audit_disconnect_wave(
        worker_id="w0",
        worker_pid=1001,
        hold_bench_id=hold_bid,
        blocked_bench_id=blk_bid,
        entity=("u0", 1, "p0"),
        inflight_block_reply={
            "worker_id": "w0",
            "worker_pid": 1001,
            "status": 429,
            "parsed_429": p_uconc,
        },
        frames_before_cancel=2,
        mock_drained=base_mock_full,
        logs=base_logs_full,
        samples={
            **base_samples_full,
            "charges": {hold_bid: base_samples_full["charges"][hold_bid] * 2},
        },
        before_counters={},
        after_counters=base_after_full,
        reservations_after=0,
        settled_ok=True,
        hold_prompt_content=prompt_text,
    )
    assert dup_charge["passed"] is False
    assert "hold_missing_or_dup_charge" in dup_charge["issues"]
    assert dup_charge["billing_verification_status"] == "unknown"

    # 7c. Missing hold log while charge and counters remain -> passed=False & status="unknown".
    missing_log = audit_disconnect_wave(
        worker_id="w0",
        worker_pid=1001,
        hold_bench_id=hold_bid,
        blocked_bench_id=blk_bid,
        entity=("u0", 1, "p0"),
        inflight_block_reply={
            "worker_id": "w0",
            "worker_pid": 1001,
            "status": 429,
            "parsed_429": p_uconc,
        },
        frames_before_cancel=2,
        mock_drained=base_mock_full,
        logs=[],
        samples=base_samples_full,
        before_counters={},
        after_counters=base_after_full,
        reservations_after=0,
        settled_ok=True,
        hold_prompt_content=prompt_text,
    )
    assert missing_log["passed"] is False
    assert "hold_missing_or_dup_log" in missing_log["issues"]
    assert missing_log["billing_verification_status"] == "unknown"

    # 7d. Unattributed charge -> passed=False & status="unknown".
    unattr_charge = audit_disconnect_wave(
        worker_id="w0",
        worker_pid=1001,
        hold_bench_id=hold_bid,
        blocked_bench_id=blk_bid,
        entity=("u0", 1, "p0"),
        inflight_block_reply={
            "worker_id": "w0",
            "worker_pid": 1001,
            "status": 429,
            "parsed_429": p_uconc,
        },
        frames_before_cancel=2,
        mock_drained=base_mock_full,
        logs=base_logs_full,
        samples={**base_samples_full, "unattributed_charges": 1},
        before_counters={},
        after_counters=base_after_full,
        reservations_after=0,
        settled_ok=True,
        hold_prompt_content=prompt_text,
    )
    assert unattr_charge["passed"] is False
    assert "unattributed_charges" in unattr_charge["issues"]
    assert unattr_charge["billing_verification_status"] == "unknown"

    # 7e. Unrelated non-billing failure (leaked reservation / missed 429 block) does NOT pollute verified billing.
    non_billing_fail = audit_disconnect_wave(
        worker_id="w0",
        worker_pid=1001,
        hold_bench_id=hold_bid,
        blocked_bench_id=blk_bid,
        entity=("u0", 1, "p0"),
        inflight_block_reply={"worker_id": "w0", "worker_pid": 1001, "status": 200},
        frames_before_cancel=2,
        mock_drained=base_mock_full,
        logs=base_logs_full,
        samples=base_samples_full,
        before_counters={},
        after_counters=base_after_full,
        reservations_after=1,
        settled_ok=True,
        hold_prompt_content=prompt_text,
    )
    assert non_billing_fail["passed"] is False
    assert "inflight_cap1_not_enforced" in non_billing_fail["issues"]
    assert "disconnect_leaked_reservations" in non_billing_fail["issues"]
    assert non_billing_fail["billing_verification_status"] == "verified"


@pytest.mark.unit
def test_review3_reconcile_reverse_checks_extra_probe_writes_and_charges_and_handled_counts() -> (
    None
):
    """Review3 reconcile & skew items: ghost writes/charges fail; ok+busy handled count is additive, not max."""
    roster = [
        {"worker_id": "w0", "pid": 2001, "generation": 1, "accounting_mode": "shared"},
        {"worker_id": "w1", "pid": 2002, "generation": 1, "accounting_mode": "shared"},
    ]
    owners = [("u0", 1, "p0"), ("u1", 2, "p1")]
    contract = UsageContract.standard_synthetic(frames=0)
    day = "2026-12-25"
    month = "2026-12"

    # Build a clean W=2 detail run with:
    # - w0: 5 ok requests + 3 busy (503) rejections + 1 logged 429 rejection + 1 fallback retry (2 upstream attempts)
    # - w1: 2 ok requests
    requests: list[dict[str, Any]] = []
    logs: list[dict[str, Any]] = []
    upstream: list[dict[str, Any]] = []
    w0_writes: dict[str, int] = {}
    w0_charges: dict[str, list[dict[str, Any]]] = {}
    w0_idmap: dict[str, list[str]] = {}
    w0_busy: list[str] = []
    w1_writes: dict[str, int] = {}
    w1_charges: dict[str, list[dict[str, Any]]] = {}
    w1_idmap: dict[str, list[str]] = {}

    for i in range(5):
        cid = f"ok-w0-{i}"
        rid = f"srv-w0-{i}"
        requests.append(
            {
                "ID": cid,
                "Account": 0,
                "Result": "ok",
                "Finish": 1000,
                "Status": 200,
                "WorkerIndex": 0,
            }
        )
        logs.append(
            {
                "client": cid,
                "request_id": rid,
                "user_id": "u0",
                "kid": "1",
                "col_key_id": 1,
                "project_id": "p0",
                "col_project_id": "p0",
                "status_code": 200,
                "prompt_tokens": 16,
                "completion_tokens": 1,
                "amount": 17,
                "has_content": False,
                "estimated": False,
            }
        )
        upstream.append(
            {
                "bench_id": cid,
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "first_content_us": 500,
                "frames_sent": 1,
                "usage_reported": True,
                "prompt_tokens": 16,
                "completion_tokens": 1,
            }
        )
        w0_writes[rid] = 1100
        w0_idmap[cid] = [rid]
        w0_charges[cid] = [
            {
                "user_id": "u0",
                "api_key_id": 1,
                "project_id": "p0",
                "day": day,
                "amount": 17,
                "request_id": rid,
            }
        ]

    # 3 busy 503 rejections on w0 (no upstream, no log, no charge)
    for i in range(3):
        cid = f"busy-w0-{i}"
        requests.append(
            {
                "ID": cid,
                "Account": 0,
                "Result": "http",
                "Finish": 1000,
                "Status": 503,
                "WorkerIndex": 0,
            }
        )
        w0_busy.append(cid)

    # 1 logged 429 rejection on w0 (no upstream, 0 cost, write ack present -> must be consumed!)
    requests.append(
        {
            "ID": "rej-w0-0",
            "Account": 0,
            "Result": "http",
            "Finish": 1000,
            "Status": 429,
            "WorkerIndex": 0,
        }
    )
    logs.append(
        {
            "client": "rej-w0-0",
            "request_id": "srv-w0-rej",
            "user_id": "u0",
            "kid": "1",
            "col_key_id": 1,
            "project_id": "p0",
            "col_project_id": "p0",
            "status_code": 429,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "amount": 0,
            "has_content": False,
            "estimated": False,
        }
    )
    w0_writes["srv-w0-rej"] = 1100
    w0_idmap["rej-w0-0"] = ["srv-w0-rej"]

    # 1 fallback retry request on w0 (attempt 1=503, attempt 2=200 ok)
    requests.append(
        {
            "ID": "fb-w0-0",
            "Account": 0,
            "Result": "ok",
            "Finish": 1000,
            "Status": 200,
            "WorkerIndex": 0,
        }
    )
    logs.append(
        {
            "client": "fb-w0-0",
            "request_id": "srv-w0-fb",
            "user_id": "u0",
            "kid": "1",
            "col_key_id": 1,
            "project_id": "p0",
            "col_project_id": "p0",
            "status_code": 200,
            "prompt_tokens": 16,
            "completion_tokens": 1,
            "amount": 17,
            "has_content": False,
            "estimated": False,
        }
    )
    upstream.extend(
        [
            {
                "bench_id": "fb-w0-0",
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 503,
                "outcome": "http_error",
                "first_content_us": -1,
                "frames_sent": 0,
            },
            {
                "bench_id": "fb-w0-0",
                "endpoint_alias": "fallback",
                "attempt_seq": 2,
                "status": 200,
                "outcome": "ok",
                "first_content_us": 500,
                "frames_sent": 1,
                "usage_reported": True,
                "prompt_tokens": 16,
                "completion_tokens": 1,
            },
        ]
    )
    w0_writes["srv-w0-fb"] = 1100
    w0_idmap["fb-w0-0"] = ["srv-w0-fb"]
    w0_charges["fb-w0-0"] = [
        {
            "user_id": "u0",
            "api_key_id": 1,
            "project_id": "p0",
            "day": day,
            "amount": 17,
            "request_id": "srv-w0-fb",
        }
    ]

    # 2 ok requests on w1
    for i in range(2):
        cid = f"ok-w1-{i}"
        rid = f"srv-w1-{i}"
        requests.append(
            {
                "ID": cid,
                "Account": 1,
                "Result": "ok",
                "Finish": 1000,
                "Status": 200,
                "WorkerIndex": 1,
            }
        )
        logs.append(
            {
                "client": cid,
                "request_id": rid,
                "user_id": "u1",
                "kid": "2",
                "col_key_id": 2,
                "project_id": "p1",
                "col_project_id": "p1",
                "status_code": 200,
                "prompt_tokens": 16,
                "completion_tokens": 1,
                "amount": 17,
                "has_content": False,
                "estimated": False,
            }
        )
        upstream.append(
            {
                "bench_id": cid,
                "endpoint_alias": "primary",
                "attempt_seq": 1,
                "status": 200,
                "outcome": "ok",
                "first_content_us": 500,
                "frames_sent": 1,
                "usage_reported": True,
                "prompt_tokens": 16,
                "completion_tokens": 1,
            }
        )
        w1_writes[rid] = 1100
        w1_idmap[cid] = [rid]
        w1_charges[cid] = [
            {
                "user_id": "u1",
                "api_key_id": 2,
                "project_id": "p1",
                "day": day,
                "amount": 17,
                "request_id": rid,
            }
        ]

    after_c = {
        ("user", "u0", day): (6, 102),
        ("key", "1", day): (6, 102),
        ("scope", "p0", f"d:{day}"): (6, 102),
        ("scope", "p0", f"m:{month}"): (6, 102),
        ("user", "u1", day): (2, 34),
        ("key", "2", day): (2, 34),
        ("scope", "p1", f"d:{day}"): (2, 34),
        ("scope", "p1", f"m:{month}"): (2, 34),
    }

    def _run_rec(*, extra_write: bool = False, extra_charge: bool = False) -> dict[str, Any]:
        s0 = {
            "worker_id": "w0",
            "pid": 2001,
            "generation": 1,
            "mode": "shared",
            "detail_enabled": True,
            "skip_log": False,
            "us": {},
            "writes": {**w0_writes, **({"srv-ghost": 1200} if extra_write else {})},
            "charges": {
                **w0_charges,
                **(
                    {
                        "ghost": [
                            {
                                "user_id": "u0",
                                "api_key_id": 1,
                                "project_id": "p0",
                                "day": day,
                                "amount": 17,
                                "request_id": "srv-ghost",
                            }
                        ]
                    }
                    if extra_charge
                    else {}
                ),
            },
            "unattributed_charges": 0,
            "request_id_map": dict(w0_idmap),
            "timeline": [],
            "busy": list(w0_busy),
            "cancelled": {},
        }
        s1 = {
            "worker_id": "w1",
            "pid": 2002,
            "generation": 1,
            "mode": "shared",
            "detail_enabled": True,
            "skip_log": False,
            "us": {},
            "writes": dict(w1_writes),
            "charges": dict(w1_charges),
            "unattributed_charges": 0,
            "request_id_map": dict(w1_idmap),
            "timeline": [],
            "busy": [],
            "cancelled": {},
        }
        merged, m_errs = merge_worker_probe_samples(
            {"w0": s0, "w1": s1}, expected_workers=roster, expected_accounting_mode="shared"
        )
        assert m_errs == []
        return reconcile_trial(
            requests=requests,
            logs=logs,
            samples=merged,
            owners=owners,
            before_counters={},
            after_counters=after_c,
            contract=contract,
            request_probe="detail",
            upstream=upstream,
            require_drain_evidence=False,
            require_upstream_evidence=True,
            require_probe_evidence=True,
        )

    # 1. Clean run with ok + busy + logged 429 + fallback retry -> PASSES & exact handled_requests!
    clean = _run_rec()
    assert clean["accounted"] is True
    assert clean["issues"] == {}
    # w0 handled: 5 ok + 3 busy + 1 logged 429 + 1 fallback ok = 10 unique requests (NOT max(7, 3) = 7!)
    assert clean["per_worker_evidence"]["w0"]["handled_requests"] == 10
    assert clean["per_worker_evidence"]["w1"]["handled_requests"] == 2

    # Verify report.py worker_skew reports actual handled counts (10 and 2), NOT max (7 and 2)!
    t0 = _make_worker_telemetry(worker_id="w0", pid=2001, wall_sec=10.0, snapshot_seq=1)
    t1 = _make_worker_telemetry(worker_id="w1", pid=2002, wall_sec=10.0, snapshot_seq=1)
    t0_p = _make_worker_telemetry(worker_id="w0", pid=2001, wall_sec=10.5, snapshot_seq=2)
    t1_p = _make_worker_telemetry(worker_id="w1", pid=2002, wall_sec=10.5, snapshot_seq=2)
    tp_rec = build_throughput_trial_record(
        trial_id="rps10-r1",
        repeat_index=1,
        raw_report={
            "target": 10,
            "seconds": 10,
            "complete": False,
            "accounted": True,
            "reservations": 0,
            "load": {
                "scheduled": 12,
                "sent": 12,
                "ok": 8,
                "dropped": 0,
                "complete_rps": 0.8,
                "goodput": 0.8,
                "paired_ok_count": 7,
                "unpaired_ok_count": 0,
                "invalid_pairing_count": 0,
                "multi_attempt_excluded": 1,
                "measured_window_us": 10_000_000,
                "measured_window_sec": 10.0,
                "has_window_time_evidence": True,
                "added_ms": {"n": 7, "p50": 1.0, "p99": 2.0},
                "e2e_ms": {"n": 8, "p50": 5.0, "p99": 6.0},
            },
            "gateway": t0,
            "gateway_by_worker": {"w0": t0, "w1": t1},
            "post_drain_gateway": t0_p,
            "post_drain_gateway_by_worker": {"w0": t0_p, "w1": t1_p},
            "rss": {"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "sample_count": 5},
            "audit": clean,
        },
        warmup_idle_rss_mb=180.0,
        request_probe="detail",
        expected_workers=roster,
        expected_accounting_mode="shared",
    )
    assert tp_rec["cluster"]["worker_skew"]["per_worker_requests"] == {"w0": 10, "w1": 2}
    assert tp_rec["cluster"]["worker_skew"]["max_to_avg_ratio"] == pytest.approx(
        10.0 / 6.0, rel=1e-3
    )

    # 2. Extra ghost write in w0.writes -> MUST FAIL accounting!
    ghost_w = _run_rec(extra_write=True)
    assert ghost_w["accounted"] is False
    assert ghost_w["issues"].get("unexpected_probe_write") == 1

    # 3. Extra ghost charge in w0.charges -> MUST FAIL accounting!
    ghost_c = _run_rec(extra_charge=True)
    assert ghost_c["accounted"] is False
    assert ghost_c["issues"].get("unexpected_probe_charge") == 1


@pytest.mark.unit
def test_review3_missing_window_qsize_stays_none_and_snapshot_seq_must_advance() -> None:
    """Review3 queue & snapshot_seq items: missing window-end qsize fails acceptance; post_drain snapshot_seq must be > window."""
    # 1. W=1 ports 60s acceptance removing window-end qsize -> qsize stays None & target_pass is False!
    t0_no_q = _make_worker_telemetry(
        worker_id="w0", pid=1001, wall_sec=60.0, reset_seq=1, snapshot_seq=7
    )
    del t0_no_q["log_queue"]["qsize"]
    t0_post = _make_worker_telemetry(
        worker_id="w0", pid=1001, wall_sec=60.5, reset_seq=1, snapshot_seq=10, qsize=0
    )
    agg_w1 = aggregate_worker_telemetry(
        per_worker_telemetry={"w0": t0_no_q}, expected_worker_ids=["w0"]
    )
    assert agg_w1["combined_telemetry"]["log_queue"]["qsize"] is None

    roster_w1 = [
        {
            "worker_id": "w0",
            "pid": 1001,
            "generation": 1,
            "accounting_mode": "shared",
            "config_version": "v1",
        }
    ]
    raw_tp_no_q = {
        "target": 1000,
        "seconds": 60,
        "complete": True,
        "accounted": True,
        "reservations": 0,
        "load": {
            "scheduled": 60000,
            "sent": 60000,
            "ok": 60000,
            "dropped": 0,
            "complete_rps": 1000.0,
            "completed_in_window": 60000,
            "measured_window_us": 60_000_000,
            "measured_window_sec": 60.0,
            "has_window_time_evidence": True,
            "goodput": 1000.0,
            "paired_ok_count": 60000,
            "unpaired_ok_count": 0,
            "invalid_pairing_count": 0,
            "multi_attempt_excluded": 0,
            "negative_added_ttft_count": 0,
            "negative_added_e2e_count": 0,
            "mock_dropped_events": 0,
            "mock_dropped_timings": 0,
            "added_ms": {"n": 60000, "p50": 5.0, "p99": 12.0},
            "e2e_ms": {"n": 60000, "p50": 15.0, "p99": 22.0},
        },
        "gateway": t0_no_q,
        "gateway_by_worker": {"w0": t0_no_q},
        "post_drain_gateway": t0_post,
        "post_drain_gateway_by_worker": {"w0": t0_post},
        "rss": {"avg_mb": 200.0, "peak_mb": 210.0, "end_mb": 205.0, "sample_count": 10},
        "synchronized_queue_snapshots": [(10.0, {"w0": 0}), (30.0, {"w0": 0}), (50.0, {"w0": 0})],
        "audit": {"accounted": True, "issues": {}, "reservations_after": 0},
    }
    rec_no_q = build_throughput_trial_record(
        trial_id="rps1000-noq",
        repeat_index=1,
        raw_report=raw_tp_no_q,
        warmup_idle_rss_mb=180.0,
        worker_pid=1001,
        request_probe="detail",
        check_mode="acceptance",
        expected_workers=roster_w1,
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert rec_no_q["verdict"]["target_pass"] is False
    assert "missing_log_queue_evidence" in rec_no_q["verdict"]["reasons"]

    # 2. W=2 where w1 omits qsize (or is missing) -> combined qsize is None!
    t0_ok = _make_worker_telemetry(
        worker_id="w0", pid=1001, wall_sec=60.0, reset_seq=1, snapshot_seq=7, qsize=0
    )
    t1_no_q = _make_worker_telemetry(
        worker_id="w1", pid=1002, wall_sec=60.0, reset_seq=1, snapshot_seq=7
    )
    del t1_no_q["log_queue"]["qsize"]
    agg_w2_noq = aggregate_worker_telemetry(
        per_worker_telemetry={"w0": t0_ok, "w1": t1_no_q}, expected_worker_ids=["w0", "w1"]
    )
    assert agg_w2_noq["combined_telemetry"]["log_queue"]["qsize"] is None
    agg_w2_miss = aggregate_worker_telemetry(
        per_worker_telemetry={"w0": t0_ok}, expected_worker_ids=["w0", "w1"]
    )
    assert agg_w2_miss["combined_telemetry"]["log_queue"]["qsize"] is None

    # 3. snapshot_seq progression: positive (10 > 7), duplicate (7 == 7), missing (None), regressed (6 < 7), reset_seq changed.
    assert (
        validate_post_drain_snapshot_progression(
            expected_workers=roster_w1,
            window_snapshots_by_worker={"w0": t0_ok},
            post_drain_snapshots_by_worker={"w0": t0_post},
        )
        == []
    )

    # Duplicate snapshot_seq=7 (reusing t0 as both window and post-drain) -> FAILS!
    dup_errs = validate_post_drain_snapshot_progression(
        expected_workers=roster_w1,
        window_snapshots_by_worker={"w0": t0_ok},
        post_drain_snapshots_by_worker={"w0": t0_ok},
    )
    assert any("post_drain:duplicate_worker_snapshot_seq:w0" in e for e in dup_errs)
    raw_tp_dup = {
        **raw_tp_no_q,
        "gateway": t0_ok,
        "gateway_by_worker": {"w0": t0_ok},
        "post_drain_gateway": t0_ok,
        "post_drain_gateway_by_worker": {"w0": t0_ok},
    }
    rec_dup = build_throughput_trial_record(
        trial_id="rps1000-dupseq",
        repeat_index=1,
        raw_report=raw_tp_dup,
        warmup_idle_rss_mb=180.0,
        worker_pid=1001,
        request_probe="detail",
        check_mode="acceptance",
        expected_workers=roster_w1,
        expected_accounting_mode="shared",
        expected_config_version="v1",
    )
    assert rec_dup["verdict"]["valid"] is False
    assert any("duplicate_worker_snapshot_seq:w0" in r for r in rec_dup["verdict"]["reasons"])

    # Missing snapshot_seq -> FAILS!
    t0_post_noseq = _make_worker_telemetry(
        worker_id="w0", pid=1001, wall_sec=60.5, reset_seq=1, snapshot_seq=None
    )
    miss_errs = validate_post_drain_snapshot_progression(
        expected_workers=roster_w1,
        window_snapshots_by_worker={"w0": t0_ok},
        post_drain_snapshots_by_worker={"w0": t0_post_noseq},
    )
    assert any("post_drain:missing_worker_snapshot_seq:w0" in e for e in miss_errs)

    # Regressed snapshot_seq (6 < 7) -> FAILS!
    t0_post_reg = _make_worker_telemetry(
        worker_id="w0", pid=1001, wall_sec=60.5, reset_seq=1, snapshot_seq=6
    )
    reg_errs = validate_post_drain_snapshot_progression(
        expected_workers=roster_w1,
        window_snapshots_by_worker={"w0": t0_ok},
        post_drain_snapshots_by_worker={"w0": t0_post_reg},
    )
    assert any("post_drain:regressed_worker_snapshot_seq:w0" in e for e in reg_errs)

    # Changed reset_seq between window and post-drain -> FAILS!
    t0_post_r2 = _make_worker_telemetry(
        worker_id="w0", pid=1001, wall_sec=60.5, reset_seq=2, snapshot_seq=10
    )
    rseq_errs = validate_post_drain_snapshot_progression(
        expected_workers=roster_w1,
        window_snapshots_by_worker={"w0": t0_ok},
        post_drain_snapshots_by_worker={"w0": t0_post_r2},
    )
    assert any("post_drain:reset_seq_changed_since_window:w0" in e for e in rseq_errs)


@pytest.mark.unit
@pytest.mark.parametrize("workers", [1, 2])
def test_ports_reconcile_late_mock_events_after_drain(
    workers: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from benchmark.streaming import run

    cluster = MagicMock()
    cluster.workers = [MagicMock(worker_id=f"w{i}") for i in range(workers)]
    cluster.samples_all.return_value = ({}, {}, None)
    events = tmp_path / "events.json"
    events.write_text('[{"seq":1}]')
    records = tmp_path / "records.json"
    records.write_text("[]")
    drain = MagicMock(return_value=({}, {"active_streams": 0}, {}, 0.05, False, []))
    monkeypatch.setattr(run, "_wait_backend_drain_cluster", drain)
    monkeypatch.setattr(
        run, "_snapshot_streaming_post_trial_async", AsyncMock(return_value=({}, [], 0))
    )
    monkeypatch.setattr(run, "merge_worker_probe_samples", lambda *a, **kw: ({}, []))
    audit = MagicMock(return_value={})
    monkeypatch.setattr(run, "reconcile_trial", audit)

    def tail(url: str, **kwargs: Any) -> dict[str, Any]:
        assert drain.called and url.endswith("/__mock__/events?after=1")
        return {"events": [{"seq": 1}, {"seq": 2}, {"seq": 2}], "dropped_events": 3}

    monkeypatch.setattr(run.harness, "_http_json", tail)
    for previous in (1, 4):
        run._finish_streaming_trial_audit_cluster(
            db_handle=MagicMock(),
            cluster=cluster,
            mock_url="http://127.0.0.1:9998",
            last_log_id=0,
            before_counters={},
            owners=[],
            records_path=records,
            mock_events_path=events,
            contract=MagicMock(),
            request_probe="detail",
            window_tel_by_worker={},
            expected_accounting_mode="shared",
            mock_dropped_events=previous,
        )
        evidence = audit.call_args.kwargs
        assert evidence["upstream"] == [{"seq": 1}, {"seq": 2}]
        assert evidence["drain_state"]["mock_dropped_events"] == max(3, previous)
