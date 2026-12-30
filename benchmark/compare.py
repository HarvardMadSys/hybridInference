"""Compare two versioned benchmark report directories with strict comparability checks."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

from benchmark.common.report import load_run_bundle

_COMPARABILITY_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("schema_version", ("schema_version",)),
    ("scenario", ("scenario",)),
    ("git.commit", ("git", "commit")),
    ("protocol", ("run_spec", "traffic", "protocol")),
    ("input_profile", ("run_spec", "traffic", "input_profile")),
    ("router", ("run_spec", "routing", "router")),
    ("routing.profile", ("run_spec", "routing", "profile")),
    ("routing.routewise_candidates", ("run_spec", "routing", "routewise_candidates")),
    ("routing.routewise_hedge", ("run_spec", "routing", "routewise_hedge")),
    ("routing.nimbus_mode", ("run_spec", "routing", "nimbus_mode")),
    ("routing.nimbus_cloud", ("run_spec", "routing", "nimbus_cloud")),
    ("routing.frames_per_flush", ("run_spec", "routing", "frames_per_flush")),
    ("routing.profile_cpu", ("run_spec", "routing", "profile_cpu")),
    ("workers", ("run_spec", "deployment", "workers")),
    ("topology", ("run_spec", "deployment", "topology")),
    ("loop", ("run_spec", "deployment", "loop")),
    ("http", ("run_spec", "deployment", "http")),
    ("disable_gc", ("run_spec", "deployment", "disable_gc")),
    ("request_pool", ("run_spec", "deployment", "request_pool")),
    ("db_mode", ("run_spec", "data", "db_mode")),
    ("accounting_mode", ("run_spec", "data", "accounting_mode")),
    ("store_full_content", ("run_spec", "data", "store_full_content")),
    ("accounts", ("run_spec", "data", "accounts")),
    ("single_project", ("run_spec", "data", "single_project")),
    ("prefill_rows", ("run_spec", "data", "prefill_rows")),
    ("analytics", ("run_spec", "data", "analytics")),
    ("price_per_million", ("run_spec", "data", "price_per_million")),
    ("request_probe", ("run_spec", "observability", "request_probe")),
    ("check_mode", ("run_spec", "experiment", "check_mode")),
    ("warm_sec", ("run_spec", "experiment", "warm_sec")),
    ("ramp_sec", ("run_spec", "experiment", "ramp_sec")),
    ("duration_sec", ("run_spec", "experiment", "duration_sec")),
    ("window_tolerance_pct", ("run_spec", "experiment", "window_tolerance_pct")),
    ("ttft_p99_budget_ms", ("run_spec", "experiment", "ttft_p99_budget_ms")),
    ("error_rate_budget", ("run_spec", "experiment", "error_rate_budget")),
    ("slo_ms", ("run_spec", "traffic", "slo_ms")),
    ("in_flight_limit", ("run_spec", "traffic", "in_flight_limit")),
    ("prompt_bytes", ("run_spec", "traffic", "prompt_bytes")),
    ("frames", ("run_spec", "traffic", "frames")),
    ("ttft_ms", ("run_spec", "traffic", "ttft_ms")),
    ("frame_interval_ms", ("run_spec", "traffic", "frame_interval_ms")),
    ("mixed", ("run_spec", "traffic", "mixed")),
    ("cpu_shared", ("cpu_allocation", "shared")),
    ("cpu_active_roles", ("cpu_allocation", "active_roles")),
    ("os_system", ("environment", "os_system")),
    ("machine", ("environment", "machine")),
    ("cpu_count", ("environment", "cpu_count")),
    ("python_version", ("environment", "python_version")),
    ("runtime.event_loop_class", ("runtime", "event_loop_class")),
    ("runtime.configured_http", ("runtime", "configured_http")),
    ("runtime.gc_enabled", ("runtime", "gc_enabled")),
    (
        "runtime.upstream_concurrency_initial_limit",
        ("runtime", "upstream_concurrency_initial_limit"),
    ),
    (
        "runtime.upstream_concurrency_max_limit",
        ("runtime", "upstream_concurrency_max_limit"),
    ),
    ("runtime.gc_freeze_env", ("runtime", "gc_freeze_env")),
    ("runtime.gc_thresholds_env", ("runtime", "gc_thresholds_env")),
    ("runtime.gc_thresholds", ("runtime", "gc_thresholds")),
    ("database.durability", ("database", "durability")),
    ("engine.source_matches", ("engine", "source_matches")),
    ("engine.current_source_sha256", ("engine", "current_source_sha256")),
    ("engine.built_source_sha256", ("engine", "built_source_sha256")),
    ("calibration_status", ("calibration_status",)),
    ("skip_direct", ("run_spec", "traffic", "skip_direct")),
)


def _dig(obj: dict[str, Any], path: tuple[str, ...]) -> Any:
    cur: Any = obj
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def _summary_stats(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"n": 0, "median": None, "min": None, "max": None}
    return {
        "n": len(values),
        "median": round(float(statistics.median(values)), 4),
        "min": round(float(min(values)), 4),
        "max": round(float(max(values)), 4),
    }


def _diff_metric(
    base_vals: list[float],
    cand_vals: list[float],
    *,
    direction: str,
    unit: str,
) -> dict[str, Any]:
    b_stat, c_stat = _summary_stats(base_vals), _summary_stats(cand_vals)
    b_med, c_med = b_stat["median"], c_stat["median"]
    if b_med is None or c_med is None:
        return {
            "direction": direction,
            "unit": unit,
            "base": b_stat,
            "candidate": c_stat,
            "abs_diff": None,
            "rel_diff_pct": None,
        }
    abs_diff = round(float(c_med) - float(b_med), 4)
    rel_diff_pct = round((abs_diff / float(b_med)) * 100.0, 2) if float(b_med) != 0.0 else None
    return {
        "direction": direction,
        "unit": unit,
        "base": b_stat,
        "candidate": c_stat,
        "abs_diff": abs_diff,
        "rel_diff_pct": rel_diff_pct,
    }


def _trial_cluster_cpu_percent(trial: dict[str, Any]) -> float | None:
    cluster = trial.get("cluster")
    if isinstance(cluster, dict) and isinstance(cluster.get("cluster_cpu_percent"), (int, float)):
        return float(cluster["cluster_cpu_percent"])
    workers = [
        float(w["cpu_percent"])
        for w in (trial.get("workers") or [])
        if isinstance(w, dict) and isinstance(w.get("cpu_percent"), (int, float))
    ]
    return float(sum(workers)) if workers else None


def _valid_paired_ttft_p99(trial: dict[str, Any]) -> float | None:
    """Return finite paired added_ttft_ms P99 for one trial, or None when unpaired/empty."""
    att = (trial.get("streaming") or {}).get("added_ttft_ms")
    if not isinstance(att, dict):
        return None
    if att.get("unpaired"):
        return None
    if "count" in att:
        cnt = att.get("count")
        if not isinstance(cnt, int) or isinstance(cnt, bool) or cnt <= 0:
            return None
    p99 = att.get("p99")
    if isinstance(p99, (int, float)) and not isinstance(p99, bool) and math.isfinite(float(p99)):
        return float(p99)
    return None


def _map_paired_ttft_p99(trials: list[dict[str, Any]], *, use_positional: bool) -> dict[int, float]:
    """Map repeat key (repeat_index or positional fallback) to valid added_ttft_ms P99."""
    mapped: dict[int, float] = {}
    for idx, trial in enumerate(trials):
        if use_positional:
            key = idx
        else:
            rep = trial.get("repeat_index")
            if not isinstance(rep, int) or isinstance(rep, bool):
                continue
            key = rep
        val = _valid_paired_ttft_p99(trial)
        if val is not None:
            mapped[key] = val
    return mapped


def _diff_paired_ttft(bt: list[dict[str, Any]], ct: list[dict[str, Any]]) -> dict[str, Any]:
    has_repeat_index = any(
        isinstance(t.get("repeat_index"), int) and not isinstance(t.get("repeat_index"), bool)
        for t in (*bt, *ct)
    )
    use_positional = not has_repeat_index
    b_map = _map_paired_ttft_p99(bt, use_positional=use_positional)
    c_map = _map_paired_ttft_p99(ct, use_positional=use_positional)
    common = sorted(b_map.keys() & c_map.keys())
    b_vals = [b_map[k] for k in common]
    c_vals = [c_map[k] for k in common]
    diff = _diff_metric(b_vals, c_vals, direction="lower_is_better", unit="ms")
    excluded_base = len(bt) - len(common)
    excluded_candidate = len(ct) - len(common)
    diff["excluded_base"] = excluded_base
    diff["excluded_candidate"] = excluded_candidate
    if not common:
        diff["unpaired"] = True
        diff["status"] = "unpaired"
    elif excluded_base > 0 or excluded_candidate > 0:
        diff["partially_unpaired"] = True
        diff["status"] = "partially_unpaired"
    return diff


def _group_trials_by_key(trials: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for trial in trials:
        key_obj = trial.get("key") or {}
        if "streams" in key_obj and "target_rps" in key_obj:
            pat = key_obj.get("long_pattern", "smooth")
            role = key_obj.get("role", "mixed")
            cid = key_obj.get("case_id")
            if cid:
                label = f"{cid},C={key_obj['streams']},R={key_obj['target_rps']},{pat}"
            else:
                label = f"C={key_obj['streams']},R={key_obj['target_rps']},{pat},{role}"
        elif "concurrency" in key_obj:
            label = f"C={key_obj['concurrency']}"
        elif "target_rps" in key_obj:
            label = f"RPS={key_obj['target_rps']}"
        else:
            label = str(trial.get("trial_id", "unknown"))
        grouped.setdefault(label, []).append(trial)
    return grouped


def compare_runs(
    base_dir: Path,
    candidate_dir: Path,
    *,
    allow_diff: set[str] | frozenset[str] = frozenset({"git.commit"}),
) -> dict[str, Any]:
    """Compare two benchmark report bundles, rejecting incompatible configurations."""
    base_manifest, base_trials_doc = load_run_bundle(base_dir)
    cand_manifest, cand_trials_doc = load_run_bundle(candidate_dir)

    mismatches: list[dict[str, Any]] = []
    for name, path in _COMPARABILITY_FIELDS:
        if name in allow_diff:
            continue
        bv, cv = _dig(base_manifest, path), _dig(cand_manifest, path)
        if bv != cv:
            mismatches.append({"field": name, "base": bv, "candidate": cv})

    if not base_trials_doc.get("verdict", {}).get("valid", False):
        mismatches.append(
            {
                "field": "base.verdict.valid",
                "base": False,
                "candidate": cand_trials_doc.get("verdict", {}).get("valid", False),
            }
        )
    if not cand_trials_doc.get("verdict", {}).get("valid", False):
        mismatches.append(
            {
                "field": "candidate.verdict.valid",
                "base": base_trials_doc.get("verdict", {}).get("valid", False),
                "candidate": False,
            }
        )
    for side, tdoc in (("base", base_trials_doc), ("candidate", cand_trials_doc)):
        v_obj = tdoc.get("verdict") if isinstance(tdoc.get("verdict"), dict) else {}
        if "routing_verified" in v_obj and v_obj.get("routing_verified") is not True:
            mismatches.append(
                {
                    "field": f"{side}.verdict.routing_verified",
                    "base": (base_trials_doc.get("verdict") or {}).get("routing_verified"),
                    "candidate": (cand_trials_doc.get("verdict") or {}).get("routing_verified"),
                }
            )
    for side, mf in (("base", base_manifest), ("candidate", cand_manifest)):
        rt = mf.get("runtime") if isinstance(mf.get("runtime"), dict) else {}
        if rt.get("abort_reason") or rt.get("aborted_remaining_trials"):
            mismatches.append(
                {
                    "field": f"{side}.runtime.abort_reason",
                    "base": (base_manifest.get("runtime") or {}).get("abort_reason"),
                    "candidate": (cand_manifest.get("runtime") or {}).get("abort_reason"),
                }
            )

    if mismatches:
        return {
            "schema_version": 1,
            "compatible": False,
            "allow_diff": sorted(allow_diff),
            "mismatches": mismatches,
            "pairs": [],
        }

    scenario = base_manifest["scenario"]
    base_groups = _group_trials_by_key(base_trials_doc["trials"])
    cand_groups = _group_trials_by_key(cand_trials_doc["trials"])
    if scenario == "mixed" and sorted(base_groups) != sorted(cand_groups):
        return {
            "schema_version": 1,
            "compatible": False,
            "allow_diff": sorted(allow_diff),
            "mismatches": [
                {
                    "field": "workload_keys",
                    "base": sorted(base_groups),
                    "candidate": sorted(cand_groups),
                }
            ],
            "pairs": [],
        }
    common_keys = [k for k in base_groups if k in cand_groups]
    if not common_keys:
        return {
            "schema_version": 1,
            "compatible": False,
            "allow_diff": sorted(allow_diff),
            "mismatches": [
                {
                    "field": "workload_keys",
                    "base": sorted(base_groups),
                    "candidate": sorted(cand_groups),
                }
            ],
            "pairs": [],
        }

    pairs: list[dict[str, Any]] = []
    for key in common_keys:
        bt, ct = base_groups[key], cand_groups[key]
        metrics: dict[str, Any] = {}
        if scenario == "streaming":
            metrics["delivered_frames_per_sec"] = _diff_metric(
                [float(t["streaming"]["delivered_frames_per_sec"]) for t in bt],
                [float(t["streaming"]["delivered_frames_per_sec"]) for t in ct],
                direction="higher_is_better",
                unit="fps",
            )
            metrics["added_ttft_p99_ms"] = _diff_paired_ttft(bt, ct)
            metrics["itl_p99_ms"] = _diff_metric(
                [float(t["streaming"]["itl_ms"]["p99"]) for t in bt],
                [float(t["streaming"]["itl_ms"]["p99"]) for t in ct],
                direction="lower_is_better",
                unit="ms",
            )
        elif scenario == "throughput":
            metrics["complete_rps"] = _diff_metric(
                [float(t["short"]["complete_rps"]) for t in bt],
                [float(t["short"]["complete_rps"]) for t in ct],
                direction="higher_is_better",
                unit="rps",
            )
            metrics["goodput"] = _diff_metric(
                [float(t["short"]["goodput"]) for t in bt],
                [float(t["short"]["goodput"]) for t in ct],
                direction="higher_is_better",
                unit="rps",
            )
            metrics["e2e_p99_ms"] = _diff_metric(
                [
                    float(t["short"]["e2e_ms"]["p99"])
                    for t in bt
                    if t["short"]["e2e_ms"].get("p99") is not None
                ],
                [
                    float(t["short"]["e2e_ms"]["p99"])
                    for t in ct
                    if t["short"]["e2e_ms"].get("p99") is not None
                ],
                direction="lower_is_better",
                unit="ms",
            )
        elif scenario == "mixed":
            if any((t.get("streaming") or {}).get("active") for t in bt):
                metrics["long_delivered_frames_per_sec"] = _diff_metric(
                    [float(t["streaming"]["delivered_frames_per_sec"]) for t in bt],
                    [float(t["streaming"]["delivered_frames_per_sec"]) for t in ct],
                    direction="higher_is_better",
                    unit="fps",
                )
                metrics["long_added_ttft_p99_ms"] = _diff_paired_ttft(bt, ct)
                metrics["long_itl_p99_ms"] = _diff_metric(
                    [float(t["streaming"]["itl_ms"]["p99"]) for t in bt],
                    [float(t["streaming"]["itl_ms"]["p99"]) for t in ct],
                    direction="lower_is_better",
                    unit="ms",
                )
                metrics["long_max_silence_ms"] = _diff_metric(
                    [
                        float(t["streaming"]["max_silence_ms"])
                        for t in bt
                        if t["streaming"].get("max_silence_ms") is not None
                    ],
                    [
                        float(t["streaming"]["max_silence_ms"])
                        for t in ct
                        if t["streaming"].get("max_silence_ms") is not None
                    ],
                    direction="lower_is_better",
                    unit="ms",
                )
            if any((t.get("short") or {}).get("active") for t in bt):
                metrics["short_complete_rps"] = _diff_metric(
                    [float(t["short"]["complete_rps"]) for t in bt],
                    [float(t["short"]["complete_rps"]) for t in ct],
                    direction="higher_is_better",
                    unit="rps",
                )
                metrics["short_goodput"] = _diff_metric(
                    [float(t["short"]["goodput"]) for t in bt],
                    [float(t["short"]["goodput"]) for t in ct],
                    direction="higher_is_better",
                    unit="rps",
                )
                metrics["short_e2e_p99_ms"] = _diff_metric(
                    [
                        float(t["short"]["e2e_ms"]["p99"])
                        for t in bt
                        if (t["short"].get("e2e_ms") or {}).get("p99") is not None
                    ],
                    [
                        float(t["short"]["e2e_ms"]["p99"])
                        for t in ct
                        if (t["short"].get("e2e_ms") or {}).get("p99") is not None
                    ],
                    direction="lower_is_better",
                    unit="ms",
                )
        metrics["cpu_percent"] = _diff_metric(
            [v for t in bt if (v := _trial_cluster_cpu_percent(t)) is not None],
            [v for t in ct if (v := _trial_cluster_cpu_percent(t)) is not None],
            direction="lower_is_better",
            unit="pp",
        )
        metrics["steady_rss_peak_mb"] = _diff_metric(
            [
                float(t["memory"]["steady_rss_peak_mb"])
                for t in bt
                if (t.get("memory") or {}).get("steady_rss_peak_mb") is not None
            ],
            [
                float(t["memory"]["steady_rss_peak_mb"])
                for t in ct
                if (t.get("memory") or {}).get("steady_rss_peak_mb") is not None
            ],
            direction="lower_is_better",
            unit="MiB",
        )
        metrics["incremental_rss_per_active_stream_kb"] = _diff_metric(
            [
                float(t["memory"]["incremental_rss_per_active_stream_kb"])
                for t in bt
                if (t.get("memory") or {}).get("incremental_rss_per_active_stream_kb") is not None
            ],
            [
                float(t["memory"]["incremental_rss_per_active_stream_kb"])
                for t in ct
                if (t.get("memory") or {}).get("incremental_rss_per_active_stream_kb") is not None
            ],
            direction="lower_is_better",
            unit="KiB/stream",
        )
        pairs.append({"key": key, "base_n": len(bt), "candidate_n": len(ct), "metrics": metrics})

    base_w = _dig(base_manifest, ("run_spec", "deployment", "workers")) or 1
    cand_w = _dig(cand_manifest, ("run_spec", "deployment", "workers")) or 1
    scaling_summary: dict[str, Any] | None = None
    if isinstance(base_w, int) and isinstance(cand_w, int) and base_w > 0 and cand_w != base_w:
        scale_factor = cand_w / base_w
        # A mixed workload runs short requests, long streams or both.
        candidates = {
            "streaming": ["delivered_frames_per_sec"],
            "mixed": ["short_complete_rps", "long_delivered_frames_per_sec"],
        }.get(scenario, ["complete_rps"])
        ratios: dict[str, dict[str, float | None]] = {}
        for metric in candidates:
            for pair in pairs:
                if metric not in pair["metrics"]:
                    continue
                m = pair["metrics"][metric]
                bm, cm = m["base"]["median"], m["candidate"]["median"]
                ratios.setdefault(metric, {})[pair["key"]] = (
                    round(cm / bm, 4) if bm and cm is not None else None
                )
        throughput_metric = next(iter(ratios), candidates[0])
        fixed_ratio_by_key = {
            pair["key"]: ratios.get(throughput_metric, {}).get(pair["key"]) for pair in pairs
        }

        # Sustainable capacity scaling efficiency requires BOTH sides to be calibrated, valid,
        # reconciled (accounted=True), pass contention/target checks, and exhibit a strictly
        # monotone stable rung sequence up to a ceiling followed by a cleanly failing higher rung
        # (never mixed pass/fail on the same rung, nor lower-rung failure + higher-rung pass).
        def _qualified_capacity_boundary(
            manifest_doc: dict[str, Any], trials_doc: dict[str, Any]
        ) -> tuple[float | None, str | None]:
            if manifest_doc.get("calibration_status") != "calibrated":
                return None, "uncalibrated_run"
            v_doc = trials_doc.get("verdict") or {}
            if not v_doc.get("valid"):
                return None, "invalid_run"
            if v_doc.get("accounted") is not True:
                return None, "unaccounted_run"
            if v_doc.get("contention_pass") is False:
                return None, "contention_failed"
            if v_doc.get("disconnect_pass") is False:
                return None, "disconnect_failed"
            trials_list = trials_doc.get("trials") or []
            rungs: dict[float, list[dict[str, Any]]] = {}
            for t_obj in trials_list:
                if scenario == "streaming":
                    rung_key = (t_obj.get("streaming") or {}).get("concurrency")
                else:
                    rung_key = (t_obj.get("short") or {}).get("target_rps")
                if not isinstance(rung_key, (int, float)) or isinstance(rung_key, bool):
                    return None, "missing_rung_key"
                rungs.setdefault(float(rung_key), []).append(t_obj)
            if not rungs:
                return None, "no_trials"

            highest_passing_cap: float | None = None
            highest_passing_repeats = 0
            saw_breach_after_pass = False
            saw_any_breach = False
            for rkey in sorted(rungs):
                rung_trials = rungs[rkey]
                pass_vals: list[float] = []
                fail_valid = 0
                invalid_cnt = 0
                for t_obj in rung_trials:
                    tv = t_obj.get("verdict") or {}
                    if not tv.get("valid"):
                        invalid_cnt += 1
                        continue
                    if tv.get("contention_pass") is False:
                        return None, "contention_failed"
                    # Successful drain does not prove the queue kept up during the window.
                    if tv.get("steady_queue_pass") is not True:
                        return None, (
                            "steady_queue_backlog"
                            if tv.get("steady_queue_pass") is False
                            else "missing_steady_queue_evidence"
                        )
                    trial_passed = (
                        tv.get("delivery_pass") is True
                        and tv.get("accounted") is True
                        and tv.get("target_pass") is not False
                    )
                    if trial_passed:
                        val = (
                            (t_obj.get("streaming") or {}).get("delivered_frames_per_sec")
                            if scenario == "streaming"
                            else (t_obj.get("short") or {}).get("complete_rps")
                        )
                        if not isinstance(val, (int, float)) or isinstance(val, bool):
                            return None, "missing_throughput_metric"
                        pass_vals.append(float(val))
                    else:
                        fail_valid += 1

                if invalid_cnt > 0:
                    return None, "invalid_trial_in_rung"
                if pass_vals and fail_valid > 0:
                    return None, "inconsistent_rung_pass_fail"
                if pass_vals:
                    if saw_any_breach:
                        return None, "non_monotone_capacity_rungs"
                    highest_passing_cap = float(statistics.median(pass_vals))
                    highest_passing_repeats = len(pass_vals)
                else:
                    saw_any_breach = True
                    if highest_passing_cap is not None:
                        saw_breach_after_pass = True

            if highest_passing_cap is None:
                return None, "no_passing_qualified_trial"
            if highest_passing_repeats < 3:
                return (
                    None,
                    f"insufficient_passing_repeats_for_capacity_boundary({highest_passing_repeats}<3)",
                )
            if not saw_breach_after_pass:
                return None, "no_higher_rung_capacity_breach"
            return round(highest_passing_cap, 4), None

        base_cap, base_cap_reason = _qualified_capacity_boundary(base_manifest, base_trials_doc)
        cand_cap, cand_cap_reason = _qualified_capacity_boundary(cand_manifest, cand_trials_doc)
        if base_cap is not None and base_cap > 0 and cand_cap is not None:
            sustained_eff: float | None = round(cand_cap / (scale_factor * base_cap), 4)
            cap_reason: str | None = None
            comp_kind = "qualified_sustainable_capacity_boundary"
        else:
            sustained_eff = None
            cap_reason = f"base:{base_cap_reason or 'ok'},candidate:{cand_cap_reason or 'ok'}"
            comp_kind = "fixed_workload_ratio_not_capacity_boundary"

        scaling_summary = {
            "comparison_kind": comp_kind,
            "base_workers": base_w,
            "candidate_workers": cand_w,
            "worker_scale_factor": round(scale_factor, 4),
            "throughput_metric": throughput_metric,
            "fixed_workload_throughput_ratio_by_key": fixed_ratio_by_key,
            "fixed_workload_throughput_ratios": ratios,
            "base_qualified_capacity": base_cap,
            "candidate_qualified_capacity": cand_cap,
            "sustainable_capacity_scaling_efficiency": sustained_eff,
            "capacity_boundary_unavailable_reason": cap_reason,
        }

    return {
        "schema_version": 1,
        "compatible": True,
        "scenario": scenario,
        "base_run_id": base_manifest.get("run_id"),
        "candidate_run_id": cand_manifest.get("run_id"),
        "base_commit": _dig(base_manifest, ("git", "commit")),
        "candidate_commit": _dig(cand_manifest, ("git", "commit")),
        "allow_diff": sorted(allow_diff),
        "mismatches": [],
        "pairs": pairs,
        "scaling": scaling_summary,
    }


def format_comparison_markdown(result: dict[str, Any]) -> str:
    """Format a comparison result dictionary as readable Markdown."""
    if not result["compatible"]:
        lines = [
            "### Benchmark Comparison Rejected (Incompatible Runs)",
            "",
            "| Field | Base | Candidate |",
            "|---|---|---|",
        ]
        for mm in result["mismatches"]:
            lines.append(f"| `{mm['field']}` | `{mm['base']}` | `{mm['candidate']}` |")
        lines.extend(
            [
                "",
                "Pass `--allow-diff <field1,field2>` only for intentionally varied dimensions.",
            ]
        )
        return "\n".join(lines) + "\n"

    lines = [
        f"### Benchmark Comparison (`{result['scenario']}`: `{result['base_commit']}` vs `{result['candidate_commit']}`)",
        "",
        "*(Descriptive summary only; small repeat counts do not imply statistical significance.)*",
        "",
        "| Workload | Metric (Direction) | Base med (min..max) | Cand med (min..max) | Abs Diff | Rel Diff |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for pair in result["pairs"]:
        for mname, m in pair["metrics"].items():
            b, c = m["base"], m["candidate"]
            if b["median"] is None and c["median"] is None:
                continue
            b_str = f"{b['median']} ({b['min']}..{b['max']})" if b["median"] is not None else "null"
            c_str = f"{c['median']} ({c['min']}..{c['max']})" if c["median"] is not None else "null"
            abs_str = f"{m['abs_diff']:+} {m['unit']}" if m["abs_diff"] is not None else "n/a"
            rel_str = f"{m['rel_diff_pct']:+}%" if m["rel_diff_pct"] is not None else "n/a"
            lines.append(
                f"| `{pair['key']}` | `{mname}` ({m['direction']}) | {b_str} | {c_str} | {abs_str} | {rel_str} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m benchmark.compare <base> <candidate>``."""
    p = argparse.ArgumentParser(description="Compare two versioned HybridInference benchmark runs")
    p.add_argument("base", type=Path, help="Base run report directory")
    p.add_argument("candidate", type=Path, help="Candidate run report directory")
    p.add_argument(
        "--allow-diff",
        default="git.commit",
        help="Comma-separated manifest fields explicitly allowed to differ (default: git.commit)",
    )
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = p.parse_args(argv)

    allow = {x.strip() for x in args.allow_diff.split(",") if x.strip()}
    try:
        res = compare_runs(args.base, args.candidate, allow_diff=allow)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(res, indent=2))
    else:
        print(format_comparison_markdown(res), end="")
    return 0 if res["compatible"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
