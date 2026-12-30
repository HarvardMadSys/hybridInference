# Repeating the gateway evaluation

[Findings](README.md) · [Data dictionary](data/README.md) · [Benchmark manual](../../README.md)

There are two different checks: recompute the historical numbers, or run the
workload again on a named checkout. The latter produces new evidence. It
does not reconstruct an unpublished Rust binary, experimental codec, custom
profiler or database instrumentation.

## 🔢 Check the published numbers

Run from the repository root with Python 3.11 or newer. This reads only the
CSV exports and does not need the gateway, a database or network access.

```sh
python3 - <<'PY'
import csv
from pathlib import Path
from statistics import mean, median

root = Path("benchmark/evaluations/2026-12-gateway/data")

def read(name):
    with (root / f"{name}.csv").open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))

for workload in ("short", "mixed"):
    runs = [r for r in read("chat-30s") if r["workload"] == workload]
    assert len(runs) == 5
    sent = sum(int(r["short_sent"]) for r in runs)
    ok = sum(int(r["short_ok"]) for r in runs)
    errors = sum(int(r["short_resource_errors"]) + int(r["short_policy_rejects"])
                 for r in runs)
    assert ok + errors == sent == 30000
    print(workload, f"{ok}/{sent}", "median window P99 (ms):",
          median(float(r["short_p99_ms"]) for r in runs))

    batches = [r for r in read("batches") if r["workload"] == workload
               and r["metric"] == "settle_member_batch_sizes"]
    n = sum(int(r["batches"]) for r in batches)
    members = sum(int(r["total"]) for r in batches)
    singles = sum(int(r["size_1"]) for r in batches)
    print("  members/batch:", round(members/n, 3), "singletons:", f"{singles/n:.2%}")

    pg = next(r for r in read("postgres") if r["workload"] == workload)
    sql = [r for r in read("statements") if r["workload"] == workload]
    assert sum(int(r["calls"]) for r in sql) == int(pg["statement_calls"])
    assert sum(int(r["wal_bytes"]) for r in sql) == int(pg["wal_bytes"])
    cost = sum(float(r["execution_ms"]) for r in sql if r["operation"] == "cost_increments")
    print("  cost increment share of SQL execution time:", f"{cost/float(pg['execution_ms']):.2%}")

for contrast, a, b in [("full", "base", "full"), ("send", "no-merge", "full"),
                       ("parser", "full", "rust"), ("mixed", "base", "full"),
                       ("mixed", "full", "rust")]:
    def cpu(arm):
        rows = [float(r["gateway_pct"]) for r in read("chat-ablation")
                if r["contrast"] == contrast and r["arm"] == arm]
        assert len(rows) == 2
        return mean(rows)
    print(contrast, a, "to", b, f"{cpu(b)/cpu(a)-1:+.2%} relative CPU")
PY
```

Expected short and mixed successes: 30,000 and 29,105. Expected mean settlement
sizes: 1.009 and 1.082. A negative CPU delta denotes lower utilization.
The contrasts are separate experiments; do not subtract deltas from different
contrasts to claim an isolated effect.

## 🧰 Run the two-worker workload

Use an isolated Linux test host, Docker, Go, `uv`, `taskset` and the locked
gateway dependencies. No production database, credentials, provider traffic
or user prompts are needed. Start with a clean checkout, record `git rev-parse
HEAD`, and follow the [setup guide](../../../docs/developer/contributing.md).
The source benchmark uses private PostgreSQL 16. Some historical tests used
PG15. Compare like with like.

Create a CPU plan outside the checkout using the [role-based plan format](../../README.md#role-based-cpu-plan-json).
Choose **two distinct physical cores for the gateway**, two each for the
generator, mock and database, and one for `nimbus`. Check SMT siblings,
cpuset restrictions and other jobs. The following numbers are illustrative,
not the original host's identifiers.

```json
{
  "version": 1,
  "gateway": [0, 1],
  "load": [2, 3],
  "mock": [4, 5],
  "postgres": [6, 7],
  "nimbus": [8]
}
```

Set `CPU_PLAN` to the path of your plan. Run this block with Bash. It
defaults to planning only; set `RUN_BENCH=1` explicitly to start services
and generate traffic. The output directory must be new for each invocation.

```bash
set -eu
: "${CPU_PLAN:?Set CPU_PLAN to your local CPU plan JSON file}"
out=$(mktemp -d)
echo "Evaluation output: $out"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
export UPSTREAM_CONCURRENCY_INITIAL_LIMIT=256 UPSTREAM_CONCURRENCY_MAX_LIMIT=256
common=(
  --scenario mixed --mixed-mode sweep --sweep-direction grid
  --router nimbus --routing-profile differentiated --nimbus-mode decline_50
  --nimbus-cloud routewise --protocol chat --input-profile custom
  --workers 2 --topology ports --loop uvloop --http httptools
  --cpu-plan "$CPU_PLAN" --request-pool 4 --db private-tmpfs
  --accounting shared --accounts 256 --account-contention disjoint
  --no-single-controls --in-flight-limit 1024 --slo-ms 250
  --check regression --request-probe detail --prompt-bytes 256
  --long-pattern smooth --long-frames 128 --long-ttft-ms 50
  --long-frame-interval-ms 25 --long-prompt-bytes 256 --long-input-profile custom
  --short-frames 0 --short-ttft-ms 10 --short-frame-interval-ms 0
  --short-prompt-bytes 1024 --short-input-profile custom
)
run_case() {
  local name=$1
  shift
  local mode=(--plan-only)
  if [[ ${RUN_BENCH:-0} == 1 ]]; then mode=(); fi
  uv run --frozen python -m benchmark "${common[@]}" "$@" \
    "${mode[@]}" --output "$out/$name"
}
warm=(--ramp-sec 5 --short-warm-sec 5 --duration-sec 30 --repeats 5)
run_case short "${warm[@]}" --streams 0 --rates 200
run_case mixed "${warm[@]}" --streams 64 --rates 200 --frames-per-flush 4
```

For the older exploratory controls, keep the same function and use the
following **instead** of the two warm cases. The short side starts cold.
Do not mix these latency distributions with the warm series.

```bash
cold=(--ramp-sec 4 --short-warm-sec 0 --duration-sec 8 --repeats 2)
run_case long8 "${cold[@]}" --streams 64 --rates 0 --frames-per-flush 4
run_case short8 "${cold[@]}" --streams 0 --rates 200
run_case mixed8 "${cold[@]}" --streams 64 --rates 200 --frames-per-flush 4
```

The upstream cap is a **test control**, not a deployment recommendation.
Short requests set `stream: false` at the client. The gateway may buffer
an upstream stream for models with admission. In the grouped mock, the
first event is separate and subsequent groups are sent at the deadline of
their final event. Changing this setting changes arrival timing as well as
read size.

The archived diagnostics used a prebuilt Go engine with a stale-engine
override permitted. This recipe builds from source instead. Record the
engine source hash, actual binary, Python and PostgreSQL versions,
CPU allocation, effective limits, filesystem, durability settings and probe
mode. Do not compare a changed engine or changed probe as if the application
were the only variable.

## 📐 Evaluate a change

1. Run the same cases on baseline and candidate. Alternate order (for
   example A–B–B–A) and rotate which workload runs first. Record whether
   database state is reused. Compare seeded statistics and cold start
   separately. Run on durable disk before making a write-capacity claim.
2. Keep `manifest.json`, `trial.json`, `timeline.ndjson`, `histograms.json`
   and `summary.md` outside the checkout. Check the planned versus actual
   workers, delivered frames, attempt counts, active streams, error
   categories, P99, pool pressure, memory and queues during the run.
   A zero exit status or `valid=true` is not enough. `target_pass=null`
   is not an SLO pass. Preserve failed windows and explain any exclusions.
3. After drain, reconcile successful requests against upstream attempts,
   logs, charges, account/key/project counters and released reservations.
   Include retries and cancellation. Separate tests of the same account
   or project are necessary; disjoint traffic cannot validate contention.
4. Compare CPU **per successfully delivered unit** at matched load, along
   with success rate. Report the sum of gateway processes, including any
   side worker. Measure PG CPU separately. For a pure stream, divide CPU
   seconds by delivered content frames. Never divide all mixed CPU by
   only the long-stream frames.

### Database attribution

Use both `db_pools.request_pool_timings.stages.queries_total` and
`db_pools.general_pool_timings.stages.queries_total` from each worker's
[telemetry](../../common/gateway_runner.py). These count wrapped operations,
including transaction entry/exit. They exclude some pool housekeeping.
In the historical short diagnostic, `41,987 + 68,626 + 8,262 = 118,875`
modeled round trips. The last term estimates one reset per general-pool
return. Extra prepare steps or pipelining can break a one-to-one mapping.

For a separate diagnostic run, use a disposable DB with `pg_stat_statements`
enabled. Take database-wide snapshots once, not once per worker. Difference
calls, rows, summed execution time, buffer counters and WAL bytes between
the measurement barriers. Exclude diagnostic queries. Capture commit and
maintenance counters independently. Check for statistics resets and
evictions. A cumulative maximum is not a window maximum. Application
timings in this archive bracketed the awaited method; batch lengths came
from actual method arguments. The instrumentation is not part of the CLI.
Boundary requests and counter refresh can cause small mismatches.

Do not interpret `cProfile` coroutine `ncalls` as SQL or request counts.
In a CPython 3.13 / asyncpg 0.31 control with simulated I/O, 100 executor
operations produced 200 `_do_execute` calls, or 300 when preparation also
suspended. Unparameterized `execute` can bypass that method entirely.

### Correctness gates before a faster stream

Start with the existing [stream differential tests](../../../tests/unit/serving/servers/routers/test_stream_msgspec_parity.py),
[SSE parser tests](../../../tests/unit/serving/servers/test_sse.py),
[queue tests](../../../tests/unit/serving/test_stream.py) and
[shared accounting integration tests](../../../tests/integration/serving/storage/test_shared_spend_postgres.py).
Compare against an independent reference, not two flags that now select
the same implementation.

* Replay the same logical events in one read and across arbitrary UTF-8,
  CRLF, tool-argument and terminal boundaries. Test clean EOF and reset
  separately. A later bad event must not swallow an earlier valid prefix.
* Cancel before the first response, after each delivered event, with a
  full queue and during reader teardown. Compare status, observed usage,
  estimates, partial storage, logs, routing feedback and lease releases.
  A successful ASGI send is not proof of client receipt.
* For shared accounting, pause just before commit and check a second
  worker's decision with cost below, equal to and above the estimate.
  Exercise lost commit acknowledgments, duplicate batches, account erasure,
  day boundaries and shutdown. Keep the post-lock read in a fresh
  `READ COMMITTED` statement. A final balance alone cannot prove equivalent
  admission decisions.

Publish a new comparison with the exact revisions, input distribution,
per-window results and exclusions in [the capacity tracker](https://github.com/HarvardMadSys/hybridInference/issues/2118).
Review exports for machine metadata, identities, inputs and connection
details before sharing them.
