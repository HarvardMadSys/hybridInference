"""Unit and negative tests for benchmark foundation (RunSpec, CPU plan, engine, reports, compare)."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from argparse import Namespace
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from benchmark.cli import main as bench_cli_main, parse_args_to_run_spec
from benchmark.common import harness
from benchmark.common.cluster import (
    EngineInfo,
    ResourceScope,
    compute_rss_memory_metrics,
    file_sha256,
    probe_engine_version,
    resolve_go_engine,
)
from benchmark.common.config import (
    ConfigError,
    CpuPlan,
    DataSpec,
    DeploymentSpec,
    ExperimentSpec,
    ObservabilitySpec,
    RoutingSpec,
    RunSpec,
    TrafficSpec,
    build_execution_plan,
    cpu_plan_from_legacy_seven,
    load_cpu_plan,
    preset_run_spec,
    validate_cpu_plan,
    validate_run_spec,
)
from benchmark.common.database import DatabaseHandle
from benchmark.common.report import (
    SCHEMA_VERSION,
    build_manifest,
    build_reproduce_command,
    build_streaming_trial_record,
    build_throughput_trial_record,
    load_run_bundle,
    write_run_bundle,
)
from benchmark.compare import compare_runs, format_comparison_markdown, main as compare_cli_main
from benchmark.streaming import run as streaming_run
from benchmark.throughput import run as throughput_run


def _fake_engine_info(*, source_matches: bool = True) -> EngineInfo:
    return EngineInfo(
        mode="source",
        binary_path=Path("/tmp/fake/gateway_bench_engine"),
        binary_sha256="a" * 64,
        build_version="abc1234+bbbbbbbbbbbb",
        built_source_sha256="b" * 64,
        built_git_commit="abc1234",
        current_source_sha256="b" * 64 if source_matches else "c" * 64,
        current_git_commit="abc1234",
        source_matches=source_matches,
        go_version="go1.25.4",
        goos="linux",
        goarch="amd64",
    )


def _sample_streaming_load(
    *,
    conc: int = 128,
    avg_active: float = 126.0,
    fps: float = 5040.0,
    ttft_p99: float = 12.5,
    duration_sec: float = 60.0,
    valid_run: bool = True,
) -> dict[str, Any]:
    return {
        "concurrency": conc,
        "duration_sec": duration_sec,
        "target_frames_per_sec": conc * 40.0,
        "delivered_frames_per_sec": fps,
        "requests_started": 128,
        "streams_completed": 128,
        "drain_timed_out": 0,
        "valid_run": valid_run,
        "invalid_reasons": [] if valid_run else ["telemetry_snapshot_missing"],
        "avg_active_streams": avg_active,
        "peak_active_streams": conc,
        "error_rate": 0.0,
        "window_error_rate": 0.0,
        "error_reasons": {},
        "added_ttft_ms": {"count": 128, "p50": 3.0, "p95": 8.0, "p99": ttft_p99, "max": 20.0},
        "itl_ms": {"count": 4000, "p50": 25.0, "p95": 26.0, "p99": 27.0, "max": 35.0},
        "integrity": {
            "missing_frames": 0,
            "duplicate_frames": 0,
            "out_of_order_frames": 0,
            "truncated_streams": 0,
            "stream_read_errors": 0,
        },
    }


def _sample_telemetry(*, cpu_pct: float = 64.0, wall_sec: float = 60.0) -> dict[str, Any]:
    return {
        "rusage": {"cpu_percent": cpu_pct, "user_sec": 30.0, "sys_sec": 8.4, "wall_sec": wall_sec},
        "event_loop_lag_ms": {"count": 600, "p50": 0.2, "p95": 0.8, "p99": 1.5, "max": 4.0},
        "db_pools": {"database_busy_errors": 0},
        "log_queue": {"dropped_window": 0, "failed_window": 0},
    }


@pytest.mark.unit
def test_cpu_plan_validation_and_negative_cases(tmp_path: Path) -> None:
    """CPU plans validate versions, unknown keys, overlaps, cpuset bounds, and SMT siblings."""
    good_file = tmp_path / "cpu.json"
    good_file.write_text(
        json.dumps(
            {
                "version": 1,
                "gateway": [0, 2, 4, 6],
                "load": [8, 10],
                "mock": [12, 14],
                "postgres": [16, 18],
            }
        ),
        encoding="utf-8",
    )
    plan = load_cpu_plan(good_file)
    # Pair (2k, 2k+1) are SMT siblings on a 16-core/32-thread EPYC.
    siblings = {c: f"{(c // 2) * 2},{(c // 2) * 2 + 1}" for c in range(32)}
    alloc = validate_cpu_plan(
        plan,
        workers=1,
        db_mode="private-tmpfs",
        allowed_cpus=tuple(range(32)),
        sibling_reader=siblings.get,
    )
    assert alloc.active_roles["gateway"] == (0,)
    assert alloc.unused_gateway_cpus == (2, 4, 6)
    assert alloc.topology_checked is True and alloc.shared is False

    # Unknown key in JSON fails fast.
    bad_key = tmp_path / "bad_key.json"
    bad_key.write_text(json.dumps({"version": 1, "gateway": [0], "extra": [2]}), encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown keys"):
        load_cpu_plan(bad_key)

    # Overlapping logical CPU across roles fails.
    overlap = CpuPlan(version=1, gateway=(0,), load=(0, 2), mock=(4,), postgres=(6,))
    with pytest.raises(ConfigError, match="overlaps"):
        validate_cpu_plan(
            overlap,
            workers=1,
            db_mode="private-tmpfs",
            allowed_cpus=tuple(range(32)),
            sibling_reader=siblings.get,
        )

    # SMT sibling collision (CPU 0 and CPU 1 share physical core 0) fails.
    smt_clash = CpuPlan(version=1, gateway=(0,), load=(1,), mock=(4,), postgres=(6,))
    with pytest.raises(ConfigError, match="SMT siblings"):
        validate_cpu_plan(
            smt_clash,
            workers=1,
            db_mode="private-tmpfs",
            allowed_cpus=tuple(range(32)),
            sibling_reader=siblings.get,
        )

    # CPU outside allowed cpuset fails.
    outside = CpuPlan(version=1, gateway=(0,), load=(2,), mock=(4,), postgres=(20,))
    with pytest.raises(ConfigError, match="outside allowed cpuset"):
        validate_cpu_plan(
            outside,
            workers=1,
            db_mode="private-tmpfs",
            allowed_cpus=tuple(range(16)),
            sibling_reader=siblings.get,
        )

    # Legacy 7-CPU parser maps roles and rejects bad counts.
    legacy = cpu_plan_from_legacy_seven("0,2,4,6,8,10,12")
    assert legacy.gateway == (0,) and legacy.mock == (2, 4) and legacy.load == (6, 8)
    with pytest.raises(ConfigError, match="7 distinct"):
        cpu_plan_from_legacy_seven("0,2,4")


@pytest.mark.unit
def test_run_spec_conflicts_and_unsupported_modes(tmp_path: Path) -> None:
    """Conflicting CLI flags, invalid DB names, existing outputs, and unsupported modes fail fast."""
    with pytest.raises(ConfigError, match="not both"):
        parse_args_to_run_spec(["--suite", "smoke", "--scenario", "streaming"])

    with pytest.raises(ConfigError, match="conflicting flags"):
        parse_args_to_run_spec(
            ["--scenario", "streaming", "--mode", "regression", "--check", "acceptance"]
        )

    with pytest.raises(ConfigError, match="invalid for streaming"):
        parse_args_to_run_spec(["--scenario", "streaming", "--mode", "local"])

    with pytest.raises(ConfigError, match="conflicting flags"):
        parse_args_to_run_spec(
            ["--scenario", "throughput", "--mode", "local", "--accounting", "shared"]
        )

    # Unimplemented execution modes are cleanly rejected during preflight validation.
    for bad_spec, match in [
        (
            RunSpec(
                experiment=ExperimentSpec(scenario="mixed"),
                deployment=DeploymentSpec(workers=1),
            ),
            "requires TrafficSpec.mixed",
        ),
        (
            RunSpec(
                experiment=ExperimentSpec(scenario="streaming"),
                deployment=DeploymentSpec(workers=2, topology="single"),
            ),
            "requires topology='ports'",
        ),
        (
            RunSpec(
                experiment=ExperimentSpec(scenario="streaming"),
                deployment=DeploymentSpec(workers=2, topology="proxy"),
            ),
            "not supported yet",
        ),
        (
            RunSpec(
                experiment=ExperimentSpec(scenario="streaming"),
                routing=RoutingSpec(router="routewise"),
            ),
            "only router='fixed'",
        ),
        (
            RunSpec(
                experiment=ExperimentSpec(scenario="streaming"),
                traffic=TrafficSpec(protocol="responses"),
            ),
            "deferred",
        ),
        (
            RunSpec(
                experiment=ExperimentSpec(scenario="throughput"),
                traffic=TrafficSpec(frames=0),
                data=DataSpec(db_mode="shared-local"),
            ),
            "private PostgreSQL",
        ),
        (
            RunSpec(
                experiment=ExperimentSpec(scenario="streaming"),
                data=DataSpec(db_name="production_db"),
            ),
            "_test_",
        ),
        (
            RunSpec(
                experiment=ExperimentSpec(scenario="throughput"),
                traffic=TrafficSpec(frames=0),
                data=DataSpec(db_mode="private-tmpfs", prefill_rows=10_000_000),
            ),
            "private-disk",
        ),
    ]:
        with pytest.raises(ConfigError, match=match):
            validate_run_spec(bad_spec)

    # Non-empty output dir cannot be reused.
    used_dir = tmp_path / "existing"
    used_dir.mkdir()
    (used_dir / "keep.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ConfigError, match="must not be reused"):
        validate_run_spec(
            preset_run_spec("smoke", output_dir=used_dir),
        )


@pytest.mark.unit
def test_plan_only_cli_outputs_valid_json_without_starting_services(capsys: Any) -> None:
    """``--plan-only`` returns a structured execution plan with zero external side effects."""
    rc = bench_cli_main(["--suite", "smoke", "--plan-only"])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["schema_version"] == 1
    assert plan["plan_only"] is True
    assert plan["run_spec"]["experiment"]["scenario"] == "streaming"
    assert plan["resource_budget"]["workers"] == 1
    assert plan["trial_count"] >= 2

    # Invalid configuration returns non-zero cleanly.
    rc_bad = bench_cli_main(["--scenario", "streaming", "--workers", "4", "--plan-only"])
    assert rc_bad == 2


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("go") is None, reason="go toolchain required")
def test_prebuilt_go_engine_version_check_and_stale_rejection(tmp_path: Path) -> None:
    """Source build embeds SHA256; prebuilt verification accepts match and rejects stale source."""
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    src_info = resolve_go_engine(build_dir)
    assert src_info.mode == "source"
    assert src_info.source_matches is True
    assert len(src_info.binary_sha256) == 64
    assert src_info.built_source_sha256 == src_info.current_source_sha256

    # Reusing the exact prebuilt binary against the same engine.go succeeds.
    prebuilt_info = resolve_go_engine(tmp_path / "unused", engine_bin=src_info.binary_path)
    assert prebuilt_info.mode == "prebuilt"
    assert prebuilt_info.source_matches is True
    assert prebuilt_info.binary_sha256 == src_info.binary_sha256
    assert prebuilt_info.build_version == src_info.build_version

    # Mutated engine.go simulates a stale prebuilt binary -> MUST fail by default.
    fake_src = tmp_path / "modified_engine.go"
    fake_src.write_text("// modified source\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="SHA256 mismatch"):
        resolve_go_engine(
            tmp_path / "unused2",
            engine_bin=src_info.binary_path,
            engine_src=fake_src,
        )

    # Diagnostic override explicitly flags source_matches=False.
    diag_info = resolve_go_engine(
        tmp_path / "unused3",
        engine_bin=src_info.binary_path,
        allow_stale=True,
        engine_src=fake_src,
    )
    assert diag_info.source_matches is False
    assert diag_info.built_source_sha256 != diag_info.current_source_sha256


@pytest.mark.unit
def test_rss_memory_metrics_and_insufficient_sampling_returns_null() -> None:
    """Memory metrics compute idle, steady, and incremental KiB/stream, or null when insufficient."""
    ok = compute_rss_memory_metrics(
        warmup_idle_rss_mb=100.0,
        rss_summary={
            "avg_mb": 150.0,
            "peak_mb": 160.0,
            "end_mb": 145.0,
            "all_peak_mb": 162.0,
            "steady_sample_count": 10,
        },
        avg_active_streams=100.0,
    )
    assert ok["warmup_idle_rss_mb"] == 100.0
    assert ok["steady_rss_avg_mb"] == 150.0
    assert ok["steady_rss_peak_mb"] == 160.0
    assert ok["incremental_rss_per_active_stream_kb"] == 512.0
    assert ok["incremental_peak_rss_per_active_stream_kb"] == 614.4
    assert ok["missing_reasons"] == []

    # Missing idle baseline -> null incremental metric.
    no_idle = compute_rss_memory_metrics(
        warmup_idle_rss_mb=None,
        rss_summary={"avg_mb": 150.0, "peak_mb": 160.0, "steady_sample_count": 5},
        avg_active_streams=100.0,
    )
    assert no_idle["warmup_idle_rss_mb"] is None
    assert no_idle["incremental_rss_per_active_stream_kb"] is None
    assert "warmup_idle_rss_unavailable" in no_idle["missing_reasons"]

    # Zero steady-state samples -> null steady & incremental metrics.
    no_steady = compute_rss_memory_metrics(
        warmup_idle_rss_mb=100.0,
        rss_summary={"avg_mb": 0.0, "peak_mb": 0.0, "steady_sample_count": 0},
        avg_active_streams=100.0,
    )
    assert no_steady["steady_rss_avg_mb"] is None
    assert no_steady["incremental_rss_per_active_stream_kb"] is None

    # Non-streaming or < 1 active stream -> null incremental metric.
    non_stream = compute_rss_memory_metrics(
        warmup_idle_rss_mb=100.0,
        rss_summary={"avg_mb": 120.0, "peak_mb": 125.0, "steady_sample_count": 5},
        avg_active_streams=None,
    )
    assert non_stream["steady_rss_avg_mb"] == 120.0
    assert non_stream["incremental_rss_per_active_stream_kb"] is None
    assert "active_streams_below_threshold" in non_stream["missing_reasons"]


@pytest.mark.unit
def test_report_bundle_verdicts_and_compare_compatibility(tmp_path: Path) -> None:
    """Versioned reports enforce layered verdicts and compare rejects incompatible runs."""
    spec_base = preset_run_spec("smoke")
    alloc = validate_run_spec(spec_base)
    eng = _fake_engine_info()

    # Section 9.1 acceptance anti-example: C=1000 with 980.5 active & 39315 fps passes legacy 98%
    # but MUST fail strict #2118 acceptance target_pass.
    strict_anti = build_streaming_trial_record(
        trial_id="c1000-r1",
        repeat_index=1,
        load=_sample_streaming_load(
            conc=1000, avg_active=980.5, fps=39315.0, ttft_p99=10.0, duration_sec=3600.0
        ),
        telemetry=_sample_telemetry(cpu_pct=50.0, wall_sec=3600.0),
        rss={"avg_mb": 200.0, "peak_mb": 220.0, "end_mb": 210.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        check_mode="acceptance",
    )
    assert strict_anti["verdict"]["legacy_pass"] is True
    assert strict_anti["verdict"]["target_pass"] is False
    assert strict_anti["verdict"]["accounted"] is None

    # Throughput overloaded 503 example: valid=True, delivery_pass=False, accounted=True.
    overloaded = build_throughput_trial_record(
        trial_id="rps350-r1",
        repeat_index=1,
        raw_report={
            "target": 350,
            "seconds": 60,
            "prefix": "run0",
            "load": {
                "scheduled": 21000,
                "sent": 21000,
                "ok": 19500,
                "dropped": 0,
                "late_writes": 0,
                "scheduled_rps": 350.0,
                "sent_rps": 350.0,
                "complete_rps": 325.0,
                "cohort_rps": 325.0,
                "goodput": 320.0,
                "peak": 120,
                "e2e_ms": {"n": 19500, "p50": 12.0, "p95": 40.0, "p99": 90.0, "max": 200.0},
                "added_ms": {"n": 19500, "p50": 2.0, "p95": 15.0, "p99": 40.0, "max": 80.0},
                "scheduler_ms": {"n": 21000, "p50": 0.1, "p95": 0.3, "p99": 0.8, "max": 2.0},
                "outcomes": {"200/ok": 19500, "503/service is busy": 1500},
            },
            "gateway": _sample_telemetry(cpu_pct=82.0),
            "rss": {"avg_mb": 140.0, "peak_mb": 148.0, "end_mb": 142.0, "steady_sample_count": 12},
            "audit": {
                "issues": {},
                "rows": 19500,
                "expected_micro_usd": 331500,
                "charged_micro_usd": 331500,
            },
            "reservations": 0,
            "accounted": True,
            "complete": False,
        },
        warmup_idle_rss_mb=110.0,
    )
    assert overloaded["verdict"]["valid"] is True
    assert overloaded["verdict"]["delivery_pass"] is False
    assert overloaded["verdict"]["accounted"] is True
    assert overloaded["memory"]["incremental_rss_per_active_stream_kb"] is None

    # Write two comparable runs across different git commits (CPU 64% -> 56% = -8pp, -12.5%).
    base_dir, cand_dir, diff_db_dir = tmp_path / "base", tmp_path / "cand", tmp_path / "diff_db"
    m_base = build_manifest(
        spec=spec_base,
        allocation=alloc,
        engine=eng,
        database={"mode": "private-tmpfs", "io_available": False, "sampled_device": None},
        git_info={"commit": "aaaa111", "full_sha": "a" * 40, "dirty": False},
        run_id="run-base",
    )
    m_cand = build_manifest(
        spec=spec_base,
        allocation=alloc,
        engine=eng,
        database={"mode": "private-tmpfs", "io_available": False, "sampled_device": None},
        git_info={"commit": "bbbb222", "full_sha": "b" * 40, "dirty": False},
        run_id="run-cand",
    )
    t_base = build_streaming_trial_record(
        trial_id="c2-r1",
        repeat_index=1,
        load=_sample_streaming_load(conc=2, avg_active=2.0, fps=80.0, ttft_p99=10.0),
        telemetry=_sample_telemetry(cpu_pct=64.0),
        rss={"avg_mb": 120.0, "peak_mb": 124.0, "end_mb": 121.0, "steady_sample_count": 5},
        warmup_idle_rss_mb=100.0,
    )
    t_cand = build_streaming_trial_record(
        trial_id="c2-r1",
        repeat_index=1,
        load=_sample_streaming_load(conc=2, avg_active=2.0, fps=80.0, ttft_p99=8.0),
        telemetry=_sample_telemetry(cpu_pct=56.0),
        rss={"avg_mb": 116.0, "peak_mb": 120.0, "end_mb": 117.0, "steady_sample_count": 5},
        warmup_idle_rss_mb=100.0,
    )
    write_run_bundle(
        base_dir, m_base, [t_base], timelines={"c2-r1": [{"elapsed_s": 1.0, "rss_mb": 120.0}]}
    )
    write_run_bundle(
        cand_dir, m_cand, [t_cand], timelines={"c2-r1": [{"elapsed_s": 1.0, "rss_mb": 116.0}]}
    )

    loaded_m, loaded_t = load_run_bundle(base_dir)
    assert loaded_m["schema_version"] == SCHEMA_VERSION
    assert loaded_t["trials"][0]["memory"]["warmup_idle_rss_mb"] == 100.0
    assert "warmup_idle_rss_mb" in (base_dir / "trial.json").read_text(encoding="utf-8")
    assert "Idle RSS (MiB)" in (base_dir / "summary.md").read_text(encoding="utf-8")

    cmp_ok = compare_runs(base_dir, cand_dir)
    assert cmp_ok["compatible"] is True
    cpu_m = cmp_ok["pairs"][0]["metrics"]["cpu_percent"]
    assert cpu_m["abs_diff"] == -8.0 and cpu_m["rel_diff_pct"] == -12.5
    assert "cpu_percent" in format_comparison_markdown(cmp_ok)
    assert compare_cli_main([str(base_dir), str(cand_dir)]) == 0

    # Incompatible db_mode MUST be rejected by compare (exit code 2).
    spec_disk = preset_run_spec("smoke", db_mode="private-disk")
    m_disk = build_manifest(
        spec=spec_disk,
        allocation=validate_run_spec(spec_disk),
        engine=eng,
        database={"mode": "private-disk", "io_available": True, "sampled_device": "vda"},
        git_info={"commit": "bbbb222", "full_sha": "b" * 40, "dirty": False},
        run_id="run-disk",
    )
    write_run_bundle(diff_db_dir, m_disk, [t_cand])
    cmp_bad = compare_runs(base_dir, diff_db_dir)
    assert cmp_bad["compatible"] is False
    assert any(mm["field"] == "db_mode" for mm in cmp_bad["mismatches"])
    assert compare_cli_main([str(base_dir), str(diff_db_dir)]) == 2

    # Unsupported schema_version MUST be rejected by load_run_bundle / compare.
    bad_ver = tmp_path / "bad_ver"
    write_run_bundle(bad_ver, m_cand, [t_cand])
    man_p = bad_ver / "manifest.json"
    man_p.write_text(json.dumps({**m_cand, "schema_version": 99}), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported schema_version"):
        load_run_bundle(bad_ver)
    assert compare_cli_main([str(base_dir), str(bad_ver)]) == 2


@pytest.mark.unit
def test_resource_scope_cleans_up_on_mid_startup_failure() -> None:
    """Processes registered before a mid-startup error are terminated with zero stragglers."""
    proc_box: list[subprocess.Popen[Any]] = []
    with pytest.raises(RuntimeError, match="boom"), ResourceScope() as scope:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        proc_box.append(proc)
        scope.register("dummy", proc)
        assert "dummy" in scope.active_pids()
        raise RuntimeError("boom")
    assert proc_box[0].poll() is not None


@pytest.mark.unit
@pytest.mark.skipif(shutil.which("make") is None, reason="requires make")
def test_unified_make_bench_entrypoint() -> None:
    """``make bench`` exposes unified CLI help and ``--plan-only``."""
    repo_root = Path(__file__).resolve().parents[3]
    res = subprocess.run(
        ["make", "-s", "bench", "UV_RUN=env", "ARGS=--suite smoke --plan-only"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    plan = json.loads(res.stdout)
    assert plan["plan_only"] is True
    assert plan["run_spec"]["experiment"]["suite"] == "smoke"


@pytest.mark.unit
def test_build_execution_plan_for_both_scenarios() -> None:
    """Execution plan summarizes combinations and resource budgets for streaming and throughput."""
    for suite in ("smoke", "throughput-smoke"):
        spec = preset_run_spec(suite)
        alloc = validate_run_spec(spec)
        plan = build_execution_plan(spec, alloc)
        assert plan["trial_count"] >= 2
        assert plan["resource_budget"]["min_nofile"] >= 256


@pytest.mark.unit
def test_compare_rejects_slo_cpu_engine_warm_and_runtime_drift(tmp_path: Path) -> None:
    """Identical latencies with looser slo_ms (or different CPU/engine/warm/analytics) must not compare."""
    eng_a = _fake_engine_info()
    spec_150 = RunSpec(
        experiment=ExperimentSpec(scenario="throughput", warm_sec=1.0, duration_sec=3.0),
        deployment=DeploymentSpec(
            workers=1, cpu_plan=CpuPlan(gateway=(0,), load=(2,), mock=(4,), postgres=(6,))
        ),
        traffic=TrafficSpec(
            rates=(2,),
            slo_ms=150,
            in_flight_limit=128,
            direct_rate=10,
            direct_seconds=2,
            frames=0,
            prompt_bytes=1024,
        ),
        data=DataSpec(
            db_mode="private-tmpfs", accounts=16, accounting_mode="local", analytics=False
        ),
        observability=ObservabilitySpec(request_probe="detail"),
    )
    spec_250 = RunSpec(
        experiment=spec_150.experiment,
        deployment=spec_150.deployment,
        traffic=TrafficSpec(
            rates=(2,),
            slo_ms=250,
            in_flight_limit=128,
            direct_rate=10,
            direct_seconds=2,
            frames=0,
            prompt_bytes=1024,
        ),
        data=spec_150.data,
        observability=spec_150.observability,
    )
    siblings = {c: f"{(c // 2) * 2},{(c // 2) * 2 + 1}" for c in range(32)}
    alloc_a = validate_run_spec(
        spec_150, allowed_cpus=tuple(range(32)), sibling_reader=siblings.get
    )
    alloc_b = validate_run_spec(
        spec_250, allowed_cpus=tuple(range(32)), sibling_reader=siblings.get
    )

    def _req_trial(goodput: float) -> dict[str, Any]:
        return build_throughput_trial_record(
            trial_id="rps2-r1",
            repeat_index=1,
            raw_report={
                "target": 2,
                "seconds": 3,
                "prefix": "run0",
                "load": {
                    "scheduled": 6,
                    "sent": 6,
                    "ok": 6,
                    "dropped": 0,
                    "late_writes": 0,
                    "scheduled_rps": 2.0,
                    "sent_rps": 2.0,
                    "complete_rps": 2.0,
                    "cohort_rps": 2.0,
                    "goodput": goodput,
                    "peak": 1,
                    "e2e_ms": {"n": 6, "p50": 100.0, "p95": 200.0, "p99": 200.0, "max": 200.0},
                    "added_ms": {"n": 6, "p50": 10.0, "p95": 20.0, "p99": 20.0, "max": 20.0},
                    "scheduler_ms": {"n": 6, "p50": 0.1, "p95": 0.2, "p99": 0.2, "max": 0.2},
                    "outcomes": {"200/ok": 6},
                },
                "gateway": _sample_telemetry(cpu_pct=5.0, wall_sec=3.0),
                "rss": {
                    "avg_mb": 120.0,
                    "peak_mb": 120.0,
                    "end_mb": 120.0,
                    "steady_sample_count": 3,
                },
                "audit": {
                    "issues": {},
                    "rows": 6,
                    "expected_micro_usd": 102,
                    "charged_micro_usd": 102,
                },
                "reservations": 0,
                "accounted": True,
                "complete": True,
            },
            warmup_idle_rss_mb=120.0,
        )

    dir_150, dir_250 = tmp_path / "slo150", tmp_path / "slo250"
    write_run_bundle(
        dir_150,
        build_manifest(
            spec=spec_150,
            allocation=alloc_a,
            engine=eng_a,
            database={"mode": "private-tmpfs", "durability": {"fsync": "on"}},
        ),
        [_req_trial(1.0)],
    )
    write_run_bundle(
        dir_250,
        build_manifest(
            spec=spec_250,
            allocation=alloc_b,
            engine=eng_a,
            database={"mode": "private-tmpfs", "durability": {"fsync": "on"}},
        ),
        [_req_trial(2.0)],
    )
    cmp_slo = compare_runs(dir_150, dir_250)
    assert cmp_slo["compatible"] is False
    assert any(m["field"] == "slo_ms" for m in cmp_slo["mismatches"])
    assert compare_cli_main([str(dir_150), str(dir_250)]) == 2

    # Different CPU active roles, engine source SHA, warm_sec, analytics, or in_flight_limit also fail.
    dir_mut = tmp_path / "mut"
    m_mut = build_manifest(
        spec=spec_150,
        allocation=alloc_a,
        engine=eng_a,
        database={"mode": "private-tmpfs", "durability": {"fsync": "on"}},
    )
    m_mut["cpu_allocation"]["active_roles"]["gateway"] = [8]
    m_mut["engine"]["current_source_sha256"] = "d" * 64
    m_mut["run_spec"]["experiment"]["warm_sec"] = 5.0
    m_mut["run_spec"]["data"]["analytics"] = True
    m_mut["run_spec"]["traffic"]["in_flight_limit"] = 256
    write_run_bundle(dir_mut, m_mut, [_req_trial(1.0)])
    cmp_mut = compare_runs(dir_150, dir_mut)
    assert cmp_mut["compatible"] is False
    fields = {m["field"] for m in cmp_mut["mismatches"]}
    assert {
        "cpu_active_roles",
        "engine.current_source_sha256",
        "warm_sec",
        "analytics",
        "in_flight_limit",
    } <= fields


@pytest.mark.unit
def test_streaming_config_fidelity_and_unsupported_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Streaming rejects unsupported flags and faithfully passes request_pool, accounts, interval=0."""
    for argv, match in [
        (["--scenario", "streaming", "--prefill", "1000000", "--plan-only"], "--prefill"),
        (["--scenario", "streaming", "--analytics", "--plan-only"], "--analytics"),
        (["--scenario", "streaming", "--cases", "--plan-only"], "--cases"),
    ]:
        spec, _ = parse_args_to_run_spec(argv)
        with pytest.raises(ConfigError, match=match):
            validate_run_spec(spec)

    # Streaming supports --accounting shared as well as local.
    shared_stream_spec, _ = parse_args_to_run_spec(
        ["--scenario", "streaming", "--accounting", "shared", "--plan-only"]
    )
    validate_run_spec(shared_stream_spec)
    assert shared_stream_spec.data.accounting_mode == "shared"

    # Streaming supports --request-probe detail|light|no-log for per-request reconciliation.
    for probe_mode in ("detail", "light", "no-log"):
        probe_spec, _ = parse_args_to_run_spec(
            ["--suite", "smoke", "--request-probe", probe_mode, "--plan-only"]
        )
        validate_run_spec(probe_spec)
        assert probe_spec.observability.request_probe == probe_mode

    # Explicit --accounts 1 with --concurrencies 1000 is preserved verbatim; omitted --accounts computes 532 upfront.
    spec_hot, _ = parse_args_to_run_spec(
        ["--scenario", "streaming", "--accounts", "1", "--concurrencies", "1000", "--plan-only"]
    )
    assert spec_hot.data.accounts == 1
    spec_auto, _ = parse_args_to_run_spec(
        ["--scenario", "streaming", "--concurrencies", "1000", "--plan-only"]
    )
    assert spec_auto.data.accounts == 532

    # --frame-interval-ms 0 must be forwarded explicitly to Go loadgen (not dropped to default 25ms).
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        captured_cmds.append(cmd)
        return Namespace(stdout="{}")

    monkeypatch.setattr(streaming_run.subprocess, "run", fake_run)
    streaming_run._run_load(
        Path("/fake/engine"),
        "http://127.0.0.1:8000",
        "http://127.0.0.1:9000",
        "bench-chat",
        frame_interval_ms=0.0,
        ramp_sec=0.0,
        drain_timeout_sec=0.0,
    )
    cmd = captured_cmds[0]
    assert "--frame-interval-ms" in cmd and cmd[cmd.index("--frame-interval-ms") + 1] == "0.0"
    assert "--ramp-sec" in cmd and cmd[cmd.index("--ramp-sec") + 1] == "0.0"
    assert "--drain-timeout-sec" not in cmd

    # --request-pool 16 must be passed to gateway_runner even without --request-probe.
    gw_cmds: list[list[str]] = []

    class _FakeProc:
        pid = 99999

        def poll(self) -> None:
            return None

    def fake_popen(cmd: list[str], **_kwargs: Any) -> _FakeProc:
        gw_cmds.append(cmd)
        return _FakeProc()

    monkeypatch.setattr(harness.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(harness, "_wait_http_ok", lambda *_a, **_kw: None)
    monkeypatch.setattr(harness, "_http_json", lambda *_a, **_kw: {"runtime": {}})
    harness._start_gateway(
        tmp_path,
        "hi_bench_x_test_db",
        "a" * 48,
        "b" * 48,
        Namespace(
            store_full_content=False,
            loop="uvloop",
            http="httptools",
            disable_gc=False,
            request_probe=None,
            request_pool=16,
        ),
    )
    assert "--request-pool" in gw_cmds[0]
    assert gw_cmds[0][gw_cmds[0].index("--request-pool") + 1] == "16"
    assert "--request-probe" not in gw_cmds[0]


@pytest.mark.unit
def test_validity_catches_bad_calibration_window_drift_and_missing_timings(
    tmp_path: Path,
) -> None:
    """Invalid direct baseline, window drift (60s vs 90s), and partial timing pairs fail valid."""
    spec = preset_run_spec("smoke")
    alloc = validate_run_spec(spec)
    eng = _fake_engine_info()

    # 1. Direct baseline invalid -> overall verdict valid=False.
    good_trial = build_streaming_trial_record(
        trial_id="c2-r1",
        repeat_index=1,
        load=_sample_streaming_load(conc=2, avg_active=2.0, fps=80.0, duration_sec=60.0),
        telemetry=_sample_telemetry(cpu_pct=10.0, wall_sec=60.0),
        rss={"avg_mb": 120.0, "peak_mb": 120.0, "end_mb": 120.0, "steady_sample_count": 5},
        warmup_idle_rss_mb=100.0,
        configured_window_s=60.0,
    )
    assert good_trial["verdict"]["valid"] is True
    bad_cal_manifest = build_manifest(
        spec=spec,
        allocation=alloc,
        engine=eng,
        database={"mode": "private-tmpfs"},
        calibration={"valid_run": False, "invalid_reasons": ["zero_window_ttft_samples"]},
    )
    out_cal = write_run_bundle(tmp_path / "bad-cal", bad_cal_manifest, [good_trial])
    assert out_cal["verdict"]["valid"] is False
    assert out_cal["verdict"]["delivery_pass"] is False
    assert any("calibration_direct_invalid" in r for r in out_cal["verdict"]["reasons"])

    # 2. Configured 60s window vs actual gateway telemetry wall_sec=90s -> valid=False and actual 90s recorded.
    drift_trial = build_streaming_trial_record(
        trial_id="c2-r1",
        repeat_index=1,
        load=_sample_streaming_load(conc=2, avg_active=2.0, fps=80.0, duration_sec=60.0),
        telemetry=_sample_telemetry(cpu_pct=10.0, wall_sec=90.0),
        rss={"avg_mb": 120.0, "peak_mb": 120.0, "end_mb": 120.0, "steady_sample_count": 5},
        warmup_idle_rss_mb=100.0,
        configured_window_s=60.0,
        window_tolerance_pct=1.0,
    )
    assert drift_trial["verdict"]["valid"] is False
    assert drift_trial["verdict"]["delivery_pass"] is False
    assert drift_trial["window_s"] == 90.0
    assert drift_trial["configured_window_s"] == 60.0
    assert any("window_duration_drift_telemetry" in r for r in drift_trial["verdict"]["reasons"])

    # 3. 2 ok short requests with only 1 paired timing -> valid=False, delivery_pass=False.
    missing_pair = build_throughput_trial_record(
        trial_id="rps2-r1",
        repeat_index=1,
        raw_report={
            "target": 2,
            "seconds": 1,
            "prefix": "run0",
            "load": {
                "scheduled": 2,
                "sent": 2,
                "ok": 2,
                "dropped": 0,
                "late_writes": 0,
                "scheduled_rps": 2.0,
                "sent_rps": 2.0,
                "complete_rps": 2.0,
                "cohort_rps": 2.0,
                "goodput": 2.0,
                "peak": 1,
                "e2e_ms": {"n": 2, "p50": 10.0, "p95": 12.0, "p99": 12.0, "max": 12.0},
                "added_ms": {"n": 1, "p50": 2.0, "p95": 2.0, "p99": 2.0, "max": 2.0},
                "scheduler_ms": {"n": 2, "p50": 0.1, "p95": 0.2, "p99": 0.2, "max": 0.2},
                "outcomes": {"200/ok": 2},
            },
            "gateway": _sample_telemetry(cpu_pct=2.0, wall_sec=1.0),
            "rss": {"avg_mb": 120.0, "peak_mb": 120.0, "end_mb": 120.0, "steady_sample_count": 2},
            "audit": {"issues": {}, "rows": 2, "expected_micro_usd": 34, "charged_micro_usd": 34},
            "reservations": 0,
            "accounted": True,
            "complete": False,
        },
        warmup_idle_rss_mb=120.0,
    )
    assert missing_pair["verdict"]["valid"] is False
    assert missing_pair["verdict"]["delivery_pass"] is False
    assert "missing_paired_timings(1/2)" in missing_pair["verdict"]["reasons"]


@pytest.mark.unit
def test_reproduce_cmd_plan_only_bounds_duplicate_rungs_and_startup_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Lossless reproduce command, Go engine bounds, no duplicate rungs, startup timeout cleanup."""
    custom_spec, _ = parse_args_to_run_spec(
        [
            "--suite",
            "smoke",
            "--concurrencies",
            "16,32",
            "--frames",
            "80",
            "--prompt-bytes",
            "512",
            "--accounts",
            "12",
            "--request-pool",
            "16",
            "--store-full-content",
            "--frame-interval-ms",
            "0",
            "--plan-only",
        ]
    )
    repro = build_reproduce_command(custom_spec)
    assert repro.startswith('make bench ARGS="') and repro.endswith('"')
    repro_args = shlex.split(repro.removeprefix('make bench ARGS="').removesuffix('"'))
    reparsed, _ = parse_args_to_run_spec(repro_args)
    assert reparsed.traffic.concurrencies == (16, 32)
    assert reparsed.traffic.frames == 80
    assert reparsed.traffic.prompt_bytes == 512
    assert reparsed.traffic.frame_interval_ms == 0.0
    assert reparsed.data.accounts == 12
    assert reparsed.data.store_full_content is True
    assert reparsed.deployment.request_pool == 16

    for argv, match in [
        (["--scenario", "throughput", "--frames", "5", "--plan-only"], "0..4"),
        (
            [
                "--scenario",
                "throughput",
                "--rates",
                "1000",
                "--duration-sec",
                "3600",
                "--plan-only",
            ],
            "2,000,000",
        ),
        (
            ["--scenario", "throughput", "--rates", "10", "--duration-sec", "3.5", "--plan-only"],
            "whole integers",
        ),
        (
            ["--scenario", "throughput", "--rates", "10", "--prompt-bytes", "32", "--plan-only"],
            "64..1048576",
        ),
    ]:
        spec, _ = parse_args_to_run_spec(argv)
        with pytest.raises(ConfigError, match=match):
            validate_run_spec(spec)

    for argv in (
        ["--scenario", "streaming", "--concurrencies", "64,64", "--plan-only"],
        ["--scenario", "throughput", "--rates", "100,100", "--plan-only"],
    ):
        spec, _ = parse_args_to_run_spec(argv)
        with pytest.raises(ConfigError, match="duplicate"):
            validate_run_spec(spec)

    terminated: list[Any] = []

    class _FakeProc:
        def __init__(self, name: str) -> None:
            self.name = name
            self.pid = 4242

        def poll(self) -> None:
            return None

    monkeypatch.setattr(harness, "_terminate", terminated.append)
    monkeypatch.setattr(
        harness,
        "_wait_http_ok",
        lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("boom")),
    )

    def _mock_popen(*_a: Any, **_kw: Any) -> _FakeProc:
        (tmp_path / "mock.addr").write_text("127.0.0.1:9999", encoding="utf-8")
        return _FakeProc("mock")

    monkeypatch.setattr(harness.subprocess, "Popen", _mock_popen)
    with pytest.raises(TimeoutError, match="boom"):
        harness._start_mock(
            Path("/fake/engine"), tmp_path, Namespace(ttft_ms=10, frame_interval_ms=0, frames=0)
        )
    assert [p.name for p in terminated] == ["mock"]

    monkeypatch.setattr(harness.subprocess, "Popen", lambda *_a, **_kw: _FakeProc("gw"))
    with pytest.raises(RuntimeError, match="gateway failed to boot"):
        harness._start_gateway(
            tmp_path,
            "hi_bench_x_test_db",
            "a" * 48,
            "b" * 48,
            Namespace(
                store_full_content=False,
                loop="uvloop",
                http="httptools",
                disable_gc=False,
                request_probe=None,
                request_pool=4,
            ),
        )
    assert [p.name for p in terminated] == ["mock", "gw"]


@pytest.mark.unit
def test_throughput_private_db_uses_managed_database_without_mutating_globals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Architecture unification: throughput.private_db delegates to managed_database with zero global mutation."""
    orig_port, orig_pw = harness.BENCH_DB_PORT, harness.BENCH_DB_PASSWORD
    seen_calls: list[tuple[str, tuple[int, ...]]] = []

    @contextmanager
    def fake_managed(db_mode: str, **kwargs: Any):
        seen_calls.append((db_mode, kwargs["pg_cpus"]))
        yield DatabaseHandle(
            mode="private-tmpfs",
            host="127.0.0.1",
            port=59999,
            user="postgres",
            password="ephemeral-secret-not-global",
            db_name="hi_bench_unified_test_db",
            container_id="cid123",
            sampled_device="vda",
        )

    monkeypatch.setattr(throughput_run, "managed_database", fake_managed)
    args = Namespace(disk=False, pg_cpu="10,12", block=None, shared_cpus=False)
    with throughput_run.private_db(args) as db_name:
        assert db_name == "hi_bench_unified_test_db"
        assert args._db_handle.port == 59999
        assert orig_port == harness.BENCH_DB_PORT
        assert orig_pw == harness.BENCH_DB_PASSWORD
    assert args._db_handle is None
    assert seen_calls == [("private-tmpfs", (10, 12))]


@pytest.mark.unit
def test_streaming_ttft_pairing_never_skipped_on_single_503() -> None:
    """One HTTP 503 must never bypass client_ttft_ms vs added_ttft_ms pairing checks."""
    # Exact counterexample: 3000 requests, 2999 ok, 1 HTTP 503 (0.033%), 2999 client TTFTs, only 1 paired TTFT.
    broken = _sample_streaming_load(conc=128, avg_active=126.0, fps=5040.0, duration_sec=60.0)
    broken.update(
        {
            "requests_started": 3000,
            "streams_completed": 2999,
            "window_requests_started": 3000,
            "error_count": 1,
            "error_rate": 1 / 3000,
            "window_error_rate": 1 / 3000,
            "error_reasons": {"503:service is busy": 1},
            "client_ttft_ms": {
                "count": 2999,
                "p50": 205.0,
                "p95": 210.0,
                "p99": 215.0,
                "max": 220.0,
            },
            "added_ttft_ms": {"count": 1, "p50": 3.0, "p95": 3.0, "p99": 3.0, "max": 3.0},
        }
    )
    rec = build_streaming_trial_record(
        trial_id="c128-r1",
        repeat_index=1,
        load=broken,
        telemetry=_sample_telemetry(cpu_pct=45.0, wall_sec=60.0),
        rss={"avg_mb": 150.0, "peak_mb": 160.0, "end_mb": 155.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        configured_window_s=60.0,
    )
    assert rec["verdict"]["valid"] is False
    assert rec["verdict"]["delivery_pass"] is False
    assert "missing_paired_ttft(1/2999)" in rec["verdict"]["reasons"]

    # When all 2999 client TTFTs are paired, the single 503 (<0.1%) stays valid and preserves error evidence.
    paired = {
        **broken,
        "added_ttft_ms": {"count": 2999, "p50": 3.0, "p95": 8.0, "p99": 12.0, "max": 20.0},
    }
    rec_ok = build_streaming_trial_record(
        trial_id="c128-r1",
        repeat_index=1,
        load=paired,
        telemetry=_sample_telemetry(cpu_pct=45.0, wall_sec=60.0),
        rss={"avg_mb": 150.0, "peak_mb": 160.0, "end_mb": 155.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        configured_window_s=60.0,
    )
    assert rec_ok["verdict"]["valid"] is True
    assert rec_ok["verdict"]["delivery_pass"] is True

    # Mock dropped timings also invalidate the run even with valid_run=True.
    dropped = {**paired, "mock_dropped_timings": 5}
    rec_drop = build_streaming_trial_record(
        trial_id="c128-r1",
        repeat_index=1,
        load=dropped,
        telemetry=_sample_telemetry(cpu_pct=45.0, wall_sec=60.0),
        rss={"avg_mb": 150.0, "peak_mb": 160.0, "end_mb": 155.0, "steady_sample_count": 10},
        warmup_idle_rss_mb=100.0,
        configured_window_s=60.0,
    )
    assert rec_drop["verdict"]["valid"] is False
    assert "mock_dropped_timings=5" in rec_drop["verdict"]["reasons"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_throughput_telemetry_and_rss_separated_from_drain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Throughput captures steady-state CPU/RSS before drain and rejects drain-diluted wall_sec."""
    # 1. Report/Compare guard against the exact 3s window + 3s drain -> fake 25% CPU counterexample.
    spec = preset_run_spec("throughput-smoke")
    alloc = validate_run_spec(spec)
    eng = _fake_engine_info()
    base_raw = {
        "target": 10,
        "seconds": 3,
        "prefix": "run0",
        "drain_s": 0.0,
        "load": {
            "scheduled": 30,
            "sent": 30,
            "ok": 30,
            "dropped": 0,
            "late_writes": 0,
            "scheduled_rps": 10.0,
            "sent_rps": 10.0,
            "complete_rps": 10.0,
            "cohort_rps": 10.0,
            "goodput": 10.0,
            "peak": 2,
            "e2e_ms": {"n": 30, "p50": 15.0, "p95": 18.0, "p99": 20.0, "max": 22.0},
            "added_ms": {"n": 30, "p50": 5.0, "p95": 7.0, "p99": 8.0, "max": 10.0},
            "scheduler_ms": {"n": 30, "p50": 0.1, "p95": 0.2, "p99": 0.3, "max": 0.4},
            "outcomes": {"200/ok": 30},
        },
        "gateway": {
            "rusage": {"cpu_percent": 50.0, "user_sec": 1.2, "sys_sec": 0.3, "wall_sec": 3.0},
            "event_loop_lag_ms": {"count": 300, "p50": 0.2, "p95": 0.5, "p99": 1.0, "max": 2.0},
            "db_pools": {},
            "log_queue": {"dropped_window": 0, "failed_window": 0},
        },
        "rss": {"avg_mb": 200.0, "peak_mb": 200.0, "end_mb": 200.0, "steady_sample_count": 6},
        "audit": {"issues": {}, "rows": 30, "expected_micro_usd": 510, "charged_micro_usd": 510},
        "reservations": 0,
        "accounted": True,
        "complete": True,
    }
    diluted_raw = {
        **base_raw,
        "drain_s": 3.0,
        "gateway": {
            **base_raw["gateway"],
            "rusage": {"cpu_percent": 25.0, "user_sec": 1.2, "sys_sec": 0.3, "wall_sec": 6.0},
        },
    }
    t_a = build_throughput_trial_record(
        trial_id="rps10-r1", repeat_index=1, raw_report=base_raw, warmup_idle_rss_mb=200.0
    )
    t_b = build_throughput_trial_record(
        trial_id="rps10-r1", repeat_index=1, raw_report=diluted_raw, warmup_idle_rss_mb=200.0
    )
    assert t_a["verdict"]["valid"] is True
    assert t_b["verdict"]["valid"] is False
    assert any("window_duration_drift_telemetry" in r for r in t_b["verdict"]["reasons"])

    dir_a, dir_b = tmp_path / "drain_a", tmp_path / "drain_b"
    cal_ok = {
        "scheduled": 100,
        "ok": 100,
        "scheduled_rps": 50.0,
        "sent_rps": 50.0,
        "scheduler_ms": {"p99": 1.0},
        "added_ms": {"n": 100},
    }
    write_run_bundle(
        dir_a,
        build_manifest(
            spec=spec,
            allocation=alloc,
            engine=eng,
            database={"mode": "private-tmpfs"},
            calibration=cal_ok,
        ),
        [t_a],
    )
    write_run_bundle(
        dir_b,
        build_manifest(
            spec=spec,
            allocation=alloc,
            engine=eng,
            database={"mode": "private-tmpfs"},
            calibration=cal_ok,
        ),
        [t_b],
    )
    cmp_res = compare_runs(dir_a, dir_b)
    assert cmp_res["compatible"] is False

    # 2. Runtime ordering test in throughput.run.trial(): telemetry + RSS window stop BEFORE drain loop.
    events: list[str] = []
    rss_stop_kwargs: dict[str, Any] = {}
    drain_polls = {"n": 0}

    class _FakePoller:
        def __init__(self, _pid: int) -> None:
            pass

        def start(self) -> None:
            events.append("rss_start")

        def stop(self, **kwargs: Any) -> dict[str, Any]:
            rss_stop_kwargs.update(kwargs)
            events.append("rss_stop")
            return {"avg_mb": 200.0, "peak_mb": 200.0, "end_mb": 200.0, "steady_sample_count": 2}

        def timeline(self) -> list[dict[str, float]]:
            return []

    class _FakeProc:
        returncode: int | None = None

        async def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.returncode = -9

    async def fake_exec(*_cmd: Any, stdout: Any = None, **_kw: Any) -> _FakeProc:
        stdout.write(
            json.dumps(
                [
                    {
                        "ID": "run0-0",
                        "Account": 0,
                        "Plan": 0,
                        "Dispatch": 10,
                        "Sent": 20,
                        "End": 10000,
                        "Finish": 100,
                        "Status": 200,
                        "Result": "ok",
                        "Active": 1,
                    }
                ]
            ).encode("utf-8")
        )
        stdout.flush()
        return _FakeProc()

    async def fake_get(url: str, method: str = "GET") -> dict[str, Any]:
        if url.endswith("/begin"):
            return {"mode": "local"}
        if url.endswith("/reset"):
            return {"ok": True}
        if url.endswith("/drain"):
            return {"timings_us": {"run0-0": 5000}}
        if url.endswith("/telemetry"):
            if "drain_done" not in events:
                events.append("window_telemetry")
                return {
                    "rusage": {"cpu_percent": 50.0, "wall_sec": 1.0},
                    "event_loop_lag_ms": {"p99": 0.5},
                    "db_pools": {},
                    "log_queue": {"dropped_window": 0, "failed_window": 0},
                }
            events.append("post_drain_telemetry")
            return {
                "rusage": {"cpu_percent": 25.0, "wall_sec": 2.0},
                "event_loop_lag_ms": {"p99": 0.5},
                "db_pools": {},
                "log_queue": {"dropped_window": 0, "failed_window": 1},
            }
        if url.endswith("/progress"):
            drain_polls["n"] += 1
            done = drain_polls["n"] >= 2
            if done:
                events.append("drain_done")
            return {
                "scheduled": 1,
                "logs": {"finished": done, "queued": 0},
                "reserved": 0,
                "ledgers": [{"confirmed": True, "finished": done}],
            }
        if url.endswith("/samples"):
            return {"timeline": [], "us": {}, "charges": {"run0-0": [[8, 17]]}, "writes": {}}
        return {}

    async def fake_snapshot(_mon: Any, _name: str) -> tuple[dict[str, int], dict[Any, Any]]:
        return (
            {
                "xact_commit": 0,
                "xact_rollback": 0,
                "tup_inserted": 0,
                "tup_updated": 0,
                "tup_deleted": 0,
                "blks_hit": 10,
                "blks_read": 0,
                "deadlocks": 0,
                "blk_read_time": 0,
                "blk_write_time": 0,
                "wal": 0,
            },
            {},
        )

    class _FakeDb:
        async def fetchval(self, _q: str) -> int:
            return 0

        async def fetch(self, q: str, *_a: Any) -> list[Any]:
            if "FROM api_logs" in q:
                return [
                    {
                        "request_id": "req1",
                        "user_id": "alice",
                        "kid": "8",
                        "client": "run0-0",
                        "status_code": 200,
                        "amount": 17,
                        "prompt_tokens": 16,
                        "completion_tokens": 1,
                        "estimated": False,
                        "has_content": False,
                    }
                ]
            return []

    counter_seq = iter(
        [
            {},
            {
                ("user", "alice"): (1, 17),
                ("key", "8"): (1, 17),
                ("scope", "pd:"): (1, 17),
                ("scope", "pm:"): (1, 17),
            },
        ]
    )

    async def _next_counters(_db: Any, **_kw: Any) -> dict[Any, Any]:
        return next(counter_seq)

    async def _fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(throughput_run.base, "_RssPoller", _FakePoller)
    monkeypatch.setattr(throughput_run.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(throughput_run, "get", fake_get)
    monkeypatch.setattr(throughput_run, "snapshot", fake_snapshot)
    monkeypatch.setattr(throughput_run, "counters", _next_counters)
    monkeypatch.setattr(throughput_run, "snapshot_counters", _next_counters)
    monkeypatch.setattr(throughput_run.asyncio, "sleep", _fast_sleep)

    args = Namespace(
        mode="local",
        db="hi_bench_x_test_db",
        pid=1234,
        load_cpu="",
        shared_cpus=True,
        size=1024,
        frames=0,
        limit=10,
        keys=tmp_path / "keys",
        block=None,
        analytics=False,
        slo_ms=250,
        request_probe="detail",
        store_full_content=False,
        output=tmp_path,
    )
    rep = await throughput_run.trial(
        args,
        Path("/fake/engine"),
        "http://127.0.0.1:9000",
        1,
        1,
        "run0",
        gw="http://127.0.0.1:8000",
        db=_FakeDb(),
        mon=_FakeDb(),
        owners=[("alice", 8, "p")],
    )
    assert events.index("window_telemetry") < events.index("drain_done")
    assert events.index("drain_done") < events.index("post_drain_telemetry")
    assert rep["gateway"]["rusage"]["cpu_percent"] == 50.0
    assert rep["post_drain_gateway"]["rusage"]["cpu_percent"] == 25.0
    assert rss_stop_kwargs["win_start"] == 0.0
    assert rss_stop_kwargs["win_end"] is not None
    # Post-drain log write failure must still fail accounted even though steady-state window had 0.
    assert rep["accounted"] is False


@pytest.mark.unit
def test_reproduce_command_full_roundtrip_and_compare_compatible(tmp_path: Path) -> None:
    """Both throughput custom ttft/interval and default --suite smoke round-trip and pass compare."""
    eng = _fake_engine_info()

    # 1. Throughput custom --ttft-ms 360 --frame-interval-ms 75 round-trips verbatim and passes compare.
    req_spec, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "throughput",
            "--rates",
            "10",
            "--warm-sec",
            "1",
            "--duration-sec",
            "3",
            "--frames",
            "2",
            "--ttft-ms",
            "360",
            "--frame-interval-ms",
            "75",
            "--slo-ms",
            "150",
            "--direct-rate",
            "50",
            "--direct-seconds",
            "2",
        ]
    )
    req_alloc = validate_run_spec(req_spec)
    repro_req = build_reproduce_command(req_spec)
    repro_req_args = shlex.split(repro_req.removeprefix('make bench ARGS="').removesuffix('"'))
    out_idx = repro_req_args.index("--output")
    del repro_req_args[out_idx : out_idx + 2]
    req_reparsed, _ = parse_args_to_run_spec(repro_req_args)
    req_reparsed_alloc = validate_run_spec(req_reparsed)
    assert req_reparsed.traffic.ttft_ms == 360.0
    assert req_reparsed.traffic.frame_interval_ms == 75.0
    assert req_reparsed.traffic.frames == 2
    assert req_reparsed.traffic.slo_ms == 150
    assert req_reparsed_alloc.active_roles == req_alloc.active_roles

    # 2. Default --suite smoke reproduces with identical shared CPU roles and passes compare_runs!
    smoke_spec, _ = parse_args_to_run_spec(["--suite", "smoke"])
    smoke_alloc = validate_run_spec(smoke_spec)
    repro_smoke = build_reproduce_command(smoke_spec)
    repro_smoke_args = shlex.split(repro_smoke.removeprefix('make bench ARGS="').removesuffix('"'))
    out_idx = repro_smoke_args.index("--output")
    del repro_smoke_args[out_idx : out_idx + 2]
    smoke_reparsed, _ = parse_args_to_run_spec(repro_smoke_args)
    smoke_reparsed_alloc = validate_run_spec(smoke_reparsed)
    assert smoke_reparsed_alloc.active_roles == smoke_alloc.active_roles
    assert smoke_reparsed_alloc.shared == smoke_alloc.shared

    cal_good = _sample_streaming_load(conc=2, avg_active=2.0, fps=100.0, duration_sec=6.0)
    cal_good["target_frames_per_sec"] = 100.0
    cal_good["client_ttft_ms"] = {"count": 128, "p50": 10.0, "p95": 11.0, "p99": 12.0, "max": 15.0}
    tr = build_streaming_trial_record(
        trial_id="c2-r1",
        repeat_index=1,
        load=cal_good,
        telemetry=_sample_telemetry(cpu_pct=5.0, wall_sec=6.0),
        rss={"avg_mb": 120.0, "peak_mb": 120.0, "end_mb": 120.0, "steady_sample_count": 5},
        warmup_idle_rss_mb=120.0,
        configured_window_s=6.0,
    )
    d_orig, d_repro = tmp_path / "smoke_orig", tmp_path / "smoke_repro"
    write_run_bundle(
        d_orig,
        build_manifest(
            spec=smoke_spec,
            allocation=smoke_alloc,
            engine=eng,
            database={"mode": "private-tmpfs"},
            calibration=cal_good,
        ),
        [tr],
    )
    write_run_bundle(
        d_repro,
        build_manifest(
            spec=smoke_reparsed,
            allocation=smoke_reparsed_alloc,
            engine=eng,
            database={"mode": "private-tmpfs"},
            calibration=cal_good,
        ),
        [tr],
    )
    cmp_self = compare_runs(d_orig, d_repro)
    assert cmp_self["compatible"] is True, cmp_self["mismatches"]


@pytest.mark.unit
def test_direct_calibration_validation_and_skip_direct_guard(tmp_path: Path) -> None:
    """Degraded Direct baseline fails valid; --skip-direct marks uncalibrated and blocks mixed compare."""
    spec_cal = preset_run_spec("smoke")
    alloc_cal = validate_run_spec(spec_cal)
    eng = _fake_engine_info()

    good_load = _sample_streaming_load(conc=2, avg_active=2.0, fps=100.0, duration_sec=6.0)
    good_load["target_frames_per_sec"] = 100.0
    good_load["client_ttft_ms"] = {"count": 128, "p50": 10.0, "p95": 11.0, "p99": 12.0, "max": 15.0}
    good_trial = build_streaming_trial_record(
        trial_id="c2-r1",
        repeat_index=1,
        load=good_load,
        telemetry=_sample_telemetry(cpu_pct=5.0, wall_sec=6.0),
        rss={"avg_mb": 120.0, "peak_mb": 120.0, "end_mb": 120.0, "steady_sample_count": 5},
        warmup_idle_rss_mb=120.0,
        configured_window_s=6.0,
    )

    # Exact counterexample: valid_run=True, target 100 fps, actual 30 fps, 5/12 errors.
    bad_direct = {
        **good_load,
        "valid_run": True,
        "target_frames_per_sec": 100.0,
        "delivered_frames_per_sec": 30.0,
        "requests_started": 12,
        "streams_completed": 7,
        "error_count": 5,
        "error_rate": 5 / 12,
        "window_error_rate": 5 / 12,
    }
    m_bad_cal = build_manifest(
        spec=spec_cal,
        allocation=alloc_cal,
        engine=eng,
        database={"mode": "private-tmpfs"},
        calibration=bad_direct,
    )
    assert m_bad_cal["calibration_status"] == "failed"
    bad_dir = tmp_path / "bad_direct"
    res_bad = write_run_bundle(bad_dir, m_bad_cal, [good_trial])
    assert res_bad["verdict"]["valid"] is False
    assert res_bad["verdict"]["delivery_pass"] is False
    assert any("calibration_direct_errors" in r for r in res_bad["verdict"]["reasons"])
    assert any("calibration_direct_low_fps" in r for r in res_bad["verdict"]["reasons"])

    # Calibrated run vs --skip-direct run must mark uncalibrated and be rejected by compare.
    cal_dir, uncal_dir = tmp_path / "calibrated", tmp_path / "uncalibrated"
    m_ok = build_manifest(
        spec=spec_cal,
        allocation=alloc_cal,
        engine=eng,
        database={"mode": "private-tmpfs"},
        calibration=good_load,
    )
    assert m_ok["calibration_status"] == "calibrated"
    write_run_bundle(cal_dir, m_ok, [good_trial])

    spec_skip, _ = parse_args_to_run_spec(["--suite", "smoke", "--skip-direct"])
    alloc_skip = validate_run_spec(spec_skip)
    m_skip = build_manifest(
        spec=spec_skip,
        allocation=alloc_skip,
        engine=eng,
        database={"mode": "private-tmpfs"},
        calibration=None,
    )
    assert m_skip["calibration_status"] == "skipped_uncalibrated"
    write_run_bundle(uncal_dir, m_skip, [good_trial])
    assert "skipped_uncalibrated" in (uncal_dir / "summary.md").read_text(encoding="utf-8")

    cmp_mix = compare_runs(cal_dir, uncal_dir)
    assert cmp_mix["compatible"] is False
    assert {"calibration_status", "skip_direct"} <= {m["field"] for m in cmp_mix["mismatches"]}


@pytest.mark.unit
def test_relative_prebuilt_engine_path_resolves_without_path_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    """Relative ``./binary`` paths resolve to absolute paths instead of searching PATH."""
    src_sha = file_sha256(harness.GO_ENGINE_SRC)
    local_bin = tmp_path / "local_bench_engine"
    local_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'version':\n"
        f"    print(json.dumps({{'build_version': 'test+1', 'source_sha256': {src_sha!r}, "
        "'git_commit': 'abc1234', 'go_version': 'go1.25', 'goos': 'linux', 'goarch': 'amd64'}))\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(2)\n",
        encoding="utf-8",
    )
    local_bin.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    # Remove current directory from PATH so an unresolved bare name would fail with FileNotFoundError.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent))

    rel = Path("./local_bench_engine")
    assert str(rel) == "local_bench_engine"

    meta = probe_engine_version(rel)
    assert meta["source_sha256"] == src_sha

    info = resolve_go_engine(tmp_path / "unused", engine_bin=rel)
    assert info.mode == "prebuilt"
    assert info.binary_path.is_absolute()
    assert info.binary_path == local_bin.resolve()
    assert info.source_matches is True

    # CLI flag ``--engine-bin ./local_bench_engine`` succeeds and keeps manifest sanitized.
    rc = bench_cli_main(["--suite", "smoke", "--engine-bin", "./local_bench_engine", "--plan-only"])
    assert rc == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["engine"]["mode"] == "prebuilt"
    assert plan["engine"]["binary_name"] == "local_bench_engine"
    assert plan["engine"]["source_matches"] is True

    # Environment variable ``BENCH_ENGINE_BIN=./local_bench_engine`` also resolves cleanly.
    monkeypatch.setenv("BENCH_ENGINE_BIN", "./local_bench_engine")
    info_env = resolve_go_engine(tmp_path / "unused2")
    assert info_env.binary_path == local_bin.resolve()
    rc_env = bench_cli_main(["--suite", "smoke", "--plan-only"])
    assert rc_env == 0
    plan_env = json.loads(capsys.readouterr().out)
    assert plan_env["engine"]["prebuilt_checked"] is True


@pytest.mark.unit
def test_throughput_rejects_streaming_only_skip_flags(capsys: Any) -> None:
    """Throughput validation rejects ``--skip-direct`` and ``--skip-disconnect`` upfront."""
    spec_skip_dir, _ = parse_args_to_run_spec(
        ["--suite", "throughput-smoke", "--skip-direct", "--plan-only"]
    )
    with pytest.raises(ConfigError, match="--skip-direct"):
        validate_run_spec(spec_skip_dir)

    assert bench_cli_main(["--suite", "throughput-smoke", "--skip-direct", "--plan-only"]) == 2
    assert "--skip-direct" in capsys.readouterr().err

    spec_skip_disc, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "throughput",
            "--rates",
            "10",
            "--warm-sec",
            "1",
            "--duration-sec",
            "3",
            "--skip-disconnect",
            "--plan-only",
        ]
    )
    with pytest.raises(ConfigError, match="--skip-disconnect"):
        validate_run_spec(spec_skip_disc)


@pytest.mark.unit
def test_legacy_throughput_output_and_report_dir_handling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Legacy throughput supports shared ``--output``/``--report-dir`` and rejects overlaps upfront."""
    # Preflight helper covers identical, disjoint, existing, and nested directory combinations.
    same = tmp_path / "same_out"
    assert throughput_run._validate_legacy_output_dirs(same, same) is True
    assert throughput_run._validate_legacy_output_dirs(tmp_path / "raw", tmp_path / "rep") is False

    existing = tmp_path / "already_exists"
    existing.mkdir()
    with pytest.raises(ConfigError, match="already exists"):
        throughput_run._validate_legacy_output_dirs(existing, None)

    non_empty_rep = tmp_path / "non_empty_rep"
    non_empty_rep.mkdir()
    (non_empty_rep / "keep.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ConfigError, match="already exists"):
        throughput_run._validate_legacy_output_dirs(tmp_path / "fresh_raw", non_empty_rep)

    with pytest.raises(ConfigError, match="non-overlapping"):
        throughput_run._validate_legacy_output_dirs(tmp_path / "nest", tmp_path / "nest" / "rep")
    with pytest.raises(ConfigError, match="non-overlapping"):
        throughput_run._validate_legacy_output_dirs(tmp_path / "nest" / "raw", tmp_path / "nest")

    # End-to-end legacy main() with identical --output and --report-dir writes both raw and bundle.
    block_stat = tmp_path / "block.stat"
    block_stat.write_text("0 0 0 0 0 0 0 0\n", encoding="utf-8")
    cpu_plan_file = tmp_path / "cpu.json"
    cpu_plan_file.write_text(
        json.dumps(
            {
                "version": 1,
                "gateway": [0],
                "load": [2, 4],
                "mock": [6, 8],
                "postgres": [10, 12],
            }
        ),
        encoding="utf-8",
    )
    shared_out = tmp_path / "shared_legacy_run"

    async def fake_run(args: Namespace, _tmp: Path) -> None:
        (args.output / "run0.json").write_text('{"raw": true}\n', encoding="utf-8")
        args._engine_info = _fake_engine_info()
        args._direct_report = {
            "load": {
                "scheduled": 50,
                "ok": 50,
                "scheduled_rps": 50.0,
                "sent_rps": 50.0,
                "scheduler_ms": {"p99": 0.5},
                "added_ms": {"n": 50},
            }
        }
        args._run_meta = {
            "settings": {"fsync": "on"},
            "runtime": {"event_loop_class": "uvloop.Loop"},
            "warmup_idle_rss_mb": 120.0,
            "worker_pid": 1234,
            "sampled_device": "vda",
            "io_available": True,
            "run_reports": [
                (
                    "rps10-r1",
                    1,
                    {
                        "target": 10,
                        "seconds": 3,
                        "prefix": "run0",
                        "drain_s": 0.01,
                        "load": {
                            "scheduled": 30,
                            "sent": 30,
                            "ok": 30,
                            "dropped": 0,
                            "late_writes": 0,
                            "scheduled_rps": 10.0,
                            "sent_rps": 10.0,
                            "complete_rps": 10.0,
                            "cohort_rps": 10.0,
                            "goodput": 10.0,
                            "peak": 1,
                            "e2e_ms": {"n": 30, "p50": 12.0, "p95": 15.0, "p99": 16.0, "max": 18.0},
                            "added_ms": {"n": 30, "p50": 2.0, "p95": 4.0, "p99": 5.0, "max": 6.0},
                            "scheduler_ms": {
                                "n": 30,
                                "p50": 0.1,
                                "p95": 0.2,
                                "p99": 0.3,
                                "max": 0.4,
                            },
                            "outcomes": {"200/ok": 30},
                        },
                        "gateway": _sample_telemetry(cpu_pct=5.0, wall_sec=3.0),
                        "rss": {
                            "avg_mb": 120.0,
                            "peak_mb": 120.0,
                            "end_mb": 120.0,
                            "steady_sample_count": 3,
                        },
                        "rss_timeline": [{"elapsed_s": 1.0, "rss_mb": 120.0}],
                        "timeline": [{"elapsed_ms": 1000, "persisted": 10}],
                        "audit": {
                            "issues": {},
                            "rows": 30,
                            "expected_micro_usd": 510,
                            "charged_micro_usd": 510,
                        },
                        "reservations": 0,
                        "accounted": True,
                        "complete": True,
                    },
                )
            ],
        }

    siblings = {c: f"{(c // 2) * 2},{(c // 2) * 2 + 1}" for c in range(32)}
    orig_validate = throughput_run.validate_run_spec
    monkeypatch.setattr(
        throughput_run,
        "validate_run_spec",
        lambda spec, **kw: orig_validate(
            spec, allowed_cpus=tuple(range(32)), sibling_reader=siblings.get, **kw
        ),
    )
    monkeypatch.setattr(throughput_run, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark.throughput.run",
            "--cpu-plan",
            str(cpu_plan_file),
            "--block",
            str(block_stat),
            "--rates",
            "10",
            "--warm",
            "1",
            "--seconds",
            "3",
            "--direct-rate",
            "25",
            "--direct-seconds",
            "2",
            "--accounts",
            "16",
            "--output",
            str(shared_out),
            "--report-dir",
            str(shared_out),
        ],
    )
    throughput_run.main()

    assert (shared_out / "run0.json").is_file()
    manifest, trial_doc = load_run_bundle(shared_out)
    assert manifest["calibration_status"] == "calibrated"
    assert trial_doc["verdict"]["valid"] is True
    assert trial_doc["verdict"]["accounted"] is True
    assert (shared_out / "timeline.ndjson").read_text(encoding="utf-8").strip() != ""


@pytest.mark.unit
def test_unified_throughput_accepts_existing_empty_dir_and_protects_non_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Unified throughput accepts an existing empty directory (``mktemp -d``) and rejects non-empty dirs."""
    empty_dir = tmp_path / "mktemp_empty"
    empty_dir.mkdir()
    spec_empty = preset_run_spec("throughput-smoke", output_dir=empty_dir)
    alloc_empty = validate_run_spec(spec_empty)
    assert (
        bench_cli_main(["--suite", "throughput-smoke", "--output", str(empty_dir), "--plan-only"])
        == 0
    )

    async def fake_run(args: Namespace, _tmp: Path) -> None:
        (args.output / "run0.json").write_text('{"raw": true}\n', encoding="utf-8")
        args._engine_info = _fake_engine_info()
        args._direct_report = {
            "load": {
                "scheduled": 50,
                "ok": 50,
                "scheduled_rps": 50.0,
                "sent_rps": 50.0,
                "scheduler_ms": {"p99": 0.5},
                "added_ms": {"n": 50},
            }
        }
        args._run_meta = {
            "settings": {"fsync": "on"},
            "runtime": {"event_loop_class": "uvloop.Loop"},
            "warmup_idle_rss_mb": 120.0,
            "worker_pid": 1234,
            "sampled_device": None,
            "io_available": False,
            "run_reports": [
                (
                    "rps10-r1",
                    1,
                    {
                        "target": 10,
                        "seconds": 3,
                        "prefix": "run0",
                        "drain_s": 0.01,
                        "load": {
                            "scheduled": 30,
                            "sent": 30,
                            "ok": 30,
                            "dropped": 0,
                            "late_writes": 0,
                            "scheduled_rps": 10.0,
                            "sent_rps": 10.0,
                            "complete_rps": 10.0,
                            "cohort_rps": 10.0,
                            "goodput": 10.0,
                            "peak": 1,
                            "e2e_ms": {"n": 30, "p50": 12.0, "p95": 15.0, "p99": 16.0, "max": 18.0},
                            "added_ms": {"n": 30, "p50": 2.0, "p95": 4.0, "p99": 5.0, "max": 6.0},
                            "scheduler_ms": {
                                "n": 30,
                                "p50": 0.1,
                                "p95": 0.2,
                                "p99": 0.3,
                                "max": 0.4,
                            },
                            "outcomes": {"200/ok": 30},
                        },
                        "gateway": _sample_telemetry(cpu_pct=5.0, wall_sec=3.0),
                        "rss": {
                            "avg_mb": 120.0,
                            "peak_mb": 120.0,
                            "end_mb": 120.0,
                            "steady_sample_count": 3,
                        },
                        "rss_timeline": [{"elapsed_s": 1.0, "rss_mb": 120.0}],
                        "timeline": [{"elapsed_ms": 1000, "persisted": 10}],
                        "audit": {
                            "issues": {},
                            "rows": 30,
                            "expected_micro_usd": 510,
                            "charged_micro_usd": 510,
                        },
                        "reservations": 0,
                        "accounted": True,
                        "complete": True,
                    },
                )
            ],
        }

    monkeypatch.setattr(throughput_run, "run", fake_run)
    root_trial = throughput_run.run_from_spec(spec_empty, alloc_empty)
    assert root_trial["verdict"]["valid"] is True
    assert (empty_dir / "run0.json").is_file()
    manifest, _ = load_run_bundle(empty_dir)
    assert manifest["calibration_status"] == "calibrated"

    # Reusing the now-populated report directory must fail both preflight and direct run_from_spec.
    with pytest.raises(ConfigError, match="must not be reused"):
        validate_run_spec(spec_empty)
    with pytest.raises(ConfigError, match="must not be reused"):
        throughput_run.run_from_spec(spec_empty, alloc_empty)

    # An existing regular file path must also be rejected before execution.
    regular_file = tmp_path / "existing_file.txt"
    regular_file.write_text("keep", encoding="utf-8")
    spec_file = preset_run_spec("throughput-smoke", output_dir=regular_file)
    with pytest.raises(ConfigError, match="must not be reused"):
        validate_run_spec(spec_file)
    with pytest.raises(ConfigError, match="must not be reused"):
        throughput_run.run_from_spec(spec_file, alloc_empty)


@pytest.mark.unit
def test_unified_throughput_db_name_forwarding_default_and_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Unified throughput forwards custom --db-name, preserves default isolation, and enforces validation."""
    from dataclasses import replace

    from benchmark.common.config import build_execution_plan, validate_db_name
    from benchmark.common.database import managed_database

    provisioned: list[tuple[str | None, str]] = []

    @contextmanager
    def fake_managed_database(
        db_mode: str,
        *,
        db_name: str | None = None,
        pg_cpus: tuple[int, ...] = (),
        block_device: Path | None = None,
        shared_cpus: bool = False,
    ):
        _ = (pg_cpus, block_device, shared_cpus)
        resolved = validate_db_name(
            db_name if db_name is not None else harness.default_bench_db_name()
        )
        provisioned.append((db_name, resolved))
        yield DatabaseHandle(
            mode=db_mode,  # type: ignore[arg-type]
            host="127.0.0.1",
            port=59998,
            user="postgres",
            password="ephemeral-secret-not-global",
            db_name=resolved,
            container_id="cid-db-name-test",
            sampled_device=None,
        )

    async def fake_run(args: Namespace, _tmp: Path) -> None:
        with throughput_run.private_db(args) as active_db_name:
            args.db = active_db_name
        (args.output / "run0.json").write_text('{"raw": true}\n', encoding="utf-8")
        args._engine_info = _fake_engine_info()
        args._direct_report = {
            "load": {
                "scheduled": 50,
                "ok": 50,
                "scheduled_rps": 50.0,
                "sent_rps": 50.0,
                "scheduler_ms": {"p99": 0.5},
                "added_ms": {"n": 50},
            }
        }
        args._run_meta = {
            "settings": {"fsync": "on"},
            "runtime": {"event_loop_class": "uvloop.Loop"},
            "warmup_idle_rss_mb": 120.0,
            "worker_pid": 1234,
            "sampled_device": None,
            "io_available": False,
            "run_reports": [
                (
                    "rps10-r1",
                    1,
                    {
                        "target": 10,
                        "seconds": 3,
                        "prefix": "run0",
                        "drain_s": 0.01,
                        "load": {
                            "scheduled": 30,
                            "sent": 30,
                            "ok": 30,
                            "dropped": 0,
                            "late_writes": 0,
                            "scheduled_rps": 10.0,
                            "sent_rps": 10.0,
                            "complete_rps": 10.0,
                            "cohort_rps": 10.0,
                            "goodput": 10.0,
                            "peak": 1,
                            "e2e_ms": {"n": 30, "p50": 12.0, "p95": 15.0, "p99": 16.0, "max": 18.0},
                            "added_ms": {"n": 30, "p50": 2.0, "p95": 4.0, "p99": 5.0, "max": 6.0},
                            "scheduler_ms": {
                                "n": 30,
                                "p50": 0.1,
                                "p95": 0.2,
                                "p99": 0.3,
                                "max": 0.4,
                            },
                            "outcomes": {"200/ok": 30},
                        },
                        "gateway": _sample_telemetry(cpu_pct=5.0, wall_sec=3.0),
                        "rss": {
                            "avg_mb": 120.0,
                            "peak_mb": 120.0,
                            "end_mb": 120.0,
                            "steady_sample_count": 3,
                        },
                        "rss_timeline": [{"elapsed_s": 1.0, "rss_mb": 120.0}],
                        "timeline": [{"elapsed_ms": 1000, "persisted": 10}],
                        "audit": {
                            "issues": {},
                            "rows": 30,
                            "expected_micro_usd": 510,
                            "charged_micro_usd": 510,
                        },
                        "reservations": 0,
                        "accounted": True,
                        "complete": True,
                    },
                )
            ],
        }

    monkeypatch.setattr(throughput_run, "managed_database", fake_managed_database)
    monkeypatch.setattr(throughput_run, "run", fake_run)

    # 1. Explicit --db-name: plan, execution, and manifest provenance must all agree.
    custom_out = tmp_path / "custom_db_run"
    custom_spec, _ = parse_args_to_run_spec(
        [
            "--suite",
            "throughput-smoke",
            "--db-name",
            "custom_test_benchmark",
            "--output",
            str(custom_out),
        ]
    )
    custom_alloc = validate_run_spec(custom_spec)
    custom_plan = build_execution_plan(custom_spec, custom_alloc)
    assert custom_plan["run_spec"]["data"]["db_name"] == "custom_test_benchmark"

    throughput_run.run_from_spec(custom_spec, custom_alloc)
    custom_manifest, custom_trials = load_run_bundle(custom_out)
    assert provisioned[-1] == ("custom_test_benchmark", "custom_test_benchmark")
    assert custom_manifest["run_spec"]["data"]["db_name"] == "custom_test_benchmark"
    assert custom_manifest["database"]["db_name"] == "custom_test_benchmark"
    assert custom_trials["verdict"]["valid"] is True

    # Also verify explicit --scenario throughput path forwards --db-name identically.
    scen_out = tmp_path / "scenario_custom_db_run"
    scen_spec, _ = parse_args_to_run_spec(
        [
            "--scenario",
            "throughput",
            "--rates",
            "10",
            "--warm-sec",
            "1",
            "--duration-sec",
            "3",
            "--direct-rate",
            "25",
            "--direct-seconds",
            "2",
            "--db-name",
            "scenario_test_benchmark",
            "--output",
            str(scen_out),
        ]
    )
    scen_alloc = validate_run_spec(scen_spec)
    throughput_run.run_from_spec(scen_spec, scen_alloc)
    scen_manifest, _ = load_run_bundle(scen_out)
    assert provisioned[-1] == ("scenario_test_benchmark", "scenario_test_benchmark")
    assert scen_manifest["run_spec"]["data"]["db_name"] == "scenario_test_benchmark"
    assert scen_manifest["database"]["db_name"] == "scenario_test_benchmark"

    # 2. Omitted --db-name: execution uses worktree-isolated default and manifest reports it.
    default_out = tmp_path / "default_db_run"
    default_spec, _ = parse_args_to_run_spec(
        ["--suite", "throughput-smoke", "--output", str(default_out)]
    )
    default_alloc = validate_run_spec(default_spec)
    expected_default_db = harness.default_bench_db_name()
    assert "_test_" in expected_default_db

    throughput_run.run_from_spec(default_spec, default_alloc)
    default_manifest, default_trials = load_run_bundle(default_out)
    assert provisioned[-1] == (None, expected_default_db)
    assert default_manifest["run_spec"]["data"]["db_name"] is None
    assert default_manifest["database"]["db_name"] == expected_default_db
    assert default_trials["verdict"]["valid"] is True

    # 3. Validation guardrails: invalid DB names (including empty string) are rejected before execution.
    for bad_name in ("prod_db", "bad-name_test_db", ""):
        bad_spec, _ = parse_args_to_run_spec(
            ["--suite", "throughput-smoke", "--db-name", bad_name, "--plan-only"]
        )
        assert bad_spec.data.db_name == bad_name
        with pytest.raises(ConfigError, match="_test_"):
            validate_run_spec(bad_spec)

        bad_out = tmp_path / f"bad_db_{len(bad_name)}"
        bad_direct_spec = replace(
            default_spec,
            data=replace(default_spec.data, db_name=bad_name),
            observability=replace(default_spec.observability, output_dir=bad_out),
        )
        with pytest.raises(ConfigError, match="_test_"):
            throughput_run.run_from_spec(bad_direct_spec, default_alloc)
        assert not bad_out.exists()

        with (
            pytest.raises(ConfigError, match="_test_"),
            managed_database("private-tmpfs", db_name=bad_name),
        ):
            pass


@pytest.mark.unit
def test_streaming_unified_report_records_disconnect_check_states(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Unified streaming bundles record pass/fail/skip disconnect checks without polluting steady metrics."""

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def poll(self) -> int | None:
            return None

    class _FakePoller:
        def __init__(self, _pid: int, interval_sec: float = 0.5) -> None:
            _ = interval_sec

        def start(self) -> None:
            pass

        def stop(self, **_kw: Any) -> dict[str, Any]:
            return {
                "avg_mb": 140.0,
                "peak_mb": 145.0,
                "end_mb": 142.0,
                "all_peak_mb": 145.0,
                "steady_sample_count": 6,
                "sample_count": 8,
            }

        def timeline(self) -> list[dict[str, float]]:
            return [{"elapsed_s": 1.0, "rss_mb": 140.0}]

    @contextmanager
    def fake_managed_database(db_mode: str, **kwargs: Any):
        _ = kwargs
        yield DatabaseHandle(
            mode=db_mode,  # type: ignore[arg-type]
            host="127.0.0.1",
            port=59997,
            user="postgres",
            password="ephemeral-secret-not-global",
            db_name="hi_bench_disc_test_db",
            container_id="cid-disc-test",
        )

    async def fake_seed_db(**kwargs: Any) -> None:
        Path(kwargs["keys_path"]).write_text("sk-bench-key\n", encoding="utf-8")

    monkeypatch.setattr(streaming_run, "resolve_go_engine", lambda *_a, **_kw: _fake_engine_info())
    monkeypatch.setattr(streaming_run, "managed_database", fake_managed_database)
    monkeypatch.setattr(streaming_run, "apply_cpu_affinity", lambda *_a, **_kw: None)
    monkeypatch.setattr(streaming_run, "_wait_idle", lambda *_a, **_kw: None)
    monkeypatch.setattr(streaming_run, "sample_idle_rss_mb", lambda _pid: 100.0)
    monkeypatch.setattr(harness, "raise_nofile_limit", lambda _t=65536: (65536, 65536))
    monkeypatch.setattr(
        harness, "_start_mock", lambda *_a, **_kw: (_FakeProc(101), "http://127.0.0.1:18081")
    )
    monkeypatch.setattr(
        harness,
        "_start_gateway",
        lambda *_a, **_kw: (
            _FakeProc(102),
            "http://127.0.0.1:18082",
            {"event_loop_class": "uvloop.Loop", "configured_http": "httptools", "gc_enabled": True},
        ),
    )
    monkeypatch.setattr(harness, "_seed_db", fake_seed_db)
    monkeypatch.setattr(harness, "_terminate", lambda _p: None)
    monkeypatch.setattr(harness, "_RssPoller", _FakePoller)
    monkeypatch.setattr(
        streaming_run, "_fetch_streaming_owners", lambda _h: [("user-0", 1, "proj-0")]
    )
    monkeypatch.setattr(streaming_run, "_begin_streaming_trial_audit", lambda *_a, **_kw: ({}, 0))
    monkeypatch.setattr(
        streaming_run,
        "_finish_streaming_trial_audit",
        lambda **_kw: (
            {
                "accounted": True,
                "issues": {},
                "missing_evidence": [],
                "rows": 128,
                "expected_logs": 128,
                "client_requests": 128,
                "client_ok": 128,
                "phase_counts": {"window": 128},
                "upstream_attempts": 128,
                "upstream_unique_requests": 128,
                "multi_attempt_requests": 0,
                "upstream_amplification": 1.0,
                "expected_micro_usd": 14848,
                "logged_micro_usd": 14848,
                "charged_micro_usd": 14848,
                "key_delta_micro_usd": 14848,
                "scope_daily_delta_micro_usd": 14848,
                "scope_monthly_delta_micro_usd": 14848,
                "reservations_after": 0,
                "mock_active_after": 0,
                "client_end_to_commit_ack_ms": {
                    "n": 128,
                    "p50": 1.0,
                    "p95": 2.0,
                    "p99": 3.0,
                    "p999": 4.0,
                    "max": 4.0,
                },
            },
            0.05,
            _sample_telemetry(cpu_pct=20.0, wall_sec=6.0),
        ),
    )

    def _run_case(
        out_dir: Path, *, skip_disconnect: bool, disconnect_payload: dict[str, Any] | None
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        def fake_run_load(*_a: Any, **flags: Any) -> dict[str, Any]:
            if flags.get("disconnect_count"):
                assert disconnect_payload is not None
                return dict(disconnect_payload)
            conc = int(flags["concurrency"])
            dur = float(flags["duration_sec"])
            load = _sample_streaming_load(
                conc=conc, avg_active=float(conc), fps=conc * 40.0, duration_sec=dur
            )
            load.setdefault("error_count", 0)
            if flags.get("telemetry_url"):
                load["window_telemetry"] = _sample_telemetry(cpu_pct=20.0, wall_sec=dur)
            return load

        monkeypatch.setattr(streaming_run, "_run_load", fake_run_load)
        argv = ["--suite", "smoke", "--output", str(out_dir)]
        if skip_disconnect:
            argv.append("--skip-disconnect")
        spec, _ = parse_args_to_run_spec(argv)
        alloc = validate_run_spec(spec)
        streaming_run.run_from_spec(spec, alloc)
        manifest, trial_doc = load_run_bundle(out_dir)
        summary_md = (out_dir / "summary.md").read_text(encoding="utf-8")
        return manifest, trial_doc, summary_md

    # 1. Failed disconnect check (upstream leak): visible in manifest, trial.json, and summary.md,
    # flips overall delivery_pass=False without mixing into steady-state trial metrics.
    fail_dir = tmp_path / "streaming_disc_fail"
    fail_manifest, fail_trial, fail_summary = _run_case(
        fail_dir,
        skip_disconnect=False,
        disconnect_payload={
            "requested": 16,
            "cancelled_after_frame_2": 16,
            "drain_elapsed_ms": 3001.5,
            "upstream_released": False,
            "mock_stats": {"active_streams": 3, "client_disconnects": 13},
            "errors": [],
        },
    )
    assert fail_manifest["disconnect_check_status"] == "failed"
    assert fail_manifest["disconnect_check"]["status"] == "failed"
    assert fail_manifest["disconnect_check"]["passed"] is False
    assert fail_manifest["disconnect_check"]["skipped"] is False
    assert fail_manifest["disconnect_check"]["upstream_released"] is False
    assert fail_trial["disconnect_check"]["status"] == "failed"
    assert fail_trial["disconnect_check"]["upstream_released"] is False
    assert fail_trial["disconnect_check"]["mock_stats"]["active_streams"] == 3
    assert fail_trial["verdict"]["valid"] is True
    assert fail_trial["verdict"]["delivery_pass"] is False
    assert fail_trial["verdict"]["disconnect_pass"] is False
    assert any("disconnect_check" in r for r in fail_trial["verdict"]["reasons"])
    # Steady-state trial metrics remain completely unmixed.
    assert fail_trial["trial_count"] == 1
    assert len(fail_trial["trials"]) == 1
    assert fail_trial["trials"][0]["phase"] == "steady"
    assert fail_trial["trials"][0]["verdict"]["delivery_pass"] is True
    fail_hist = json.loads((fail_dir / "histograms.json").read_text(encoding="utf-8"))
    assert list(fail_hist["trials"].keys()) == ["c2-r1"]
    assert len([ln for ln in fail_summary.splitlines() if ln.startswith("| `")]) == 1
    assert "Disconnect Check" in fail_summary
    assert "status=`failed`" in fail_summary
    assert "upstream_released=False" in fail_summary
    assert "delivery_pass=`False`" in fail_summary
    assert "disconnect_pass=`False`" in fail_summary
    assert "Failure & Diagnostic Reasons" in fail_summary
    assert "disconnect_check" in fail_summary

    # Acceptance mode: a failed disconnect check flips overall target_pass to False
    # even when the steady-state trial itself has target_pass=True.
    acc_spec = preset_run_spec("smoke")
    acc_alloc = validate_run_spec(acc_spec)
    steady_target_pass_trial = {
        **fail_trial["trials"][0],
        "verdict": {
            "valid": True,
            "delivery_pass": True,
            "accounted": True,
            "target_pass": True,
            "legacy_pass": True,
            "reasons": [],
        },
    }
    acc_dir = tmp_path / "streaming_disc_acceptance_fail"
    acc_manifest = build_manifest(
        spec=acc_spec,
        allocation=acc_alloc,
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
        disconnect_check={
            "requested": 16,
            "cancelled_after_frame_2": 16,
            "drain_elapsed_ms": 120.0,
            "upstream_released": True,
            "mock_stats": {"active_streams": 0, "client_disconnects": 16},
            "errors": ["status=503"],
        },
    )
    acc_root = write_run_bundle(acc_dir, acc_manifest, [steady_target_pass_trial])
    assert acc_root["disconnect_check"]["status"] == "failed"
    assert acc_root["verdict"]["valid"] is True
    assert acc_root["verdict"]["delivery_pass"] is False
    assert acc_root["verdict"]["target_pass"] is False
    assert acc_root["verdict"]["disconnect_pass"] is False
    assert acc_root["trials"][0]["verdict"]["target_pass"] is True
    assert any("disconnect_check_errors(count=1)" in r for r in acc_root["verdict"]["reasons"])

    # 2. Passed disconnect check: clearly marked passed and keeps overall delivery_pass=True.
    pass_dir = tmp_path / "streaming_disc_pass"
    pass_manifest, pass_trial, pass_summary = _run_case(
        pass_dir,
        skip_disconnect=False,
        disconnect_payload={
            "requested": 16,
            "cancelled_after_frame_2": 16,
            "drain_elapsed_ms": 22.4,
            "upstream_released": True,
            "mock_stats": {"active_streams": 0, "client_disconnects": 16},
            "errors": [],
        },
    )
    assert pass_manifest["disconnect_check_status"] == "passed"
    assert pass_trial["disconnect_check"]["status"] == "passed"
    assert pass_trial["disconnect_check"]["passed"] is True
    assert pass_trial["disconnect_check"]["skipped"] is False
    assert pass_trial["verdict"]["valid"] is True
    assert pass_trial["verdict"]["delivery_pass"] is True
    assert pass_trial["verdict"]["disconnect_pass"] is True
    assert pass_trial["verdict"]["reasons"] == []
    assert "Disconnect Check" in pass_summary
    assert "status=`passed`" in pass_summary

    # 3. Skipped disconnect check (--skip-disconnect): clearly distinguished from pass and fail.
    skip_dir = tmp_path / "streaming_disc_skip"
    skip_manifest, skip_trial, skip_summary = _run_case(
        skip_dir,
        skip_disconnect=True,
        disconnect_payload=None,
    )
    assert skip_manifest["disconnect_check_status"] == "skipped"
    assert skip_trial["disconnect_check"]["status"] == "skipped"
    assert skip_trial["disconnect_check"]["passed"] is None
    assert skip_trial["disconnect_check"]["skipped"] is True
    assert skip_trial["verdict"]["valid"] is True
    assert skip_trial["verdict"]["delivery_pass"] is True
    assert skip_trial["verdict"]["disconnect_pass"] is None
    assert skip_trial["verdict"]["reasons"] == []
    assert "Disconnect Check" in skip_summary
    assert "status=`skipped`" in skip_summary

    # 4. compare_runs still compares steady-state trials cleanly without disconnect-check pollution.
    cmp_res = compare_runs(pass_dir, fail_dir)
    assert cmp_res["compatible"] is True
    assert [p["key"] for p in cmp_res["pairs"]] == ["C=2"]

    # 5. Throughput bundles report disconnect_check_status='not_applicable' and omit streaming disconnect output.
    tp_spec = preset_run_spec("throughput-smoke")
    tp_alloc = validate_run_spec(tp_spec)
    tp_dir = tmp_path / "throughput_no_disc"
    tp_manifest = build_manifest(
        spec=tp_spec,
        allocation=tp_alloc,
        engine=_fake_engine_info(),
        database={"mode": "private-tmpfs"},
        calibration={
            "scheduled": 50,
            "ok": 50,
            "scheduled_rps": 50.0,
            "sent_rps": 50.0,
            "scheduler_ms": {"p99": 0.5},
            "added_ms": {"n": 50},
        },
    )
    tp_trial = build_throughput_trial_record(
        trial_id="rps10-r1",
        repeat_index=1,
        raw_report={
            "target": 10,
            "seconds": 3,
            "prefix": "run0",
            "drain_s": 0.01,
            "load": {
                "scheduled": 30,
                "sent": 30,
                "ok": 30,
                "dropped": 0,
                "late_writes": 0,
                "scheduled_rps": 10.0,
                "sent_rps": 10.0,
                "complete_rps": 10.0,
                "cohort_rps": 10.0,
                "goodput": 10.0,
                "peak": 1,
                "e2e_ms": {"n": 30, "p50": 12.0, "p95": 15.0, "p99": 16.0, "max": 18.0},
                "added_ms": {"n": 30, "p50": 2.0, "p95": 4.0, "p99": 5.0, "max": 6.0},
                "scheduler_ms": {"n": 30, "p50": 0.1, "p95": 0.2, "p99": 0.3, "max": 0.4},
                "outcomes": {"200/ok": 30},
            },
            "gateway": _sample_telemetry(cpu_pct=5.0, wall_sec=3.0),
            "rss": {"avg_mb": 120.0, "peak_mb": 120.0, "end_mb": 120.0, "steady_sample_count": 3},
            "audit": {
                "issues": {},
                "rows": 30,
                "expected_micro_usd": 510,
                "charged_micro_usd": 510,
            },
            "reservations": 0,
            "accounted": True,
            "complete": True,
        },
        warmup_idle_rss_mb=120.0,
    )
    write_run_bundle(tp_dir, tp_manifest, [tp_trial])
    tp_m, tp_t = load_run_bundle(tp_dir)
    assert tp_m["disconnect_check_status"] == "not_applicable"
    assert tp_m["disconnect_check"] is None
    assert tp_t["disconnect_check"] is None
    assert tp_t["verdict"]["disconnect_pass"] is None
    assert "Disconnect Check" not in (tp_dir / "summary.md").read_text(encoding="utf-8")


@pytest.mark.unit
@pytest.mark.parametrize("check_mode", ["acceptance", "regression"])
def test_throughput_reproduce_command_preserves_check_mode(tmp_path: Path, check_mode: str) -> None:
    """Throughput reproduction commands preserve --check and round-trip through CLI and compare_runs."""
    for label, argv in [
        ("suite", ["--suite", "throughput-smoke", "--check", check_mode, "--plan-only"]),
        (
            "scenario",
            [
                "--scenario",
                "throughput",
                "--rates",
                "10",
                "--warm-sec",
                "1",
                "--duration-sec",
                "3",
                "--direct-rate",
                "50",
                "--direct-seconds",
                "2",
                "--check",
                check_mode,
                "--plan-only",
            ],
        ),
    ]:
        spec, _ = parse_args_to_run_spec(argv)
        alloc = validate_run_spec(spec)
        assert spec.experiment.check_mode == check_mode

        repro = build_reproduce_command(spec)
        repro_args = shlex.split(repro.removeprefix('make bench ARGS="').removesuffix('"'))
        assert "--check" in repro_args
        assert repro_args[repro_args.index("--check") + 1] == check_mode

        reparsed, _ = parse_args_to_run_spec(repro_args)
        reparsed_alloc = validate_run_spec(reparsed)
        assert reparsed.experiment.check_mode == check_mode

        eng = _fake_engine_info()
        cal = {
            "scheduled": 50,
            "ok": 50,
            "scheduled_rps": 50.0,
            "sent_rps": 50.0,
            "scheduler_ms": {"p99": 0.5},
            "added_ms": {"n": 50},
        }
        raw_trial = {
            "target": 10,
            "seconds": 3,
            "prefix": "run0",
            "drain_s": 0.01,
            "load": {
                "scheduled": 30,
                "sent": 30,
                "ok": 30,
                "dropped": 0,
                "late_writes": 0,
                "scheduled_rps": 10.0,
                "sent_rps": 10.0,
                "complete_rps": 10.0,
                "cohort_rps": 10.0,
                "goodput": 10.0,
                "peak": 1,
                "e2e_ms": {"n": 30, "p50": 12.0, "p95": 15.0, "p99": 16.0, "max": 18.0},
                "added_ms": {"n": 30, "p50": 2.0, "p95": 4.0, "p99": 5.0, "max": 6.0},
                "scheduler_ms": {"n": 30, "p50": 0.1, "p95": 0.2, "p99": 0.3, "max": 0.4},
                "outcomes": {"200/ok": 30},
            },
            "gateway": _sample_telemetry(cpu_pct=5.0, wall_sec=3.0),
            "rss": {"avg_mb": 120.0, "peak_mb": 120.0, "end_mb": 120.0, "steady_sample_count": 3},
            "audit": {
                "issues": {},
                "rows": 30,
                "expected_micro_usd": 510,
                "charged_micro_usd": 510,
            },
            "reservations": 0,
            "accounted": True,
            "complete": True,
        }
        trial_rec = build_throughput_trial_record(
            trial_id="rps10-r1", repeat_index=1, raw_report=raw_trial, warmup_idle_rss_mb=120.0
        )
        orig_dir = tmp_path / f"orig_{label}_{check_mode}"
        repro_dir = tmp_path / f"repro_{label}_{check_mode}"
        write_run_bundle(
            orig_dir,
            build_manifest(
                spec=spec,
                allocation=alloc,
                engine=eng,
                database={"mode": "private-tmpfs"},
                calibration=cal,
            ),
            [trial_rec],
        )
        write_run_bundle(
            repro_dir,
            build_manifest(
                spec=reparsed,
                allocation=reparsed_alloc,
                engine=eng,
                database={"mode": "private-tmpfs"},
                calibration=cal,
            ),
            [trial_rec],
        )
        cmp_res = compare_runs(orig_dir, repro_dir)
        assert cmp_res["compatible"] is True, cmp_res["mismatches"]


@pytest.mark.unit
@pytest.mark.parametrize("scenario", ["streaming", "throughput", "mixed"])
def test_cli_exit_code_follows_the_bundle_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """An invalid or unaccounted bundle fails the run; delivery alone does not."""
    passing = {"valid": True, "delivery_pass": True, "accounted": True}
    cases = [
        (passing, [], 0),
        ({**passing, "delivery_pass": False}, [], 0),
        ({**passing, "valid": False}, [], 1),
        ({**passing, "accounted": False}, [], 1),
        ({**passing, "accounted": None}, [], 1),
        # These probes cannot prove the accounting, so null is their normal result.
        ({**passing, "accounted": None}, ["--request-probe", "no-log"], 0),
        ({**passing, "accounted": False}, ["--request-probe", "light"], 1),
        (None, [], 1),
    ]
    for i, (verdict, extra, expected) in enumerate(cases):

        def run(spec: RunSpec, _allocation: object, *, verdict: Any = verdict) -> None:
            if verdict is not None:
                out = spec.observability.output_dir
                assert out is not None
                out.mkdir(parents=True)
                (out / "trial.json").write_text(json.dumps({"verdict": verdict}))

        monkeypatch.setattr(f"benchmark.{scenario}.run.run_from_spec", run)
        argv = ["--scenario", scenario, "--output", str(tmp_path / f"{i}"), *extra]
        assert bench_cli_main(argv) == expected, (verdict, extra)
