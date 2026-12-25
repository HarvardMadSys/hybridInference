# Gateway benchmarks

Run these commands from the repository root on Linux with uv, Go (or a verified
prebuilt Go engine binary) and Docker available. Each benchmark starts a local
gateway worker and a local mock upstream. The Go load generator, mock, gateway
runner, frozen run configuration, database isolation, and versioned reporting
live in `common/`. The scenarios use synthetic accounts and local PostgreSQL 15.
Keep reports outside the checkout and review machine metadata before sharing.

## Unified entrypoint (`make bench`)

Use `make bench` for versioned presets, dry-run planning (`--plan-only`),
role-based JSON CPU plans, private PostgreSQL selection, and unified versioned
report bundles (`manifest.json`, `trial.json`, `timeline.ndjson`,
`histograms.json`, `summary.md`):

```sh
# Dry-run plan (validates RunSpec, CPU plan, and resource budgets without starting services)
make bench ARGS="--suite smoke --plan-only"

# Single-worker streaming smoke with private PostgreSQL 15 and unified report bundle
out=$(mktemp -d)/smoke
make bench ARGS="--suite smoke --output $out"

# Single-worker throughput smoke with private PostgreSQL 15 and unified report bundle
out=$(mktemp -d)/throughput-smoke
make bench ARGS="--suite throughput-smoke --output $out"

# Compare two versioned report directories (rejects mismatched configs by default)
uv run python -m benchmark.compare "$out_base" "$out_candidate"
```

### Role-based CPU plan JSON

Pass `--cpu-plan /path/to/cpu-plan.json` to bind gateway, load, mock, and
PostgreSQL processes to distinct physical cores without SMT sibling overlap:

```json
{
  "version": 1,
  "gateway": [0],
  "load": [2, 4],
  "mock": [6, 8],
  "postgres": [10, 12]
}
```

### Prebuilt Go engine binary

By default, benchmarks compile `benchmark/common/engine.go` from source and
embed build metadata (`build_version`, `source_sha256`, `git_commit`). On hosts
without a local Go toolchain, cross-compile the engine on a build machine with
the same ldflags and pass `--engine-bin /path/to/gateway_bench_engine` (or set
`BENCH_ENGINE_BIN`). The runner records the binary SHA-256, build version, and
current source SHA-256 in `manifest.json`, and refuses binaries whose embedded
source SHA-256 does not match `benchmark/common/engine.go` unless
`--allow-stale-engine` is explicitly passed for diagnostics.

### Versioned report contract (schema v1)

Each run directory contains:

- `manifest.json` — git SHA/dirty state, Go engine provenance, sanitized runtime
  and CPU allocation, PostgreSQL durability/device metadata, frozen `RunSpec`,
  calibration summary, and copyable sanitized reproduction command.
- `trial.json` (plus `trials/<trial_id>/trial.json`) — delivery metrics,
  per-worker stats, warmup idle RSS, steady-state RSS, incremental memory per
  active stream (`null` when sampling conditions are insufficient), and layered
  verdict (`valid`, `delivery_pass`, `accounted`, `target_pass`).
- `timeline.ndjson` — timestamped RSS and probe samples.
- `histograms.json` — histogram bucket specification and summaries.
- `summary.md` — human-readable summary table linked to each trial.

`accounted` is `true` only when full reconciliation passes; unverified runs
(including streaming runs without per-request reconciliation and throughput `no-log` mode) record `null`.

## Streaming capacity (legacy entrypoint)

Run `make bench-streaming` to see the options. All existing flags, defaults,
and output formats remain supported. You can also opt into `--db-mode
private-tmpfs|private-disk`, `--cpu-plan`, `--engine-bin`, and `--report-dir`:

```sh
out=$(mktemp -d)
make bench-streaming ARGS="--concurrencies 2 --accounts 40 --ttft-ms 10 --frame-interval-ms 20 --frames 100 --ramp-sec 1 --duration-sec 6 --output $out/stream.json"
```

The runner prints a Markdown summary and writes JSON to the specified file.
Use a comma-separated concurrency list and `--repeats` for longer runs.
By default (`--db-mode shared-local`), the streaming runner uses
`ops/dev/test-db-local.sh` and resets data in a dedicated worktree-specific
benchmark database. Only use `--db-name` for a disposable database containing
`_test_` in its name. Pass `--db-mode private-tmpfs` or `--db-mode private-disk`
to run against an isolated disposable PostgreSQL 15 container.

## Request throughput (legacy entrypoint)

Run `make bench-throughput` to see the options. This scenario schedules
requests at fixed rates and reconciles responses with logs and accounting.
Use `lscpu -p=cpu,core` to select seven CPUs on distinct physical cores (or pass
`--cpu-plan`). The first CPU runs the gateway; the next three pairs run the
mock, load generator and PostgreSQL respectively. Install `taskset` and adjust
the CPU list and device statistics path below to match the host.

```sh
out=$(mktemp -d)
make bench-throughput ARGS="--cpus 0,2,4,6,8,10,12 --block /sys/block/vda/stat --accounts 40 --rates 10,25 --direct-rate 100 --direct-seconds 2 --warm 1 --seconds 3 --output $out/requests"
```

The output directory must be new. It receives a configuration file and JSON
reports for the direct mock baseline and gateway trials (pass `--report-dir` to
also write a unified versioned report bundle). The runner creates and removes a
private PostgreSQL container for each invocation. It uses tmpfs by default.
Pass `--disk` to measure disk-backed writes. Keep storage mode, CPU placement
and workload settings fixed across comparisons.

With `--cases`, the fault checks run in a separate disposable PostgreSQL
container before the rate ladder. Inspect `cases.json` for per-case issues.
The 1-second upstream deadline and quota edits apply only to those checks.

`accounted` checks logs and settlement after drain. A client can time out
while the gateway still completes or bills an interrupted request. Such a
request can reconcile but never counts toward `complete`. A confirmed
database refusal before upstream work can have no request log. Other
unlogged 5xx responses fail the audit. The diagnostic `no-log` mode skips
persistence checks and cannot qualify as a complete trial.

Host disk rates use `disk_sample_s` from load start through drain. The extra
wait for PostgreSQL statistics to refresh falls outside this interval.
