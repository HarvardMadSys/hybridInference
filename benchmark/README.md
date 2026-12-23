# Gateway benchmarks

Run these commands from the repository root on Linux with uv, Go and Docker
available. Each benchmark starts a single gateway worker and a local mock
upstream. The Go load generator, mock, gateway runner and database setup live
in `common/`. The scenarios use synthetic accounts and local PostgreSQL 15.
Keep reports outside the checkout and review machine metadata before sharing.

## Streaming capacity

Run `make bench-streaming` to see the options. For a quick end-to-end check
of SSE delivery, time to first token and disconnect handling, run

```sh
out=$(mktemp -d)
make bench-streaming ARGS="--concurrencies 2 --accounts 40 --ttft-ms 10 --frame-interval-ms 20 --frames 100 --ramp-sec 1 --duration-sec 6 --output $out/stream.json"
```

The runner prints a Markdown summary and writes JSON to the specified file.
Use a comma-separated concurrency list and `--repeats` for longer runs.
The streaming runner uses `ops/dev/test-db-local.sh` and resets data in a
dedicated worktree-specific benchmark database. Only use `--db-name` for
a disposable database containing `_test_` in its name. The local test
container uses tmpfs and disables durability for speed.

## Request throughput

Run `make bench-throughput` to see the options. This scenario schedules
requests at fixed rates and reconciles responses with logs and accounting.
Use `lscpu -p=cpu,core` to select seven CPUs on distinct physical cores.
The first CPU runs the gateway. The next three pairs run the mock, load
generator and PostgreSQL respectively. Install `taskset` and adjust the
CPU list and device statistics path below to match the host.

```sh
out=$(mktemp -d)
make bench-throughput ARGS="--cpus 0,2,4,6,8,10,12 --block /sys/block/vda/stat --accounts 40 --rates 10,25 --direct-rate 100 --direct-seconds 2 --warm 1 --seconds 3 --output $out/requests"
```

The output directory must be new. It receives a configuration file and JSON
reports for the direct mock baseline and gateway trials. The runner creates
and removes a private PostgreSQL container for each invocation. It uses tmpfs
by default. Pass `--disk` to measure disk-backed writes. Keep storage mode,
CPU placement and workload settings fixed across comparisons.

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
