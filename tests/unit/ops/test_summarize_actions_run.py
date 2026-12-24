"""Tests for GitHub Actions queue and duration summaries."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ops.ci.summarize_actions_run import MetricsError, render_markdown, summarize_jobs

REPO_ROOT = Path(__file__).resolve().parents[3]
SUMMARIZER = REPO_ROOT / "ops/ci/summarize_actions_run.py"


def _run(created: str = "2026-11-28T19:12:02Z", **fields: object) -> dict[str, object]:
    return {
        "id": 123,
        "run_attempt": 1,
        "event": "push",
        "repository": {"full_name": "owner/repo"},
        "status": "completed",
        "conclusion": "success",
        "created_at": created,
        "head_sha": "a" * 40,
        "head_branch": "dev",
        **fields,
    }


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

    report = summarize_jobs(payload, _run("2026-09-12T14:50:44Z"))

    assert report["anomalies"] == [
        {"job": "docker-build", "issue": "duration was negative (-1.0s); clamped to 0.0s"}
    ]
    skipped = next(job for job in report["jobs"] if job["name"] == "docker-build")
    assert skipped["duration_seconds"] == 0.0
    assert skipped["run_wait_seconds"] == 220.0
    # The healthy sibling still reports real numbers.
    assert report["summary"]["job_count"] == 2
    assert report["summary"]["measured_job_count"] == 1
    assert report["summary"]["queue_p50_seconds"] == 1.0
    assert report["summary"]["max_duration_seconds"] == 19.0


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

    report = summarize_jobs(payload, _run("2026-07-22T08:41:14Z"))

    assert [anomaly["issue"] for anomaly in report["anomalies"]] == [
        "completed_at without a started_at; duration unknown",
        "job started_at is not a valid ISO timestamp",
    ]
    assert report["summary"]["job_count"] == 1
    assert report["summary"]["measured_job_count"] == 0
    assert report["jobs"][0]["duration_seconds"] is None


def test_wall_time_uses_the_last_executed_job_not_metadata_updates_or_skips() -> None:
    run = _run("2026-07-22T08:41:00Z", updated_at="2026-12-10T08:41:15Z")
    jobs = [
        {"id": 1, "name": "a", "conclusion": "success", "completed_at": "2026-07-22T08:42:00Z"},
        {"id": 2, "name": "b", "conclusion": "success", "completed_at": "2026-07-22T08:42:14Z"},
        {"id": 3, "name": "c", "conclusion": "skipped", "completed_at": "2026-07-22T09:00:00Z"},
    ]
    assert summarize_jobs({"jobs": jobs}, run)["wall_seconds"] == 74
    with pytest.raises(MetricsError, match="duplicate"):
        summarize_jobs({"jobs": jobs + jobs}, run)
    jobs[1].pop("completed_at")
    assert summarize_jobs({"jobs": jobs}, run)["wall_seconds"] is None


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
        _run("2026-09-12T14:50:44Z"),
    )

    markdown = render_markdown(report)

    assert "| docker-build ⚠️ | — | 0.0s | 220.0s | 0.0s | skipped |" in markdown
    assert "> [!WARNING]" in markdown
    assert "> - docker-build: duration was negative (-1.0s); clamped to 0.0s" in markdown


def test_reports_no_jobs_for_a_run_cancelled_before_any_job_started() -> None:
    """Regression: a dev push run superseded while it waited failed this workflow.

    ``gh api --paginate --slurp`` gave exactly this payload for run 46179917562,
    and the summary failed with "Actions payload contains no jobs".
    """
    report = summarize_jobs([{"total_count": 0, "jobs": []}], _run(conclusion="cancelled"))

    assert report["conclusion"] == "cancelled"
    assert report["jobs"] == report["anomalies"] == []
    assert report["summary"] == {
        "job_count": 0,
        "queued_job_count": 0,
        "measured_job_count": 0,
        "queue_p50_seconds": None,
        "queue_p95_seconds": None,
        "duration_p50_seconds": None,
        "duration_p95_seconds": None,
        "max_duration_seconds": None,
    }
    assert "cancelled" in render_markdown(report)
    assert "has no jobs" in render_markdown(report)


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
        pytest.param([{"total_count": "0", "jobs": []}], "not a count: '0'", id="string"),
        pytest.param({"jobs": ["Backend"]}, "must be objects", id="job-not-an-object"),
        pytest.param({"jobs": [{"conclusion": "success"}]}, "job name", id="job-without-name"),
    ],
)
def test_a_malformed_payload_is_not_taken_for_a_run_with_no_jobs(
    payload: object, message: str
) -> None:
    with pytest.raises(MetricsError, match=message):
        summarize_jobs(payload, _run())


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


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        # A page lost from the listing would undercount the run.
        pytest.param(
            [_page(3, "Backend", "Docs")], "gives total_count 3 but lists 2 jobs", id="lost"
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
        summarize_jobs(payload, _run())


def test_cli_exits_zero_on_out_of_order_timestamps(tmp_path: Path) -> None:
    result, output_path, markdown_path = _run_cli(
        tmp_path,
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
        _run("2026-09-12T14:50:44Z", id=34700471765),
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

    report = summarize_jobs(payload, _run("2026-07-22T08:41:14Z", conclusion="cancelled"))

    assert report["summary"]["job_count"] == 1
    assert report["summary"]["measured_job_count"] == 0
    assert report["jobs"][0]["queue_seconds"] is None
    assert report["jobs"][0]["failed_steps"] is None
    assert "| Test | — | — | — | — | cancelled |" in render_markdown(report)


def test_cli_records_the_exact_pr_attempt_and_only_public_metadata(tmp_path: Path) -> None:
    hostile = "a | `![image](https://example.org)`\n::error:: <b>@all</b>"
    run = _run(
        "2026-07-01T00:00:00Z",
        run_attempt=2,
        run_started_at="2026-07-22T08:41:00Z",
        event="pull_request",
        conclusion="failure",
        head_branch=hostile,
        pull_requests=[{"number": 42, "url": "do-not-copy"}],
        head_commit={"message": "do-not-copy"},
        html_url="do-not-copy",
    )
    job = {
        **_job(
            hostile,
            created="2026-07-22T08:41:14Z",
            started="2026-07-22T08:41:15Z",
            completed="2026-07-22T08:41:35Z",
            runner=hostile,
        ),
        "id": 456,
        "run_id": 123,
        "run_attempt": 2,
        "runner_id": 12,
        "runner_group_name": "pool",
        "labels": ["self-hosted", "X64"],
        "status": "completed",
        "conclusion": "failure",
        "steps": [
            {"number": 1, "name": "Setup", "conclusion": "success"},
            {"number": 2, "name": hostile, "conclusion": "failure", "extra": "do-not-copy"},
            {"number": 3, "name": "Cleanup", "conclusion": "timed_out"},
            {"number": 4, "name": "Upload", "conclusion": "cancelled"},
        ],
        "logs_url": "do-not-copy",
    }
    result, output_path, markdown_path = _run_cli(
        tmp_path, json.dumps([{"total_count": 1, "jobs": [job]}]), run
    )
    assert result.returncode == 0, result.stderr
    raw = output_path.read_text(encoding="utf-8")
    report = json.loads(raw)
    assert report["version"] == 2
    assert report["run_id"] == "123"
    assert report["run_attempt"] == 2
    assert report["wall_seconds"] == 35
    assert report["run_url"] == "https://github.com/owner/repo/actions/runs/123/attempts/2"
    assert report["event"] == "pull_request"
    assert report["pull_requests"] == [42]
    assert report["head_branch"] == hostile
    assert report["head_sha"] == run["head_sha"]
    (metric,) = report["jobs"]
    assert metric["status"] == "completed" and metric["conclusion"] == "failure"
    assert metric["job_id"] == 456 and metric["runner_id"] == 12
    assert metric["runner_name"] == hostile
    assert metric["runner_group_name"] == "pool"
    assert metric["labels"] == ["self-hosted", "X64"]
    assert metric["queue_seconds"] == 1 and metric["run_wait_seconds"] == 15
    assert metric["duration_seconds"] == 20
    assert metric["failed_steps"] == [
        {"number": 2, "name": hostile, "conclusion": "failure"},
        {"number": 3, "name": "Cleanup", "conclusion": "timed_out"},
    ]
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "CI timing" in markdown and "pull_request #42" in markdown
    assert "3. Cleanup (timed out)" in markdown and "(pool)" in markdown
    assert report["run_url"] in markdown
    assert "do-not-copy" not in raw + markdown + result.stderr
    assert "&#124;" in markdown
    for marker in ("![image]", "::error::", "<b>", "@all", "https://example.org"):
        assert marker not in markdown + result.stderr


def test_anomalous_pr_job_cannot_inject_commands_into_runner_logs(tmp_path: Path) -> None:
    job = {"name": "Test\n::error::unexpected", "started_at": "not a timestamp"}
    result, _, markdown_path = _run_cli(
        tmp_path, json.dumps({"jobs": [job]}), _run(event="pull_request")
    )
    assert result.returncode == 0
    assert result.stderr.startswith("warning: Test ")
    assert "::error::" not in result.stderr + markdown_path.read_text()


@pytest.mark.parametrize("wrong", [{"run_attempt": 2}, {"run_id": 456}])
def test_rejects_jobs_from_other_attempts(wrong: dict[str, int]) -> None:
    with pytest.raises(MetricsError, match="different run or attempt"):
        summarize_jobs({"jobs": [{"name": "Test", **wrong}]}, _run())


def test_rerun_does_not_invent_queue_or_step_data() -> None:
    job = {
        "name": "Test",
        "conclusion": "failure",
        "created_at": "2026-11-28T19:12:05Z",
        "started_at": "2026-11-30T20:00:02Z",
        "completed_at": "2026-11-30T20:00:17Z",
    }
    report = summarize_jobs(
        {"jobs": [job]}, _run(run_attempt=2, run_started_at="2026-11-30T20:00:00Z")
    )
    assert report["jobs"][0]["queue_seconds"] is None
    assert report["jobs"][0]["failed_steps"] is None
    assert "Not reported" in render_markdown(report)
    report = summarize_jobs(
        {"jobs": [{**job, "created_at": None, "steps": []}]}, _run(run_attempt=2)
    )
    assert report["jobs"][0]["run_wait_seconds"] is None
    assert report["jobs"][0]["queue_seconds"] is None
    assert report["jobs"][0]["duration_seconds"] == 15
    assert report["jobs"][0]["failed_steps"] == []


@pytest.mark.parametrize("copied_created", ["2026-12-23T06:40:44Z", "2026-12-23T06:31:29Z"])
def test_rerun_does_not_charge_previously_successful_jobs_again(copied_created):
    copied = _job(
        "Security Scan",
        created=copied_created,
        started="2026-12-23T06:31:31Z",
        completed="2026-12-23T06:31:50Z",
    )
    actual = _job(
        "test (2)",
        created="2026-12-23T06:40:44Z",
        started="2026-12-23T06:40:45Z",
        completed="2026-12-23T06:42:53Z",
    )
    report = summarize_jobs(
        {"jobs": [copied, actual]}, _run(run_attempt=2, run_started_at="2026-12-23T06:40:42Z")
    )
    assert report["wall_seconds"] == 131
    assert report["summary"]["measured_job_count"] == 1
    assert report["summary"]["queue_p50_seconds"] == 1
    carried, fresh = report["jobs"]
    assert carried["carried_over"] and not fresh["carried_over"]
    assert carried["duration_seconds"] is None and carried["queue_seconds"] is None
    assert not report["anomalies"]
    markdown = render_markdown(report)
    assert "Security Scan (carried over)" in markdown
    assert "[!WARNING]" not in markdown and "⚠️" not in markdown


def _run_cli(
    tmp_path: Path, payload: str, run: dict[str, object]
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    jobs_path = tmp_path / "jobs.json"
    event_path = tmp_path / "event.json"
    output_path = tmp_path / "metrics.json"
    markdown_path = tmp_path / "metrics.md"
    jobs_path.write_text(payload, encoding="utf-8")
    event_path.write_text(json.dumps({"workflow_run": run, "token": "do-not-copy"}))
    result = subprocess.run(
        [
            sys.executable,
            str(SUMMARIZER),
            "--jobs",
            str(jobs_path),
            "--event",
            str(event_path),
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
        tmp_path, '[{"total_count":0,"jobs":[]}]', _run(id=46179917562, conclusion="cancelled")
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
    result, output_path, markdown_path = _run_cli(tmp_path, "[]", _run(id=46179917562))

    assert result.returncode == 2
    assert "error: Actions payload must contain a jobs array" in result.stderr
    assert not output_path.exists()
    assert not markdown_path.exists()


def test_workflow_reads_only_metadata_for_prs_and_uses_the_triggering_attempt() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci-observability.yml").read_text())
    triggers = workflow.get("on") or workflow[True]
    assert triggers["workflow_run"] == {"workflows": ["CI"], "types": ["completed"]}
    assert set(triggers) == {"workflow_run", "schedule", "workflow_dispatch"}
    assert triggers["workflow_dispatch"]["inputs"]["week_start"]["required"] is False
    assert workflow["permissions"] == {"actions": "read", "contents": "read"}
    job = workflow["jobs"]["summarize"]
    weekly = workflow["jobs"]["weekly"]
    assert (
        weekly["if"]
        == "github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'"
    )
    assert weekly["steps"][0]["with"] == {
        "ref": "${{ github.event.repository.default_branch }}",
        "persist-credentials": False,
    }
    assert weekly["steps"][1]["env"]["WEEK_START"] == "${{ inputs.week_start }}"
    assert "${{" not in weekly["steps"][1]["run"]
    assert "permissions" not in job
    assert job["timeout-minutes"] == 10
    assert job["runs-on"] == "ubuntu-latest"
    assert (
        job["if"] == "github.event_name == 'workflow_run' && "
        "(github.event.workflow_run.event == 'push' || github.event.workflow_run.event == 'pull_request')"
    )
    steps = job["steps"]
    (checkout,) = [s["with"] for s in steps if "actions/checkout@" in s.get("uses", "")]
    assert checkout["ref"] == "${{ github.event.repository.default_branch }}"
    assert checkout["persist-credentials"] is False
    (metadata,) = [s for s in steps if "gh api" in s.get("run", "")]
    assert metadata["env"]["TARGET_RUN_ID"] == "${{ github.event.workflow_run.id }}"
    assert metadata["env"]["TARGET_RUN_ATTEMPT"] == "${{ github.event.workflow_run.run_attempt }}"
    assert "/runs/${TARGET_RUN_ID}/attempts/${TARGET_RUN_ATTEMPT}/jobs?" in metadata["run"]
    assert "--paginate --slurp" in metadata["run"]
    (metrics,) = [s for s in steps if s.get("id") == "metrics"]
    assert '--event "${GITHUB_EVENT_PATH}"' in metrics["run"]
    assert "GH_TOKEN" not in metrics.get("env", {})
    assert all("${{ github.event." not in step.get("run", "") for step in steps)
    (download,) = [s for s in steps if "actions/download-artifact@" in s.get("uses", "")]
    (merge,) = [s for s in steps if "merge_pytest_durations.py" in s.get("run", "")]
    assert (
        download["if"]
        == merge["if"]
        == (
            "github.event.workflow_run.event == 'push' && github.event.workflow_run.conclusion == 'success'"
        )
    )
    (upload,) = [s for s in steps if "actions/upload-artifact@" in s.get("uses", "")]
    assert upload["with"]["name"] == (
        "ci-metrics-v2-${{ github.event.workflow_run.id }}-${{ github.event.workflow_run.run_attempt }}"
    )
