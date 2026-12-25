"""Report weekly CI trends from downloaded ci-metrics.json files, offline."""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ops.ci.summarize_actions_run import (
    DECIDED,
    EVENTS,
    FAILURES,
    VERSION,
    MetricsError,
    _nearest_rank,
    timing_summary,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

Attempts = dict[int, dict[str, Any]]


def _check_time(value: Any, field: str, path: Path) -> None:
    if value is not None and (
        type(value) not in (int, float) or not math.isfinite(value) or value < 0
    ):
        raise MetricsError(f"{path}: invalid {field}")


def _load(path: Path) -> dict[str, Any]:
    report = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("version") != VERSION:
        raise MetricsError(f"{path}: expected version {VERSION} CI metrics")
    run_id, attempt = report.get("run_id"), report.get("run_attempt")
    if (
        not isinstance(run_id, str)
        or not run_id.isascii()
        or not run_id.isdecimal()
        or type(attempt) is not int
        or attempt < 1
        or report.get("event") not in EVENTS
        or not isinstance(report.get("jobs"), list)
    ):
        raise MetricsError(f"{path}: invalid run metadata")
    _check_time(report.get("wall_seconds"), "wall_seconds", path)
    for job in report["jobs"]:
        for field in ("queue_seconds", "duration_seconds"):
            _check_time(job[field], field, path)
    return report


def _read_runs(paths: Sequence[Path]) -> dict[str, Attempts]:
    runs: dict[str, Attempts] = defaultdict(dict)
    for root in paths:
        for path in root.rglob("ci-metrics.json") if root.is_dir() else [root]:
            report = _load(path)
            run_id, attempt = report["run_id"], report["run_attempt"]
            attempts = runs[run_id]
            if attempts:
                # GitHub can return the retry's own created_at for the same run ID.
                previous = attempts[min(attempts)]
                if any(
                    report[field] != previous[field]
                    for field in ("repository", "event", "head_sha")
                ):
                    raise MetricsError(f"{path}: inconsistent metadata for run {run_id}")
            if attempts.setdefault(attempt, report) != report:
                raise MetricsError(f"{path}: conflicting copies of run {run_id} attempt {attempt}")
    if not runs:
        raise MetricsError("no ci-metrics.json files found")
    return runs


def _ratio(numerator: int, denominator: int) -> str:
    return f"{numerator}/{denominator}" if denominator else "—"


def _timing(stats: dict[str, Any], field: str, count: int) -> str:
    if not count:
        return "—"
    return f"{stats[field + '_p50_seconds']:.1f}s / {stats[field + '_p95_seconds']:.1f}s ({count})"


def render_trends(paths: Sequence[Path]) -> str:
    """Summarize downloaded reports without API access."""
    return summarize_weeks(_read_runs(paths))


def summarize_weeks(observed: dict[str, Attempts]) -> str:
    """Use first attempts for latency; a failed-jobs-only rerun isn't another full CI run."""
    groups: dict[tuple[str, str], list[Attempts]] = defaultdict(list)
    for attempts in observed.values():
        # A rerun can cross a UTC week. File system order is not attempt order.
        run = attempts[min(attempts)]
        created = datetime.fromisoformat(run["run_created_at"])
        if created.tzinfo is None:
            raise MetricsError("run_created_at lacks a time zone")
        week = created.astimezone(UTC).strftime("%G-W%V")
        groups[run["event"], week].append(attempts)

    lines = [
        "| Event | UTC week | Attempts (cancelled) | CI P50/P95 (n) | Queue P50/P95 (n) | Job P50/P95 (n) | Failed first | Retried | Recovered |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    recovered: list[str] = []
    for (event, week), runs in sorted(groups.items()):
        all_attempts = [run for attempts in runs for run in attempts.values()]
        cancelled = sum(run["conclusion"] == "cancelled" for run in all_attempts)
        first = [
            run for run in all_attempts if run["run_attempt"] == 1 and run["conclusion"] in DECIDED
        ]
        stats = timing_summary([job for run in first for job in run["jobs"]])
        walls = [
            run["wall_seconds"]
            for run in first
            if run["conclusion"] == "success" and run.get("wall_seconds") is not None
        ]
        latency = (
            f"{_nearest_rank(walls, 0.5):.1f}s / {_nearest_rank(walls, 0.95):.1f}s ({len(walls)})"
            if walls
            else "—"
        )
        failed = retried = passed = 0
        for attempts in runs:
            if 1 not in attempts or attempts[1]["conclusion"] not in FAILURES:
                continue
            failed += 1
            later = {n: run["conclusion"] for n, run in attempts.items() if n > 1}
            if not any(result in DECIDED for result in later.values()):
                continue
            retried += 1
            successes = [n for n, result in later.items() if result == "success"]
            if successes:
                passed += 1
                recovered.append(f"{attempts[1]['run_id']} (1 → {min(successes)})")
        lines.append(
            f"| {event} | {week} | {len(all_attempts)} ({cancelled}) | {latency} | "
            f"{_timing(stats, 'queue', stats['queued_job_count'])} | "
            f"{_timing(stats, 'duration', stats['measured_job_count'])} | "
            f"{_ratio(failed, len(first))} | {_ratio(retried, failed)} | {_ratio(passed, retried)} |"
        )
    lines.extend(
        [
            "",
            "CI time is creation to last job for successful first attempts. Queue and job "
            "timings pool first-attempt jobs. Failures include failure, timed_out and startup_failure.",
            "Failed first / decided first attempts; retried / failed first; recovered / retried. "
            "Only success or failure outcomes count as decided.",
            "Flake candidates, not confirmed flaky (run and attempts): "
            + (", ".join(sorted(recovered)) or "none"),
        ]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Print a Markdown report without contacting GitHub."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path, help="metrics files or download directories")
    args = parser.parse_args(argv)
    try:
        print(render_trends(args.paths))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
