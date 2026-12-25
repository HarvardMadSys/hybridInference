# CI timing

On Mondays **CI Observability** reports the previous complete UTC week in
the **Weekly CI trends** job summary. It reads Actions metadata only, never
PR code, logs or artifacts. It does not gate merges. It refuses incomplete
listings and weeks above 750 attempts to limit API use; use the offline
report for busy weeks or a longer history.

**Run workflow** runs the same read-only weekly report, not the test
suite. Leave `week_start` blank for last week or specify the UTC Monday
of a completed week (`YYYY-MM-DD`). For example, from the default branch:

```sh
gh workflow run ci-observability.yml -f week_start=2026-12-14
```

After a push or PR run, the observer publishes a job summary and
`ci-metrics-v2-<CI run ID>-<CI attempt>` (up to 90 days). Download from the
**observer** run, not the triggering CI run. Repeat the first command in a
separate directory per observer, then report locally from the repository root:

```sh
gh run download "$observer_id" --pattern 'ci-metrics-v2-*' --dir "metrics/$observer_id"
python3 -m ops.ci.report_actions_runs metrics
```

`ci-metrics.json` records the source attempt URL, SHA, job IDs, runner names,
groups and labels. Runner names identify services, not necessarily physical
hosts. Join separate test evidence by CI run ID, attempt and matrix job. The
observer never reads PR artifacts. Successful pushes can also include merged
pytest file timings.

Queue is job creation to start; execution is start to completion. Time from
attempt start includes dependencies, and uses `run_started_at` on reruns.
Jobs reused by GitHub from earlier attempts are marked `carried_over`,
not warnings, and contribute no new time.
The CI latency column measures creation to last non-skipped job completion
for successful first attempts. `updated_at` can change months later. Queue
and job timings pool jobs on attempt 1. GitHub can report a different
`created_at` on each retry: use the lowest available attempt number for
the UTC week, regardless of download order. P50/P95 are nearest ranks,
not averages of per-run percentiles. Count `failure`, `timed_out` and
`startup_failure` as failures; only those outcomes and `success` enter
rates. Identical downloads count once; conflicting copies fail.

A recovery means attempt 1 failed and **any** later attempt of that run passed.
The recovery denominator is first failures with an observed success/failure
retry. Missing first attempts and cancelled-only retries cannot establish
recovery. Candidates can reflect infrastructure failures, not just flaky tests.

## Test evidence

The original CI run (not the observer) keeps `ci-cases-<run>-<attempt>-*`
artifacts for 14 days. Each pytest shard and Vitest write case IDs, times in
seconds and outcomes, without tracebacks, captured output or DOM snapshots.
Pytest includes setup and teardown. Parameter values are replaced with a
stable hash. Vitest keys include the project, relative file and declared
suite/test names; dynamic labels use fingerprints. Only identical siblings
need a collection-order suffix. Treat this data as untrusted, especially
on PRs. A missing report is not a passing suite.

Only on attempt 1, a non-DB shard with 1–5 failures, all in test calls,
diagnoses the failed node IDs once in a fresh serial pytest process from
the pytest root with a 45-second limit. `diagnostic.passed_on_replay` is evidence to investigate
ordering, load and timing, not a verdict. The original failure stays red.
There is no automatic replay of a used test database, collection failures,
setup/teardown failures, or Vitest jobs.
