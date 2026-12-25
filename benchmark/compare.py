"""Compare two versioned benchmark report directories with strict comparability checks."""

from __future__ import annotations

import argparse
import json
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
    ("router", ("run_spec", "routing", "router")),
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
    ("cpu_shared", ("cpu_allocation", "shared")),
    ("cpu_active_roles", ("cpu_allocation", "active_roles")),
    ("os_system", ("environment", "os_system")),
    ("machine", ("environment", "machine")),
    ("cpu_count", ("environment", "cpu_count")),
    ("python_version", ("environment", "python_version")),
    ("runtime.event_loop_class", ("runtime", "event_loop_class")),
    ("runtime.configured_http", ("runtime", "configured_http")),
    ("runtime.gc_enabled", ("runtime", "gc_enabled")),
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


def _trial_cluster_cpu_percent(trial: dict[str, Any]) -> float:
    cluster = trial.get("cluster")
    if isinstance(cluster, dict) and isinstance(cluster.get("cluster_cpu_percent"), (int, float)):
        return float(cluster["cluster_cpu_percent"])
    workers = trial.get("workers") or []
    return float(sum(float(w.get("cpu_percent", 0.0)) for w in workers if isinstance(w, dict)))


def _group_trials_by_key(trials: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for trial in trials:
        key_obj = trial.get("key") or {}
        if "concurrency" in key_obj:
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
            metrics["added_ttft_p99_ms"] = _diff_metric(
                [float(t["streaming"]["added_ttft_ms"]["p99"]) for t in bt],
                [float(t["streaming"]["added_ttft_ms"]["p99"]) for t in ct],
                direction="lower_is_better",
                unit="ms",
            )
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
        metrics["cpu_percent"] = _diff_metric(
            [_trial_cluster_cpu_percent(t) for t in bt],
            [_trial_cluster_cpu_percent(t) for t in ct],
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
        throughput_metric = (
            "delivered_frames_per_sec" if scenario == "streaming" else "complete_rps"
        )
        eff_by_key: dict[str, float | None] = {}
        for pair in pairs:
            m = pair["metrics"].get(throughput_metric) or {}
            bm = (m.get("base") or {}).get("median")
            cm = (m.get("candidate") or {}).get("median")
            if isinstance(bm, (int, float)) and bm > 0 and isinstance(cm, (int, float)):
                eff_by_key[pair["key"]] = round(cm / (scale_factor * bm), 4)
            else:
                eff_by_key[pair["key"]] = None
        scaling_summary = {
            "base_workers": base_w,
            "candidate_workers": cand_w,
            "throughput_metric": throughput_metric,
            "efficiency_by_key": eff_by_key,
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
