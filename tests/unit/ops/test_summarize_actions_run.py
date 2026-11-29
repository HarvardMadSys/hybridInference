"""Tests for GitHub Actions queue and duration summaries."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ops.ci.summarize_actions_run import MetricsError, render_markdown, summarize_jobs

REPO_ROOT = Path(__file__).resolve().parents[3]
SUMMARIZER = REPO_ROOT / "ops/ci/summarize_actions_run.py"


def _job(
    name: str,
    *,
    created: str,
    started: str,
    completed: str,
    runner: str = "runner-1",
) -> dict[str, str]:
    return {
        "name": name,
        "conclusion": "success",
        "runner_name": runner,
        "created_at": created,
        "started_at": started,
        "completed_at": completed,
    }


def test_summarizes_queue_wait_and_duration_deterministically() -> None:
    payload = {
        "jobs": [
            _job(
                "Test B",
                created="2026-07-22T08:41:14Z",
                started="2026-07-22T08:43:14Z",
                completed="2026-07-22T08:44:44Z",
            ),
            _job(
                "Test A",
                created="2026-07-22T08:41:24Z",
                started="2026-07-22T08:41:44Z",
                completed="2026-07-22T08:42:44Z",
            ),
        ]
    }

    report = summarize_jobs(payload, "2026-07-22T08:41:14Z")

    assert report["version"] == 1
    assert report["summary"] == {
        "job_count": 2,
        "measured_job_count": 2,
        "queue_p50_seconds": 20.0,
        "queue_p95_seconds": 120.0,
        "max_duration_seconds": 90.0,
    }
    assert [job["name"] for job in report["jobs"]] == ["Test A", "Test B"]
    assert report["jobs"][0]["run_wait_seconds"] == 30.0
    assert report["anomalies"] == []


def test_accepts_paginated_gh_api_slurp_payload() -> None:
    payload = [
        {
            "jobs": [
                _job(
                    "Backend",
                    created="2026-07-22T08:41:14Z",
                    started="2026-07-22T08:41:15Z",
                    completed="2026-07-22T08:41:35Z",
                )
            ]
        },
        {
            "jobs": [
                _job(
                    "Frontend",
                    created="2026-07-22T08:41:14Z",
                    started="2026-07-22T08:41:16Z",
                    completed="2026-07-22T08:41:46Z",
                )
            ]
        },
    ]

    report = summarize_jobs(payload, "2026-07-22T08:41:14Z")

    assert report["summary"]["job_count"] == 2
    assert {job["name"] for job in report["jobs"]} == {"Backend", "Frontend"}


def test_clamps_skipped_job_completed_before_it_started() -> None:
    """Regression: run 34700471765 aborted the whole report over this one job.

    GitHub reported the skipped ``docker-build`` job as completing one second
    before it started. A timing report must survive that.
    """
    payload = {
        "jobs": [
            {
                "name": "docker-build",
                "conclusion": "skipped",
                "runner_name": None,
                "created_at": "2026-09-12T14:54:24Z",
                "started_at": "2026-09-12T14:54:24Z",
                "completed_at": "2026-09-12T14:54:23Z",
            },
            _job(
                "Backend Quality",
                created="2026-09-12T14:54:23Z",
                started="2026-09-12T14:54:24Z",
                completed="2026-09-12T14:54:43Z",
            ),
        ]
    }

    report = summarize_jobs(payload, "2026-09-12T14:50:44Z")

    assert report["anomalies"] == [
        {"job": "docker-build", "issue": "duration was negative (-1.0s); clamped to 0.0s"}
    ]
    skipped = next(job for job in report["jobs"] if job["name"] == "docker-build")
    assert skipped["duration_seconds"] == 0.0
    assert skipped["run_wait_seconds"] == 220.0
    # The healthy sibling still reports real numbers.
    assert report["summary"]["job_count"] == 2
    assert report["summary"]["max_duration_seconds"] == 19.0


def test_clamps_start_preceding_creation_and_run_start() -> None:
    payload = {
        "jobs": [
            _job(
                "broken",
                created="2026-07-22T08:42:00Z",
                started="2026-07-22T08:41:00Z",
                completed="2026-07-22T08:43:00Z",
            )
        ]
    }

    report = summarize_jobs(payload, "2026-07-22T08:41:30Z")

    assert [anomaly["issue"] for anomaly in report["anomalies"]] == [
        "queue time was negative (-60.0s); clamped to 0.0s",
        "time from run start was negative (-30.0s); clamped to 0.0s",
    ]
    assert report["jobs"][0]["queue_seconds"] == 0.0
    assert report["jobs"][0]["run_wait_seconds"] == 0.0
    assert report["jobs"][0]["duration_seconds"] == 120.0


def test_keeps_job_with_unparseable_timestamp() -> None:
    payload = {
        "jobs": [
            {
                "name": "rerun",
                "conclusion": "success",
                "runner_name": "runner-1",
                "created_at": "2026-07-22T08:41:14Z",
                "started_at": "not-a-timestamp",
                "completed_at": "2026-07-22T08:43:00Z",
            }
        ]
    }

    report = summarize_jobs(payload, "2026-07-22T08:41:14Z")

    assert [anomaly["issue"] for anomaly in report["anomalies"]] == [
        "completed_at without a started_at; duration unknown",
        "job started_at is not a valid ISO timestamp: 'not-a-timestamp'",
    ]
    assert report["summary"]["job_count"] == 1
    assert report["summary"]["measured_job_count"] == 0
    assert report["jobs"][0]["duration_seconds"] is None


def test_markdown_annotates_anomalous_job_and_warns() -> None:
    report = summarize_jobs(
        {
            "jobs": [
                {
                    "name": "docker-build",
                    "conclusion": "skipped",
                    "runner_name": None,
                    "created_at": "2026-09-12T14:54:24Z",
                    "started_at": "2026-09-12T14:54:24Z",
                    "completed_at": "2026-09-12T14:54:23Z",
                }
            ]
        },
        "2026-09-12T14:50:44Z",
    )

    markdown = render_markdown(report, "34700471765")

    assert "| docker-build ⚠️ | — | 0.0s | 220.0s | 0.0s | skipped |" in markdown
    assert "> [!WARNING]" in markdown
    assert "> - `docker-build`: duration was negative (-1.0s); clamped to 0.0s" in markdown


def test_still_rejects_structurally_invalid_payload() -> None:
    """Timing quirks are tolerated; a payload with no jobs array is still fatal."""
    with pytest.raises(MetricsError, match="jobs array"):
        summarize_jobs({"total_count": 0}, "2026-07-22T08:41:14Z")


def test_reports_no_jobs_for_a_run_cancelled_before_any_job_started() -> None:
    """Regression: a dev push run superseded while it waited failed this workflow.

    ``gh api --paginate --slurp`` gave exactly this payload for run 46179917562,
    and the summary failed with "Actions payload contains no jobs".
    """
    report = summarize_jobs([{"total_count": 0, "jobs": []}], "2026-11-28T19:12:02Z")

    assert report == {
        "version": 1,
        "summary": {
            "job_count": 0,
            "measured_job_count": 0,
            "queue_p50_seconds": None,
            "queue_p95_seconds": None,
            "max_duration_seconds": None,
        },
        "jobs": [],
        "anomalies": [],
    }
    assert render_markdown(report, "46179917562") == (
        "## CI timing\n\nRun `46179917562` has no jobs, so there is nothing to summarize.\n"
    )


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        pytest.param([], "jobs array", id="no-pages"),
        pytest.param([{"total_count": 0, "jobs": []}, {}], "jobs array", id="page-without-jobs"),
        pytest.param(
            [{"total_count": 2, "jobs": []}],
            "gives total_count 2 but lists 0 jobs",
            id="counted-unlisted",
        ),
        # Nothing says the run has no jobs: the API gives total_count on every page.
        pytest.param([{"jobs": []}], "a page gives no total_count", id="uncounted"),
        pytest.param(
            [{"total_count": 0, "jobs": []}, {"jobs": []}],
            "a page gives no total_count",
            id="a-page-uncounted",
        ),
        pytest.param([{"total_count": False, "jobs": []}], "not a count: False", id="false"),
        pytest.param([{"total_count": "0", "jobs": []}], "not a count: '0'", id="string"),
        pytest.param({"jobs": ["Backend"]}, "must be objects", id="job-not-an-object"),
        pytest.param({"jobs": [{"conclusion": "success"}]}, "job name", id="job-without-name"),
    ],
)
def test_a_malformed_payload_is_not_taken_for_a_run_with_no_jobs(
    payload: object, message: str
) -> None:
    with pytest.raises(MetricsError, match=message):
        summarize_jobs(payload, "2026-11-28T19:12:02Z")


def _page(total_count: int, *names: str) -> dict[str, object]:
    """One page of ``gh api --paginate --slurp``: every page repeats ``total_count``."""
    return {
        "total_count": total_count,
        "jobs": [
            _job(
                name,
                created="2026-11-28T19:12:02Z",
                started="2026-11-28T19:12:04Z",
                completed="2026-11-28T19:13:04Z",
            )
            for name in names
        ],
    }


def test_accepts_pages_that_list_every_job_they_count() -> None:
    report = summarize_jobs(
        [_page(3, "Backend", "Docs"), _page(3, "Frontend")], "2026-11-28T19:12:02Z"
    )

    assert report["summary"]["job_count"] == 3
    assert [job["name"] for job in report["jobs"]] == ["Backend", "Docs", "Frontend"]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        # A page lost from the listing would undercount the run.
        pytest.param(
            [_page(3, "Backend", "Docs")], "gives total_count 3 but lists 2 jobs", id="lost"
        ),
        pytest.param(
            [_page(1, "Backend", "Docs")], "gives total_count 1 but lists 2 jobs", id="extra"
        ),
        pytest.param(
            [_page(3, "Backend", "Docs"), _page(4, "Frontend")],
            r"pages disagree on total_count: \[3, 4\]",
            id="disagree",
        ),
        pytest.param([_page(True, "Backend")], "not a count: True", id="true"),
    ],
)
def test_rejects_a_listing_that_disagrees_with_its_count(payload: object, message: str) -> None:
    with pytest.raises(MetricsError, match=message):
        summarize_jobs(payload, "2026-11-28T19:12:02Z")


def test_cli_exits_zero_on_out_of_order_timestamps(tmp_path: Path) -> None:
    jobs_path = tmp_path / "jobs.json"
    output_path = tmp_path / "metrics.json"
    markdown_path = tmp_path / "metrics.md"
    jobs_path.write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "name": "docker-build",
                        "conclusion": "skipped",
                        "runner_name": None,
                        "created_at": "2026-09-12T14:54:24Z",
                        "started_at": "2026-09-12T14:54:24Z",
                        "completed_at": "2026-09-12T14:54:23Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            sys.executable,
            str(SUMMARIZER),
            "--jobs",
            str(jobs_path),
            "--run-id",
            "34700471765",
            "--run-created-at",
            "2026-09-12T14:50:44Z",
            "--output",
            str(output_path),
            "--markdown",
            str(markdown_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "warning: docker-build: duration was negative" in result.stderr
    assert json.loads(output_path.read_text(encoding="utf-8"))["anomalies"]
    assert "> [!WARNING]" in markdown_path.read_text(encoding="utf-8")


def test_keeps_unstarted_cancelled_job_without_fabricating_timings() -> None:
    payload = {
        "jobs": [
            {
                "name": "Test",
                "conclusion": "cancelled",
                "runner_name": None,
                "created_at": "2026-07-22T08:41:14Z",
                "started_at": None,
                "completed_at": None,
            }
        ]
    }

    report = summarize_jobs(payload, "2026-07-22T08:41:14Z")

    assert report["summary"] == {
        "job_count": 1,
        "measured_job_count": 0,
        "queue_p50_seconds": None,
        "queue_p95_seconds": None,
        "max_duration_seconds": None,
    }
    assert report["jobs"][0]["queue_seconds"] is None
    assert "| Test | — | — | — | — | cancelled |" in render_markdown(report, "123")


def test_markdown_includes_runner_and_summary() -> None:
    report = summarize_jobs(
        {
            "jobs": [
                _job(
                    "Backend",
                    created="2026-07-22T08:41:14Z",
                    started="2026-07-22T08:41:15Z",
                    completed="2026-07-22T08:41:35Z",
                    runner="self-hosted-1",
                )
            ]
        },
        "2026-07-22T08:41:14Z",
    )

    markdown = render_markdown(report, "123")

    assert "Run `123`" in markdown
    assert "| Backend | self-hosted-1 | 1.0s | 1.0s | 20.0s | success |" in markdown


def test_cli_writes_json_and_markdown(tmp_path: Path) -> None:
    jobs_path = tmp_path / "jobs.json"
    output_path = tmp_path / "metrics.json"
    markdown_path = tmp_path / "metrics.md"
    jobs_path.write_text(
        json.dumps(
            {
                "jobs": [
                    _job(
                        "Backend",
                        created="2026-07-22T08:41:14Z",
                        started="2026-07-22T08:41:15Z",
                        completed="2026-07-22T08:41:35Z",
                    )
                ]
            }
        ),
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            sys.executable,
            str(SUMMARIZER),
            "--jobs",
            str(jobs_path),
            "--run-id",
            "123",
            "--run-created-at",
            "2026-07-22T08:41:14Z",
            "--output",
            str(output_path),
            "--markdown",
            str(markdown_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(output_path.read_text(encoding="utf-8"))["run_id"] == "123"
    assert "CI timing" in markdown_path.read_text(encoding="utf-8")


def _run_cli(
    tmp_path: Path, payload: str, run_id: str
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    jobs_path = tmp_path / "jobs.json"
    output_path = tmp_path / "metrics.json"
    markdown_path = tmp_path / "metrics.md"
    jobs_path.write_text(payload, encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(SUMMARIZER),
            "--jobs",
            str(jobs_path),
            "--run-id",
            run_id,
            "--run-created-at",
            "2026-11-28T19:12:02Z",
            "--output",
            str(output_path),
            "--markdown",
            str(markdown_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    return result, output_path, markdown_path


def test_cli_exits_zero_with_a_notice_for_a_run_with_no_jobs(tmp_path: Path) -> None:
    result, output_path, markdown_path = _run_cli(
        tmp_path, '[{"total_count":0,"jobs":[]}]', "46179917562"
    )

    assert result.returncode == 0, result.stderr
    assert "notice: run 46179917562 has no jobs, so there is nothing to summarize" in result.stderr
    assert "error" not in result.stderr
    report = json.loads(output_path.read_text(encoding="utf-8"))
    assert report["run_id"] == "46179917562"
    assert report["summary"]["job_count"] == 0
    assert report["jobs"] == []
    assert "nothing to summarize" in markdown_path.read_text(encoding="utf-8")


def test_cli_still_fails_on_a_payload_without_a_jobs_array(tmp_path: Path) -> None:
    result, output_path, markdown_path = _run_cli(tmp_path, "[]", "46179917562")

    assert result.returncode == 2
    assert "error: Actions payload must contain a jobs array" in result.stderr
    assert not output_path.exists()
    assert not markdown_path.exists()
