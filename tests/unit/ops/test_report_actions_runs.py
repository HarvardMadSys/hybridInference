"""Offline CI trends count distinct attempts, not downloads or matrix size."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from ops.ci import weekly_ci
from ops.ci.report_actions_runs import main, render_trends
from ops.ci.summarize_actions_run import MetricsError


def _job(queue: int | None, duration: int, result: str = "success") -> dict[str, object]:
    return {"conclusion": result, "queue_seconds": queue, "duration_seconds": duration}


def _write(
    root: Path,
    run_id: int,
    attempt: int,
    result: str,
    *jobs: dict[str, object],
    event: str = "pull_request",
    created: str = "2026-01-01T00:00:00Z",
) -> Path:
    path = root / f"ci-metrics-v2-{run_id}-{attempt}" / "ci-metrics.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "repository": "owner/repo",
                "event": event,
                "run_created_at": created,
                "run_id": str(run_id),
                "run_attempt": attempt,
                "head_sha": "a" * 40,
                "conclusion": result,
                "wall_seconds": 189 if attempt == 1 else 987,
                "jobs": jobs,
            }
        )
    )
    return path


def test_cli_pools_first_attempt_jobs_per_event_and_week(tmp_path: Path) -> None:
    first = _write(
        tmp_path,
        1,
        1,
        "failure",
        _job(1, 10, "failure"),
        _job(2, 20),
        _job(3, 30),
        _job(0, 0, "skipped"),
        _job(999, 999, "cancelled"),
    )
    _write(tmp_path, 1, 2, "failure", _job(999, 999))
    _write(tmp_path, 1, 3, "success", _job(999, 999))
    _write(tmp_path, 1, 4, "failure")  # A later failure doesn't erase the recovery.
    _write(tmp_path, 2, 1, "success", _job(100, 100))
    _write(tmp_path, 3, 1, "failure", _job(None, 40))
    _write(tmp_path, 3, 2, "cancelled")  # No conclusive retry.
    _write(tmp_path, 4, 1, "failure")
    _write(tmp_path, 4, 2, "failure")
    _write(tmp_path, 5, 1, "cancelled", _job(999, 999))
    _write(tmp_path, 6, 2, "success", _job(999, 999))  # Missing attempt 1.
    _write(tmp_path, 7, 1, "failure", _job(6, 60), event="push")
    _write(tmp_path, 8, 1, "success", event="push")  # Same SHA isn't the same run.
    _write(tmp_path, 9, 1, "cancelled", created="2026-01-12T00:00:00Z")
    (first.parent / "pytest-file-durations.json").write_text('{"version": 1}')
    # Both a directory and an overlapping explicit file: the same download counts once.
    result = subprocess.run(
        [sys.executable, "-m", "ops.ci.report_actions_runs", str(tmp_path), str(first)],
        cwd=Path(__file__).resolve().parents[3],
        check=True,
        capture_output=True,
        text=True,
    )
    assert (
        "| pull_request | 2026-W01 | 11 (2) | 189.0s / 189.0s (1) | 2.0s / 100.0s (4) | 30.0s / 100.0s (5) | 3/4 | 2/3 | 1/2 |"
        in result.stdout
    )
    assert (
        "| push | 2026-W01 | 2 (0) | 189.0s / 189.0s (1) | 6.0s / 6.0s (1) | 60.0s / 60.0s (1) | 1/2 | 0/1 | — |"
        in result.stdout
    )
    assert "| pull_request | 2026-W03 | 1 (1) | — | — | — | — | — | — |" in result.stdout
    assert "not confirmed flaky" in result.stdout
    assert result.stdout.rstrip().endswith("1 (1 → 3)")


def test_conflicts_do_not_silently_change_the_outcome(tmp_path: Path) -> None:
    _write(tmp_path / "a", 1, 1, "success")
    _write(tmp_path / "b", 1, 1, "failure")
    with pytest.raises(MetricsError, match="conflicting copies"):
        render_trends([tmp_path])


def test_reruns_with_distinct_creation_times_use_first_attempts_utc_week(tmp_path: Path):
    first = _write(tmp_path, 1, 1, "failure", created="2026-12-27T23:59:00Z")
    retry = _write(tmp_path, 1, 2, "success", created="2026-12-28T00:01:00Z")
    report = render_trends([retry, first])
    assert report == render_trends([first, retry])
    assert "2026-W52" in report and "2026-W53" not in report
    assert "1 (1 → 2)" in report
    assert "2026-W53" in render_trends([retry])  # first attempt missing


@pytest.mark.parametrize("field", ["repository", "head_sha"])
def test_changed_creation_time_does_not_allow_mixing_runs(tmp_path: Path, field: str):
    first = _write(tmp_path, 1, 1, "failure")
    retry = _write(tmp_path, 1, 2, "success", created="2026-01-05T00:00:00Z")
    retry.write_text(json.dumps({**json.loads(retry.read_text()), field: "different"}))
    with pytest.raises(MetricsError, match="inconsistent metadata"):
        render_trends([retry, first])


def test_timeout_and_startup_failures_count_but_cancellations_do_not(tmp_path: Path):
    _write(tmp_path, 1, 1, "timed_out", _job(2, 37, "timed_out"))
    _write(tmp_path, 1, 2, "success")
    _write(tmp_path, 2, 1, "startup_failure")
    _write(tmp_path, 2, 2, "timed_out")
    _write(tmp_path, 3, 1, "cancelled")
    _write(tmp_path, 4, 1, "action_required")
    _write(tmp_path, 5, 1, "success")
    report = render_trends([tmp_path])
    assert "7 (1)" in report and "37.0s / 37.0s (1)" in report
    assert "2/3 | 2/2 | 1/2 |" in report
    assert "1 (1 → 2)" in report


def test_rejects_mismatched_attempts_and_unsupported_or_empty_input(tmp_path: Path) -> None:
    assert main([str(tmp_path)]) == 2
    first = _write(tmp_path, 1, 1, "failure")
    _write(tmp_path, 1, 2, "success", event="push")
    with pytest.raises(MetricsError, match="inconsistent metadata"):
        render_trends([tmp_path])
    first.write_text('{"version": 1}')
    assert main([str(first)]) == 2
    malformed = _write(tmp_path, 2, 1, "success", _job(-1, 20))
    assert main([str(malformed)]) == 2


def test_weekly_summary_uses_last_complete_week_and_first_attempt_timings(monkeypatch):
    base = {
        "id": 1,
        "run_attempt": 1,
        "head_sha": "a" * 40,
        "event": "push",
        "status": "completed",
        "repository": {"full_name": "example/repo"},
        "created_at": "2026-12-15T00:00:00Z",
    }
    latest = dict(base, run_attempt=2, conclusion="success")
    jobs = [
        {
            "name": "unit",
            "conclusion": "failure",
            "started_at": "2026-12-15T00:00:02Z",
            "completed_at": "2026-12-15T00:00:12Z",
        }
    ]
    responses = {
        "workflows/ci.yml/runs?created=2026-12-14..2026-12-20&per_page=100": [
            {
                "total_count": 5,
                "workflow_runs": [
                    latest,
                    dict(base, id=2, event="schedule"),
                    dict(base, id=3, conclusion="cancelled"),
                    dict(latest, id=4, status="in_progress", conclusion=None),
                    dict(base, id=5, status="queued", conclusion=None),
                ],
            }
        ],
        "runs/1/attempts/1": [dict(base, conclusion="failure")],
        "runs/1/attempts/1/jobs?per_page=100": [{"total_count": 1, "jobs": jobs}],
        "runs/4/attempts/1": [dict(base, id=4, conclusion="failure")],
        "runs/4/attempts/1/jobs?per_page=100": [{"total_count": 1, "jobs": jobs}],
    }
    monkeypatch.setattr(weekly_ci, "_api", responses.pop)
    summary = weekly_ci.weekly_report(date(2026, 12, 21))
    assert not responses
    assert "4 (1)" in summary and "2/2 | 1/2 | 1/1" in summary
    assert "10.0s / 10.0s (2)" in summary and "1 (1 → 2)" in summary


def test_weekly_job_refuses_truncated_results(monkeypatch):
    monkeypatch.setattr(weekly_ci, "_api", lambda _: [{"total_count": 10, "workflow_runs": []}])
    with pytest.raises(MetricsError, match="incomplete week"):
        weekly_ci.weekly_report(date(2026, 12, 21))


def test_manual_backfill_queries_exactly_one_complete_iso_week(monkeypatch):
    calls = []

    def api(path):
        calls.append(path)
        return [{"total_count": 0, "workflow_runs": []}]

    monkeypatch.setattr(weekly_ci, "_api", api)
    weekly_ci.weekly_report(date(2027, 1, 12), "2026-12-28")
    assert calls == ["workflows/ci.yml/runs?created=2026-12-28..2027-01-03&per_page=100"]


@pytest.mark.parametrize(
    "start", ["20261214", "not-a-date", "2026-12-15", "2026-12-21", "2027-01-04"]
)
def test_bad_or_incomplete_week_fails_before_api_access(monkeypatch, start):
    monkeypatch.setattr(weekly_ci, "_api", lambda _: pytest.fail("unexpected API call"))
    with pytest.raises(MetricsError, match="week_start"):
        weekly_ci.weekly_report(date(2026, 12, 24), start)
