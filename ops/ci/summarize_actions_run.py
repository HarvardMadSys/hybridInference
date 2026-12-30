#!/usr/bin/env python3
"""Summarize one completed CI attempt from a workflow_run event and its jobs API JSON."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

VERSION = 2
EVENTS = ("push", "pull_request")
FAILURES = frozenset({"failure", "timed_out", "startup_failure"})
DECIDED = FAILURES | {"success"}


class MetricsError(ValueError):
    """Raised when an Actions jobs payload cannot produce trustworthy metrics."""


@dataclass(frozen=True)
class JobMetric:
    """Actions metadata only: never the job's logs, environment or artifacts."""

    job_id: int | None
    name: str
    status: str | None
    conclusion: str | None
    carried_over: bool
    failed_steps: list[dict[str, Any]] | None
    runner_id: int | None
    runner_name: str | None
    runner_group_name: str | None
    labels: list[str]
    queue_seconds: float | None
    run_wait_seconds: float | None
    duration_seconds: float | None


@dataclass(frozen=True)
class JobAnomaly:
    """A job whose timestamps the Actions API reported inconsistently."""

    job: str
    issue: str


def _parse_timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise MetricsError(f"{field} must be a non-empty timestamp")
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise MetricsError(f"{field} is not a valid ISO timestamp") from exc
    if timestamp.tzinfo is None:
        raise MetricsError(f"{field} lacks a time zone")
    return timestamp


def _optional_timestamp(
    value: Any,
    field: str,
    job_name: str,
    anomalies: list[JobAnomaly],
) -> datetime | None:
    """Parse a job timestamp, recording an anomaly rather than raising on bad data."""
    if value is None or (isinstance(value, str) and not value):
        return None
    try:
        return _parse_timestamp(value, f"job {field}")
    except MetricsError as exc:
        anomalies.append(JobAnomaly(job=job_name, issue=str(exc)))
        return None


def _elapsed(
    start: datetime | None,
    end: datetime | None,
    label: str,
    job_name: str,
    anomalies: list[JobAnomaly],
) -> float | None:
    """Return a non-negative interval, clamping and recording out-of-order timestamps.

    The Actions API reports inverted timestamps for skipped jobs, matrix legs,
    reruns and cancelled-then-superseded runs. Those are reporting artifacts, not
    build failures, so the offending value is clamped to zero and annotated.
    """
    if start is None or end is None:
        return None
    seconds = (end - start).total_seconds()
    if seconds < 0:
        anomalies.append(
            JobAnomaly(
                job=job_name,
                issue=f"{label} was negative ({seconds:.1f}s); clamped to 0.0s",
            )
        )
        return 0.0
    return seconds


def _jobs_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Return the jobs a payload lists, checked against the ``total_count`` it gives.

    The jobs API gives ``total_count`` on every page: the number of jobs in
    the requested attempt. It must be a count, agree with the other
    pages and equal the jobs listed, so a page lost from the listing fails
    instead of undercounting the run.

    A run cancelled before any job started, as when a newer push supersedes it
    while it waits, lists none: there is nothing to summarize. Such a payload
    must say so with a ``total_count`` of 0 on every page.
    """
    pages = payload if isinstance(payload, list) else [payload]
    if not pages:
        raise MetricsError("Actions payload must contain a jobs array")
    jobs: list[dict[str, Any]] = []
    totals: set[int] = set()
    uncounted = False
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("jobs"), list):
            raise MetricsError("Actions payload must contain a jobs array")
        for job in page["jobs"]:
            if not isinstance(job, dict):
                raise MetricsError("Actions jobs entries must be objects")
            jobs.append(job)
        if "total_count" not in page:
            uncounted = True
            continue
        total = page["total_count"]
        # Not isinstance: a bool is an int, and False would read as 0.
        if type(total) is not int or total < 0:
            raise MetricsError(f"Actions payload total_count is not a count: {total!r}")
        totals.add(total)
    if len(totals) > 1:
        raise MetricsError(f"Actions payload pages disagree on total_count: {sorted(totals)}")
    for total in totals:
        if len(jobs) != total:
            raise MetricsError(
                f"Actions payload gives total_count {total} but lists {len(jobs)} jobs"
            )
    if not jobs and uncounted:
        raise MetricsError("Actions payload lists no jobs and a page gives no total_count")
    return jobs


def _nearest_rank(values: Sequence[float], percentile: float) -> float:
    if not values:
        raise MetricsError("cannot calculate a percentile from no values")
    if not 0 < percentile <= 1:
        raise MetricsError("percentile must be in the interval (0, 1]")
    ordered = sorted(values)
    return ordered[math.ceil(percentile * len(ordered)) - 1]


def timing_summary(jobs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Pool observations, not percentiles. Skips and cancellations aren't full jobs."""
    measured = [job for job in jobs if job["conclusion"] in DECIDED and not job.get("carried_over")]
    queue = [job["queue_seconds"] for job in measured if job["queue_seconds"] is not None]
    duration = [job["duration_seconds"] for job in measured if job["duration_seconds"] is not None]
    return {
        "job_count": len(jobs),
        "queued_job_count": len(queue),
        "measured_job_count": len(duration),
        "queue_p50_seconds": _nearest_rank(queue, 0.50) if queue else None,
        "queue_p95_seconds": _nearest_rank(queue, 0.95) if queue else None,
        "duration_p50_seconds": _nearest_rank(duration, 0.50) if duration else None,
        "duration_p95_seconds": _nearest_rank(duration, 0.95) if duration else None,
        "max_duration_seconds": max(duration, default=None),
    }


def _failed_steps(steps: Any) -> list[dict[str, Any]] | None:
    """A missing list is different from a list with no reported failure."""
    if steps is None:
        return None
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
        raise MetricsError("Actions job steps must be an array of objects")
    return [
        {field: step.get(field) for field in ("number", "name", "conclusion")}
        for step in steps
        if step.get("conclusion") in ("failure", "timed_out")
    ]


def summarize_jobs(payload: Any, run: dict[str, Any]) -> dict[str, Any]:
    """Build a versioned report using the event snapshot, never the latest run."""
    run_id, attempt = run.get("id"), run.get("run_attempt")
    if type(run_id) is not int or run_id < 1 or type(attempt) is not int or attempt < 1:
        raise MetricsError("workflow_run must identify a run and attempt")
    if run.get("event") not in EVENTS:
        raise MetricsError("expected a push or pull_request run")
    repository = (run.get("repository") or {}).get("full_name", "")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        raise MetricsError("expected a workflow_run repository")

    # The run and attempt endpoints can return different created_at values.
    # Rerun latency always starts at the attempt's own run_started_at.
    origin = _parse_timestamp(run.get("created_at"), "run_created_at")
    if attempt > 1:
        started_at = run.get("run_started_at")
        origin = _parse_timestamp(started_at, "run_started_at") if started_at else None
    metrics: list[JobMetric] = []
    anomalies: list[JobAnomaly] = []
    finishes: list[datetime] = []
    missing_finish = False
    seen_ids: set[int] = set()

    for job in _jobs_from_payload(payload):
        if job.get("run_id", run_id) != run_id or job.get("run_attempt", attempt) != attempt:
            raise MetricsError("Actions job belongs to a different run or attempt")
        if job.get("id") is not None:
            if job["id"] in seen_ids:
                raise MetricsError("duplicate Actions job in attempt")
            seen_ids.add(job["id"])
        name = job.get("name")
        if not isinstance(name, str) or not name:
            raise MetricsError("Actions job name must be a non-empty string")

        started = _optional_timestamp(job.get("started_at"), "started_at", name, anomalies)
        completed = _optional_timestamp(job.get("completed_at"), "completed_at", name, anomalies)
        created = _optional_timestamp(job.get("created_at"), "created_at", name, anomalies)
        # A "rerun failed jobs" response also includes successful jobs copied
        # from an earlier attempt, with a new job id but their original times.
        carried = (
            attempt > 1 and origin is not None and completed is not None and completed < origin
        )
        if carried:
            created = started = completed = None
        elif attempt > 1 and origin and created and created < origin:
            anomalies.append(JobAnomaly(name, "created_at predates this attempt; queue unknown"))
            created = None
        conclusion = job.get("conclusion")
        if conclusion != "skipped" and not carried:
            if completed is None:
                missing_finish = True
            else:
                finishes.append(completed)
        if started is None and completed is not None and conclusion not in ("skipped", "cancelled"):
            anomalies.append(
                JobAnomaly(job=name, issue="completed_at without a started_at; duration unknown")
            )

        metrics.append(
            JobMetric(
                job_id=job.get("id"),
                name=name,
                status=job.get("status"),
                conclusion=conclusion,
                carried_over=carried,
                failed_steps=_failed_steps(job.get("steps")),
                runner_id=job.get("runner_id"),
                runner_name=job.get("runner_name"),
                runner_group_name=job.get("runner_group_name"),
                labels=job.get("labels") or [],
                queue_seconds=_elapsed(created, started, "queue time", name, anomalies),
                run_wait_seconds=_elapsed(
                    origin, started, "time from attempt start", name, anomalies
                ),
                duration_seconds=_elapsed(started, completed, "duration", name, anomalies),
            )
        )

    # The run's updated_at changes even months later. CI latency includes queueing
    # and dependencies; summing overlapping jobs or using the longest job loses it.
    end = max(finishes) if finishes and not missing_finish else None
    wall = (end - origin).total_seconds() if origin and end and end >= origin else None
    jobs = [asdict(metric) for metric in sorted(metrics, key=lambda item: item.name)]
    return {
        "version": VERSION,
        "repository": repository,
        "run_id": str(run_id),
        "run_attempt": attempt,
        "run_url": f"https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt}",
        "run_created_at": run["created_at"],
        "run_started_at": run.get("run_started_at"),
        "wall_seconds": wall,
        "updated_at": run.get("updated_at"),
        "event": run["event"],
        "status": run.get("status"),
        "conclusion": run.get("conclusion"),
        "head_sha": run.get("head_sha"),
        "head_branch": run.get("head_branch"),
        "pull_requests": [
            pr["number"] for pr in run.get("pull_requests") or [] if type(pr.get("number")) is int
        ],
        "summary": timing_summary(jobs),
        "jobs": jobs,
        "anomalies": [
            asdict(anomaly)
            for anomaly in sorted(anomalies, key=lambda item: (item.job, item.issue))
        ],
    }


def _text(value: str | None) -> str:
    """Keep PR-controlled text on one line and inert in GFM tables and runner logs."""
    text = " ".join((value or "").split())[:160]
    return (
        "".join(
            char if char.isalnum() or char in " -()," else f"&#{ord(char)};"
            for char in text
            if char.isprintable()
        )
        or "—"
    )


def render_markdown(report: dict[str, Any]) -> str:
    """Render a compact GitHub job-summary table."""
    summary = report["summary"]
    anomalies = report.get("anomalies") or []
    flagged = {anomaly["job"] for anomaly in anomalies}
    source = report["event"] + "".join(f" #{number}" for number in report["pull_requests"])
    lines = [
        "## CI timing",
        "",
        f"[Run {report['run_id']} · attempt {report['run_attempt']}]({report['run_url']}) · "
        f"{source} · {_text(report['conclusion'])} · {_text(report['head_branch'])} "
        f"({_text((report['head_sha'] or '')[:12])})",
        "",
    ]
    if not report["jobs"]:
        return "\n".join(lines) + "\nThis attempt has no jobs, so there is nothing to summarize.\n"
    lines.extend(
        [
            f"Attempt wall time `{_format_seconds(report['wall_seconds'])}` · "
            f"queue P50/P95 `{_format_seconds(summary['queue_p50_seconds'])}` / "
            f"`{_format_seconds(summary['queue_p95_seconds'])}` · "
            f"execution P50/P95 `{_format_seconds(summary['duration_p50_seconds'])}` / "
            f"`{_format_seconds(summary['duration_p95_seconds'])}` · "
            f"longest job `{_format_seconds(summary['max_duration_seconds'])}`",
            "",
            "| Job | Runner | Queue | From attempt start | Duration | Result | Failed steps |",
            "|---|---|---:|---:|---:|---|---|",
        ]
    )
    for job in report["jobs"]:
        marker = " ⚠️" if job["name"] in flagged else ""
        if job.get("carried_over"):
            marker += " (carried over)"
        runner = _text(job["runner_name"])
        if job["runner_group_name"]:
            runner += f" ({_text(job['runner_group_name'])})"
        failures = ", ".join(
            (f"{step['number']}. " if type(step["number"]) is int else "")
            + _text(step["name"])
            + (" (timed out)" if step["conclusion"] == "timed_out" else "")
            for step in job["failed_steps"] or []
        )
        if not failures and job["conclusion"] in ("failure", "timed_out"):
            failures = "Not reported"
        lines.append(
            f"| {_text(job['name'])}{marker} | {runner} | "
            f"{_format_seconds(job['queue_seconds'])} | "
            f"{_format_seconds(job['run_wait_seconds'])} | "
            f"{_format_seconds(job['duration_seconds'])} | "
            f"{_text(job['conclusion'] or job['status'])} | {failures or '—'} |"
        )
    if anomalies:
        lines.extend(
            [
                "",
                "> [!WARNING]",
                "> The Actions API reported inconsistent timestamps for some jobs. "
                "Affected values are clamped or unavailable.",
            ]
        )
        lines.extend(f"> - {_text(anomaly['job'])}: {anomaly['issue']}" for anomaly in anomalies)
    return "\n".join(lines) + "\n"


def _format_seconds(value: float | None) -> str:
    return f"{value:.1f}s" if value is not None else "—"


def _write_atomic(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(contents, encoding="utf-8")
    temporary.replace(path)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=Path, required=True, help="Actions jobs API JSON")
    parser.add_argument("--event", type=Path, required=True, help="workflow_run GITHUB_EVENT_PATH")
    parser.add_argument("--output", type=Path, required=True, help="versioned JSON output")
    parser.add_argument("--markdown", type=Path, help="optional Markdown summary output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Actions timing summarizer."""
    args = _build_parser().parse_args(argv)
    try:
        payload = json.loads(args.jobs.read_text(encoding="utf-8"))
        event = json.loads(args.event.read_text(encoding="utf-8"))
        if not isinstance(event, dict) or not isinstance(event.get("workflow_run"), dict):
            raise MetricsError("expected a workflow_run event")
        report = summarize_jobs(payload, event["workflow_run"])
        for anomaly in report["anomalies"]:
            print(f"warning: {_text(anomaly['job'])}: {anomaly['issue']}", file=sys.stderr)
        if not report["jobs"]:
            print(
                f"notice: run {report['run_id']} has no jobs, so there is nothing to summarize",
                file=sys.stderr,
            )
        _write_atomic(args.output, json.dumps(report, indent=2, sort_keys=True) + "\n")
        if args.markdown:
            _write_atomic(args.markdown, render_markdown(report))
        return 0
    except (OSError, json.JSONDecodeError, MetricsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
