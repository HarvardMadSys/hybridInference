# Runner worker budgets

GitHub-hosted jobs keep `nproc` for pytest and Vitest's native default.
Backend checks and test jobs create the environment with the workflow's
Python minor explicitly. `uv python install` alone does not select that
interpreter on a host that already has another supported version.
Self-hosted jobs default to **2** for both. Only the runner service should
inject `CI_RUNNER_CPU_BUDGET` (one digit, 1–8, per runner, not per host).
Missing or invalid values fall back to 2. Leave it unset until measured;
visible CPUs do not tell you what other services share. Keep the sum of
simultaneous allocations within the host's available capacity.

## Compare worker counts

Run from the root of one clean checkout with frozen dependencies cached.
On an idle self-hosted runner with the default two-worker budget, specify
both counts explicitly:

```sh
uv run --frozen --python 3.12 --offline python -m ops.ci.benchmark_workers \
  --suite routing --workers 1 2 --repeats 3
```

Use the CLI default counts (2, 4, 8) only on a machine reserved for eight
workers. On a self-hosted runner, the service must already grant that budget;
don't override it in the job:

```sh
uv run --frozen --python 3.12 --offline python -m ops.ci.benchmark_workers \
  --suite routing --workers 2 4 8 --repeats 3
```

`routing` is a quick sample. Repeat with `shard-1` through `shard-4` (the CI
partitioner, with `--tier unit` when supported), `non-db` (all offline non-DB
tests), or `db`. Only `db` uses Docker. Before timing, `test-db-local.sh env`
prepares the checkout's databases for the largest requested worker count.
Each timed `run` still includes lock wait, preparation checks and pytest under
the checkout lock. Preparation and pytest use the benchmark's Python, so a
ready virtualenv can also run `python -m ops.ci.benchmark_workers` without
`uv` on `PATH`. Warm caches equally; avoid other runs.

Trials are serial, rotate order and respect the self-hosted budget. JSON on
stdout includes the revision, runner, wall samples and passes per median wall
second; logs go to stderr. Keep output outside tracked inputs. Failed tests,
no passes, different passing cases or checkout drift abort the comparison.
`--allow-dirty` fingerprints uncommitted files for exploratory trials only.

## Check concurrent PRs separately

For each existing PR run overlapping another on the same pool, set `run` and
`attempt` to its Actions run ID and attempt number. The raw timings are available
even if the corresponding CI Observability artifact is missing:

```sh
api="repos/{owner}/{repo}/actions/runs/$run/attempts/$attempt"
gh api --paginate "$api/jobs?per_page=100" --jq \
  '.jobs[] | select(.conclusion == "success" or .conclusion == "failure") |
  [.name, .runner_name, .created_at, .started_at, .completed_at] | @tsv'
```

Compare queue p50/p95 (job creation to start) and execution time for matching
executed jobs against quiet runs. Run-to-start also includes dependencies.
Prefer the smallest budget near peak throughput; verify Vitest stability and
concurrent PR completion times before increasing shared allocations.
