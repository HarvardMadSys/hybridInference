# December 2026 evaluation data

[Report](../README.md) · [Reproduction and checks](../reproduce.md) · [Benchmark manual](../../../README.md)

These are **reduced historical measurements**, not `trial.json` bundles.
They preserve numeric outcomes and workload labels from the available run
records. They omit request bodies, identifiers, SQL text and parameters,
host information, credentials, raw profiles, binaries and private source.
Do not feed these CSVs to `benchmark.compare`. They include overlapping
views of the same runs, diagnostics and aggregates. Do not sum the files
to obtain an experiment or request count.

* A blank means unavailable or not applicable, never a measured zero.
  Boolean checks refer to the harness of the time. `valid` alone is not
  a successful delivery or an SLO verdict.
* `gateway_pct` and `cpu_pct` use 100% per core. `gateway_ms` in the
  worker series is CPU time per completed request, including the side
  process where used. `pg_ms` is database CPU per request where available,
  **not** the SQL timer in `statements.csv`.
* Rates are per second. `fps` counts frames, not tokens. `goodput` is
  short requests/s meeting the run's latency budget, usually 250 ms.
  `first` or `client` measures client latency; `added` subtracts matched
  upstream time. `gap` measures inter-frame latency. `p999` means P99.9.
* A repeat index is local to a workload and arm. Some archives sort by
  arm rather than execution time. Printed measurements retain source
  rounding. Aggregating rounded values can differ in the last digit.
* Short Git IDs name historical inputs. Some are local experiments or
  integration trees, not public Git objects. The [public implementation
  index](../README.md#what-reached-the-python-gateway) is the reference
  for code that actually landed.

## 🔬 Baselines and controls

| File | Unit of observation | Interpretation |
| --- | --- | --- |
| [throughput.csv](throughput.csv) | 98 early request-throughput windows | Baseline `90f69736a`, synthetic Fixed Chat. Includes calibration, overload, cancellation, payload, pool, contention, logging, instrumentation and recovery variants. `disk` distinguishes disk-backed and memory-backed runs. `expected_micro` and `charged_micro` are synthetic micro-USD totals. `row` indexes the export; compare only within a matched group. |
| [generators.csv](generators.csv) | 44 generator records | Fixed Chat, 1 KiB prompt, 10 ms mock, persistent PG15, 256 in-flight limit. Only `phase=run` (20 rows) is the Go vs k6 comparison. `missing` counts successes without a matching log; `left` is the remaining reservation count. `complete` is the original integrity check, not a latency verdict. |
| [forwarding.csv](forwarding.csv) | 51 six-second windows | Prototype `ce26c27a9`. `level` is scheduled requests/s for HTTP and concurrency for SSE. `goodput_or_fps` is HTTP goodput or delivered SSE frames/s; `client_p99_ms` is end-to-end or TTFT respectively. `gateway` is the full reference; `python`, `go` and `rust` are minimal proxies. Three rotating repeats per point. |
| [stack-comparison.csv](stack-comparison.csv) | 14 historical summary rows | One worker on Linux x86-64, persistent XFS PG15, `fsync`, `synchronous_commit` and `full_page_writes` enabled. Compares a December 13 snapshot to a December 28 experimental stack, including unmerged work. Long-only offered 250 streams at 40 frames/s each. A saturated baseline sometimes lost work: at local C64 + R300 it lost 7,536 logs. Not a per-PR comparison. |

## ⚙️ Independent stream worker

The series evolved from a Linux socket handoff to durable dispatch tickets,
pooled IPC, settlement receipts and alternative ticket stores. The **ticket**
store could be SQLite or PostgreSQL; the business ledger still used PostgreSQL.
`c64` and `c96` are closed-loop tests; `json250` is a separate open-loop
non-streaming control. In the later gates the mock emitted 64 text frames
at 10 ms intervals. The stream gate checked added TTFT P99 below 50 ms and
at least 95% of target activity and frame rate, in addition to correctness.
CPU savings alone do not imply that gate passed.

| File | Scope | Interpretation |
| --- | --- | --- |
| [worker-v10.csv](worker-v10.csv) | 10 completed 15 s windows | ARM64, one shared CPU, 768 MiB, durable PG15. `process` is the Rust worker. `active` is a count. CPU includes ramp and drain; `steady_flows` counts steady arrivals that completed. Stopped before the third C96 pair and JSON tests. |
| [worker-v23.csv](worker-v23.csv) | 197 historical rows | Exploratory matrices and diagnostic probes, not independent repeats of a single test. `stage` distinguishes Python, journal, pooled transport and receipt variants. Filter `series=matrix-rc4` for the final 60 s series. `window` encodes load and order. `added_p99_ms` is added latency, not JSON end-to-end latency. |
| [worker-v24.csv](worker-v24.csv), [worker-v25.csv](worker-v25.csv) | 98 and 83 storage windows | `main` compares ticket stores on the original layout, `xfs` on the same device, `delay` adds ticket-path delay, `legacy` also changes code and `delivery` is a confirmation series. `key_p99_ms` is added TTFT for streams and end-to-end latency for JSON. `quiet` is an interference filter, not success. Some runs only have aggregate evidence below. |
| [worker-gates.csv](worker-gates.csv) | 9 paired summaries | Same-generation Python vs worker. `concurrency=0` means JSON. `saving_pct` uses the original paired calculation, not the ratio of the two medians. `manual` means a separate JSON check. |
| [worker-scale.csv](worker-scale.csv) | 62 scaling windows from v2.4–v2.5 | Keep `series`, `storage`, `shared` and `workers` fixed when comparing like workloads. `completed` includes boundary requests, `window_completed` does not. `verified` concerns reconciliation. `accepted` is the original sample filter, not a global release verdict. |
| [worker-v25-audit.csv](worker-v25-audit.csv) | 32 groups covering all 128 formal windows | Includes failed and interrupted runs outside the paired tables. `requests` counts successes, `attempts` includes errors, `unverified` counts successes without per-request evidence. 1,215,665 attempts, 1,815 errors in five windows, 13,961 unverified successes. Do not add this file to the individual windows. |
| [worker-v26-early.csv](worker-v26-early.csv) | 40 audited 60 s windows | Early RC2 application tree, not RC7. `gate1a` and `gate1b` compare ticket storage layouts; `gate2` compares worker and Python; `gate3` changes worker count. `p99_ms` is client end-to-end for JSON, added TTFT otherwise. Suspect two-worker activity/delivery denominators are omitted, not silently corrected. |
| [worker-v26-rc7.csv](worker-v26-rc7.csv) | 40 window counts from the final candidate report | Candidate `0dade5cee`, Linux x86-64, PG15. `1a`: original storage layout, `1b`: same-device ext4, `2`: PG-only worker vs Python, `3`: one vs two workers sharing two CPUs. `sq` = SQLite. **Only** `completed`, stream `added_p99_ms` and gate 3 `window_rps` are per-window. `pair_*` and `arm_peak_mib` are arm summaries repeated on both rows; never treat them as two observations. |

For storage comparisons, match adjacent arms within a workload and round.
In v2.4, the host/sibling busy limits were 28%/10%; rejecting either
window rejected the pair. In the original layout only two of six C64
pairs qualified. Retain the non-qualifying rows to see selection effects.
CPU and memory scopes differ between experiments.

## 🧪 In-process streaming and protocol experiments

| File | Unit of observation | How to compare |
| --- | --- | --- |
| [codec-bakeoff.csv](codec-bakeoff.csv) | Six arm-mean comparisons | `ed823e587`, mirrored standard library → msgspec → PyO3 → PyO3 → msgspec → standard library. Plain Chat: 200 frames × 25 ms. Tool/reasoning and translated Messages: 128 × 30 ms. All three used the same Python hot-path baseline. `frames_per_read` is the intended upstream grouping, not a TCP guarantee. |
| [candidate-r2.csv](candidate-r2.csv) | 22 windows on `2f289c4a8` | Routing, mixed smoke and early batch-enabled Messages comparisons. Only `group=abba` has the CPU comparison. The batch version failed later protocol tests; not the merged codec. |
| [candidate-r3.csv](candidate-r3.csv) | 54 windows | `original`: earlier review matrix. `supplemental`: default upstream limits (initial 8, max 64). `limit512`: repeated with both limits set to 512, for isolation only. `base` and `cand` compare combined trees; `stdlib` and `msgspec` compare a setting within a candidate. `checks_ok` also requires complete delivery. Preserve all nine failed default-limit controls and four overloaded single-worker repeats. |
| [codec-gc.csv](codec-gc.csv) | 32 factorial windows + two controls | Messages, Nimbus → RouteWise, four frames/flush, upstream limits 512. Treat `arm` as a **string**: bit 1 enables msgspec, bit 2 extra GC tuning. Four blocks per workload on `3f5f1ba24`; `default` rows on `d2cd5de61` are checks, not a fifth block. |
| [messages.csv](messages.csv) | 27 rows, including 20 comparison windows | `d2cd5de61`, translated plain text only. Case names encode series/repeat, upstream frames per flush, workers, arm. A: baseline; P: reuse known text; G: merge ready output; D: both; Z: output counter. Use `a` and `b` for 1 worker/local, `x` for 2 workers/shared + R200. Exclude the entire `m` series from comparisons because of overlapping CPU assignments; `c` is diagnostic only. |
| [chat-ablation.csv](chat-ablation.csv) | 18 windows in four contrasts | C64, 128 frames × 25 ms, four frames/flush. `base` = `f1b5f1b50`, `full` = `1f5caee4d`, `no-merge` removes ready-only wire merging, `rust` adds a stateless PyO3 parser to `full`. First three contrasts: 1 worker, ABBA. Mixed: 2 workers + R200, ABCCBA. `leg` is local to the contrast. None of these rows measures `b6b0b8ae9`. |
| [responses-early.csv](responses-early.csv) | Eight local TCP windows | One worker, C64, 32 warm-ups and 256 timed requests per leg. A = baseline; B = early coalescing candidate. 128 frames, mock writes every 1 ms. In-memory store, authentication and concurrency dependencies replaced, timed requests `store=false`. `client_chunks_per_req` counts nonempty client chunks, not socket reads or system calls. |

The codec-only microbenchmark on 128 tool/reasoning frames took
2,188 / 1,069 / 383 µs for Chat and 3,467 / 1,467 / 356 µs for Anthropic
at one frame per input (standard library / msgspec / PyO3). At eight it
took 1,756 / 742 / 294 and 2,903 / 1,153 / 298 µs respectively. These
are historical summaries, **not** end-to-end request timings. The earlier
`fc9d33644` extension and `e1b48bc6a` integrated prototype were experimental
snapshots. An integrated Messages comparison reached 79.49 µs/frame vs
143.68 on its earlier baseline while also changing outer parsing and output
frequency. It cannot attribute that difference to a codec.

Two smaller [timeout](https://github.com/HarvardMadSys/hybridInference/pull/2644)
and [routing snapshot](https://github.com/HarvardMadSys/hybridInference/pull/2645)
experiments were closed, not merged. Local CPython 3.13 component checks
measured about 1.17 µs saved **per request** with 128 response-body messages,
not per frame. A model-entry check plus one attempt fell from 0.995 to
0.519 µs while sequentially seeding 1,000 models rose from 0.90 to 61.96 ms.
Neither experiment established a mixed-workload improvement.

## 📊 Two-worker Chat and PostgreSQL

All rows in this section are from the `b6b0b8ae9` evaluation family, using
synthetic accounts, shared accounting, Nimbus `decline_50`, cloud RouteWise
and private tmpfs PostgreSQL. The profiler and database instrumentations were
run separately from the unprofiled comparisons. See [the recipe](../reproduce.md).

| File | Rows | Meaning |
| --- | ---: | --- |
| [chat-8s.csv](chat-8s.csv) | 6 | Two repeats each: long C64, short R200 and mixed. Four-second ramp, no short warm-up. `hold` is request-pool connection hold time. |
| [chat-30s.csv](chat-30s.csv) | 10 | Five repeats each: short and mixed. `short_warm` is actual warm-up sends. `short_ok` counts successes from the cohort, including those completing after the window. `stream_events` and TTFT refer to long streams. Worker suffixes are local ordinals. Counts of pool operations and returns are window counters, not cohort counts. |
| [profile.csv](profile.csv) | 45 | One 8 s Python stack sampling pass per workload. `share_pct` = fraction of samples; `estimated_pp` = that fraction × unprofiled mean CPU. This is approximate attribution, not a native profile or removable CPU. |
| [pool-operations.csv](pool-operations.csv) | 32 | Per worker and pool. `seconds=8` uses the short-window controls; `30` uses the separate instrumented runs, not the ten repeats. `operations` includes transaction boundaries. `returned` counts hold-time samples. Query time here sums client-observed waits within a checkout. |
| [app-operations.csv](app-operations.csv) | 28 | Timed application calls per worker, including `await` time. Operations nest and overlap; do not add the durations to obtain CPU or request latency. |
| [batches.csv](batches.csv) | 12 | Per worker histograms: `size_N` counts batches of size N. Member counts and distinct-user counts describe the same settlements. `log_batch_sizes` excludes the single-row method; see `log_request_single` in application calls. |
| [postgres.csv](postgres.csv) | 2 | Database-wide deltas for the two isolated diagnostic windows. WAL in bytes. Transaction counters and filtered statement counters have different scopes. |
| [statements.csv](statements.csv) | 144 | 74 short-only and 70 mixed statement entries, ranked by summed execution time within each workload. Entries sharing a label can have different statement IDs. Identifiers and SQL text were replaced with operation families; `other` retains unclassified work. `rows` is PostgreSQL's reported count, not the number of counters changed by a CTE. |
| [table-activity.csv](table-activity.csv) | 20 | Selected `pg_stat_user_tables` counter deltas. `live_est` and `dead_est` are end-of-window estimates, not deltas or measured table bloat. |

Profile categories: `1a` authentication, quota and spend; `2a` logging,
tokenization and cost; `3` routing; `4` SSE, JSON and stream session;
`5` upstream HTTP and adapter; `6` input and request orchestration; `7`
middleware and context; `8a` FastAPI; `8b` Starlette/AnyIO; `8c` Uvicorn;
`10` benchmark probes. `db_*` groups driver frames by the closest classified
caller, including probe and server frames. These are not PG server samples.
The 500 Hz `ITIMER_PROF` handler walked Python frames on signal delivery.
The long, short and mixed runs collected 1,414, 5,223 and 6,717 samples.
CPU was 36.73%, 134.38% and 169.81% with sampling on. Native work and
scheduling can be attributed to the wrong Python frame.

These exports retain the reported precision. No historical candidate,
raw request trace or machine-specific configuration is required to check
the arithmetic. An experiment lacking public code can be reimplemented
from the stated design, but not exactly replayed from these summaries.
