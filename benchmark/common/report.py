"""Versioned benchmark report outer layer (manifest, trials, timeline, histograms, summary)."""

from __future__ import annotations

import datetime
import json
import math
import os
import platform
import secrets
from typing import TYPE_CHECKING, Any

from benchmark.common.cluster import (
    RSS_SHARED_PAGES_NOTE,
    EngineInfo,
    aggregate_worker_telemetry,
    compute_rss_memory_metrics,
    current_git_info,
    validate_post_drain_snapshot_progression,
    validate_worker_snapshots,
)

if TYPE_CHECKING:
    from pathlib import Path

    from benchmark.common.config import CpuAllocation, RunSpec
    from benchmark.common.database import DatabaseHandle

SCHEMA_VERSION = 1

HISTOGRAM_SPEC_V1: dict[str, Any] = {
    "version": "piecewise-v1",
    "unit": "ms",
    "bands": [
        {"range_ms": [0.0, 100.0], "step_ms": 0.1, "buckets": 1000},
        {"range_ms": [100.0, 1000.0], "step_ms": 1.0, "buckets": 900},
        {"range_ms": [1000.0, 60000.0], "step_ms": 10.0, "buckets": 5900},
    ],
}


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=False, allow_nan=False) + "\n")


def _sanitized_environment(rlimit_nofile: tuple[int, int] | None = None) -> dict[str, Any]:
    """Return host-neutral OS and Python runtime facts without hostname or username."""
    return {
        "os_system": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
        "rlimit_nofile": (
            {"soft": rlimit_nofile[0], "hard": rlimit_nofile[1]}
            if rlimit_nofile is not None
            else None
        ),
    }


def build_reproduce_command(spec: RunSpec) -> str:
    """Construct a lossless, sanitized reproduction command using placeholder paths."""
    exp, dep, traf, data, rout, obs = (
        spec.experiment,
        spec.deployment,
        spec.traffic,
        spec.data,
        spec.routing,
        spec.observability,
    )
    args: list[str] = (
        ["--suite", exp.suite] if exp.suite == "routing-smoke" else ["--scenario", exp.scenario]
    )
    if exp.scenario == "streaming":
        args.extend(["--concurrencies", ",".join(str(c) for c in traf.concurrencies)])
        args.extend(["--check", exp.check_mode])
        args.extend(["--ramp-sec", str(exp.ramp_sec)])
        if exp.drain_timeout_sec:
            args.extend(["--drain-timeout-sec", str(exp.drain_timeout_sec)])
        args.extend(["--frames", str(traf.frames)])
        args.extend(["--ttft-ms", str(traf.ttft_ms)])
        args.extend(["--frame-interval-ms", str(traf.frame_interval_ms)])
        if traf.skip_direct:
            args.append("--skip-direct")
        if traf.skip_disconnect:
            args.append("--skip-disconnect")
    elif exp.scenario == "throughput":
        args.extend(["--rates", ",".join(str(r) for r in traf.rates)])
        args.extend(["--check", exp.check_mode])
        args.extend(["--warm-sec", str(int(exp.warm_sec))])
        args.extend(["--frames", str(traf.frames)])
        args.extend(["--ttft-ms", str(traf.ttft_ms)])
        args.extend(["--frame-interval-ms", str(traf.frame_interval_ms)])
        args.extend(["--slo-ms", str(traf.slo_ms)])
        args.extend(["--in-flight-limit", str(traf.in_flight_limit)])
        args.extend(["--direct-rate", str(traf.direct_rate)])
        args.extend(["--direct-seconds", str(traf.direct_seconds)])
        if data.prefill_rows:
            args.extend(["--prefill", str(data.prefill_rows)])
        if data.analytics:
            args.append("--analytics")
        if data.cases:
            args.append("--cases")
        if data.block_device is not None:
            args.extend(["--block", "$BLOCK_STAT"])
    elif exp.scenario == "mixed":
        mx = traf.mixed
        if mx is not None:
            from benchmark.common.config import format_short_stages_spec

            args.extend(["--streams", ",".join(str(c) for c in mx.streams)])
            args.extend(["--rates", ",".join(str(r) for r in mx.rates)])
            args.extend(["--mixed-mode", mx.mode])
            args.extend(["--sweep-direction", mx.sweep_direction])
            args.extend(["--long-pattern", mx.long_pattern])
            args.extend(["--long-frames", str(mx.long_frames)])
            args.extend(["--long-ttft-ms", str(mx.long_ttft_ms)])
            args.extend(["--long-frame-interval-ms", str(mx.long_frame_interval_ms)])
            args.extend(["--long-prompt-bytes", str(mx.long_prompt_bytes)])
            args.extend(["--long-input-profile", mx.long_input_profile])
            args.extend(["--short-frames", str(mx.short_frames)])
            args.extend(["--short-ttft-ms", str(mx.short_ttft_ms)])
            args.extend(["--short-frame-interval-ms", str(mx.short_frame_interval_ms)])
            args.extend(["--short-prompt-bytes", str(mx.short_prompt_bytes)])
            args.extend(["--short-input-profile", mx.short_input_profile])
            if mx.short_warm_sec:
                args.extend(["--short-warm-sec", str(mx.short_warm_sec)])
            if mx.short_stages:
                args.extend(["--short-stages", format_short_stages_spec(mx.short_stages)])
            args.extend(["--account-contention", mx.account_contention])
            if not mx.include_single_controls:
                args.append("--no-single-controls")
            args.extend(["--in-flight-limit", str(mx.short_in_flight_limit)])
            args.extend(["--slo-ms", str(mx.short_slo_ms)])
            if mx.long_itl_p99_budget_ms is not None:
                args.extend(["--long-itl-p99-budget-ms", str(mx.long_itl_p99_budget_ms)])
            if mx.long_ttft_p99_budget_ms is not None:
                args.extend(["--long-ttft-p99-budget-ms", str(mx.long_ttft_p99_budget_ms)])
            if mx.short_e2e_p99_budget_ms is not None:
                args.extend(["--short-e2e-p99-budget-ms", str(mx.short_e2e_p99_budget_ms)])
            if mx.short_goodput_ratio_budget is not None:
                args.extend(["--short-goodput-ratio-budget", str(mx.short_goodput_ratio_budget)])
        args.extend(["--check", exp.check_mode])
        args.extend(["--ramp-sec", str(exp.ramp_sec)])
        if exp.drain_timeout_sec:
            args.extend(["--drain-timeout-sec", str(exp.drain_timeout_sec)])
        if traf.skip_direct:
            args.append("--skip-direct")
        if data.block_device is not None:
            args.extend(["--block", "$BLOCK_STAT"])

    if obs.request_probe:
        args.extend(["--request-probe", obs.request_probe])

    dur_val = int(exp.duration_sec) if exp.scenario == "throughput" else exp.duration_sec
    args.extend(["--duration-sec", str(dur_val)])
    args.extend(["--repeats", str(exp.repeats)])
    args.extend(["--prompt-bytes", str(traf.prompt_bytes)])
    args.extend(["--accounts", str(data.accounts)])
    args.extend(["--workers", str(dep.workers)])
    args.extend(["--topology", dep.topology])
    args.extend(["--loop", dep.loop])
    args.extend(["--http", dep.http])
    args.extend(["--request-pool", str(dep.request_pool)])
    if dep.disable_gc:
        args.append("--disable-gc")
    args.extend(["--db", data.db_mode])
    args.extend(["--accounting", data.accounting_mode])
    if data.store_full_content:
        args.append("--store-full-content")
    if data.single_project:
        args.append("--single-project")
    if data.contention_checks:
        args.append("--contention-checks")
    if data.protocol_checks:
        args.append("--protocol-checks")
    if data.compare_full_content:
        args.append("--compare-full-content")
    from benchmark.common.config import is_routing_run

    if exp.suite != "routing-smoke":
        args.extend(["--router", rout.router])
    if is_routing_run(spec):
        args.extend(["--routing-profile", rout.profile])
        if rout.routewise_candidates != 2:
            args.extend(["--routewise-candidates", str(rout.routewise_candidates)])
        if rout.routewise_hedge:
            args.append("--routewise-hedge")
        if rout.nimbus_mode is not None:
            args.extend(["--nimbus-mode", rout.nimbus_mode])
        if rout.nimbus_cloud != "fixed":
            args.extend(["--nimbus-cloud", rout.nimbus_cloud])
        if rout.frames_per_flush != 1:
            args.extend(["--frames-per-flush", str(rout.frames_per_flush)])
        if rout.profile_cpu:
            args.append("--profile-cpu")
    args.extend(["--protocol", traf.protocol])
    args.extend(["--input-profile", traf.input_profile])
    if dep.cpu_plan is not None and not dep.cpu_plan.shared:
        args.extend(["--cpu-plan", "$CPU_PLAN"])
    if dep.engine_bin is not None:
        args.extend(["--engine-bin", "$ENGINE_BIN"])
        if dep.allow_stale_engine:
            args.append("--allow-stale-engine")
    args.extend(["--output", "$OUT"])
    return 'make bench ARGS="' + " ".join(args) + '"'


def _disconnect_check_failure_reasons(disconnect_check: dict[str, Any]) -> list[str]:
    """Return diagnostic failure reasons for a streaming mid-stream disconnect check."""
    reasons: list[str] = []
    requested = int(disconnect_check.get("requested", 0))
    cancelled = int(disconnect_check.get("cancelled_after_frame_2", 0))
    mock_stats = disconnect_check.get("mock_stats")
    mock_stats_dict = mock_stats if isinstance(mock_stats, dict) else {}
    active_after = mock_stats_dict.get("active_streams")
    mock_disconnects = mock_stats_dict.get("client_disconnects")
    if disconnect_check.get("upstream_released") is not True:
        reasons.append(
            "disconnect_check_upstream_not_released("
            f"cancelled={cancelled}/{requested},"
            f"mock_disconnects={mock_disconnects},"
            f"mock_active_after={active_after})"
        )
    elif isinstance(active_after, int) and active_after > 0:
        reasons.append(f"disconnect_check_mock_active_after={active_after}")
    elif requested > 0 and cancelled < requested:
        reasons.append(f"disconnect_check_incomplete_cancel({cancelled}/{requested})")
    if disconnect_check.get("reacquire_all_ok") is False:
        reasons.append("disconnect_check_reacquire_failed")
    errors = disconnect_check.get("errors")
    if isinstance(errors, list) and errors:
        reasons.append(f"disconnect_check_errors(count={len(errors)})")
    return reasons


def _normalize_disconnect_check(
    scenario: str,
    disconnect_check: dict[str, Any] | None,
    *,
    skip_disconnect: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Normalize streaming disconnect-check state into passed, failed, skipped, or not_applicable."""
    if scenario != "streaming":
        return "not_applicable", None
    if isinstance(disconnect_check, dict):
        if (
            disconnect_check.get("status") == "skipped"
            and "upstream_released" not in disconnect_check
        ):
            return "skipped", {
                "status": "skipped",
                "passed": None,
                "skipped": True,
                "reasons": list(disconnect_check.get("reasons") or []),
            }
        fail_reasons = _disconnect_check_failure_reasons(disconnect_check)
        passed = len(fail_reasons) == 0
        status = "passed" if passed else "failed"
        mock_stats = disconnect_check.get("mock_stats")
        errors = disconnect_check.get("errors")
        return status, {
            "status": status,
            "passed": passed,
            "skipped": False,
            "protocol": disconnect_check.get("protocol"),
            "requested": int(disconnect_check.get("requested", 0)),
            "cancelled_after_frame_2": int(disconnect_check.get("cancelled_after_frame_2", 0)),
            "drain_elapsed_ms": disconnect_check.get("drain_elapsed_ms"),
            "request_bytes_avg": disconnect_check.get("request_bytes_avg"),
            "request_bytes_max": disconnect_check.get("request_bytes_max"),
            "upstream_released": bool(disconnect_check.get("upstream_released", False)),
            "reacquire_all_ok": disconnect_check.get("reacquire_all_ok"),
            "reacquire_checks": list(disconnect_check.get("reacquire_checks") or []),
            "mock_stats": dict(mock_stats) if isinstance(mock_stats, dict) else {},
            "errors": list(errors) if isinstance(errors, list) else [],
            "reasons": fail_reasons,
        }
    skip_reason = (
        "disconnect_check_skipped_by_flag" if skip_disconnect else "disconnect_check_not_recorded"
    )
    return "skipped", {
        "status": "skipped",
        "passed": None,
        "skipped": True,
        "reasons": [skip_reason],
    }


def _sanitize_calibration(calibration: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip raw per-request arrays from calibration summaries before writing manifest.json."""
    if not isinstance(calibration, dict):
        return None
    sanitized = {k: v for k, v in calibration.items() if k not in ("events", "timings_us")}
    mock_block = sanitized.get("mock")
    if isinstance(mock_block, dict):
        events = mock_block.get("events")
        clean_mock = {k: v for k, v in mock_block.items() if k not in ("events", "timings_us")}
        if isinstance(events, list) and "events_count" not in clean_mock:
            clean_mock["events_count"] = len(events)
        sanitized["mock"] = clean_mock
    return sanitized


def build_manifest(
    *,
    spec: RunSpec,
    allocation: CpuAllocation,
    engine: EngineInfo,
    database: DatabaseHandle | dict[str, Any],
    runtime: dict[str, Any] | None = None,
    calibration: dict[str, Any] | None = None,
    disconnect_check: dict[str, Any] | None = None,
    workers_roster: list[dict[str, Any]] | None = None,
    contention_checks: dict[str, Any] | None = None,
    protocol_checks: dict[str, Any] | None = None,
    rlimit_nofile: tuple[int, int] | None = None,
    git_info: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Build the versioned ``manifest.json`` document for a benchmark run."""
    db_dict = (
        database.to_sanitized_dict() if hasattr(database, "to_sanitized_dict") else dict(database)
    )
    now_utc = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean_calibration = _sanitize_calibration(calibration)
    if spec.traffic.skip_direct or clean_calibration is None:
        cal_status = "skipped_uncalibrated"
    elif _calibration_invalid_reasons(spec.experiment.scenario, clean_calibration):
        cal_status = "failed"
    else:
        cal_status = "calibrated"
    disc_status, disc_record = _normalize_disconnect_check(
        spec.experiment.scenario,
        disconnect_check,
        skip_disconnect=spec.traffic.skip_disconnect,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id
        or f"run-{datetime.datetime.now(datetime.UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}",
        "created_at_utc": now_utc,
        "scenario": spec.experiment.scenario,
        "suite": spec.experiment.suite,
        "git": git_info if git_info is not None else current_git_info(),
        "engine": engine.to_sanitized_dict(),
        "environment": _sanitized_environment(rlimit_nofile),
        "runtime": dict(runtime or {}),
        "cpu_allocation": allocation.to_dict(),
        "database": db_dict,
        "run_spec": spec.to_sanitized_dict(),
        "reproduce_command": build_reproduce_command(spec),
        "calibration_status": cal_status,
        "calibration": clean_calibration,
        "disconnect_check_status": disc_status,
        "disconnect_check": disc_record,
        "workers": list(workers_roster) if workers_roster is not None else [],
        "contention_checks": contention_checks,
        "protocol_checks": protocol_checks,
        "thresholds": {
            "check_mode": spec.experiment.check_mode,
            "ttft_p99_budget_ms": spec.experiment.ttft_p99_budget_ms,
            "error_rate_budget": spec.experiment.error_rate_budget,
            "slo_ms": spec.traffic.slo_ms,
            "window_tolerance_pct": spec.experiment.window_tolerance_pct,
        },
    }


def _window_drift_reason(
    configured_s: float,
    observed_s: float | None,
    *,
    label: str,
    tolerance_pct: float = 1.0,
) -> str | None:
    if configured_s <= 0 or observed_s is None or observed_s <= 0:
        return None
    allowed_delta = max(0.25, configured_s * (tolerance_pct / 100.0))
    if abs(observed_s - configured_s) > allowed_delta:
        return (
            f"window_duration_drift_{label}"
            f"(configured={configured_s:.2f}s,actual={observed_s:.2f}s,tol={tolerance_pct:.1f}%)"
        )
    return None


def _validate_worker_window_durations(
    worker_entries: list[dict[str, Any]],
    *,
    configured_window_s: float,
    window_tolerance_pct: float = 1.0,
    barrier_skew_ms: float | None = None,
    check_mode: str = "regression",
    require_acceptance_min_duration_s: float | None = None,
) -> list[str]:
    """Validate every worker's individual telemetry window duration and cross-worker alignment."""
    reasons: list[str] = []
    observed_walls: list[float] = []
    for w in worker_entries:
        wid = str(w.get("worker_id", "unknown"))
        ru = w.get("rusage") if isinstance(w.get("rusage"), dict) else {}
        wall_raw = ru.get("wall_sec")
        if not isinstance(wall_raw, (int, float)) or isinstance(wall_raw, bool) or wall_raw <= 0:
            reasons.append(f"missing_worker_window_duration:{wid}")
            continue
        wall_f = float(wall_raw)
        observed_walls.append(wall_f)
        drift = _window_drift_reason(
            configured_window_s,
            wall_f,
            label=f"worker_{wid}",
            tolerance_pct=window_tolerance_pct,
        )
        if drift is not None:
            reasons.append(drift)
        if (
            check_mode == "acceptance"
            and require_acceptance_min_duration_s is not None
            and wall_f < require_acceptance_min_duration_s
        ):
            reasons.append(
                f"target_worker_duration_s:{wid}({wall_f:.3f}<{require_acceptance_min_duration_s:g})"
            )

    if len(observed_walls) >= 2 and configured_window_s > 0:
        min_w, max_w = min(observed_walls), max(observed_walls)
        spread = max_w - min_w
        allowed_spread = max(0.25, configured_window_s * (window_tolerance_pct / 100.0))
        if spread > allowed_spread:
            reasons.append(
                f"worker_window_spread(min={min_w:.3f}s,max={max_w:.3f}s,"
                f"spread={spread:.3f}s>allowed={allowed_spread:.3f}s)"
            )

    if isinstance(barrier_skew_ms, (int, float)) and not isinstance(barrier_skew_ms, bool):
        allowed_skew_ms = max(
            250.0,
            min(2000.0, configured_window_s * 1000.0 * (window_tolerance_pct / 100.0)),
        )
        if float(barrier_skew_ms) > allowed_skew_ms:
            reasons.append(
                f"telemetry_barrier_skew({float(barrier_skew_ms):.1f}ms>{allowed_skew_ms:.1f}ms)"
            )
    return reasons


def _int_metric(mapping: Any, *keys: str) -> int | None:
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


def _evaluate_steady_queue_backlog(
    log_q_raw: Any,
    queue_depth_samples: list[int] | None,
    *,
    window_s: float,
    request_probe: str | None,
) -> tuple[bool, bool, list[str]]:
    """Verify steady-state log-queue observability and bounded queue depth (no sustained backlog).

    Returns ``(has_evidence, backlog_ok, reasons)``. Zero drops/failures alone cannot prove
    zero backlog if queue depth climbed steadily during the window and drained after T1, or
    if in-window queue depth was never observed.
    """
    if request_probe == "no-log":
        return True, True, []
    reasons: list[str] = []
    if not isinstance(log_q_raw, dict):
        return False, False, ["missing_log_queue_evidence"]
    has_drop_fail = (
        _int_metric(log_q_raw, "dropped_window", "dropped_total") is not None
        and _int_metric(log_q_raw, "failed_window", "failed_total") is not None
    )
    qsize_raw = _int_metric(log_q_raw, "qsize")
    if not has_drop_fail or qsize_raw is None:
        return False, False, ["missing_log_queue_evidence"]

    samples = [
        int(v)
        for v in (queue_depth_samples or ())
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0
    ]
    if window_s >= 2.0 and len(samples) < 2:
        return False, False, ["missing_steady_queue_depth_evidence"]

    qsize = int(qsize_raw)
    # _LOG_BATCH_MAX_SIZE is 64; sustained queue depth above one full batch at T1 or
    # steady monotonic growth across the steady window indicates backlog, not normal batching.
    if qsize > 64:
        reasons.append(f"steady_state_log_queue_backlog(window_end_qsize={qsize}>64)")
    elif len(samples) >= 3:
        tail = samples[-3:]
        mid = samples[len(samples) // 2]
        if (
            tail[-1] > 16
            and tail[0] <= tail[1] <= tail[2]
            and tail[2] > tail[0]
            and tail[-1] > mid
            and (tail[-1] - samples[0]) >= 16
        ):
            reasons.append(
                f"steady_state_log_queue_backlog(rising={samples[0]}->{mid}->{tail[-1]})"
            )
    return True, len(reasons) == 0, reasons


def _evaluate_streaming_verdict(
    *,
    load: dict[str, Any],
    telemetry: dict[str, Any],
    check_mode: str,
    configured_window_s: float | None = None,
    window_tolerance_pct: float = 1.0,
    ttft_budget_ms: float = 50.0,
    error_budget: float = 0.001,
    audit: dict[str, Any] | None = None,
    request_probe: str | None = None,
    post_drain_telemetry: dict[str, Any] | None = None,
    queue_depth_samples: list[int] | None = None,
) -> dict[str, Any]:
    """Compute layered valid / delivery_pass / accounted / legacy_pass / target_pass verdict."""
    invalid_reasons = list(load.get("invalid_reasons") or [])
    valid = bool(load.get("valid_run", True))
    ttft_cnt = int((load.get("added_ttft_ms") or {}).get("count", 0))
    multi_attempt = int(load.get("multi_attempt_count", 0))
    if ttft_cnt <= 0 and multi_attempt <= 0 and "zero_window_ttft_samples" not in invalid_reasons:
        valid = False
        invalid_reasons.append("zero_window_ttft_samples")
    if int(load.get("drain_timed_out", 0)) > 0:
        valid = False
        if not any(r.startswith("drain_timed_out") for r in invalid_reasons):
            invalid_reasons.append(f"drain_timed_out={int(load['drain_timed_out'])}")

    client_ttft = load.get("client_ttft_ms")
    if isinstance(client_ttft, dict):
        client_ttft_cnt = int(client_ttft.get("count", 0))
        expected_paired = max(0, client_ttft_cnt - multi_attempt)
        if expected_paired > 0 and ttft_cnt != expected_paired:
            valid = False
            invalid_reasons.append(f"missing_paired_ttft({ttft_cnt}/{expected_paired})")
    else:
        win_started = load.get("window_requests_started")
        err_cnt = int(load.get("error_count", 0))
        if (
            isinstance(win_started, int)
            and win_started > 0
            and err_cnt == 0
            and ttft_cnt < max(0, win_started - multi_attempt)
        ):
            valid = False
            invalid_reasons.append(f"missing_paired_ttft({ttft_cnt}/{win_started})")
    if (dropped_timings := int(load.get("mock_dropped_timings", 0))) > 0:
        valid = False
        if not any(r.startswith("mock_dropped_timings") for r in invalid_reasons):
            invalid_reasons.append(f"mock_dropped_timings={dropped_timings}")
    if (dropped_events := int(load.get("mock_dropped_events", 0))) > 0:
        valid = False
        if not any(r.startswith("mock_dropped_events") for r in invalid_reasons):
            invalid_reasons.append(f"mock_dropped_events={dropped_events}")
    if (neg_added := int(load.get("negative_added_ttft_count", 0))) > 0:
        valid = False
        min_neg = load.get("min_added_ttft_ms")
        suffix = f",min_ms={min_neg}" if min_neg is not None else ""
        if not any(r.startswith("negative_added_ttft") for r in invalid_reasons):
            invalid_reasons.append(f"negative_added_ttft(count={neg_added}{suffix})")

    measured_ns_raw = load.get("measured_window_ns")
    has_exact_window_ns = (
        isinstance(measured_ns_raw, int)
        and not isinstance(measured_ns_raw, bool)
        and measured_ns_raw > 0
    )
    measured_load_raw = load.get("measured_window_sec")
    has_measured_load_dur = has_exact_window_ns or (
        isinstance(measured_load_raw, (int, float)) and measured_load_raw > 0
    )
    if has_exact_window_ns:
        load_dur = measured_ns_raw / 1_000_000_000.0
    elif isinstance(measured_load_raw, (int, float)) and measured_load_raw > 0:
        load_dur = float(measured_load_raw)
    else:
        load_dur = float(load.get("duration_sec", 0.0))
    cfg_dur = configured_window_s if configured_window_s is not None else load_dur
    tel_wall_raw = (telemetry.get("rusage") or {}).get("wall_sec")
    tel_wall = (
        float(tel_wall_raw) if isinstance(tel_wall_raw, (int, float)) and tel_wall_raw > 0 else None
    )

    for lbl, obs_s in (("load", load_dur), ("telemetry", tel_wall)):
        drift = _window_drift_reason(cfg_dur, obs_s, label=lbl, tolerance_pct=window_tolerance_pct)
        if drift is not None:
            valid = False
            invalid_reasons.append(drift)

    delivery_reasons: list[str] = list(invalid_reasons)
    conc = int(load.get("concurrency", 0))
    avg_active = float(load.get("avg_active_streams", 0.0))
    active_ns_raw = load.get("active_stream_ns")
    has_exact_active_ns = (
        has_exact_window_ns
        and isinstance(active_ns_raw, int)
        and not isinstance(active_ns_raw, bool)
        and active_ns_raw >= 0
    )
    exact_active_raw = load.get("exact_avg_active_streams")
    has_exact_active = has_exact_active_ns or (
        isinstance(exact_active_raw, (int, float)) and exact_active_raw >= 0
    )
    strict_active: float | None = (
        (active_ns_raw / measured_ns_raw)
        if has_exact_active_ns
        else (
            float(exact_active_raw)
            if isinstance(exact_active_raw, (int, float)) and exact_active_raw >= 0
            else None
        )
    )
    win_frames_raw = load.get("window_frames")
    has_exact_frames = (
        has_exact_window_ns
        and isinstance(win_frames_raw, int)
        and not isinstance(win_frames_raw, bool)
        and win_frames_raw >= 0
    )
    delivered_fps = (
        (win_frames_raw * 1_000_000_000.0 / measured_ns_raw)
        if has_exact_frames
        else float(load.get("delivered_frames_per_sec", 0.0))
    )
    target_fps = float(load.get("target_frames_per_sec", 0.0))
    added_p99_raw = (load.get("added_ttft_ms") or {}).get("p99")
    has_valid_paired_p99 = ttft_cnt > 0 and isinstance(added_p99_raw, (int, float))
    added_p99 = float(added_p99_raw) if has_valid_paired_p99 else None

    # Exact unrounded error-rate breach whenever integer numerator/denominator exist.
    exact_pairs: list[tuple[int, int]] = []
    for num_k, den_k in (
        ("error_count", "requests_started"),
        ("window_error_count", "window_requests_started"),
    ):
        num_v, den_v = load.get(num_k), load.get(den_k)
        if isinstance(num_v, int) and isinstance(den_v, int) and den_v > 0:
            exact_pairs.append((num_v, den_v))

    eff_err_legacy = max(
        float(load.get("error_rate", 0.0)), float(load.get("window_error_rate", 0.0))
    )
    if exact_pairs:
        eff_err = max(num / den for num, den in exact_pairs)
        if error_budget == 0.001:
            err_breach = any(num * 1000 >= den for num, den in exact_pairs)
        else:
            err_breach = eff_err >= error_budget
    else:
        eff_err = eff_err_legacy
        err_breach = eff_err >= error_budget

    integrity = load.get("integrity") or {}
    legacy_bad_frames = sum(
        int(integrity.get(k, 0))
        for k in (
            "missing_frames",
            "duplicate_frames",
            "out_of_order_frames",
            "truncated_streams",
            "stream_read_errors",
        )
    )
    bad_frames = legacy_bad_frames + sum(
        int(integrity.get(k, 0))
        for k in (
            "missing_usage_streams",
            "usage_mismatch_streams",
            "trailing_after_done_streams",
            "block_protocol_errors",
            "stop_reason_mismatch_streams",
            "spliced_streams",
        )
    )
    log_q_raw = telemetry.get("log_queue")
    log_q = log_q_raw if isinstance(log_q_raw, dict) else {}
    log_drops_opt = _int_metric(log_q, "dropped_window", "dropped_total")
    log_failed_opt = _int_metric(log_q, "failed_window", "failed_total")
    log_drops = log_drops_opt if log_drops_opt is not None else 0
    log_failed = log_failed_opt if log_failed_opt is not None else 0
    post_lq = (
        post_drain_telemetry.get("log_queue")
        if isinstance(post_drain_telemetry, dict)
        and isinstance(post_drain_telemetry.get("log_queue"), dict)
        else {}
    )
    post_log_drops = _int_metric(post_lq, "dropped_window", "dropped_total") or 0
    post_log_failed = _int_metric(post_lq, "failed_window", "failed_total") or 0
    # Both window and post-drain telemetry measure dropped_window / failed_window
    # cumulatively from the same /__bench__/reset baseline, so take max (never sum).
    total_log_drops = max(log_drops, post_log_drops)
    total_log_failed = max(log_failed, post_log_failed)

    ratio = 0.98 if check_mode == "acceptance" else 0.95
    if conc > 0 and avg_active < conc * ratio:
        delivery_reasons.append(f"avg_active_streams={avg_active:.1f}<{ratio * 100:.0f}%_of_{conc}")
    if has_valid_paired_p99 and added_p99 is not None and added_p99 >= ttft_budget_ms:
        delivery_reasons.append(f"added_ttft_p99={added_p99:.2f}ms>={ttft_budget_ms:.0f}ms")
    if err_breach:
        delivery_reasons.append(f"error_rate={eff_err * 100:.4f}%>={error_budget * 100:.3f}%")
    if target_fps > 0 and delivered_fps < target_fps * ratio:
        delivery_reasons.append(
            f"delivered_fps={delivered_fps:.1f}<{ratio * 100:.0f}%_of_{target_fps:.1f}"
        )
    if bad_frames > 0:
        delivery_reasons.append(f"integrity_errors={bad_frames}")

    # Client delivery verdict stays separate from backend log-queue drops/failures.
    delivery_pass = valid and (len(delivery_reasons) == 0)

    reasons: list[str] = list(delivery_reasons)
    log_health_ok = (total_log_drops == 0) and (total_log_failed == 0)
    if total_log_drops > 0:
        reasons.append(f"log_drops={total_log_drops}")
    if total_log_failed > 0:
        reasons.append(f"log_write_failures={total_log_failed}")

    eff_dur = min(load_dur, tel_wall) if tel_wall is not None else load_dur
    # Compute legacy_pass strictly matching the original streaming/run.py::_evaluate_trial
    # contract (failing when ttft_cnt <= 0 even if multi_attempt > 0, and evaluating window
    # log drops/failures without overwriting legacy with strict-only rules).
    legacy_streams_ok = int(load.get("streams_completed", 1)) > 0
    legacy_pass = (
        valid
        and bool(load.get("valid_run", True))
        and legacy_streams_ok
        and ttft_cnt > 0
        and int(load.get("drain_timed_out", 0)) == 0
        and (conc <= 0 or avg_active >= conc * ratio)
        and (added_p99 is not None and added_p99 < ttft_budget_ms)
        and eff_err_legacy < error_budget
        and (target_fps <= 0 or delivered_fps >= target_fps * ratio)
        and legacy_bad_frames == 0
        and log_drops == 0
        and log_failed == 0
    )
    if check_mode == "acceptance":
        legacy_pass = legacy_pass and conc >= 1000 and eff_dur >= 3600.0

    accounted: bool | None = None
    if request_probe == "no-log":
        accounted = None
        reasons.append("no_log_mode_unaccounted")
    elif not log_health_ok:
        accounted = False
    elif isinstance(audit, dict):
        raw_acc = audit.get("accounted")
        if raw_acc is True and not audit.get("issues") and not audit.get("missing_evidence"):
            accounted = True
        elif raw_acc is False or audit.get("issues"):
            accounted = False
            issue_str = ",".join(f"{k}={v}" for k, v in sorted((audit.get("issues") or {}).items()))
            reasons.append(f"reconciliation_failed({issue_str or 'unknown'})")
        else:
            accounted = None

    target_pass: bool | None = None
    has_backlog_evidence, backlog_ok, backlog_reasons = _evaluate_steady_queue_backlog(
        log_q_raw,
        queue_depth_samples,
        window_s=eff_dur,
        request_probe=request_probe,
    )
    if check_mode == "acceptance":
        exact_active_ok = (
            (active_ns_raw >= 1000 * measured_ns_raw)
            if has_exact_active_ns
            else (strict_active is not None and strict_active >= 1000.0)
        )
        exact_fps_ok = (
            (win_frames_raw * 1_000_000_000 >= 40_000 * measured_ns_raw)
            if has_exact_frames
            else (delivered_fps >= 40000.0)
        )
        min_tel_wall_raw = (telemetry.get("rusage") or {}).get("min_wall_sec")
        min_tel_wall = (
            float(min_tel_wall_raw)
            if isinstance(min_tel_wall_raw, (int, float)) and min_tel_wall_raw > 0
            else tel_wall
        )
        exact_dur_ok = (
            (measured_ns_raw >= 3600 * 1_000_000_000)
            if has_exact_window_ns
            else (load_dur >= 3600.0)
        ) and (min_tel_wall is None or min_tel_wall >= 3600.0)
        strict_ok = (
            valid
            and delivery_pass
            and log_health_ok
            and has_backlog_evidence
            and backlog_ok
            and accounted is True
            and has_valid_paired_p99
            and added_p99 is not None
            and added_p99 < 50.0
            and has_exact_active
            and exact_active_ok
            and exact_fps_ok
            and not err_breach
            and has_measured_load_dur
            and exact_dur_ok
        )
        if not strict_ok:
            if not has_valid_paired_p99:
                reasons.append("missing_valid_paired_ttft_p99")
            if not has_exact_active:
                reasons.append("missing_exact_active_stream_integral")
            elif not exact_active_ok and strict_active is not None:
                reasons.append(f"target_avg_active={strict_active:.4f}<1000")
            if not exact_fps_ok:
                reasons.append(f"target_delivered_fps={delivered_fps:.2f}<40000")
            if not has_measured_load_dur:
                reasons.append("missing_measured_window_duration")
            elif not exact_dur_ok:
                reasons.append(f"target_duration_s={eff_dur:.3f}<3600")
            reasons.extend(backlog_reasons)
            if accounted is not True:
                reasons.append("target_requires_per_request_reconciliation")
        target_pass = strict_ok

    return {
        "valid": valid,
        "delivery_pass": delivery_pass,
        "accounted": accounted,
        "target_pass": target_pass,
        "steady_queue_pass": backlog_ok if has_backlog_evidence else None,
        "legacy_pass": legacy_pass,
        "reasons": reasons,
    }


def _build_worker_entries_and_cluster(
    *,
    workers_telemetry: dict[str, dict[str, Any]] | None,
    workers_rss: dict[str, dict[str, Any]] | None,
    workers_rss_timelines: dict[str, list[tuple[float, float]]] | None,
    workers_queue_timelines: dict[str, list[tuple[float, int]]] | None,
    workers_warmup_idle_rss: dict[str, float | None] | None,
    expected_workers: list[dict[str, Any]] | None,
    expected_accounting_mode: str | None,
    expected_config_version: str | None,
    per_worker_load: dict[str, Any] | None,
    worker_validation_errors: list[str] | None,
    telemetry_barrier_skew_ms: float | None,
    win_start: float | None = None,
    win_end: float | None = None,
    synchronized_rss_snapshots: list[tuple[float, dict[str, float | None]]] | None = None,
    synchronized_queue_snapshots: list[tuple[float, dict[str, int | None]]] | None = None,
    expected_reset_seqs: dict[str, int] | None = None,
    post_drain_workers_telemetry: dict[str, dict[str, Any] | None] | None = None,
    audit: dict[str, Any] | None = None,
) -> tuple[
    list[dict[str, Any]], dict[str, Any], dict[str, Any], dict[str, Any], float | None, list[str]
]:
    """Validate and aggregate multi-worker telemetry, returning per-worker list, cluster summary, and errors."""
    val_reasons: list[str] = list(worker_validation_errors or [])
    validation: dict[str, Any] | None = None
    if expected_workers is not None:
        validation = validate_worker_snapshots(
            expected_workers=expected_workers,
            snapshots_by_worker=workers_telemetry or {},
            expected_accounting_mode=expected_accounting_mode,
            expected_config_version=expected_config_version,
            expected_reset_seqs=expected_reset_seqs,
            stage="window",
            require_config_version=expected_config_version is not None,
        )
        val_reasons.extend(validation["reasons"])
        if post_drain_workers_telemetry is not None:
            post_val = validate_worker_snapshots(
                expected_workers=expected_workers,
                snapshots_by_worker=post_drain_workers_telemetry,
                expected_accounting_mode=expected_accounting_mode,
                expected_config_version=expected_config_version,
                expected_reset_seqs=expected_reset_seqs,
                stage="post_drain",
                require_config_version=expected_config_version is not None,
            )
            val_reasons.extend(post_val["reasons"])
            val_reasons.extend(
                validate_post_drain_snapshot_progression(
                    expected_workers=expected_workers,
                    window_snapshots_by_worker=workers_telemetry or {},
                    post_drain_snapshots_by_worker=post_drain_workers_telemetry,
                )
            )

    valid_tels = {
        wid: tel for wid, tel in (workers_telemetry or {}).items() if isinstance(tel, dict)
    }
    expected_wids = (
        [str(w["worker_id"]) for w in expected_workers] if expected_workers is not None else None
    )
    agg = aggregate_worker_telemetry(
        per_worker_telemetry=valid_tels,
        per_worker_rss=workers_rss,
        per_worker_rss_timelines=workers_rss_timelines,
        per_worker_queue_timelines=workers_queue_timelines,
        synchronized_rss_snapshots=synchronized_rss_snapshots,
        synchronized_queue_snapshots=synchronized_queue_snapshots,
        expected_worker_ids=expected_wids,
        per_worker_warmup_idle_rss=workers_warmup_idle_rss,
        win_start=win_start,
        win_end=win_end,
    )
    roster_by_id = {str(w["worker_id"]): w for w in (expected_workers or [])}
    all_wids = list(
        dict.fromkeys(
            [*(str(w["worker_id"]) for w in (expected_workers or [])), *sorted(valid_tels)]
        )
    )
    worker_entries: list[dict[str, Any]] = []
    for wid in all_wids:
        tel = valid_tels.get(wid) or {}
        ident = tel.get("worker") if isinstance(tel.get("worker"), dict) else {}
        roster = roster_by_id.get(wid) or {}
        w_rss = (workers_rss or {}).get(wid) or {}
        lag_obj = tel.get("event_loop_lag_ms") or {}
        cpu_raw = (tel.get("rusage") or {}).get("cpu_percent")
        lag_p99_raw = lag_obj.get("p99")
        worker_entries.append(
            {
                "worker_id": wid,
                "pid": ident.get("pid", roster.get("pid")),
                "generation": ident.get("generation", roster.get("generation", 1)),
                "config_version": ident.get("config_version", roster.get("config_version")),
                "accounting_mode": ident.get("accounting_mode", roster.get("accounting_mode")),
                "reset_seq": ident.get("reset_seq"),
                "assigned_cpus": roster.get("assigned_cpus", ident.get("allowed_cpus")),
                "cpu_percent": float(cpu_raw)
                if isinstance(cpu_raw, (int, float)) and not isinstance(cpu_raw, bool)
                else None,
                "rusage": dict(tel.get("rusage") or {}),
                "event_loop_lag_ms": dict(lag_obj),
                "event_loop_lag_p99_ms": float(lag_p99_raw)
                if isinstance(lag_p99_raw, (int, float)) and not isinstance(lag_p99_raw, bool)
                else None,
                "event_loop_lag_histogram": tel.get("event_loop_lag_histogram"),
                "rss": dict(w_rss),
                "warmup_idle_rss_mb": (workers_warmup_idle_rss or {}).get(wid),
                "db_pools": dict(tel.get("db_pools") or {}),
                "log_queue": dict(tel.get("log_queue") or {}),
                "load": (per_worker_load or {}).get(wid),
                "telemetry_present": wid in valid_tels,
            }
        )

    # Compute per-worker load skew across the FULL worker roster using actual handled counts.
    # Distinguish real 0 from unknown (None); never drop idle/zero workers from skew or coverage.
    audit_per_worker = (
        audit.get("per_worker_evidence")
        if isinstance(audit, dict) and isinstance(audit.get("per_worker_evidence"), dict)
        else None
    )
    load_counts: dict[str, int | None] = {}
    for wid in all_wids:
        actual_cnt: int | None = None
        if isinstance(audit_per_worker, dict) and isinstance(audit_per_worker.get(wid), dict):
            ev = audit_per_worker[wid]
            # Explicitly unknown execution cannot be inferred from scheduled dispatches.
            if "handled_requests" in ev and ev["handled_requests"] is None:
                load_counts[wid] = None
                continue
            raw_handled = ev.get("handled_requests")
            if isinstance(raw_handled, int) and not isinstance(raw_handled, bool):
                actual_cnt = raw_handled
            else:
                exec_n = max(
                    int(ev.get("mapped_requests", 0)),
                    int(ev.get("writes", 0)),
                    int(ev.get("charges", 0)),
                    int(ev.get("cancellations", 0)),
                )
                actual_cnt = exec_n + int(ev.get("busy", 0))
        if actual_cnt is None:
            w_load = (per_worker_load or {}).get(wid)
            if isinstance(w_load, dict):
                cnt = w_load.get("requests_started", w_load.get("requests"))
                if isinstance(cnt, int) and not isinstance(cnt, bool):
                    actual_cnt = cnt
            elif isinstance(w_load, int) and not isinstance(w_load, bool):
                actual_cnt = w_load
        load_counts[wid] = actual_cnt

    unknown_wids = [wid for wid, cnt in load_counts.items() if cnt is None]
    known_vals = [cnt for cnt in load_counts.values() if isinstance(cnt, int)]
    skew_info: dict[str, Any] | None = None
    if load_counts and (known_vals or unknown_wids):
        if unknown_wids:
            skew_info = {
                "per_worker_requests": load_counts,
                "unknown_workers": unknown_wids,
                "min": None,
                "max": None,
                "max_to_avg_ratio": None,
            }
        else:
            avg_v = sum(known_vals) / len(known_vals)
            skew_info = {
                "per_worker_requests": load_counts,
                "unknown_workers": [],
                "min": min(known_vals),
                "max": max(known_vals),
                "max_to_avg_ratio": round(max(known_vals) / avg_v, 4) if avg_v > 0 else None,
            }

    if len(all_wids) > 1:
        total_known = sum(known_vals)
        idle_wids = [wid for wid in all_wids if load_counts.get(wid) == 0]
        if not unknown_wids and total_known >= len(all_wids) and idle_wids:
            val_reasons.append(f"multi_worker_incomplete_coverage(idle={','.join(idle_wids)})")
        elif (
            isinstance(audit, dict)
            and isinstance(audit.get("worker_coverage"), dict)
            and audit["worker_coverage"].get("all_expected_active") is False
            and int(audit.get("client_requests", 0)) >= len(all_wids)
        ):
            cov_idle = audit["worker_coverage"].get("idle_workers") or []
            val_reasons.append(
                f"multi_worker_incomplete_coverage(idle={','.join(str(x) for x in cov_idle)})"
            )

    cluster_info = dict(agg["cluster"])
    cluster_info.update(
        {
            "distinct_pids": sorted(
                {w["pid"] for w in worker_entries if isinstance(w.get("pid"), int)}
            ),
            "validation": validation,
            "barrier_skew_ms": telemetry_barrier_skew_ms,
            "worker_skew": skew_info,
            "rss_shared_pages_note": RSS_SHARED_PAGES_NOTE,
        }
    )
    return (
        worker_entries,
        cluster_info,
        agg["combined_telemetry"],
        agg["cluster_rss"],
        agg["cluster_warmup_idle_rss_mb"],
        list(dict.fromkeys(val_reasons)),
    )


def build_streaming_trial_record(
    *,
    trial_id: str,
    repeat_index: int,
    load: dict[str, Any],
    telemetry: dict[str, Any],
    rss: dict[str, Any],
    warmup_idle_rss_mb: float | None,
    worker_pid: int | None = None,
    check_mode: str = "regression",
    configured_window_s: float | None = None,
    window_tolerance_pct: float = 1.0,
    audit: dict[str, Any] | None = None,
    request_probe: str | None = None,
    network_drain_s: float | None = None,
    backend_drain_s: float | None = None,
    post_drain_telemetry: dict[str, Any] | None = None,
    queue_depth_samples: list[int] | None = None,
    workers_telemetry: dict[str, dict[str, Any]] | None = None,
    workers_rss: dict[str, dict[str, Any]] | None = None,
    workers_rss_timelines: dict[str, list[tuple[float, float]]] | None = None,
    workers_queue_timelines: dict[str, list[tuple[float, int]]] | None = None,
    workers_warmup_idle_rss: dict[str, float | None] | None = None,
    expected_workers: list[dict[str, Any]] | None = None,
    expected_accounting_mode: str | None = None,
    expected_config_version: str | None = None,
    per_worker_load: dict[str, Any] | None = None,
    worker_validation_errors: list[str] | None = None,
    telemetry_barrier_skew_ms: float | None = None,
    win_start: float | None = None,
    win_end: float | None = None,
    synchronized_rss_snapshots: list[tuple[float, dict[str, float | None]]] | None = None,
    synchronized_queue_snapshots: list[tuple[float, dict[str, int | None]]] | None = None,
    expected_reset_seqs: dict[str, int] | None = None,
    post_drain_workers_telemetry: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Convert one streaming trial into the unified versioned ``trial.json`` structure."""
    cluster_block: dict[str, Any] | None = None
    worker_val_reasons: list[str] = []
    if workers_telemetry is not None or expected_workers is not None:
        (
            worker_entries,
            cluster_block,
            eff_telemetry,
            eff_rss,
            eff_idle_rss,
            worker_val_reasons,
        ) = _build_worker_entries_and_cluster(
            workers_telemetry=workers_telemetry,
            workers_rss=workers_rss,
            workers_rss_timelines=workers_rss_timelines,
            workers_queue_timelines=workers_queue_timelines,
            workers_warmup_idle_rss=workers_warmup_idle_rss,
            expected_workers=expected_workers,
            expected_accounting_mode=expected_accounting_mode,
            expected_config_version=expected_config_version,
            per_worker_load=per_worker_load or load.get("per_worker"),
            worker_validation_errors=worker_validation_errors,
            telemetry_barrier_skew_ms=telemetry_barrier_skew_ms
            if telemetry_barrier_skew_ms is not None
            else load.get("telemetry_barrier_skew_ms"),
            win_start=win_start,
            win_end=win_end,
            synchronized_rss_snapshots=synchronized_rss_snapshots,
            synchronized_queue_snapshots=synchronized_queue_snapshots,
            expected_reset_seqs=expected_reset_seqs,
            post_drain_workers_telemetry=post_drain_workers_telemetry,
            audit=audit,
        )
        if not eff_telemetry:
            eff_telemetry = telemetry
        if eff_rss.get("sample_count", 0) == 0 and rss:
            eff_rss = rss
        if eff_idle_rss is None:
            eff_idle_rss = warmup_idle_rss_mb
    else:
        eff_telemetry = telemetry
        eff_rss = rss
        eff_idle_rss = warmup_idle_rss_mb
        cpu_raw = (telemetry.get("rusage") or {}).get("cpu_percent")
        cpu_pct = (
            float(cpu_raw)
            if isinstance(cpu_raw, (int, float)) and not isinstance(cpu_raw, bool)
            else None
        )
        lag_raw = (telemetry.get("event_loop_lag_ms") or {}).get("p99")
        lag_p99 = (
            float(lag_raw)
            if isinstance(lag_raw, (int, float)) and not isinstance(lag_raw, bool)
            else None
        )
        ident = telemetry.get("worker") if isinstance(telemetry.get("worker"), dict) else {}
        worker_entries = [
            {
                "worker_id": ident.get("worker_id", "w0"),
                "pid": ident.get("pid", worker_pid),
                "generation": ident.get("generation", 1),
                "accounting_mode": ident.get("accounting_mode"),
                "cpu_percent": cpu_pct,
                "rusage": dict(telemetry.get("rusage") or {}),
                "event_loop_lag_ms": dict(telemetry.get("event_loop_lag_ms") or {}),
                "event_loop_lag_p99_ms": lag_p99,
                "rss": dict(rss),
                "db_pools": dict(telemetry.get("db_pools") or {}),
                "log_queue": dict(telemetry.get("log_queue") or {}),
            }
        ]

    avg_active = float(load.get("avg_active_streams", 0.0))
    memory = compute_rss_memory_metrics(
        warmup_idle_rss_mb=eff_idle_rss,
        rss_summary=eff_rss,
        avg_active_streams=avg_active,
    )
    if len(worker_entries) > 1:
        memory["rss_shared_pages_note"] = RSS_SHARED_PAGES_NOTE
    measured_raw = load.get("measured_window_sec")
    actual_dur = float(
        measured_raw
        if isinstance(measured_raw, (int, float)) and measured_raw > 0
        else load.get("duration_sec", 0.0)
    )
    cfg_dur = configured_window_s if configured_window_s is not None else actual_dur
    if workers_telemetry is not None or expected_workers is not None:
        worker_val_reasons.extend(
            _validate_worker_window_durations(
                worker_entries,
                configured_window_s=cfg_dur,
                window_tolerance_pct=window_tolerance_pct,
                barrier_skew_ms=telemetry_barrier_skew_ms
                if telemetry_barrier_skew_ms is not None
                else load.get("telemetry_barrier_skew_ms"),
                check_mode=check_mode,
                require_acceptance_min_duration_s=3600.0 if check_mode == "acceptance" else None,
            )
        )
        worker_val_reasons = list(dict.fromkeys(worker_val_reasons))
    tel_wall_raw = (eff_telemetry.get("rusage") or {}).get("wall_sec")
    tel_wall = (
        round(float(tel_wall_raw), 4)
        if isinstance(tel_wall_raw, (int, float)) and tel_wall_raw > 0
        else None
    )
    verdict = _evaluate_streaming_verdict(
        load=load,
        telemetry=eff_telemetry,
        check_mode=check_mode,
        configured_window_s=cfg_dur,
        window_tolerance_pct=window_tolerance_pct,
        audit=audit,
        request_probe=request_probe,
        post_drain_telemetry=post_drain_telemetry,
        queue_depth_samples=queue_depth_samples,
    )
    if worker_val_reasons:
        verdict["valid"] = False
        verdict["delivery_pass"] = False
        if verdict["target_pass"] is not None:
            verdict["target_pass"] = False
        verdict["legacy_pass"] = False
        if any(
            r.startswith(("duplicate_worker_write:", "duplicate_worker_cancel:"))
            for r in worker_val_reasons
        ):
            verdict["accounted"] = False
        verdict["reasons"] = list(dict.fromkeys([*worker_val_reasons, *verdict["reasons"]]))

    missing_reasons = list(memory["missing_reasons"])
    if isinstance(audit, dict):
        missing_reasons.extend(audit.get("missing_evidence") or [])
        audit_block: dict[str, Any] = {
            "accounted": verdict["accounted"],
            "issues": dict(audit.get("issues") or {}),
            "missing_evidence": list(audit.get("missing_evidence") or []),
            "rows": audit.get("rows"),
            "expected_logs": audit.get("expected_logs"),
            "client_requests": audit.get("client_requests"),
            "client_ok": audit.get("client_ok"),
            "phase_counts": dict(audit.get("phase_counts") or {}),
            "upstream_attempts": audit.get("upstream_attempts"),
            "upstream_unique_requests": audit.get("upstream_unique_requests"),
            "multi_attempt_requests": audit.get("multi_attempt_requests"),
            "upstream_amplification": audit.get("upstream_amplification"),
            "expected_micro_usd": audit.get("expected_micro_usd"),
            "logged_micro_usd": audit.get("logged_micro_usd"),
            "charged_micro_usd": audit.get("charged_micro_usd"),
            "key_delta_micro_usd": audit.get("key_delta_micro_usd"),
            "scope_daily_delta_micro_usd": audit.get("scope_daily_delta_micro_usd"),
            "scope_monthly_delta_micro_usd": audit.get("scope_monthly_delta_micro_usd"),
            "reservations_after": audit.get("reservations_after"),
            "mock_active_after": audit.get("mock_active_after"),
            "upstream_http_acquired_after": audit.get("upstream_http_acquired_after"),
            "request_pool_in_use_after": audit.get("request_pool_in_use_after"),
            "client_end_to_commit_ack_ms": audit.get("client_end_to_commit_ack_ms"),
            "per_worker_evidence": audit.get("per_worker_evidence"),
            "worker_coverage": audit.get("worker_coverage"),
        }
    else:
        missing_reasons.append("streaming_reconciliation_not_enabled")
        audit_block = {
            "accounted": None,
            "reason": "streaming_reconciliation_not_enabled",
        }
    eff_net_drain = (
        network_drain_s
        if network_drain_s is not None
        else (
            float(load["actual_drain_sec"])
            if isinstance(load.get("actual_drain_sec"), (int, float))
            else None
        )
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "trial_id": trial_id,
        "scenario": "streaming",
        "phase": "steady",
        "repeat_index": repeat_index,
        "key": {"concurrency": int(load.get("concurrency", 0))},
        "window_s": tel_wall if tel_wall is not None else actual_dur,
        "load_duration_s": actual_dur,
        "telemetry_wall_s": tel_wall,
        "configured_window_s": cfg_dur,
        "network_drain_s": eff_net_drain,
        "backend_drain_s": backend_drain_s,
        "streaming": {
            "concurrency": int(load.get("concurrency", 0)),
            "avg_active_streams": avg_active,
            "exact_avg_active_streams": load.get("exact_avg_active_streams"),
            "active_stream_seconds": load.get("active_stream_seconds"),
            "peak_active_streams": int(load.get("peak_active_streams", 0)),
            "delivered_frames_per_sec": float(load.get("delivered_frames_per_sec", 0.0)),
            "target_frames_per_sec": float(load.get("target_frames_per_sec", 0.0)),
            "requests_started": int(load.get("requests_started", 0)),
            "streams_completed": int(load.get("streams_completed", 0)),
            "added_ttft_ms": _normalize_added_ttft(load.get("added_ttft_ms")),
            "itl_ms": dict(load.get("itl_ms") or {}),
            "max_stall_ms": load.get("max_stall_ms"),
            "negative_added_ttft_count": int(load.get("negative_added_ttft_count", 0)),
            "min_added_ttft_ms": load.get("min_added_ttft_ms"),
            "multi_attempt_count": int(load.get("multi_attempt_count", 0)),
            "upstream_attempts_total": int(load.get("upstream_attempts_total", 0)),
            "error_rate": float(load.get("error_rate", 0.0)),
            "window_error_rate": float(load.get("window_error_rate", 0.0)),
            "error_reasons": dict(load.get("error_reasons") or {}),
            "wire_sse_events": load.get("wire_sse_events"),
            "wire_bytes": load.get("wire_bytes"),
            "request_bytes_avg": load.get("request_bytes_avg"),
            "request_bytes_max": load.get("request_bytes_max"),
            "integrity": dict(load.get("integrity") or {}),
        },
        "short": None,
        "memory": memory,
        "workers": worker_entries,
        "cluster": cluster_block,
        "audit": audit_block,
        "verdict": verdict,
        "sample_counts": {
            "added_ttft": int((load.get("added_ttft_ms") or {}).get("count", 0)),
            "itl": int((load.get("itl_ms") or {}).get("count", 0)),
            "rss_steady": int(memory["steady_sample_count"]),
        },
        "missing_reasons": list(dict.fromkeys(missing_reasons)),
        "legacy_ref": {
            "scenario": "streaming",
            "concurrency": int(load.get("concurrency", 0)),
            "repeat_index": repeat_index,
        },
    }


def build_throughput_trial_record(
    *,
    trial_id: str,
    repeat_index: int,
    raw_report: dict[str, Any],
    warmup_idle_rss_mb: float | None,
    worker_pid: int | None = None,
    request_probe: str | None = "detail",
    frames: int = 0,
    window_tolerance_pct: float = 1.0,
    check_mode: str = "regression",
    expected_workers: list[dict[str, Any]] | None = None,
    expected_accounting_mode: str | None = None,
    expected_config_version: str | None = None,
) -> dict[str, Any]:
    """Convert one throughput trial dict into the unified versioned ``trial.json`` structure."""
    load = raw_report.get("load") or {}
    gw = raw_report.get("gateway") or {}
    rss = raw_report.get("rss") or {}
    audit = raw_report.get("audit") or {}
    seconds = float(raw_report.get("seconds", 0.0))

    workers_tel = raw_report.get("gateway_by_worker")
    workers_post_tel = raw_report.get("post_drain_gateway_by_worker")
    workers_rss = raw_report.get("rss_by_worker")
    workers_rss_tl = raw_report.get("rss_series_by_worker")
    workers_q_tl = raw_report.get("queue_series_by_worker")
    sync_rss_snaps = raw_report.get("synchronized_rss_snapshots")
    sync_q_snaps = raw_report.get("synchronized_queue_snapshots")
    exp_reset_seqs = raw_report.get("expected_reset_seqs")
    workers_idle_rss = raw_report.get("warmup_idle_rss_by_worker")
    per_worker_load = (raw_report.get("meta") or {}).get("per_worker_counts")
    worker_val_errs = raw_report.get("worker_validation_errors")
    barrier_skew_ms = raw_report.get("telemetry_barrier_skew_ms")
    cluster_block: dict[str, Any] | None = None
    worker_val_reasons: list[str] = []

    if isinstance(workers_tel, dict) or expected_workers is not None:
        (
            worker_entries,
            cluster_block,
            eff_gw,
            eff_rss,
            eff_idle_rss,
            worker_val_reasons,
        ) = _build_worker_entries_and_cluster(
            workers_telemetry=workers_tel if isinstance(workers_tel, dict) else None,
            workers_rss=workers_rss if isinstance(workers_rss, dict) else None,
            workers_rss_timelines=workers_rss_tl if isinstance(workers_rss_tl, dict) else None,
            workers_queue_timelines=workers_q_tl if isinstance(workers_q_tl, dict) else None,
            workers_warmup_idle_rss=workers_idle_rss
            if isinstance(workers_idle_rss, dict)
            else None,
            expected_workers=expected_workers,
            expected_accounting_mode=expected_accounting_mode,
            expected_config_version=expected_config_version,
            per_worker_load=per_worker_load,
            worker_validation_errors=worker_val_errs if isinstance(worker_val_errs, list) else None,
            telemetry_barrier_skew_ms=barrier_skew_ms,
            win_start=0.0,
            win_end=seconds,
            synchronized_rss_snapshots=sync_rss_snaps if isinstance(sync_rss_snaps, list) else None,
            synchronized_queue_snapshots=sync_q_snaps if isinstance(sync_q_snaps, list) else None,
            expected_reset_seqs=exp_reset_seqs if isinstance(exp_reset_seqs, dict) else None,
            post_drain_workers_telemetry=workers_post_tel
            if isinstance(workers_post_tel, dict)
            else None,
            audit=audit,
        )
        worker_val_reasons.extend(
            _validate_worker_window_durations(
                worker_entries,
                configured_window_s=seconds,
                window_tolerance_pct=window_tolerance_pct,
                barrier_skew_ms=barrier_skew_ms,
                check_mode=check_mode,
                require_acceptance_min_duration_s=None,
            )
        )
        worker_val_reasons = list(dict.fromkeys(worker_val_reasons))
        if eff_gw:
            gw = eff_gw
        if eff_rss.get("sample_count", 0) > 0:
            rss = eff_rss
        if eff_idle_rss is not None:
            warmup_idle_rss_mb = eff_idle_rss
    else:
        cpu_raw = (gw.get("rusage") or {}).get("cpu_percent")
        cpu_pct = (
            float(cpu_raw)
            if isinstance(cpu_raw, (int, float)) and not isinstance(cpu_raw, bool)
            else None
        )
        lag_raw = (gw.get("event_loop_lag_ms") or {}).get("p99")
        lag_p99 = (
            float(lag_raw)
            if isinstance(lag_raw, (int, float)) and not isinstance(lag_raw, bool)
            else None
        )
        ident = gw.get("worker") if isinstance(gw.get("worker"), dict) else {}
        worker_entries = [
            {
                "worker_id": ident.get("worker_id", "w0"),
                "pid": ident.get("pid", worker_pid),
                "generation": ident.get("generation", 1),
                "accounting_mode": ident.get("accounting_mode"),
                "cpu_percent": cpu_pct,
                "rusage": dict(gw.get("rusage") or {}),
                "event_loop_lag_ms": dict(gw.get("event_loop_lag_ms") or {}),
                "event_loop_lag_p99_ms": lag_p99,
                "rss": dict(rss),
                "db_pools": dict(gw.get("db_pools") or {}),
                "log_queue": dict(gw.get("log_queue") or {}),
            }
        ]

    tel_wall_raw = (gw.get("rusage") or {}).get("wall_sec")
    tel_wall = (
        round(float(tel_wall_raw), 4)
        if isinstance(tel_wall_raw, (int, float)) and tel_wall_raw > 0
        else None
    )

    memory = compute_rss_memory_metrics(
        warmup_idle_rss_mb=warmup_idle_rss_mb,
        rss_summary=rss,
        avg_active_streams=None,
    )
    if len(worker_entries) > 1:
        memory["rss_shared_pages_note"] = RSS_SHARED_PAGES_NOTE

    scheduled = int(load.get("scheduled", 0))
    ok = int(load.get("ok", 0))
    dropped = int(load.get("dropped", 0))
    added_n = int((load.get("added_ms") or {}).get("n", 0))
    paired_ok = load.get("paired_ok_count")
    unpaired_ok = load.get("unpaired_ok_count")
    multi_attempt_excl = load.get("multi_attempt_excluded")
    invalid_pairing = load.get("invalid_pairing_count")
    neg_ttft_cnt = load.get("negative_added_ttft_count")
    neg_e2e_cnt = load.get("negative_added_e2e_count")
    mock_dropped_ev = load.get("mock_dropped_events")
    mock_dropped_timings = load.get("mock_dropped_timings")
    valid = seconds > 0 and scheduled > 0
    reasons: list[str] = []
    if not valid:
        reasons.append("empty_or_zero_duration_trial")
    if paired_ok is not None:
        if isinstance(unpaired_ok, int) and unpaired_ok > 0:
            valid = False
            reasons.append(f"unpaired_ok_requests={unpaired_ok}")
        if isinstance(invalid_pairing, int) and invalid_pairing > 0:
            valid = False
            reasons.append(f"invalid_upstream_pairing={invalid_pairing}")
        expected_paired = ok - int(multi_attempt_excl or 0)
        if ok > 0 and paired_ok != expected_paired:
            valid = False
            reasons.append(f"missing_paired_timings({paired_ok}/{expected_paired})")
    elif ok > 0 and added_n != ok:
        valid = False
        reasons.append(f"missing_paired_timings({added_n}/{ok})")
    if isinstance(neg_ttft_cnt, int) and neg_ttft_cnt > 0:
        valid = False
        reasons.append(f"negative_added_ttft={neg_ttft_cnt}")
    if isinstance(neg_e2e_cnt, int) and neg_e2e_cnt > 0:
        valid = False
        reasons.append(f"negative_added_e2e={neg_e2e_cnt}")
    if isinstance(mock_dropped_ev, int) and mock_dropped_ev > 0:
        valid = False
        reasons.append(f"mock_dropped_events={mock_dropped_ev}")
    if isinstance(mock_dropped_timings, int) and mock_dropped_timings > 0:
        valid = False
        reasons.append(f"mock_dropped_timings={mock_dropped_timings}")
    go_win_us_raw = load.get("measured_window_us")
    has_exact_go_us = (
        isinstance(go_win_us_raw, int) and not isinstance(go_win_us_raw, bool) and go_win_us_raw > 0
    )
    go_win_raw = load.get("measured_window_sec")
    go_win_s = (
        (go_win_us_raw / 1_000_000.0)
        if has_exact_go_us
        else (
            float(go_win_raw) if isinstance(go_win_raw, (int, float)) and go_win_raw > 0 else None
        )
    )
    drift = _window_drift_reason(
        seconds, tel_wall, label="telemetry", tolerance_pct=window_tolerance_pct
    )
    if drift is not None:
        valid = False
        reasons.append(drift)
    go_drift = _window_drift_reason(
        seconds, go_win_s, label="load", tolerance_pct=window_tolerance_pct
    )
    if go_drift is not None:
        valid = False
        reasons.append(go_drift)

    log_q_raw = gw.get("log_queue")
    log_q = log_q_raw if isinstance(log_q_raw, dict) else {}
    log_drops_opt = _int_metric(log_q, "dropped_window", "dropped_total")
    log_failed_opt = _int_metric(log_q, "failed_window", "failed_total")
    log_drops = log_drops_opt if log_drops_opt is not None else 0
    log_failed = log_failed_opt if log_failed_opt is not None else 0
    post_gw = raw_report.get("post_drain_gateway") or {}
    post_lq = post_gw.get("log_queue") if isinstance(post_gw.get("log_queue"), dict) else {}
    # Both window and post-drain snapshots are cumulative from /__bench__/reset; take max.
    total_log_drops = max(log_drops, _int_metric(post_lq, "dropped_window", "dropped_total") or 0)
    total_log_failed = max(log_failed, _int_metric(post_lq, "failed_window", "failed_total") or 0)
    log_health_ok = (total_log_drops == 0) and (total_log_failed == 0)

    rates_obj = raw_report.get("rates") if isinstance(raw_report.get("rates"), dict) else {}
    steady_tl_missing = [
        str(r)
        for r in (rates_obj.get("steady_timeline_missing_reasons") or ())
        if isinstance(r, str) and r
    ]
    if steady_tl_missing:
        valid = False
        reasons.extend(r for r in steady_tl_missing if r not in reasons)

    if raw_report.get("drain_error"):
        valid = False
        reasons.append(f"drain_error({raw_report['drain_error']})")

    if total_log_drops > 0:
        reasons.append(f"log_drops={total_log_drops}")
    if total_log_failed > 0:
        reasons.append(f"log_write_failures={total_log_failed}")

    if request_probe == "no-log":
        accounted: bool | None = None
        reasons.append("no_log_mode_unaccounted")
    elif not log_health_ok:
        accounted = False
    elif audit.get("issues"):
        accounted = False
        issue_str = ",".join(f"{k}={v}" for k, v in sorted((audit.get("issues") or {}).items()))
        reasons.append(f"reconciliation_failed({issue_str})")
    elif audit.get("missing_evidence"):
        accounted = None
    elif "accounted" in raw_report:
        accounted = raw_report["accounted"]
        if accounted is False:
            reasons.append("reconciliation_or_write_issues")
    elif "accounted" in audit:
        accounted = audit["accounted"]
        if accounted is False:
            reasons.append("reconciliation_or_write_issues")
    else:
        accounted = None

    if worker_val_reasons:
        valid = False
        if any(
            r.startswith(("duplicate_worker_write:", "duplicate_worker_cancel:"))
            for r in worker_val_reasons
        ):
            accounted = False
        reasons = list(dict.fromkeys([*worker_val_reasons, *reasons]))

    delivery_pass = valid and (ok == scheduled) and (dropped == 0)
    if ok != scheduled:
        reasons.append(f"incomplete_delivery({ok}/{scheduled})")
    if dropped > 0:
        reasons.append(f"dropped={dropped}")

    complete_rps = float(load.get("complete_rps", 0.0))
    completed_in_win = load.get("completed_in_window")
    has_exact_rps_counts = (
        has_exact_go_us
        and isinstance(completed_in_win, int)
        and not isinstance(completed_in_win, bool)
    )
    reservations_after = raw_report.get("reservations", audit.get("reservations_after"))
    has_go_window_evidence = (
        has_exact_go_us or bool(load.get("has_window_time_evidence")) or (go_win_s is not None)
    )
    has_paired_latency = (paired_ok is not None and paired_ok > 0) or (
        paired_ok is None and added_n > 0
    )
    win_ms = (go_win_s or seconds) * 1000.0
    tp_queue_samples: list[int] = []
    if isinstance(cluster_block, dict) and isinstance(
        cluster_block.get("queue_depth_aligned"), dict
    ):
        # Multi-worker synchronized [T0, T1) complete-roster ticks only; never zero-fill or fall back.
        for pt in cluster_block["queue_depth_aligned"].get("timeline") or []:
            if isinstance(pt, dict) and isinstance(pt.get("total"), (int, float)):
                tp_queue_samples.append(round(float(pt["total"])))
    else:
        for pt in raw_report.get("timeline") or []:
            if (
                isinstance(pt, dict)
                and pt.get("phase") != "drain"
                and pt.get("complete_roster", True) is not False
                and 0 <= float(pt.get("elapsed_ms", 0)) < win_ms
            ):
                q_val = (pt.get("logs") or {}).get("queued")
                if isinstance(q_val, int) and not isinstance(q_val, bool):
                    tp_queue_samples.append(q_val)
    target_pass: bool | None = None
    has_backlog_evidence, backlog_ok, backlog_reasons = _evaluate_steady_queue_backlog(
        log_q_raw,
        tp_queue_samples,
        window_s=go_win_s or seconds,
        request_probe=request_probe,
    )
    if check_mode == "acceptance":
        exact_rps_ok = (
            (completed_in_win * 1_000_000 >= 1000 * go_win_us_raw)
            if has_exact_rps_counts
            else (complete_rps >= 1000.0)
        )
        strict_ok = (
            valid
            and delivery_pass
            and log_health_ok
            and has_backlog_evidence
            and backlog_ok
            and has_go_window_evidence
            and has_paired_latency
            and accounted is True
            and exact_rps_ok
            and reservations_after == 0
        )
        if not strict_ok:
            if not exact_rps_ok:
                reasons.append(f"target_complete_rps={complete_rps:.4f}<1000")
            if not has_go_window_evidence:
                reasons.append("missing_measured_window_duration")
            if not has_paired_latency:
                reasons.append("missing_valid_paired_latency")
            reasons.extend(backlog_reasons)
            if accounted is not True:
                reasons.append("target_requires_per_request_reconciliation")
            if reservations_after not in (0, None):
                reasons.append(f"unsettled_reservations={reservations_after}")
        target_pass = strict_ok

    legacy_pass_val = bool(raw_report.get("complete", False)) and not worker_val_reasons

    missing_reasons = list(memory["missing_reasons"])
    missing_reasons.extend(audit.get("missing_evidence") or [])
    missing_reasons.extend(r for r in steady_tl_missing if r not in missing_reasons)
    if frames == 0:
        missing_reasons.append("non_streaming_short_request_trial")

    return {
        "schema_version": SCHEMA_VERSION,
        "trial_id": trial_id,
        "scenario": "throughput",
        "phase": "steady",
        "repeat_index": repeat_index,
        "key": {"target_rps": int(raw_report.get("target", 0))},
        "window_s": tel_wall if tel_wall is not None else seconds,
        "telemetry_wall_s": tel_wall,
        "configured_window_s": seconds,
        "drain_s": raw_report.get("drain_s"),
        "network_drain_s": raw_report.get("network_drain_s"),
        "backend_drain_s": raw_report.get("backend_drain_s"),
        "pg_stats_flush_s": raw_report.get("pg_stats_flush_s"),
        "streaming": None,
        "short": {
            "target_rps": int(raw_report.get("target", 0)),
            "scheduled": scheduled,
            "sent": int(load.get("sent", 0)),
            "ok": ok,
            "dropped": dropped,
            "late_writes": int(load.get("late_writes", 0)),
            "scheduled_rps": float(load.get("scheduled_rps", 0.0)),
            "sent_rps": float(load.get("sent_rps", 0.0)),
            "complete_rps": complete_rps,
            "cohort_rps": float(load.get("cohort_rps", 0.0)),
            "goodput": float(load.get("goodput", 0.0)),
            "peak_in_flight": int(load.get("peak", 0)),
            "client_ttft_ms": dict(load.get("client_ttft_ms") or {}),
            "e2e_ms": dict(load.get("e2e_ms") or {}),
            "added_ms": dict(load.get("added_ms") or {}),
            "added_ttft_ms": dict(load.get("added_ttft_ms") or {})
            if isinstance(load.get("added_ttft_ms"), dict)
            else None,
            "added_e2e_ms": dict(load.get("added_e2e_ms") or {})
            if isinstance(load.get("added_e2e_ms"), dict)
            else None,
            "paired_ok_count": paired_ok,
            "unpaired_ok_count": unpaired_ok,
            "multi_attempt_excluded": multi_attempt_excl,
            "invalid_pairing_count": invalid_pairing,
            "negative_added_ttft_count": neg_ttft_cnt,
            "negative_added_e2e_count": neg_e2e_cnt,
            "measured_window_sec": go_win_s,
            "has_window_time_evidence": bool(load.get("has_window_time_evidence", False)),
            "scheduler_ms": dict(load.get("scheduler_ms") or {}),
            "wire_sse_events": load.get("wire_sse_events"),
            "wire_bytes": load.get("wire_bytes"),
            "request_bytes_avg": load.get("request_bytes_avg"),
            "request_bytes_max": load.get("request_bytes_max"),
            "outcomes": dict(load.get("outcomes") or {}),
        },
        "memory": memory,
        "workers": worker_entries,
        "cluster": cluster_block,
        "audit": {
            "accounted": accounted,
            "issues": dict(audit.get("issues") or {}),
            "missing_evidence": list(audit.get("missing_evidence") or []),
            "rows": audit.get("rows"),
            "expected_logs": audit.get("expected_logs"),
            "client_requests": audit.get("client_requests"),
            "client_ok": audit.get("client_ok"),
            "upstream_attempts": audit.get("upstream_attempts"),
            "upstream_unique_requests": audit.get("upstream_unique_requests"),
            "multi_attempt_requests": audit.get("multi_attempt_requests"),
            "upstream_amplification": audit.get("upstream_amplification"),
            "expected_micro_usd": audit.get("expected_micro_usd"),
            "logged_micro_usd": audit.get("logged_micro_usd"),
            "charged_micro_usd": audit.get("charged_micro_usd"),
            "key_delta_micro_usd": audit.get("key_delta_micro_usd"),
            "scope_daily_delta_micro_usd": audit.get("scope_daily_delta_micro_usd"),
            "scope_monthly_delta_micro_usd": audit.get("scope_monthly_delta_micro_usd"),
            "reservations_after": reservations_after,
            "mock_active_after": audit.get("mock_active_after"),
            "upstream_http_acquired_after": audit.get("upstream_http_acquired_after"),
            "request_pool_in_use_after": audit.get("request_pool_in_use_after"),
            "client_end_to_commit_ack_ms": audit.get("client_end_to_commit_ack_ms"),
            "per_worker_evidence": audit.get("per_worker_evidence"),
            "worker_coverage": audit.get("worker_coverage"),
        },
        "verdict": {
            "valid": valid,
            "delivery_pass": delivery_pass,
            "accounted": accounted,
            "steady_queue_pass": backlog_ok if has_backlog_evidence else None,
            "target_pass": target_pass,
            "legacy_pass": legacy_pass_val,
            "reasons": reasons,
        },
        "sample_counts": {
            "e2e": int((load.get("e2e_ms") or {}).get("n", 0)),
            "added": int((load.get("added_ms") or {}).get("n", 0)),
            "rss_steady": int(memory["steady_sample_count"]),
        },
        "missing_reasons": list(dict.fromkeys(missing_reasons)),
        "legacy_ref": {
            "scenario": "throughput",
            "prefix": raw_report.get("prefix"),
            "target_rps": int(raw_report.get("target", 0)),
        },
    }


def _calibration_invalid_reasons(scenario: str, calibration: dict[str, Any] | None) -> list[str]:
    if not isinstance(calibration, dict):
        return []
    reasons: list[str] = []
    if scenario == "streaming":
        if calibration.get("valid_run") is False:
            inv = list(calibration.get("invalid_reasons") or [])
            suffix = f"({','.join(inv)})" if inv else ""
            reasons.append(f"calibration_direct_invalid{suffix}")
        if int(calibration.get("drain_timed_out", 0)) > 0:
            reasons.append(f"calibration_drain_timed_out={int(calibration['drain_timed_out'])}")
        err_cnt = int(calibration.get("error_count", 0))
        eff_err = max(
            float(calibration.get("error_rate", 0.0)),
            float(calibration.get("window_error_rate", 0.0)),
        )
        if err_cnt > 0 or eff_err > 0.0:
            reasons.append(f"calibration_direct_errors(count={err_cnt},rate={eff_err * 100:.2f}%)")
        target_fps = float(calibration.get("target_frames_per_sec", 0.0))
        delivered_fps = float(calibration.get("delivered_frames_per_sec", 0.0))
        if target_fps > 0 and delivered_fps < target_fps * 0.95:
            reasons.append(
                f"calibration_direct_low_fps({delivered_fps:.1f}<95%_of_{target_fps:.1f})"
            )
        conc = int(calibration.get("concurrency", 0))
        avg_active = float(calibration.get("avg_active_streams", 0.0))
        if conc > 0 and avg_active < conc * 0.95:
            reasons.append(f"calibration_direct_low_active({avg_active:.1f}<95%_of_{conc})")
        integrity = calibration.get("integrity") or {}
        bad_frames = sum(
            int(integrity.get(k, 0))
            for k in (
                "missing_frames",
                "duplicate_frames",
                "out_of_order_frames",
                "truncated_streams",
                "stream_read_errors",
            )
        )
        if bad_frames > 0:
            reasons.append(f"calibration_direct_integrity_errors={bad_frames}")
        added_ttft = calibration.get("added_ttft_ms")
        client_ttft = calibration.get("client_ttft_ms")
        if isinstance(added_ttft, dict):
            added_cnt = int(added_ttft.get("count", 0))
            if added_cnt <= 0:
                reasons.append("calibration_direct_zero_ttft_samples")
            elif isinstance(client_ttft, dict):
                client_cnt = int(client_ttft.get("count", 0))
                if client_cnt > 0 and added_cnt != client_cnt:
                    reasons.append(
                        f"calibration_direct_missing_paired_ttft({added_cnt}/{client_cnt})"
                    )
        if (dropped_t := int(calibration.get("mock_dropped_timings", 0))) > 0:
            reasons.append(f"calibration_direct_dropped_timings={dropped_t}")
    elif scenario == "throughput":
        sched = int(calibration.get("scheduled", 0))
        ok = int(calibration.get("ok", 0))
        sched_p99 = (calibration.get("scheduler_ms") or {}).get("p99")
        added_n = int((calibration.get("added_ms") or {}).get("n", 0))
        sched_rps = float(calibration.get("scheduled_rps", 0.0))
        sent_rps = float(calibration.get("sent_rps", 0.0))
        if sched <= 0 or ok != sched:
            reasons.append(f"calibration_direct_incomplete({ok}/{sched})")
        if sched_rps > 0 and sent_rps < sched_rps * 0.995:
            reasons.append(
                f"calibration_direct_low_sent_rps({sent_rps:.2f}<99.5%_of_{sched_rps:.2f})"
            )
        if isinstance(sched_p99, (int, float)) and sched_p99 > 5.0:
            reasons.append(f"calibration_scheduler_p99={sched_p99:.2f}ms>5ms")
        if ok > 0 and "added_ms" in calibration and added_n != ok:
            reasons.append(f"calibration_direct_missing_paired_timings({added_n}/{ok})")
    elif scenario == "mixed":
        if calibration.get("valid_run") is False:
            inv = list(calibration.get("invalid_reasons") or [])
            suffix = f"({','.join(inv)})" if inv else ""
            reasons.append(f"calibration_direct_invalid{suffix}")
        if int(calibration.get("mock_dropped_events", 0)) > 0:
            reasons.append(
                f"calibration_direct_dropped_events={int(calibration['mock_dropped_events'])}"
            )
        plan_audit = calibration.get("response_plan_audit") or {}
        if int(plan_audit.get("plan_mismatches", 0)) > 0:
            reasons.append(
                f"calibration_response_plan_mismatch={int(plan_audit['plan_mismatches'])}"
            )
        l_cal = calibration.get("long") or {}
        if l_cal.get("active"):
            if int(l_cal.get("error_count", 0)) > 0:
                reasons.append(f"calibration_long_errors={int(l_cal['error_count'])}")
            if int(l_cal.get("drain_timed_out", 0)) > 0:
                reasons.append(f"calibration_long_drain_timed_out={int(l_cal['drain_timed_out'])}")
            if int((l_cal.get("added_ttft_ms") or {}).get("count", 0)) <= 0:
                reasons.append("calibration_long_zero_paired_ttft")
        s_cal = calibration.get("short") or {}
        if s_cal.get("active"):
            s_sched = int(s_cal.get("scheduled", 0))
            s_ok = int(s_cal.get("ok", 0))
            if s_sched <= 0 or s_ok != s_sched:
                reasons.append(f"calibration_short_incomplete({s_ok}/{s_sched})")
            if int(s_cal.get("schedule_miss_count", 0)) > 0:
                reasons.append(f"calibration_short_missed={int(s_cal['schedule_miss_count'])}")
            if int(s_cal.get("late_cutoff", 0)) > 0:
                reasons.append(f"calibration_short_late_cutoff={int(s_cal['late_cutoff'])}")
            if int(s_cal.get("drain_timed_out", 0)) > 0:
                reasons.append(f"calibration_short_drain_timed_out={int(s_cal['drain_timed_out'])}")
            if int(s_cal.get("unpaired_ok_count", 0)) > 0:
                reasons.append(f"calibration_short_unpaired={int(s_cal['unpaired_ok_count'])}")
    return reasons


def _mixed_metric_delta(
    mixed_val: float | int | None,
    base_val: float | int | None,
    *,
    direction: str,
) -> dict[str, Any]:
    """Compute Section 6.2 degradation ``(mixed - base) / base`` (abs_diff only when base == 0)."""
    m_num = (
        float(mixed_val)
        if isinstance(mixed_val, (int, float)) and not isinstance(mixed_val, bool)
        else None
    )
    b_num = (
        float(base_val)
        if isinstance(base_val, (int, float)) and not isinstance(base_val, bool)
        else None
    )
    if m_num is None:
        return {
            "mixed": None,
            "baseline": b_num,
            "abs_diff": None,
            "ratio": None,
            "degradation_pct": None,
            "direction": direction,
        }
    if b_num is None:
        return {
            "mixed": round(m_num, 4),
            "baseline": None,
            "abs_diff": None,
            "ratio": None,
            "degradation_pct": None,
            "direction": direction,
        }
    abs_diff = round(m_num - b_num, 4)
    if b_num == 0.0:
        return {
            "mixed": round(m_num, 4),
            "baseline": 0.0,
            "abs_diff": abs_diff,
            "ratio": None,
            "degradation_pct": None,
            "direction": direction,
        }
    return {
        "mixed": round(m_num, 4),
        "baseline": round(b_num, 4),
        "abs_diff": abs_diff,
        "ratio": round(m_num / b_num, 4),
        "degradation_pct": round((m_num - b_num) / b_num * 100.0, 2),
        "direction": direction,
    }


def _extract_pool_wait_p99(trial: dict[str, Any] | None) -> float | None:
    if not isinstance(trial, dict):
        return None
    cl = trial.get("cluster")
    if isinstance(cl, dict):
        aw = ((cl.get("merged_request_pool_timings") or {}).get("acquire_wait_ms") or {}).get("p99")
        if isinstance(aw, (int, float)) and not isinstance(aw, bool):
            return float(aw)
    workers = trial.get("workers") or []
    if len(workers) == 1 and isinstance(workers[0], dict):
        aw = (
            ((workers[0].get("db_pools") or {}).get("request_pool_timings") or {}).get(
                "acquire_wait_ms"
            )
            or {}
        ).get("p99")
        if isinstance(aw, (int, float)) and not isinstance(aw, bool):
            return float(aw)
    return None


def compute_mixed_degradation(
    trial: dict[str, Any],
    *,
    long_baseline: dict[str, Any] | None = None,
    short_baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare one mixed trial against its same-config single-side baselines (Section 6.2)."""
    s_long = trial.get("streaming") or {}
    s_short = trial.get("short") or {}
    b_long = (long_baseline.get("streaming") or {}) if isinstance(long_baseline, dict) else {}
    b_short = (short_baseline.get("short") or {}) if isinstance(short_baseline, dict) else {}

    long_deg: dict[str, Any] = {}
    if s_long.get("active"):
        long_deg = {
            "baseline_trial_id": long_baseline.get("trial_id") if long_baseline else None,
            "added_ttft_p99_ms": _mixed_metric_delta(
                (s_long.get("added_ttft_ms") or {}).get("p99"),
                (b_long.get("added_ttft_ms") or {}).get("p99") if b_long else None,
                direction="lower_is_better",
            ),
            "itl_p99_ms": _mixed_metric_delta(
                (s_long.get("itl_ms") or {}).get("p99"),
                (b_long.get("itl_ms") or {}).get("p99") if b_long else None,
                direction="lower_is_better",
            ),
            "itl_p999_ms": _mixed_metric_delta(
                (s_long.get("itl_ms") or {}).get("p999"),
                (b_long.get("itl_ms") or {}).get("p999") if b_long else None,
                direction="lower_is_better",
            ),
            "max_silence_ms": _mixed_metric_delta(
                s_long.get("max_silence_ms"),
                b_long.get("max_silence_ms") if b_long else None,
                direction="lower_is_better",
            ),
            "avg_active_streams": _mixed_metric_delta(
                s_long.get("avg_active_streams"),
                b_long.get("avg_active_streams") if b_long else None,
                direction="higher_is_better",
            ),
            "delivered_frames_per_sec": _mixed_metric_delta(
                s_long.get("delivered_frames_per_sec"),
                b_long.get("delivered_frames_per_sec") if b_long else None,
                direction="higher_is_better",
            ),
        }

    short_deg: dict[str, Any] = {}
    if s_short.get("active"):
        short_deg = {
            "baseline_trial_id": short_baseline.get("trial_id") if short_baseline else None,
            "e2e_p99_ms": _mixed_metric_delta(
                (s_short.get("e2e_ms") or {}).get("p99"),
                (b_short.get("e2e_ms") or {}).get("p99") if b_short else None,
                direction="lower_is_better",
            ),
            "goodput": _mixed_metric_delta(
                s_short.get("goodput"),
                b_short.get("goodput") if b_short else None,
                direction="higher_is_better",
            ),
            "complete_rps": _mixed_metric_delta(
                s_short.get("complete_rps"),
                b_short.get("complete_rps") if b_short else None,
                direction="higher_is_better",
            ),
            "scheduler_p99_ms": _mixed_metric_delta(
                (s_short.get("scheduler_ms") or {}).get("p99"),
                (b_short.get("scheduler_ms") or {}).get("p99") if b_short else None,
                direction="lower_is_better",
            ),
            "policy_rejects": _mixed_metric_delta(
                s_short.get("policy_rejects"),
                b_short.get("policy_rejects") if b_short else None,
                direction="lower_is_better",
            ),
            "resource_errors": _mixed_metric_delta(
                s_short.get("resource_errors"),
                b_short.get("resource_errors") if b_short else None,
                direction="lower_is_better",
            ),
            "request_pool_acquire_wait_p99_ms": _mixed_metric_delta(
                _extract_pool_wait_p99(trial),
                _extract_pool_wait_p99(short_baseline),
                direction="lower_is_better",
            ),
        }
        m_stages = s_short.get("per_stage") or []
        if isinstance(m_stages, list) and len(m_stages) >= 2:
            b_stages_by_name = {
                str(st.get("name")): st
                for st in (b_short.get("per_stage") or [])
                if isinstance(st, dict) and st.get("name") is not None
            }
            per_stage_deg: list[dict[str, Any]] = []
            for st in m_stages:
                if not isinstance(st, dict):
                    continue
                sname = str(st.get("name", ""))
                bst = b_stages_by_name.get(sname)
                per_stage_deg.append(
                    {
                        "name": sname,
                        "target_rps": int(st.get("target_rps", 0)),
                        "duration_sec": float(st.get("duration_sec", 0.0)),
                        "e2e_p99_ms": _mixed_metric_delta(
                            (st.get("e2e_ms") or {}).get("p99"),
                            (bst.get("e2e_ms") or {}).get("p99") if bst else None,
                            direction="lower_is_better",
                        ),
                        "complete_rps": _mixed_metric_delta(
                            st.get("complete_rps"),
                            bst.get("complete_rps") if bst else None,
                            direction="higher_is_better",
                        ),
                        "goodput": _mixed_metric_delta(
                            st.get("goodput"),
                            bst.get("goodput") if bst else None,
                            direction="higher_is_better",
                        ),
                        "policy_rejects": _mixed_metric_delta(
                            st.get("policy_rejects"),
                            bst.get("policy_rejects") if bst else None,
                            direction="lower_is_better",
                        ),
                        "resource_errors": _mixed_metric_delta(
                            st.get("resource_errors"),
                            bst.get("resource_errors") if bst else None,
                            direction="lower_is_better",
                        ),
                    }
                )
            short_deg["per_stage"] = per_stage_deg

    return {"long": long_deg, "short": short_deg}


def _mixed_stages_sig(stages: Any) -> tuple[tuple[str, int, float], ...]:
    if not isinstance(stages, list):
        return ()
    out: list[tuple[str, int, float]] = []
    for st in stages:
        if not isinstance(st, dict):
            continue
        out.append(
            (
                str(st.get("name", "")),
                int(st.get("rate", st.get("target_rps", 0))),
                round(float(st.get("duration_sec", 0.0)), 3),
            )
        )
    return tuple(out)


def _mixed_long_baseline_key(trial: dict[str, Any]) -> tuple[Any, ...]:
    sl = trial.get("streaming") or {}
    mx = trial.get("mixed") or {}
    win_s = round(float(trial.get("configured_window_s") or 0.0), 3)
    return (
        int(sl.get("concurrency", 0)),
        str(sl.get("pattern", mx.get("long_pattern", "smooth"))),
        int(sl.get("target_frames", 0)),
        round(float(sl.get("target_ttft_ms", 0.0)), 3),
        round(float(sl.get("target_frame_interval_ms", 0.0)), 3),
        win_s,
    )


def _mixed_short_baseline_key(trial: dict[str, Any]) -> tuple[Any, ...]:
    ss = trial.get("short") or {}
    mx = trial.get("mixed") or {}
    win_s = round(float(trial.get("configured_window_s") or 0.0), 3)
    stages_raw = ss.get("stages") or mx.get("short_stages") or []
    stages_sig = _mixed_stages_sig(stages_raw)
    if len(stages_sig) >= 2:
        return (
            "stages",
            stages_sig,
            int(ss.get("target_frames", 0)),
            round(float(ss.get("target_ttft_ms", 0.0)), 3),
            win_s,
        )
    rate_val = stages_sig[0][1] if len(stages_sig) == 1 else int(ss.get("configured_rate", 0))
    return (
        "steady",
        rate_val,
        int(ss.get("target_frames", 0)),
        round(float(ss.get("target_ttft_ms", 0.0)), 3),
        win_s,
    )


def attach_mixed_baselines(trials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Match each mixed trial ONLY to a valid same-config, same-repeat single-side control.

    Invalid single-side controls are never matched, and cross-repeat fallback is
    strictly disallowed: if a repeat lacks its own valid control, the baseline
    remains empty (``None``).
    """
    long_by_rep: dict[tuple[tuple[Any, ...], int], dict[str, Any]] = {}
    short_by_rep: dict[tuple[tuple[Any, ...], int], dict[str, Any]] = {}

    for t in trials:
        if t.get("scenario") != "mixed":
            continue
        if (t.get("verdict") or {}).get("valid") is not True:
            continue
        sl = t.get("streaming") or {}
        ss = t.get("short") or {}
        rep = int(t.get("repeat_index", 1))
        if sl.get("active") and not ss.get("active"):
            l_key = _mixed_long_baseline_key(t)
            long_by_rep.setdefault((l_key, rep), t)
        elif ss.get("active") and not sl.get("active"):
            s_key = _mixed_short_baseline_key(t)
            short_by_rep.setdefault((s_key, rep), t)

    for t in trials:
        if t.get("scenario") != "mixed":
            continue
        sl = t.get("streaming") or {}
        ss = t.get("short") or {}
        rep = int(t.get("repeat_index", 1))
        l_base = None
        s_base = None
        if sl.get("active") and ss.get("active"):
            l_key = _mixed_long_baseline_key(t)
            l_base = long_by_rep.get((l_key, rep))
            s_key = _mixed_short_baseline_key(t)
            s_base = short_by_rep.get((s_key, rep))
        t["degradation"] = compute_mixed_degradation(t, long_baseline=l_base, short_baseline=s_base)
    return trials


def build_smooth_burst_comparisons(
    trials: list[dict[str, Any]],
    *,
    max_workload_diff_pct: float = 10.0,
) -> list[dict[str, Any]]:
    """Pair smooth vs burst trials per ``(streams, rate, repeat_index)`` with workload comparability."""
    grouped: dict[tuple[int, int, int], dict[str, dict[str, Any]]] = {}
    for t in trials:
        if t.get("scenario") != "mixed":
            continue
        mx_meta = t.get("mixed") or {}
        c_val = int((t.get("streaming") or {}).get("concurrency", 0))
        r_val = int((t.get("short") or {}).get("configured_rate", 0))
        rep = int(t.get("repeat_index", 1))
        pat = str(mx_meta.get("long_pattern", "smooth"))
        if c_val > 0 and len(mx_meta.get("short_stages") or []) <= 1:
            grouped.setdefault((c_val, r_val, rep), {})[pat] = t

    comparisons: list[dict[str, Any]] = []
    for (c_val, r_val, rep), pats in sorted(grouped.items()):
        if "smooth" not in pats or "burst" not in pats:
            continue
        ts, tb = pats["smooth"], pats["burst"]
        ls, lb = ts.get("streaming") or {}, tb.get("streaming") or {}
        ss, sb = ts.get("short") or {}, tb.get("short") or {}
        dur_s = float(ts.get("load_duration_s") or ts.get("configured_window_s") or 0.0)
        dur_b = float(tb.get("load_duration_s") or tb.get("configured_window_s") or 0.0)
        frames_s = int(
            ls.get("window_frames")
            if isinstance(ls.get("window_frames"), int)
            else round(float(ls.get("delivered_frames_per_sec", 0.0)) * dur_s)
        )
        frames_b = int(
            lb.get("window_frames")
            if isinstance(lb.get("window_frames"), int)
            else round(float(lb.get("delivered_frames_per_sec", 0.0)) * dur_b)
        )
        act_sec_s = round(float(ls.get("avg_active_streams", 0.0)) * dur_s, 3)
        act_sec_b = round(float(lb.get("avg_active_streams", 0.0)) * dur_b, 3)
        comp_s = int(ls.get("window_completions_in_window", ls.get("window_completions", 0)))
        comp_b = int(lb.get("window_completions_in_window", lb.get("window_completions", 0)))
        short_ok_s = int(ss.get("ok", 0))
        short_ok_b = int(sb.get("ok", 0))
        frames_diff_pct = (
            round(abs(frames_b - frames_s) / max(frames_s, 1) * 100.0, 2)
            if (frames_s > 0 or frames_b > 0)
            else 0.0
        )
        act_sec_diff_pct = (
            round(abs(act_sec_b - act_sec_s) / max(act_sec_s, 1e-6) * 100.0, 2)
            if (act_sec_s > 0.0 or act_sec_b > 0.0)
            else 0.0
        )
        comp_diff_pct = (
            round(abs(comp_b - comp_s) / max(comp_s, 1) * 100.0, 2)
            if (comp_s > 0 or comp_b > 0)
            else 0.0
        )
        short_ok_diff_pct = (
            round(abs(short_ok_b - short_ok_s) / max(short_ok_s, 1) * 100.0, 2)
            if (short_ok_s > 0 or short_ok_b > 0)
            else 0.0
        )
        incomparable_reasons: list[str] = []
        if frames_diff_pct > max_workload_diff_pct:
            incomparable_reasons.append(
                f"window_frames_diff={frames_diff_pct:.2f}%>{max_workload_diff_pct:.1f}%"
            )
        if act_sec_diff_pct > max_workload_diff_pct:
            incomparable_reasons.append(
                f"active_stream_seconds_diff={act_sec_diff_pct:.2f}%>{max_workload_diff_pct:.1f}%"
            )
        if comp_diff_pct > max_workload_diff_pct:
            incomparable_reasons.append(
                f"window_completions_diff={comp_diff_pct:.2f}%>{max_workload_diff_pct:.1f}%"
            )
        if short_ok_diff_pct > max_workload_diff_pct:
            incomparable_reasons.append(
                f"short_ok_diff={short_ok_diff_pct:.2f}%>{max_workload_diff_pct:.1f}%"
            )
        comparisons.append(
            {
                "streams": c_val,
                "rate": r_val,
                "repeat_index": rep,
                "smooth_trial_id": ts.get("trial_id"),
                "burst_trial_id": tb.get("trial_id"),
                "smooth_workload": {
                    "window_frames": frames_s,
                    "active_stream_seconds": act_sec_s,
                    "window_completions": comp_s,
                    "short_ok": short_ok_s,
                },
                "burst_workload": {
                    "window_frames": frames_b,
                    "active_stream_seconds": act_sec_b,
                    "window_completions": comp_b,
                    "short_ok": short_ok_b,
                },
                "frames_diff_pct": frames_diff_pct,
                "active_stream_seconds_diff_pct": act_sec_diff_pct,
                "window_completions_diff_pct": comp_diff_pct,
                "short_ok_diff_pct": short_ok_diff_pct,
                "workload_comparable": len(incomparable_reasons) == 0,
                "incomparable_reasons": incomparable_reasons,
                "peak_completions_per_sec": {
                    "smooth": int(ls.get("peak_completions_per_sec", 0)),
                    "burst": int(lb.get("peak_completions_per_sec", 0)),
                },
                "long_itl_p99_ms": {
                    "smooth": (ls.get("itl_ms") or {}).get("p99"),
                    "burst": (lb.get("itl_ms") or {}).get("p99"),
                },
                "short_e2e_p99_ms": {
                    "smooth": (ss.get("e2e_ms") or {}).get("p99"),
                    "burst": (sb.get("e2e_ms") or {}).get("p99"),
                },
                "cluster_peak_log_qsize": {
                    "smooth": (ts.get("cluster") or {}).get("cluster_peak_log_qsize"),
                    "burst": (tb.get("cluster") or {}).get("cluster_peak_log_qsize"),
                },
            }
        )
    return comparisons


def compute_recovery_summary(
    *,
    per_stage: list[dict[str, Any]],
    timeline: list[dict[str, Any]],
    long_interval_ms: float = 25.0,
) -> dict[str, Any] | None:
    """Analyze low -> overload -> recovery stages requiring sustained healthy convergence."""
    if len(per_stage) < 3:
        return None
    low_stage = per_stage[0]
    overload_stage = max(per_stage, key=lambda s: int(s.get("target_rps", 0)))
    rec_stage = per_stage[-1]

    low_p99 = (low_stage.get("e2e_ms") or {}).get("p99")
    ov_p99 = (overload_stage.get("e2e_ms") or {}).get("p99")
    rec_p99 = (rec_stage.get("e2e_ms") or {}).get("p99")

    rec_name = str(rec_stage.get("name", "recovery"))
    low_name = str(low_stage.get("name", "low"))
    rec_start_s = sum(float(s.get("duration_sec", 0.0)) for s in per_stage[:-1])

    low_pts = [p for p in timeline if p.get("short_stage") == low_name]
    rec_indices = [i for i, p in enumerate(timeline) if p.get("short_stage") == rec_name]
    rec_pts = [timeline[i] for i in rec_indices]

    base_inflight = max((int(p.get("short_in_flight", 0)) for p in low_pts), default=2)
    inflight_band = max(4, base_inflight * 2)
    silence_band = max(100.0, long_interval_ms * 4.0)

    # Cumulative baseline immediately prior to recovery stage (fallback if *_sec deltas omitted).
    prev_cum_err = 0
    prev_cum_drop = 0
    prev_cum_late = 0
    if rec_indices and rec_indices[0] > 0:
        prev_pt = timeline[rec_indices[0] - 1]
        prev_cum_err = int(prev_pt.get("short_errors", 0))
        prev_cum_drop = int(prev_pt.get("short_dropped", 0))
        prev_cum_late = int(prev_pt.get("short_late_cutoff", 0))

    bucket_health: list[bool] = []
    for pt in rec_pts:
        if "short_errors_sec" in pt or "short_dropped_sec" in pt:
            new_err = int(pt.get("short_errors_sec", 0))
            new_drop = int(pt.get("short_dropped_sec", 0))
            new_late = int(pt.get("short_late_cutoff_sec", 0))
        else:
            cur_err = int(pt.get("short_errors", 0))
            cur_drop = int(pt.get("short_dropped", 0))
            cur_late = int(pt.get("short_late_cutoff", 0))
            new_err = max(0, cur_err - prev_cum_err)
            new_drop = max(0, cur_drop - prev_cum_drop)
            new_late = max(0, cur_late - prev_cum_late)
            prev_cum_err, prev_cum_drop, prev_cum_late = cur_err, cur_drop, cur_late
        healthy = (
            new_err == 0
            and new_drop == 0
            and new_late == 0
            and int(pt.get("short_in_flight", 0)) <= inflight_band
            and float(pt.get("long_max_silence_ms", 0.0)) <= silence_band
        )
        bucket_health.append(healthy)

    # Require sustained convergence through the FINAL bucket of the recovery stage.
    sustained_idx: int | None = None
    if bucket_health and bucket_health[-1]:
        idx = len(bucket_health) - 1
        while idx > 0 and bucket_health[idx - 1]:
            idx -= 1
        sustained_idx = idx

    rec_sched = int(rec_stage.get("scheduled", 0))
    rec_ok = int(rec_stage.get("ok", 0))
    rec_res_err = int(rec_stage.get("resource_errors", 0))
    rec_drop = int(rec_stage.get("dropped", 0))
    rec_late = int(rec_stage.get("late_cutoff", 0))
    rec_drain_to = int(rec_stage.get("drain_timed_out", 0))

    failure_reasons: list[str] = []
    if not rec_pts:
        failure_reasons.append("recovery_no_timeline_buckets")
    elif sustained_idx is None:
        failure_reasons.append("recovery_timeline_not_sustained")
    if (
        rec_pts
        and rec_sched > 0
        and any("short_ok_sec" in pt or "short_sent_sec" in pt for pt in rec_pts)
    ):
        rec_tl_activity = sum(
            int(pt.get("short_ok_sec", 0))
            + int(pt.get("short_sent_sec", 0))
            + int(pt.get("short_errors_sec", 0))
            + int(pt.get("short_dropped_sec", 0))
            + int(pt.get("short_late_cutoff_sec", 0))
            for pt in rec_pts
        )
        if rec_tl_activity <= 0:
            failure_reasons.append("recovery_timeline_no_short_activity")
    if rec_sched <= 0 or rec_ok <= 0:
        failure_reasons.append("recovery_stage_no_ok_requests")
    if rec_late > 0:
        failure_reasons.append(f"recovery_stage_late_cutoff={rec_late}")
    if rec_drain_to > 0:
        failure_reasons.append(f"recovery_stage_drain_timed_out={rec_drain_to}")
    if len(rec_pts) <= 1:
        if rec_res_err > 0:
            failure_reasons.append(f"recovery_stage_resource_errors={rec_res_err}")
        if rec_drop > 0:
            failure_reasons.append(f"recovery_stage_dropped={rec_drop}")

    recovered = len(failure_reasons) == 0 and sustained_idx is not None
    recovery_time_sec: float | None = None
    if recovered and sustained_idx is not None:
        pt0 = rec_pts[sustained_idx]
        t_conv = float(pt0.get("bucket_start_s", pt0.get("elapsed_s", rec_start_s)))
        recovery_time_sec = round(max(0.0, t_conv - rec_start_s), 2)

    return {
        "low_stage": low_name,
        "overload_stage": str(overload_stage.get("name", "overload")),
        "recovery_stage": rec_name,
        "low_e2e_p99_ms": low_p99,
        "overload_e2e_p99_ms": ov_p99,
        "recovery_e2e_p99_ms": rec_p99,
        "recovered": recovered,
        "recovery_time_sec": recovery_time_sec,
        "recovery_buckets_checked": len(rec_pts),
        "failure_reasons": failure_reasons,
        "stages": per_stage,
    }


def build_mixed_trial_record(
    *,
    trial_id: str,
    repeat_index: int,
    role: str,
    mixed_load: dict[str, Any],
    telemetry: dict[str, Any],
    rss: dict[str, Any],
    warmup_idle_rss_mb: float | None,
    account_contention: str = "disjoint",
    worker_pid: int | None = None,
    configured_window_s: float | None = None,
    window_tolerance_pct: float = 1.0,
    audit: dict[str, Any] | None = None,
    request_probe: str | None = "detail",
    network_drain_s: float | None = None,
    backend_drain_s: float | None = None,
    post_drain_telemetry: dict[str, Any] | None = None,
    queue_depth_samples: list[int] | None = None,
    workers_telemetry: dict[str, dict[str, Any]] | None = None,
    workers_rss: dict[str, dict[str, Any]] | None = None,
    workers_rss_timelines: dict[str, list[tuple[float, float]]] | None = None,
    workers_queue_timelines: dict[str, list[tuple[float, int]]] | None = None,
    workers_warmup_idle_rss: dict[str, float | None] | None = None,
    expected_workers: list[dict[str, Any]] | None = None,
    expected_accounting_mode: str | None = None,
    expected_config_version: str | None = None,
    worker_validation_errors: list[str] | None = None,
    telemetry_barrier_skew_ms: float | None = None,
    win_start: float | None = None,
    win_end: float | None = None,
    synchronized_rss_snapshots: list[tuple[float, dict[str, float | None]]] | None = None,
    synchronized_queue_snapshots: list[tuple[float, dict[str, int | None]]] | None = None,
    expected_reset_seqs: dict[str, int] | None = None,
    post_drain_workers_telemetry: dict[str, dict[str, Any] | None] | None = None,
    mixed_budgets: dict[str, float | None] | None = None,
    mock_dropped_events_override: int | None = None,
) -> dict[str, Any]:
    """Build one versioned ``trial.json`` record for a mixed-workload (or single-side control) trial."""
    long_data = dict(mixed_load.get("long") or {})
    short_data = dict(mixed_load.get("short") or {})
    plan_audit = dict(mixed_load.get("response_plan_audit") or {})
    load_timeline = list(mixed_load.get("timeline") or [])

    # Combine per-worker client request counts across long + short for skew/coverage tracking.
    per_worker_combined: dict[str, int] = {}
    l_pw = long_data.get("per_worker") or {}
    s_pw = short_data.get("per_worker") or {}
    for wid in sorted({*l_pw.keys(), *s_pw.keys()}):
        l_cnt = (
            int(l_pw[wid].get("requests_started", 0))
            if isinstance(l_pw.get(wid), dict)
            else int(l_pw.get(wid) or 0)
        )
        s_cnt = int(s_pw.get(wid) or 0)
        per_worker_combined[str(wid)] = l_cnt + s_cnt

    cluster_block: dict[str, Any] | None = None
    worker_val_reasons: list[str] = []
    if workers_telemetry is not None or expected_workers is not None:
        (
            worker_entries,
            cluster_block,
            eff_telemetry,
            eff_rss,
            eff_idle_rss,
            worker_val_reasons,
        ) = _build_worker_entries_and_cluster(
            workers_telemetry=workers_telemetry,
            workers_rss=workers_rss,
            workers_rss_timelines=workers_rss_timelines,
            workers_queue_timelines=workers_queue_timelines,
            workers_warmup_idle_rss=workers_warmup_idle_rss,
            expected_workers=expected_workers,
            expected_accounting_mode=expected_accounting_mode,
            expected_config_version=expected_config_version,
            per_worker_load=per_worker_combined or None,
            worker_validation_errors=worker_validation_errors,
            telemetry_barrier_skew_ms=telemetry_barrier_skew_ms
            if telemetry_barrier_skew_ms is not None
            else mixed_load.get("telemetry_barrier_skew_ms"),
            win_start=win_start,
            win_end=win_end,
            synchronized_rss_snapshots=synchronized_rss_snapshots,
            synchronized_queue_snapshots=synchronized_queue_snapshots,
            expected_reset_seqs=expected_reset_seqs,
            post_drain_workers_telemetry=post_drain_workers_telemetry,
            audit=audit,
        )
        if not eff_telemetry:
            eff_telemetry = telemetry
        if eff_rss.get("sample_count", 0) == 0 and rss:
            eff_rss = rss
        if eff_idle_rss is None:
            eff_idle_rss = warmup_idle_rss_mb
    else:
        eff_telemetry = telemetry
        eff_rss = rss
        eff_idle_rss = warmup_idle_rss_mb
        cpu_raw = (telemetry.get("rusage") or {}).get("cpu_percent")
        lag_raw = (telemetry.get("event_loop_lag_ms") or {}).get("p99")
        ident = telemetry.get("worker") if isinstance(telemetry.get("worker"), dict) else {}
        worker_entries = [
            {
                "worker_id": ident.get("worker_id", "w0"),
                "pid": ident.get("pid", worker_pid),
                "generation": ident.get("generation", 1),
                "accounting_mode": ident.get("accounting_mode"),
                "cpu_percent": float(cpu_raw) if isinstance(cpu_raw, (int, float)) else None,
                "rusage": dict(telemetry.get("rusage") or {}),
                "event_loop_lag_ms": dict(telemetry.get("event_loop_lag_ms") or {}),
                "event_loop_lag_p99_ms": float(lag_raw)
                if isinstance(lag_raw, (int, float))
                else None,
                "rss": dict(rss),
                "db_pools": dict(telemetry.get("db_pools") or {}),
                "log_queue": dict(telemetry.get("log_queue") or {}),
            }
        ]

    long_active = bool(long_data.get("active", int(long_data.get("concurrency", 0)) > 0))
    if "added_ttft_ms" in long_data:
        long_data["added_ttft_ms"] = _normalize_added_ttft(long_data.get("added_ttft_ms"))
    short_active = bool(short_data.get("active", int(short_data.get("expected_scheduled", 0)) > 0))
    avg_active = float(long_data.get("avg_active_streams", 0.0)) if long_active else None
    memory = compute_rss_memory_metrics(
        warmup_idle_rss_mb=eff_idle_rss,
        rss_summary=eff_rss,
        avg_active_streams=avg_active,
    )
    if len(worker_entries) > 1:
        memory["rss_shared_pages_note"] = RSS_SHARED_PAGES_NOTE

    actual_dur = float(
        mixed_load.get("measured_window_sec") or mixed_load.get("configured_window_sec") or 0.0
    )
    cfg_dur = (
        configured_window_s
        if configured_window_s is not None
        else float(mixed_load.get("configured_window_sec") or actual_dur)
    )
    if workers_telemetry is not None or expected_workers is not None:
        worker_val_reasons.extend(
            _validate_worker_window_durations(
                worker_entries,
                configured_window_s=cfg_dur,
                window_tolerance_pct=window_tolerance_pct,
                barrier_skew_ms=telemetry_barrier_skew_ms
                if telemetry_barrier_skew_ms is not None
                else mixed_load.get("telemetry_barrier_skew_ms"),
                check_mode="regression",
                require_acceptance_min_duration_s=None,
            )
        )
        worker_val_reasons = list(dict.fromkeys(worker_val_reasons))

    tel_wall_raw = (eff_telemetry.get("rusage") or {}).get("wall_sec")
    tel_wall = (
        round(float(tel_wall_raw), 4)
        if isinstance(tel_wall_raw, (int, float)) and tel_wall_raw > 0
        else None
    )

    # Validity evaluation
    invalid_reasons: list[str] = list(mixed_load.get("invalid_reasons") or [])
    valid = bool(mixed_load.get("valid_run", True))
    if not long_active and not short_active:
        valid = False
        invalid_reasons.append("mixed_both_sides_inactive")

    for lbl, obs_s in (("load", actual_dur), ("telemetry", tel_wall)):
        drift = _window_drift_reason(cfg_dur, obs_s, label=lbl, tolerance_pct=window_tolerance_pct)
        if drift is not None:
            valid = False
            invalid_reasons.append(drift)

    eff_dropped_events = max(
        int(mixed_load.get("mock_dropped_events") or 0),
        int(mock_dropped_events_override or 0),
    )
    if eff_dropped_events > 0:
        valid = False
        invalid_reasons.append(f"mock_dropped_events={eff_dropped_events}")
    if int(mixed_load.get("mock_dropped_timings") or 0) > 0:
        valid = False
        invalid_reasons.append(f"mock_dropped_timings={int(mixed_load['mock_dropped_timings'])}")
    if int(plan_audit.get("plan_mismatches") or 0) > 0:
        valid = False
        invalid_reasons.append(f"response_plan_mismatch={int(plan_audit['plan_mismatches'])}")

    # Active-side non-empty sample checks (inactive zero-load side is NEVER required to emit samples!)
    if long_active:
        l_ttft_cnt = int((long_data.get("added_ttft_ms") or {}).get("count", 0))
        l_multi = int(long_data.get("multi_attempt_count", 0))
        if l_ttft_cnt <= 0 and l_multi <= 0:
            valid = False
            invalid_reasons.append("long:zero_window_ttft_samples")
        if int(long_data.get("drain_timed_out", 0)) > 0:
            valid = False
            invalid_reasons.append(f"long:drain_timed_out={int(long_data['drain_timed_out'])}")
        if int(long_data.get("negative_added_ttft_count", 0)) > 0:
            valid = False
            invalid_reasons.append(
                f"long:negative_added_ttft={int(long_data['negative_added_ttft_count'])}"
            )
        # Silence omission guard: reported max_silence_ms must exist and cover observed timeline & max_stall.
        rep_sil = long_data.get("max_silence_ms")
        tl_max_sil = max(
            (float(p.get("long_max_silence_ms", 0.0)) for p in load_timeline), default=0.0
        )
        max_stall = float(long_data.get("max_stall_ms") or 0.0)
        if not isinstance(rep_sil, (int, float)) or isinstance(rep_sil, bool):
            valid = False
            invalid_reasons.append("long_silence_omitted(missing_max_silence_ms)")
        elif float(rep_sil) + 0.5 < max(tl_max_sil, max_stall):
            valid = False
            invalid_reasons.append(
                f"long_silence_omitted(reported={float(rep_sil):.2f}ms"
                f"<observed={max(tl_max_sil, max_stall):.2f}ms)"
            )

    if short_active:
        exp_sched = int(short_data.get("expected_scheduled", short_data.get("scheduled", 0)))
        sched = int(short_data.get("scheduled", 0))
        sent = int(short_data.get("sent", 0))
        dropped = int(short_data.get("dropped", 0))
        late_cutoff = int(short_data.get("late_cutoff") or 0)
        short_drain_to = int(short_data.get("drain_timed_out") or 0)
        miss_cnt = int(short_data.get("schedule_miss_count", 0))
        outcomes = short_data.get("outcomes") or {}
        transport_errs = sum(
            int(v)
            for k, v in outcomes.items()
            if str(k).endswith(("/transport", "/timeout", "/drain_timeout"))
        )
        if (
            sched <= 0
            or sched < exp_sched
            or miss_cnt > 0
            or (sent + dropped + late_cutoff + transport_errs) < sched
        ):
            valid = False
            invalid_reasons.append(
                f"short_missed_dispatch(expected={exp_sched},scheduled={sched},"
                f"sent={sent},dropped={dropped},late_cutoff={late_cutoff},missed={miss_cnt})"
            )
        if late_cutoff > 0:
            valid = False
            invalid_reasons.append(f"short:late_cutoff={late_cutoff}")
        if short_drain_to > 0:
            valid = False
            invalid_reasons.append(f"short:drain_timed_out={short_drain_to}")
        if int(short_data.get("unpaired_ok_count") or 0) > 0:
            valid = False
            invalid_reasons.append(
                f"short:unpaired_ok_requests={int(short_data['unpaired_ok_count'])}"
            )
        if int(short_data.get("invalid_pairing_count") or 0) > 0:
            valid = False
            invalid_reasons.append(
                f"short:invalid_upstream_pairing={int(short_data['invalid_pairing_count'])}"
            )
        if int(short_data.get("negative_added_ttft_count") or 0) > 0:
            valid = False
            invalid_reasons.append(
                f"short:negative_added_ttft={int(short_data['negative_added_ttft_count'])}"
            )
        if int(short_data.get("negative_added_e2e_count") or 0) > 0:
            valid = False
            invalid_reasons.append(
                f"short:negative_added_e2e={int(short_data['negative_added_e2e_count'])}"
            )

    if isinstance(audit, dict):
        a_issues = audit.get("issues") or {}
        for k in (
            "long:response_plan_mismatch",
            "short:response_plan_mismatch",
            "long:ttft_plan_cross_contamination",
            "short:ttft_plan_cross_contamination",
            "mock_request_count_mismatch",
            "mock_dropped_events",
            "backend_drain_timed_out",
        ):
            if int(a_issues.get(k, 0)) > 0:
                valid = False
                invalid_reasons.append(f"audit:{k}={int(a_issues[k])}")

    if worker_val_reasons:
        valid = False
        invalid_reasons.extend(worker_val_reasons)

    # Compute segmented recovery summary BEFORE delivery & target verdicts so non-recovery fails them.
    recovery_summary = compute_recovery_summary(
        per_stage=list(short_data.get("per_stage") or []),
        timeline=load_timeline,
        long_interval_ms=float(long_data.get("target_frame_interval_ms", 25.0)),
    )

    # Delivery check (separate from validity and accounting; policy rejects vs 5xx/resource vs drops)
    delivery_reasons: list[str] = list(dict.fromkeys(invalid_reasons))
    is_recovery = role == "recovery" or len(short_data.get("per_stage") or []) >= 3
    s_late_writes = int(short_data.get("late_writes") or 0) if short_active else 0
    s_late_cutoff = int(short_data.get("late_cutoff") or 0) if short_active else 0

    if long_active:
        l_err = max(
            float(long_data.get("error_rate", 0.0)), float(long_data.get("window_error_rate", 0.0))
        )
        l_res_err = int(long_data.get("resource_errors", 0))
        l_policy = int(long_data.get("policy_rejects", 0))
        l_int = long_data.get("integrity") or {}
        l_bad = sum(
            int(l_int.get(k, 0))
            for k in (
                "missing_frames",
                "duplicate_frames",
                "out_of_order_frames",
                "truncated_streams",
                "stream_read_errors",
                "missing_usage_streams",
                "usage_mismatch_streams",
                "trailing_after_done_streams",
                "block_protocol_errors",
                "stop_reason_mismatch_streams",
                "spliced_streams",
            )
        )
        if l_bad > 0:
            delivery_reasons.append(f"long:integrity_errors={l_bad}")
        if l_res_err > 0:
            delivery_reasons.append(f"long:resource_errors={l_res_err}")
        if l_policy > 0 and account_contention == "disjoint":
            delivery_reasons.append(f"long:policy_rejects={l_policy}")
        if l_res_err == 0 and l_policy == 0 and l_err >= 0.001 and account_contention == "disjoint":
            delivery_reasons.append(f"long:error_rate={l_err * 100:.3f}%")

    if short_active:
        s_sched = int(short_data.get("scheduled", 0))
        s_ok = int(short_data.get("ok", 0))
        s_drop = int(short_data.get("dropped", 0))
        s_res_err = int(short_data.get("resource_errors", 0))
        s_policy = int(short_data.get("policy_rejects", 0))
        if not is_recovery:
            if s_res_err > 0:
                delivery_reasons.append(f"short:resource_errors={s_res_err}")
            if s_drop > 0:
                delivery_reasons.append(f"short:dropped={s_drop}")
            if account_contention == "disjoint":
                if s_policy > 0:
                    delivery_reasons.append(f"short:policy_rejects={s_policy}")
                if s_ok != s_sched:
                    delivery_reasons.append(f"short:incomplete_delivery({s_ok}/{s_sched})")
            else:
                if (s_ok + s_policy) != s_sched:
                    delivery_reasons.append(
                        f"short:unexplained_non_ok(ok={s_ok},policy_rejects={s_policy},scheduled={s_sched})"
                    )
        else:
            per_stage = list(short_data.get("per_stage") or [])
            if per_stage:
                low_st = per_stage[0]
                if int(low_st.get("resource_errors", 0)) > 0:
                    delivery_reasons.append(
                        f"recovery_low:resource_errors={int(low_st['resource_errors'])}"
                    )
                if int(low_st.get("dropped", 0)) > 0:
                    delivery_reasons.append(f"recovery_low:dropped={int(low_st['dropped'])}")
                if int(low_st.get("policy_rejects", 0)) > 0 and account_contention == "disjoint":
                    delivery_reasons.append(
                        f"recovery_low:policy_rejects={int(low_st['policy_rejects'])}"
                    )
            if not isinstance(recovery_summary, dict) or not recovery_summary.get("recovered"):
                delivery_reasons.append("recovery_not_converged")
                if isinstance(recovery_summary, dict):
                    delivery_reasons.extend(recovery_summary.get("failure_reasons") or [])

    delivery_pass = valid and len(delivery_reasons) == 0

    # Log queue health & reconciliation accounting
    log_q_raw = eff_telemetry.get("log_queue")
    log_q = log_q_raw if isinstance(log_q_raw, dict) else {}
    post_lq = (
        post_drain_telemetry.get("log_queue")
        if isinstance(post_drain_telemetry, dict)
        and isinstance(post_drain_telemetry.get("log_queue"), dict)
        else {}
    )
    total_log_drops = max(
        _int_metric(log_q, "dropped_window", "dropped_total") or 0,
        _int_metric(post_lq, "dropped_window", "dropped_total") or 0,
    )
    total_log_failed = max(
        _int_metric(log_q, "failed_window", "failed_total") or 0,
        _int_metric(post_lq, "failed_window", "failed_total") or 0,
    )
    log_health_ok = total_log_drops == 0 and total_log_failed == 0

    has_backlog_ev, backlog_ok, backlog_reasons = _evaluate_steady_queue_backlog(
        log_q_raw,
        queue_depth_samples,
        window_s=actual_dur,
        request_probe=request_probe,
    )
    steady_queue_pass: bool | None = backlog_ok if has_backlog_ev else None

    reasons = list(delivery_reasons)
    if total_log_drops > 0:
        reasons.append(f"log_drops={total_log_drops}")
    if total_log_failed > 0:
        reasons.append(f"log_write_failures={total_log_failed}")
    if s_late_writes > 0:
        reasons.append(f"short:late_writes={s_late_writes}")

    accounted: bool | None = None
    if request_probe == "no-log":
        accounted = None
        reasons.append("no_log_mode_unaccounted")
    elif not log_health_ok:
        accounted = False
    elif isinstance(audit, dict):
        raw_acc = audit.get("accounted")
        if raw_acc is True and not audit.get("issues") and not audit.get("missing_evidence"):
            accounted = True
        elif raw_acc is False or audit.get("issues"):
            accounted = False
            issue_str = ",".join(f"{k}={v}" for k, v in sorted((audit.get("issues") or {}).items()))
            reasons.append(f"reconciliation_failed({issue_str or 'unknown'})")
        else:
            accounted = None

    if any(
        r.startswith(("duplicate_worker_write:", "duplicate_worker_cancel:"))
        for r in worker_val_reasons
    ):
        accounted = False

    # Explicit mixed budget evaluation: every active side must have at least one applicable budget
    # in a mixed trial, and single-side controls without an applicable budget remain target_pass=None.
    target_pass: bool | None = None
    budgets = {k: v for k, v in (mixed_budgets or {}).items() if v is not None}
    long_budgets = {
        k: v
        for k, v in budgets.items()
        if k in ("long_itl_p99_budget_ms", "long_ttft_p99_budget_ms")
    }
    short_budgets = {
        k: v
        for k, v in budgets.items()
        if k in ("short_e2e_p99_budget_ms", "short_goodput_ratio_budget")
    }
    is_both_active = long_active and short_active
    applicable_present = (
        bool(budgets)
        if is_both_active
        else (bool(long_budgets) if long_active else bool(short_budgets))
    )
    if budgets and applicable_present:
        budget_reasons: list[str] = []
        if not has_backlog_ev or not backlog_ok:
            budget_reasons.extend(backlog_reasons)
        if is_both_active:
            if not long_budgets:
                budget_reasons.append("missing_budget_for_active_side:long")
            if not short_budgets:
                budget_reasons.append("missing_budget_for_active_side:short")
        if s_late_writes > 0:
            budget_reasons.append(f"short:late_writes={s_late_writes}")
        if s_late_cutoff > 0:
            budget_reasons.append(f"short:late_cutoff={s_late_cutoff}")
        if is_recovery and (
            not isinstance(recovery_summary, dict) or not recovery_summary.get("recovered")
        ):
            budget_reasons.append("recovery_not_converged")
        if long_active:
            if (b := long_budgets.get("long_itl_p99_budget_ms")) is not None:
                v_itl = (long_data.get("itl_ms") or {}).get("p99")
                if (
                    not isinstance(b, (int, float))
                    or isinstance(b, bool)
                    or not math.isfinite(float(b))
                    or float(b) <= 0.0
                ):
                    budget_reasons.append(f"invalid_budget:long_itl_p99_budget_ms={b!r}")
                elif (
                    not isinstance(v_itl, (int, float))
                    or isinstance(v_itl, bool)
                    or not math.isfinite(float(v_itl))
                    or float(v_itl) >= float(b)
                ):
                    budget_reasons.append(f"budget_long_itl_p99({v_itl}>={b})")
            if (b := long_budgets.get("long_ttft_p99_budget_ms")) is not None:
                v_ttft = (long_data.get("added_ttft_ms") or {}).get("p99")
                if (
                    not isinstance(b, (int, float))
                    or isinstance(b, bool)
                    or not math.isfinite(float(b))
                    or float(b) <= 0.0
                ):
                    budget_reasons.append(f"invalid_budget:long_ttft_p99_budget_ms={b!r}")
                elif (
                    not isinstance(v_ttft, (int, float))
                    or isinstance(v_ttft, bool)
                    or not math.isfinite(float(v_ttft))
                    or float(v_ttft) >= float(b)
                ):
                    budget_reasons.append(f"budget_long_ttft_p99({v_ttft}>={b})")
        if short_active:
            if (b := short_budgets.get("short_e2e_p99_budget_ms")) is not None:
                v_e2e = (short_data.get("e2e_ms") or {}).get("p99")
                if (
                    not isinstance(b, (int, float))
                    or isinstance(b, bool)
                    or not math.isfinite(float(b))
                    or float(b) <= 0.0
                ):
                    budget_reasons.append(f"invalid_budget:short_e2e_p99_budget_ms={b!r}")
                elif (
                    not isinstance(v_e2e, (int, float))
                    or isinstance(v_e2e, bool)
                    or not math.isfinite(float(v_e2e))
                    or float(v_e2e) >= float(b)
                ):
                    budget_reasons.append(f"budget_short_e2e_p99({v_e2e}>={b})")
            if (b := short_budgets.get("short_goodput_ratio_budget")) is not None:
                sched_rps = float(short_data.get("scheduled_rps", 0.0))
                gp = float(short_data.get("goodput", 0.0))
                if (
                    not isinstance(b, (int, float))
                    or isinstance(b, bool)
                    or not math.isfinite(float(b))
                    or not (0.0 < float(b) <= 1.0)
                ):
                    budget_reasons.append(f"invalid_budget:short_goodput_ratio_budget={b!r}")
                elif sched_rps <= 0 or (gp / sched_rps) < float(b):
                    ratio_val = (gp / sched_rps) if sched_rps > 0 else 0.0
                    budget_reasons.append(f"budget_short_goodput_ratio({ratio_val:.3f}<{b})")
        target_pass = (
            valid
            and delivery_pass
            and log_health_ok
            and accounted is True
            and len(budget_reasons) == 0
        )
        reasons.extend(budget_reasons)

    missing_reasons = list(memory["missing_reasons"])
    if isinstance(audit, dict):
        missing_reasons.extend(audit.get("missing_evidence") or [])
    else:
        missing_reasons.append("mixed_reconciliation_not_enabled")

    eff_net_drain = (
        network_drain_s
        if network_drain_s is not None
        else (
            float(mixed_load["actual_drain_sec"])
            if isinstance(mixed_load.get("actual_drain_sec"), (int, float))
            else None
        )
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "trial_id": trial_id,
        "scenario": "mixed",
        "phase": "recovery" if is_recovery else "steady",
        "repeat_index": repeat_index,
        "key": {
            "streams": int(long_data.get("concurrency", 0)),
            "target_rps": int(short_data.get("configured_rate", 0)),
            "long_pattern": str(long_data.get("pattern", "smooth")),
            "role": role,
        },
        "window_s": tel_wall if tel_wall is not None else actual_dur,
        "load_duration_s": actual_dur,
        "telemetry_wall_s": tel_wall,
        "configured_window_s": cfg_dur,
        "network_drain_s": eff_net_drain,
        "backend_drain_s": backend_drain_s,
        "mixed": {
            "role": role,
            "is_single_control": not (long_active and short_active),
            "long_pattern": str(long_data.get("pattern", "smooth")),
            "account_contention": account_contention,
            "short_stages": list(short_data.get("stages") or []),
            "response_plan_audit": plan_audit,
            "recovery": recovery_summary,
            "mock_dropped_events": eff_dropped_events,
            "mock_dropped_timings": int(mixed_load.get("mock_dropped_timings") or 0),
        },
        "streaming": long_data,
        "short": short_data,
        "degradation": {"long": {}, "short": {}},
        "memory": memory,
        "workers": worker_entries,
        "cluster": cluster_block,
        "audit": audit if isinstance(audit, dict) else {"accounted": None},
        "verdict": {
            "valid": valid,
            "delivery_pass": delivery_pass,
            "accounted": accounted,
            "steady_queue_pass": steady_queue_pass,
            "target_pass": target_pass,
            "reasons": list(dict.fromkeys(reasons)),
        },
        "sample_counts": {
            "long_added_ttft": int((long_data.get("added_ttft_ms") or {}).get("count", 0)),
            "long_itl": int((long_data.get("itl_ms") or {}).get("count", 0)),
            "short_e2e": int((short_data.get("e2e_ms") or {}).get("n", 0)),
            "rss_steady": int(memory["steady_sample_count"]),
        },
        "missing_reasons": list(dict.fromkeys(missing_reasons)),
    }


def _aggregate_run_verdict(
    trials: list[dict[str, Any]],
    *,
    scenario: str = "streaming",
    calibration: dict[str, Any] | None = None,
    calibration_status: str | None = None,
    disconnect_check: dict[str, Any] | None = None,
    contention_checks: dict[str, Any] | None = None,
    abort_reason: str | None = None,
) -> dict[str, Any]:
    disc_status, disc_record = _normalize_disconnect_check(scenario, disconnect_check)
    disc_reasons = (
        list(disc_record.get("reasons") or [])
        if disc_status == "failed" and isinstance(disc_record, dict)
        else []
    )
    disconnect_pass: bool | None = (
        True if disc_status == "passed" else (False if disc_status == "failed" else None)
    )
    contention_pass: bool | None = None
    contention_reasons: list[str] = []
    if isinstance(contention_checks, dict):
        contention_pass = bool(contention_checks.get("all_passed", False))
        if not contention_pass:
            failed_cases = [
                str(k)
                for k, v in (contention_checks.get("cases") or {}).items()
                if isinstance(v, dict) and not v.get("passed", False)
            ]
            contention_reasons.append(
                f"contention_checks:failed({','.join(failed_cases) or 'unknown'})"
            )
    if not trials:
        return {
            "valid": False,
            "delivery_pass": False,
            "accounted": None,
            "target_pass": None,
            "disconnect_pass": disconnect_pass,
            "contention_pass": contention_pass,
            "reasons": list(
                dict.fromkeys(
                    [
                        "no_trials_recorded",
                        *(f"disconnect_check:{r}" for r in disc_reasons),
                        *contention_reasons,
                    ]
                )
            ),
        }
    cal_reasons = _calibration_invalid_reasons(scenario, calibration)
    abort_reasons = [f"run_aborted:{abort_reason}"] if abort_reason else []
    valid = (
        (len(cal_reasons) == 0)
        and (len(abort_reasons) == 0)
        and all(bool(t["verdict"]["valid"]) for t in trials)
    )
    delivery = (
        valid
        and (disc_status != "failed")
        and all(bool(t["verdict"]["delivery_pass"]) for t in trials)
    )
    acc_vals = [t["verdict"]["accounted"] for t in trials]
    if any(v is False for v in acc_vals):
        accounted: bool | None = False
    elif all(v is True for v in acc_vals):
        accounted = True
    else:
        accounted = None

    tgt_vals = [t["verdict"]["target_pass"] for t in trials]
    extra_target_reasons: list[str] = []
    if any(v is not None for v in tgt_vals):
        cal_missing_or_skipped = calibration_status == "skipped_uncalibrated" or calibration is None
        if cal_missing_or_skipped:
            extra_target_reasons.append("target_requires_direct_calibration")
        if any(v is False for v in tgt_vals) or cal_missing_or_skipped or contention_pass is False:
            target_pass: bool | None = False
        elif all(v is True for v in tgt_vals):
            target_pass = bool(valid and disc_status != "failed")
        else:
            target_pass = False
    else:
        target_pass = None

    reasons = list(
        dict.fromkeys(
            [
                *cal_reasons,
                *abort_reasons,
                *extra_target_reasons,
                *(f"disconnect_check:{r}" for r in disc_reasons),
                *contention_reasons,
                *(
                    f"{t['trial_id']}:{r}"
                    for t in trials
                    for r in (t["verdict"].get("reasons") or [])
                ),
            ]
        )
    )
    rt_vals = [
        t["verdict"].get("routing_verified")
        for t in trials
        if "routing_verified" in (t.get("verdict") or {})
    ]
    routing_verified: bool | None = None
    if rt_vals:
        if any(v is False for v in rt_vals):
            routing_verified = False
        elif all(v is True for v in rt_vals):
            routing_verified = True
        else:
            routing_verified = None

    return {
        "valid": valid,
        "delivery_pass": delivery and (routing_verified is True if rt_vals else True),
        "accounted": accounted,
        "target_pass": target_pass,
        "disconnect_pass": disconnect_pass,
        "contention_pass": contention_pass,
        **({"routing_verified": routing_verified} if rt_vals else {}),
        "reasons": reasons,
    }


def _normalize_added_ttft(raw: Any) -> dict[str, Any]:
    """Normalize Go added_ttft_ms so count==0 reports unpaired/null instead of misleading 0.0."""
    if not isinstance(raw, dict):
        return {}
    out = dict(raw)
    cnt = out.get("count")
    if isinstance(cnt, int) and not isinstance(cnt, bool) and cnt == 0:
        out["p50"] = None
        out["p95"] = None
        out["p99"] = None
        out["max"] = None
        out["unpaired"] = True
    return out


def _fmt_ttft_p99(ttft_obj: Any) -> str:
    if not isinstance(ttft_obj, dict):
        return "null"
    cnt = ttft_obj.get("count")
    if ttft_obj.get("unpaired") or (
        isinstance(cnt, int) and not isinstance(cnt, bool) and cnt == 0
    ):
        return "unpaired"
    return _fmt_opt(ttft_obj.get("p99"))


def _fmt_opt(val: float | int | None, suffix: str = "", digits: int = 2) -> str:
    if val is None:
        return "null"
    if isinstance(val, int):
        return f"{val}{suffix}"
    return f"{val:.{digits}f}{suffix}"


def render_summary_markdown(
    manifest: dict[str, Any],
    trials: list[dict[str, Any]],
    overall_verdict: dict[str, Any],
    *,
    disconnect_check: dict[str, Any] | None = None,
) -> str:
    """Render a traceable human-readable ``summary.md`` for a benchmark run."""
    eng = manifest.get("engine") or {}
    env = manifest.get("environment") or {}
    db = manifest.get("database") or {}
    git = manifest.get("git") or {}
    cpu = manifest.get("cpu_allocation") or {}
    scenario = str(manifest.get("scenario", "streaming"))
    skip_disc = bool(((manifest.get("run_spec") or {}).get("traffic") or {}).get("skip_disconnect"))
    disc_input = (
        disconnect_check if disconnect_check is not None else manifest.get("disconnect_check")
    )
    disc_status, disc_record = _normalize_disconnect_check(
        scenario, disc_input, skip_disconnect=skip_disc
    )

    lines = [
        f"# HybridInference Benchmark Report (`{manifest['scenario']}`)",
        "",
        f"- **Run ID**: `{manifest['run_id']}` (schema v{manifest['schema_version']})",
        f"- **Git**: `{git.get('commit', 'unknown')}` (dirty=`{git.get('dirty', False)}`)",
        f"- **Engine**: mode=`{eng.get('mode')}`, build=`{eng.get('build_version')}`, "
        f"binary_sha256=`{str(eng.get('binary_sha256', ''))[:12]}`, "
        f"source_sha256=`{str(eng.get('current_source_sha256', ''))[:12]}`, "
        f"source_matches=`{eng.get('source_matches')}`",
        f"- **Runtime**: Python {env.get('python_version')}, {env.get('os_system')}/{env.get('machine')}, "
        f"{env.get('cpu_count')} CPUs, CPU plan shared=`{cpu.get('shared')}`",
        f"- **Database**: mode=`{db.get('mode')}`, io_available=`{db.get('io_available')}`, "
        f"device=`{db.get('sampled_device')}`",
        f"- **Calibration**: status=`{manifest.get('calibration_status', 'unknown')}`",
    ]
    if scenario == "streaming":
        if disc_status in ("passed", "failed") and isinstance(disc_record, dict):
            ms = disc_record.get("mock_stats") or {}
            drain_s = _fmt_opt(disc_record.get("drain_elapsed_ms"), suffix="ms", digits=1)
            lines.append(
                f"- **Disconnect Check**: status=`{disc_status}` "
                f"(upstream_released={disc_record.get('upstream_released')}, "
                f"requested={disc_record.get('requested', 0)}, "
                f"cancelled={disc_record.get('cancelled_after_frame_2', 0)}, "
                f"mock_disconnects={ms.get('client_disconnects')}, "
                f"mock_active_after={ms.get('active_streams')}, "
                f"drain={drain_s})"
            )
        else:
            skip_reasons = (
                list(disc_record.get("reasons") or []) if isinstance(disc_record, dict) else []
            )
            detail = f" ({', '.join(skip_reasons)})" if skip_reasons else ""
            lines.append(f"- **Disconnect Check**: status=`skipped`{detail}")

    verdict_parts = [
        f"valid=`{overall_verdict['valid']}`",
        f"delivery_pass=`{overall_verdict['delivery_pass']}`",
        f"accounted=`{overall_verdict['accounted']}`",
        f"target_pass=`{overall_verdict['target_pass']}`",
    ]
    if scenario == "streaming" and "disconnect_pass" in overall_verdict:
        verdict_parts.append(f"disconnect_pass=`{overall_verdict['disconnect_pass']}`")
    if overall_verdict.get("contention_pass") is not None:
        verdict_parts.append(f"contention_pass=`{overall_verdict['contention_pass']}`")
    lines.extend(["- **Overall Verdict**: " + ", ".join(verdict_parts), ""])

    if isinstance(manifest.get("contention_checks"), dict):
        cc = manifest["contention_checks"]
        lines.append(
            f"- **Contention Checks**: all_passed=`{cc.get('all_passed')}`, "
            f"workers={cc.get('workers')}, accounting=`{cc.get('accounting_mode')}`"
        )
        lines.append("")

    if isinstance(manifest.get("protocol_checks"), dict):
        pc = manifest["protocol_checks"]
        pscope = pc.get("execution_scope") if isinstance(pc.get("execution_scope"), dict) else {}
        topo = pscope.get("topology", "single_gateway_isolated")
        pworkers = pscope.get("workers", 1)
        extra_note = (
            ", metadata_vs_full_content=`smoke_sample_only(n=1/cell, not_overhead_benchmark)`"
            if pc.get("compare_full_content")
            else ""
        )
        lines.append(
            f"- **Protocol Checks** (isolated single-gateway, separate from main trial verdict): "
            f"all_passed=`{pc.get('all_passed')}`, topology=`{topo}`, workers={pworkers}, "
            f"protocols=`{','.join(pc.get('protocols') or ())}`, "
            f"cases={len(pc.get('cases') or {})}{extra_note}"
        )
        lines.append("")

    if manifest.get("calibration"):
        cal = manifest["calibration"]
        lines.append(f"**Calibration (Direct Baseline)**: `{json.dumps(cal, sort_keys=True)}`")
        lines.append("")

    def _safe_cpu_total(t_obj: dict[str, Any]) -> float | None:
        cl = t_obj.get("cluster") or {}
        if isinstance(cl.get("cluster_cpu_percent"), (int, float)):
            return float(cl["cluster_cpu_percent"])
        ws = [
            float(w["cpu_percent"])
            for w in (t_obj.get("workers") or [])
            if isinstance(w, dict) and isinstance(w.get("cpu_percent"), (int, float))
        ]
        return round(sum(ws), 2) if ws else None

    if manifest["scenario"] == "streaming":
        lines.extend(
            [
                "| Trial | C | Active (avg/pk) | Frames/s | Added TTFT P99 (ms) | ITL P99 (ms) | CPU% | Idle RSS (MiB) | Steady RSS avg/pk (MiB) | ΔRSS/Active Stream (KiB) | Verdict |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
            ]
        )
        for t in trials:
            s = t["streaming"] or {}
            m = t["memory"] or {}
            cpu_tot = _safe_cpu_total(t)
            v = t["verdict"]
            v_str = (
                f"valid={v['valid']}, deliv={v['delivery_pass']}, "
                f"acct={v['accounted']}, leg={v.get('legacy_pass')}, tgt={v['target_pass']}"
            )
            lines.append(
                f"| `{t['trial_id']}` | {s.get('concurrency', 0)} | "
                f"{s.get('avg_active_streams', 0.0):.1f}/{s.get('peak_active_streams', 0)} | "
                f"{s.get('delivered_frames_per_sec', 0.0):,.1f} | "
                f"{_fmt_ttft_p99(s.get('added_ttft_ms'))} | "
                f"{_fmt_opt((s.get('itl_ms') or {}).get('p99'))} | "
                f"{_fmt_opt(cpu_tot, suffix='%', digits=1)} | "
                f"{_fmt_opt(m.get('warmup_idle_rss_mb'))} | "
                f"{_fmt_opt(m.get('steady_rss_avg_mb'))}/{_fmt_opt(m.get('steady_rss_peak_mb'))} | "
                f"{_fmt_opt(m.get('incremental_rss_per_active_stream_kb'))} | {v_str} |"
            )
    elif manifest["scenario"] == "mixed":
        run_spec = manifest.get("run_spec") or {}
        w_cnt = int((run_spec.get("deployment") or {}).get("workers", 1))
        router_name = str((run_spec.get("routing") or {}).get("router", "fixed"))
        proto_name = str((run_spec.get("traffic") or {}).get("protocol", "chat"))

        def _fmt_deg(metric_obj: dict[str, Any] | None, unit: str = "ms") -> str:
            if not isinstance(metric_obj, dict):
                return "—"
            m_val = metric_obj.get("mixed")
            if m_val is None:
                return "—"
            deg_pct = metric_obj.get("degradation_pct")
            abs_d = metric_obj.get("abs_diff")
            if deg_pct is not None and abs_d is not None:
                return f"{float(m_val):.2f}{unit} ({float(abs_d):+.2f}, {float(deg_pct):+.1f}%)"
            if abs_d is not None:
                return f"{float(m_val):.2f}{unit} ({float(abs_d):+.2f}, base=0)"
            return f"{float(m_val):.2f}{unit} (no base)"

        lines.extend(
            [
                "## Mixed Capacity Table (Section 6.2)",
                "",
                "*(Lower is better for latency, higher is better for throughput; "
                "degradation = `(mixed - base) / base`; abs diff only when base == 0.)*",
                "",
                "| W / Router / 协议 | 长流 C / 平均活跃 | 短请求计划 / 完成 RPS | ITL P99 变化 | 短请求 P99 变化 | 对账 | 首个失败条件 |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for t in trials:
            s_long = t.get("streaming") or {}
            s_short = t.get("short") or {}
            deg = t.get("degradation") or {}
            v = t.get("verdict") or {}
            c_cfg = int(s_long.get("concurrency", 0))
            c_act = float(s_long.get("avg_active_streams", 0.0)) if s_long.get("active") else 0.0
            stages = s_short.get("stages") or []
            if len(stages) >= 2:
                seq_str = "->".join(str(int(st.get("rate", 0))) for st in stages)
                sched_avg = float(s_short.get("scheduled_rps", 0.0))
                r_plan_cell = f"{seq_str} (avg {sched_avg:.1f})"
            else:
                r_plan_cell = str(int(s_short.get("configured_rate", 0)))
            r_comp = float(s_short.get("complete_rps", 0.0)) if s_short.get("active") else 0.0
            itl_cell = (
                _fmt_deg((deg.get("long") or {}).get("itl_p99_ms")) if s_long.get("active") else "—"
            )
            short_deg_obj = deg.get("short") or {}
            if s_short.get("active"):
                per_stage_deg = short_deg_obj.get("per_stage") or []
                if isinstance(per_stage_deg, list) and len(per_stage_deg) >= 2:
                    short_p99_cell = "; ".join(
                        f"{st.get('name')}:{_fmt_deg(st.get('e2e_p99_ms'))}" for st in per_stage_deg
                    )
                else:
                    short_p99_cell = _fmt_deg(short_deg_obj.get("e2e_p99_ms"))
            else:
                short_p99_cell = "—"
            first_fail = (v.get("reasons") or ["none"])[0]
            row_router = str(
                (t.get("key") or {}).get("strategy")
                or (t.get("routing") or {}).get("strategy")
                or router_name
            )
            row_env_label = f"W={w_cnt} / {row_router} / {proto_name}"
            lines.append(
                f"| `{row_env_label}` (`{t['trial_id']}`) | {c_cfg} / {c_act:.2f} | "
                f"{r_plan_cell} / {r_comp:.2f} | {itl_cell} | {short_p99_cell} | "
                f"`{v.get('accounted')}` | `{first_fail}` |"
            )

        lines.extend(
            [
                "",
                "## Detailed Mixed Trial Breakdown",
                "",
                "| Trial | Role / Pattern | Long C (Active) | Long TTFT P99 / ITL P99 / P99.9 / MaxSilence (ms) | Long FPS | Short Rate (Comp/Goodput) | Short E2E P99 (ms) | Policy/Res Err | CPU% | Verdict |",
                "|---|---|---:|---|---:|---|---:|---|---:|---|",
            ]
        )
        for t in trials:
            mx_meta = t.get("mixed") or {}
            s_long = t.get("streaming") or {}
            s_short = t.get("short") or {}
            v = t.get("verdict") or {}
            cpu_tot = _safe_cpu_total(t)
            l_metrics = (
                f"{_fmt_ttft_p99(s_long.get('added_ttft_ms'))} / "
                f"{_fmt_opt((s_long.get('itl_ms') or {}).get('p99'))} / "
                f"{_fmt_opt((s_long.get('itl_ms') or {}).get('p999'))} / "
                f"{_fmt_opt(s_long.get('max_silence_ms'))}"
                if s_long.get("active")
                else "—"
            )
            s_rate_str = (
                f"{s_short.get('scheduled_rps', 0.0):.1f} "
                f"({s_short.get('complete_rps', 0.0):.1f}/{s_short.get('goodput', 0.0):.1f})"
                if s_short.get("active")
                else "—"
            )
            err_pair = (
                f"pol={int(s_long.get('policy_rejects', 0)) + int(s_short.get('policy_rejects', 0))}, "
                f"res={int(s_long.get('resource_errors', 0)) + int(s_short.get('resource_errors', 0))}"
            )
            v_str = (
                f"valid={v.get('valid')}, deliv={v.get('delivery_pass')}, "
                f"acct={v.get('accounted')}, tgt={v.get('target_pass')}"
            )
            lines.append(
                f"| `{t['trial_id']}` | `{mx_meta.get('role', 'mixed')}`/`{mx_meta.get('long_pattern', 'smooth')}` | "
                f"{s_long.get('concurrency', 0)} ({s_long.get('avg_active_streams', 0.0):.2f}) | "
                f"{l_metrics} | {s_long.get('delivered_frames_per_sec', 0.0):.1f} | "
                f"{s_rate_str} | {_fmt_opt((s_short.get('e2e_ms') or {}).get('p99'))} | "
                f"{err_pair} | {_fmt_opt(cpu_tot, suffix='%', digits=1)} | {v_str} |"
            )

        sb_comps = build_smooth_burst_comparisons(trials)
        burst_rows: list[str] = []
        for comp in sb_comps:
            sw = comp["smooth_workload"]
            bw = comp["burst_workload"]
            burst_rows.append(
                f"| C={comp['streams']}, R={comp['rate']}, r{comp['repeat_index']} | "
                f"frames={sw['window_frames']} vs {bw['window_frames']} ({comp['frames_diff_pct']:.1f}%), "
                f"comp={sw['window_completions']} vs {bw['window_completions']} ({comp['window_completions_diff_pct']:.1f}%), "
                f"comparable=`{comp['workload_comparable']}` | "
                f"{comp['peak_completions_per_sec']['smooth']} vs {comp['peak_completions_per_sec']['burst']} | "
                f"{_fmt_opt(comp['long_itl_p99_ms']['smooth'])} vs {_fmt_opt(comp['long_itl_p99_ms']['burst'])} | "
                f"{_fmt_opt(comp['short_e2e_p99_ms']['smooth'])} vs {_fmt_opt(comp['short_e2e_p99_ms']['burst'])} | "
                f"{_fmt_opt(comp['cluster_peak_log_qsize']['smooth'])} vs "
                f"{_fmt_opt(comp['cluster_peak_log_qsize']['burst'])} |"
            )
        if burst_rows:
            lines.extend(
                [
                    "",
                    "## Smooth vs Burst Completion Comparison",
                    "",
                    "| Workload (Repeat) | Actual Frames & Comparability (smooth vs burst) | Peak Long Comp/s (smooth vs burst) | Long ITL P99 ms (smooth vs burst) | Short E2E P99 ms (smooth vs burst) | Peak Log QSize (smooth vs burst) |",
                    "|---|---|---|---|---|---|",
                    *burst_rows,
                ]
            )

        rec_rows: list[str] = []
        for t in trials:
            rec_info = (t.get("mixed") or {}).get("recovery")
            if isinstance(rec_info, dict) and rec_info.get("stages"):
                for stg in rec_info["stages"]:
                    rec_rows.append(
                        f"| `{t['trial_id']}` | `{stg.get('name')}` | {stg.get('target_rps')} | "
                        f"{stg.get('duration_sec')}s | {stg.get('ok')}/{stg.get('scheduled')} (drop={stg.get('dropped')}) | "
                        f"{_fmt_opt((stg.get('e2e_ms') or {}).get('p99'))} | "
                        f"{stg.get('goodput', 0.0):.1f} | "
                        f"{_fmt_opt(rec_info.get('recovery_time_sec'), suffix='s', digits=2)} |"
                    )
        if rec_rows:
            lines.extend(
                [
                    "",
                    "## Segmented Recovery Breakdown",
                    "",
                    "| Trial | Stage | Target RPS | Dur | OK/Sched | Stage E2E P99 (ms) | Stage Goodput | Recovery Converge |",
                    "|---|---|---:|---:|---|---:|---:|---:|",
                    *rec_rows,
                ]
            )
    else:
        lines.extend(
            [
                "| Trial | Target RPS | Complete/Cohort RPS | Goodput | E2E P99 (ms) | Added P99 (ms) | CPU% | Idle RSS (MiB) | Steady RSS avg/pk (MiB) | ΔRSS/Active Stream (KiB) | Verdict |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
            ]
        )
        for t in trials:
            s = t["short"] or {}
            m = t["memory"] or {}
            cpu_tot = _safe_cpu_total(t)
            v = t["verdict"]
            v_str = (
                f"valid={v['valid']}, deliv={v['delivery_pass']}, "
                f"acct={v['accounted']}, leg={v.get('legacy_pass')}, tgt={v['target_pass']}"
            )
            lines.append(
                f"| `{t['trial_id']}` | {s.get('target_rps', 0)} | "
                f"{s.get('complete_rps', 0.0):.1f}/{s.get('cohort_rps', 0.0):.1f} | "
                f"{s.get('goodput', 0.0):.1f} | "
                f"{_fmt_opt((s.get('e2e_ms') or {}).get('p99'))} | "
                f"{_fmt_opt((s.get('added_ms') or {}).get('p99'))} | "
                f"{_fmt_opt(cpu_tot, suffix='%', digits=1)} | "
                f"{_fmt_opt(m.get('warmup_idle_rss_mb'))} | "
                f"{_fmt_opt(m.get('steady_rss_avg_mb'))}/{_fmt_opt(m.get('steady_rss_peak_mb'))} | "
                f"{_fmt_opt(m.get('incremental_rss_per_active_stream_kb'))} | {v_str} |"
            )

    mw_lines: list[str] = []
    for t in trials:
        workers = t.get("workers") or []
        pwe = (t.get("audit") or {}).get("per_worker_evidence") or {}
        if len(workers) > 1 or (t.get("cluster") is not None and len(workers) >= 1):
            for w in workers:
                wid = str(w.get("worker_id"))
                ev = pwe.get(wid) if isinstance(pwe, dict) else None
                ev_str = (
                    f"{ev.get('writes', 0)}/{ev.get('charges', 0)}"
                    if isinstance(ev, dict)
                    else "n/a"
                )
                mw_lines.append(
                    f"| `{t['trial_id']}` | `{wid}` | `{w.get('pid')}` | "
                    f"`{w.get('generation', 1)}` | `{w.get('accounting_mode')}` | "
                    f"{_fmt_opt(w.get('cpu_percent'), suffix='%', digits=1)} | "
                    f"{_fmt_opt(w.get('event_loop_lag_p99_ms'))} | "
                    f"{_fmt_opt((w.get('rss') or {}).get('peak_mb'))} | {ev_str} |"
                )
    if mw_lines:
        lines.extend(
            [
                "",
                "## Per-Worker Telemetry",
                "",
                "| Trial | Worker | PID | Gen | Accounting | CPU% | LoopLag P99 (ms) | Peak RSS (MiB) | Writes/Charges |",
                "|---|---|---:|---:|---|---:|---:|---:|---:|",
                *mw_lines,
            ]
        )

    audit_lines: list[str] = []
    for t in trials:
        a = t.get("audit") or {}
        if a.get("long") is not None and a.get("short") is not None:
            la, sa = a["long"], a["short"]
            audit_lines.append(
                f"- `{t['trial_id']}`: combined_accounted=`{a.get('accounted')}` "
                f"(long=`{la.get('accounted')}` logs={la.get('rows')}/{la.get('expected_logs')} "
                f"usd={la.get('expected_micro_usd')}; "
                f"short=`{sa.get('accounted')}` logs={sa.get('rows')}/{sa.get('expected_logs')} "
                f"usd={sa.get('expected_micro_usd')}), "
                f"total_charged_micro_usd={a.get('charged_micro_usd')}/{a.get('expected_micro_usd')}, "
                f"reservations_after={a.get('reservations_after')}, issues={a.get('issues') or {}}"
            )
        elif a.get("rows") is not None or a.get("expected_micro_usd") is not None:
            audit_lines.append(
                f"- `{t['trial_id']}`: accounted=`{a.get('accounted')}`, "
                f"logs={a.get('rows')}/{a.get('expected_logs')}, "
                f"expected_micro_usd={a.get('expected_micro_usd')}, "
                f"charged_micro_usd={a.get('charged_micro_usd')}, "
                f"reservations_after={a.get('reservations_after')}, "
                f"issues={a.get('issues') or {}}"
            )
    if audit_lines:
        lines.extend(["", "## Reconciliation Audit", "", *audit_lines])

    if overall_verdict["reasons"]:
        lines.extend(["", "## Failure & Diagnostic Reasons", ""])
        lines.extend(f"- `{r}`" for r in overall_verdict["reasons"])

    lines.extend(
        [
            "",
            "## Reproduce",
            "",
            "```sh",
            manifest.get("reproduce_command", ""),
            "```",
        ]
    )
    return "\n".join(lines) + "\n"


def write_run_bundle(
    output_dir: Path,
    manifest: dict[str, Any],
    trials: list[dict[str, Any]],
    *,
    timelines: dict[str, list[dict[str, Any]]] | None = None,
    histograms: dict[str, dict[str, Any]] | None = None,
    disconnect_check: dict[str, Any] | None = None,
    allow_existing: bool = False,
) -> dict[str, Any]:
    """Atomically write the unified versioned report bundle into *output_dir*."""
    if output_dir.exists() and output_dir.is_file():
        raise ValueError(f"report output path is a file, expected a directory: {output_dir}")
    if not allow_existing and output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError(f"report output directory already exists and is non-empty: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    scenario = str(manifest.get("scenario", "streaming"))
    skip_disc = bool(((manifest.get("run_spec") or {}).get("traffic") or {}).get("skip_disconnect"))
    disc_input = (
        disconnect_check if disconnect_check is not None else manifest.get("disconnect_check")
    )
    disc_status, disc_record = _normalize_disconnect_check(
        scenario, disc_input, skip_disconnect=skip_disc
    )
    manifest_out = (
        {
            **manifest,
            "disconnect_check_status": disc_status,
            "disconnect_check": disc_record,
        }
        if disconnect_check is not None or "disconnect_check_status" not in manifest
        else manifest
    )
    runtime_doc = (
        manifest_out.get("runtime") if isinstance(manifest_out.get("runtime"), dict) else {}
    )
    abort_reason_val = runtime_doc.get("abort_reason")
    overall_verdict = _aggregate_run_verdict(
        trials,
        scenario=scenario,
        calibration=manifest_out.get("calibration"),
        calibration_status=manifest_out.get("calibration_status"),
        disconnect_check=disc_record,
        contention_checks=manifest_out.get("contention_checks"),
        abort_reason=str(abort_reason_val) if abort_reason_val else None,
    )
    timelines = timelines or {}
    histograms = histograms or {}

    _atomic_write_json(output_dir / "manifest.json", manifest_out)

    all_timeline_rows: list[str] = []
    all_histograms: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "spec": HISTOGRAM_SPEC_V1,
        "trials": {},
    }

    for trial in trials:
        tid = trial["trial_id"]
        tdir = output_dir / "trials" / tid
        _atomic_write_json(tdir / "trial.json", trial)

        t_rows = timelines.get(tid, [])
        t_lines = [json.dumps({"trial_id": tid, **row}) for row in t_rows]
        _atomic_write_text(tdir / "timeline.ndjson", ("\n".join(t_lines) + "\n") if t_lines else "")
        all_timeline_rows.extend(t_lines)

        t_hist = histograms.get(tid, _extract_trial_histograms(trial))
        _atomic_write_json(
            tdir / "histograms.json",
            {
                "schema_version": SCHEMA_VERSION,
                "spec": HISTOGRAM_SPEC_V1,
                "trial_id": tid,
                "series": t_hist,
            },
        )
        all_histograms["trials"][tid] = t_hist

    root_trial = {
        "schema_version": SCHEMA_VERSION,
        "run_id": manifest_out["run_id"],
        "scenario": manifest_out["scenario"],
        "trial_count": len(trials),
        "verdict": overall_verdict,
        "disconnect_check": disc_record,
        "trials": trials,
    }
    _atomic_write_json(output_dir / "trial.json", root_trial)
    _atomic_write_text(
        output_dir / "timeline.ndjson",
        ("\n".join(all_timeline_rows) + "\n") if all_timeline_rows else "",
    )
    _atomic_write_json(output_dir / "histograms.json", all_histograms)

    summary_md = render_summary_markdown(
        manifest_out, trials, overall_verdict, disconnect_check=disc_record
    )
    _atomic_write_text(output_dir / "summary.md", summary_md)
    return root_trial


def _extract_trial_histograms(trial: dict[str, Any]) -> dict[str, Any]:
    series: dict[str, Any] = {}
    if trial.get("streaming"):
        s = trial["streaming"]
        if s.get("added_ttft_ms"):
            series["added_ttft_ms"] = {"source": "go_engine", "summary": s["added_ttft_ms"]}
        if s.get("itl_ms"):
            series["itl_ms"] = {"source": "go_engine", "summary": s["itl_ms"]}
        if s.get("per_stream_max_stall_ms"):
            series["per_stream_max_stall_ms"] = {
                "source": "go_engine",
                "summary": s["per_stream_max_stall_ms"],
            }
    if trial.get("short"):
        s = trial["short"]
        for key in ("e2e_ms", "added_ms", "scheduler_ms"):
            if s.get(key):
                series[key] = {"source": "go_engine", "summary": s[key]}
    for worker in trial.get("workers") or []:
        wid = worker.get("worker_id", "w0")
        if worker.get("event_loop_lag_ms"):
            entry: dict[str, Any] = {
                "source": "gateway_telemetry",
                "summary": worker["event_loop_lag_ms"],
            }
            if isinstance(worker.get("event_loop_lag_histogram"), dict):
                entry["histogram"] = worker["event_loop_lag_histogram"]
            series[f"{wid}.event_loop_lag_ms"] = entry
    cluster = trial.get("cluster")
    if isinstance(cluster, dict):
        if cluster.get("merged_event_loop_lag_ms"):
            c_entry: dict[str, Any] = {
                "source": "cluster_merged_histogram",
                "summary": cluster["merged_event_loop_lag_ms"],
            }
            c_hists = cluster.get("histograms") or {}
            if isinstance(c_hists.get("event_loop_lag_ms"), dict):
                c_entry["histogram"] = c_hists["event_loop_lag_ms"]
            series["cluster.event_loop_lag_ms"] = c_entry
        for k in ("acquire_wait_ms", "hold_time_ms", "sql_exec_ms"):
            c_hists = cluster.get("histograms") or {}
            merged_pt = (cluster.get("merged_request_pool_timings") or {}).get(k)
            if merged_pt:
                p_entry: dict[str, Any] = {
                    "source": "cluster_merged_histogram",
                    "summary": merged_pt,
                }
                if isinstance(c_hists.get(f"request_pool_{k}"), dict):
                    p_entry["histogram"] = c_hists[f"request_pool_{k}"]
                series[f"cluster.request_pool.{k}"] = p_entry
    return series


def load_run_bundle(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load and validate a versioned report directory for inspection or comparison."""
    required = ("manifest.json", "trial.json", "timeline.ndjson", "histograms.json", "summary.md")
    missing = [name for name in required if not (run_dir / name).is_file()]
    if missing:
        raise ValueError(f"incomplete report directory {run_dir}: missing {', '.join(missing)}")
    try:
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        trial_doc = json.loads((run_dir / "trial.json").read_text(encoding="utf-8"))
        hist_doc = json.loads((run_dir / "histograms.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"corrupt or truncated report JSON in {run_dir}: {exc}") from exc

    for name, doc in (
        ("manifest.json", manifest),
        ("trial.json", trial_doc),
        ("histograms.json", hist_doc),
    ):
        if not isinstance(doc, dict):
            raise ValueError(f"{name} in {run_dir} must be a JSON object")
        if doc.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(
                f"unsupported schema_version in {run_dir}/{name}: "
                f"{doc.get('schema_version')!r} (expected {SCHEMA_VERSION})"
            )
    if "trials" not in trial_doc or not isinstance(trial_doc["trials"], list):
        raise ValueError(f"trial.json in {run_dir} is missing a 'trials' list")
    return manifest, trial_doc
