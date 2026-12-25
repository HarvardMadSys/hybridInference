"""Report a completed UTC week from Actions metadata only."""

import json
import os
import subprocess
from datetime import UTC, date, datetime, timedelta

from ops.ci.report_actions_runs import Attempts, summarize_weeks
from ops.ci.summarize_actions_run import DECIDED, EVENTS, MetricsError, summarize_jobs


def _api(path: str) -> list[dict]:
    return json.loads(
        subprocess.check_output(
            [
                "gh",
                "api",
                "--paginate",
                "--slurp",
                f"repos/{{owner}}/{{repo}}/actions/{path}",
            ]
        )
    )


def weekly_report(today: date, week_start: str = "") -> str:
    """Keep PR artifacts out of this trusted job, even on forks."""
    monday = today - timedelta(days=today.weekday())
    start = monday - timedelta(days=7)
    if week_start:
        try:
            start = date.fromisoformat(week_start)
        except ValueError as exc:
            raise MetricsError("week_start must be a UTC Monday (YYYY-MM-DD)") from exc
        if start.isoformat() != week_start or start.weekday() != 0 or start >= monday:
            raise MetricsError("week_start must be the UTC Monday of a completed week (YYYY-MM-DD)")
    end = start + timedelta(days=6)
    pages = _api(f"workflows/ci.yml/runs?created={start}..{end}&per_page=100")
    runs = {run["id"]: run for page in pages for run in page["workflow_runs"]}
    if not pages or any(len(runs) != page["total_count"] for page in pages):
        raise MetricsError("incomplete week from Actions; use downloaded metrics instead")
    selected = [r for r in runs.values() if r["event"] in EVENTS]
    # One jobs listing per conclusive first attempt, plus older attempt metadata.
    # Leave headroom for other workflows sharing this repository's Actions token.
    if sum(r["run_attempt"] for r in selected) > 750:
        raise MetricsError("week exceeds API budget; use the offline report")

    observed: dict[str, Attempts] = {}
    for run in selected:
        run_id = str(run["id"])
        attempts: Attempts = {}
        for number in range(1, run["run_attempt"] + 1):
            if number == run["run_attempt"] and run["status"] != "completed":
                continue  # A pending retry must not hide the finished first attempt.
            path = f"runs/{run_id}/attempts/{number}"
            meta = run if number == run["run_attempt"] else _api(path)[0]
            if (meta["id"], meta["head_sha"], meta["run_attempt"]) != (
                run["id"],
                run["head_sha"],
                number,
            ):
                raise MetricsError("inconsistent retry metadata")
            # All attempts use the same normalized keys. Only conclusive first
            # attempts contribute latency observations, so skip other job listings.
            jobs = (
                _api(f"{path}/jobs?per_page=100")
                if number == 1 and meta["conclusion"] in DECIDED
                else [{"total_count": 0, "jobs": []}]
            )
            attempts[number] = summarize_jobs(jobs, meta)
        if attempts:
            observed[run_id] = attempts
    if not observed:
        return f"No completed PR or push runs created between {start} and {end}."
    return f"## CI · {start} to {end} UTC\n\n" + summarize_weeks(observed)


if __name__ == "__main__":
    print(weekly_report(datetime.now(UTC).date(), os.environ.get("WEEK_START", "")))
