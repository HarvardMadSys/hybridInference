# Gateway performance: what we kept, what we removed, and why

December 2026 · Synthetic HTTP and SSE workloads · [Capacity tracker #2118](https://github.com/HarvardMadSys/hybridInference/issues/2118) · [Data and definitions](data/README.md) · [Repeat the evaluation](reproduce.md)

At 400 requests/s, one client reported **24,000 successful HTTP responses**.
After the gateway drained, **8,737 of those responses had no matching log**.
The test failed. That [early comparison](data/generators.csv) changed what we
count as capacity: the gateway has to deliver the answer, account for the work,
persist the required records and release the resources.

Three questions drove the subsequent work:

| Question | What the measurements support | Decision |
| --- | --- | --- |
| Should Rust own the stream? | An independent worker nearly halved gateway CPU per stream on a narrow Fixed Chat path. It did not serve the Nimbus → RouteWise workload. | Retain the experiment as a reference, not a production dependency. |
| Can Python handle less work per event? | Yes. Avoiding duplicate conversion helped. Processing a whole burst before delivering its first event changed what a client saw on error. | Keep one owner of protocol state per surface. Separate transport batching from state transitions. |
| Where should the next mixed-load experiment start? | In a two-worker diagnostic, 5,907 of 5,940 shared settlement batches held just one reservation. A separate mixed run failed delivery under connection-pool pressure. | Measure settlement efficiency and overload recovery separately. Do not trade accounting visibility for throughput silently. |

This is a historical evaluation, not a release benchmark. The code index is
anchored at [`8fb3bf956`](https://github.com/HarvardMadSys/hybridInference/commit/8fb3bf9561136aa163c73f11cf830e9aa6d04dd6).
Some measurements come from earlier or unpublished candidates. A result belongs
to the configuration that produced it, not to every PR that reused some of its code.

## 🧭 How to read the results

The clients used paced mock providers, not GPUs or production traffic. **C64**
means a target of 64 concurrent long streams, not 64 continuously active streams.
**R200** means 200 scheduled short requests/s, not necessarily 200 successes/s.
One fully used core is 100% CPU; two busy workers can exceed 100%. A change
from 40% to 30% saves 10 percentage points (pp), or 25% relative.

Compare within a row or a named experiment. Prompt size, generation speed,
grouping at the upstream, probe level, worker count, accounting mode and disk
durability all changed between experiments. Unless labeled otherwise, multi-run
latency summaries below aggregate **window percentiles**, not pooled requests.
TTFT is time to first output. Added TTFT removes the matched upstream time.
An SSE content event is not necessarily one token, socket read or HTTP write.

```mermaid
flowchart TB
    accTitle: Where gateway costs appear
    accDescr: Admission precedes an upstream attempt. Events traverse the stream path repeatedly. Accounting and logs can finish after the client response, so a benchmark must also drain and reconcile.
    request["Per request: identity and budget reservation"] --> attempt["Per attempt: route and contact upstream"]
    attempt --> event["Per event: parse, translate and account"]
    event --> send["Deliver output or report a terminal error"]
    send -->|More input| event
    send -->|End or disconnect| cleanup["Close upstream and release resources"]
    cleanup --> drain["Drain settlement and logging"]
    drain --> audit["Reconcile client, upstream, ledger and log"]
```

The diagram describes what to measure, not a universal order of callbacks.
For example, a stored Responses turn must be available before its completion
event is sent. Retry and cancellation create additional paths.

## 🔎 Establishing a baseline

### The load generator is part of the experiment

The [first throughput sweep](data/throughput.csv) used Fixed routing, a
1 KiB synthetic prompt and a 10 ms mock delay. It varied rates, accounting,
content logging, pool size, database storage, contention and instrumentation.
The [independent Go versus k6 check](data/generators.csv) alternated clients
against one worker with local accounting and persistent PostgreSQL 15.
Each formal window followed 15 s of warm-up and lasted 60 s.

| Offered RPS | Go windows passing integrity | k6 windows passing integrity | What failed |
| ---: | ---: | ---: | --- |
| 200 | 3/3 | 3/3 | Neither generator lost requests or logs. |
| 250 | 3/3 | 3/3 | Integrity passed; not every run met a 250 ms P99 budget. |
| 300 | 1/3 | 1/3 | Missing logs, errors and, for k6, missed arrivals. |
| 400 | 0/1 | 0/1 | Even the all-200 k6 run lost logs. |

These are historical limits of that build, not limits of the current server.
After [batched log inserts](https://github.com/HarvardMadSys/hybridInference/pull/2289),
three 60 s runs each delivered all scheduled requests at local R300 and shared
R200. Shared R250 delivered 44,999/45,000.[^progress]

### What reached the Python gateway

Each link points to the implementation and its original verification. The
comparisons use different baselines; do not add the savings.

| Change | Evidence and scope |
| --- | --- |
| [Messages framing](https://github.com/HarvardMadSys/hybridInference/pull/2144), [compact UTF-8 requests](https://github.com/HarvardMadSys/hybridInference/pull/2164), [SSE parsing](https://github.com/HarvardMadSys/hybridInference/pull/2165) | A 100k-character CJK request shrank from 600,064 to 300,058 bytes. Parser microbenchmarks improved by 26–42% depending on frame shape and grouping. These are not whole-gateway CPU reductions. |
| [Bounded affinity and waiter operations](https://github.com/HarvardMadSys/hybridInference/pull/2166), [published view caching](https://github.com/HarvardMadSys/hybridInference/pull/2550) | 5,000 affinity writes took 155.57 → 3.09 ms; a two-endpoint Chat view lookup took 207.0 → 18.9 µs. Both are component tests. |
| [Keep structured chunks through routing](https://github.com/HarvardMadSys/hybridInference/pull/2283) | C128 gateway CPU 70.71 → 64.85%; C192 99.13 → 92.34%. Removed redundant JSON conversions, not protocol validation. |
| [Reuse stream timers](https://github.com/HarvardMadSys/hybridInference/pull/2288) | C128 CPU 63.86 → 55.45%; added TTFT P99 73.25 → 42.25 ms. At C192, candidate P99 still ranged from 43.35 to 57.15 ms. |
| [Freeze startup objects](https://github.com/HarvardMadSys/hybridInference/pull/2408) | About 93% shorter worst GC pause in two rounds. A second freeze and higher thresholds did not show repeatable end-to-end gains and could retain retired routers.[^gc] |
| [Synchronous pool telemetry](https://github.com/HarvardMadSys/hybridInference/pull/2587), [request-pool release and auth query](https://github.com/HarvardMadSys/hybridInference/pull/2589) | Asynchronous probe callbacks distorted attribution. Under the corrected probe, connection release took 51.7–66.1% of request-pool hold time in the tested setup. The stateless release contract is specific to this pool. |
| [Local spend and log batching](https://github.com/HarvardMadSys/hybridInference/pull/2590) | At R200 on durable storage, 0/10 → 20/20 ms spend/log windows reduced increment calls from 14,785 to 2,380 and log calls from 5,408 to 3,075. Short P99 increased from 19.56 to 29.31 ms. This did **not** set a 20 ms shared settlement timer. |
| [HTTP and middleware](https://github.com/HarvardMadSys/hybridInference/pull/2592), [Chat route and codecs](https://github.com/HarvardMadSys/hybridInference/pull/2593), [rounding and response parity](https://github.com/HarvardMadSys/hybridInference/pull/2597) | Split a [combined candidate](https://github.com/HarvardMadSys/hybridInference/pull/2591) into reviewable changes. Preserve dependency lifetimes, headers, error status and quota decisions. |
| [Messages routing](https://github.com/HarvardMadSys/hybridInference/pull/2595), [stateless streaming JSON](https://github.com/HarvardMadSys/hybridInference/pull/2598) | Keep route ownership and a single accounting path. The merged codec does not contain the experimental batch state machine. |

The measurement suite also changed: [streaming](https://github.com/HarvardMadSys/hybridInference/pull/2192),
[throughput](https://github.com/HarvardMadSys/hybridInference/pull/2282),
[versioned runs](https://github.com/HarvardMadSys/hybridInference/pull/2318),
[reconciliation](https://github.com/HarvardMadSys/hybridInference/pull/2543),
[multi-worker checks](https://github.com/HarvardMadSys/hybridInference/pull/2545),
[mixed traffic](https://github.com/HarvardMadSys/hybridInference/pull/2574),
[protocol checks](https://github.com/HarvardMadSys/hybridInference/pull/2578)
and [routing scenarios](https://github.com/HarvardMadSys/hybridInference/pull/2596).
Comparing latency across different probes can easily misattribute a harness
change to the gateway.

## ⚙️ Three different Rust experiments

### 1. Forwarding only

In [three rotating six-second runs](data/forwarding.csv) at 2,000 HTTP RPS,
the median CPU for the Python, Go and Rust proxies was 62.3%, 19.9% and 13.3%.
Each delivered 36,000/36,000 across its runs. At 5,000 RPS, Python delivered
61,196/90,000; Go and Rust each delivered 90,000/90,000. At C256 the three
proxies all delivered about 25.5k frames/s, using 75.3%, 44.2% and 37.3% CPU.

The proxies did not select routes, check budgets or persist charges. The full
gateway was a **separate reference** at R250 and C64. Dividing proxy throughput
by gateway throughput does not estimate the benefit of rewriting the gateway.

### 2. A separate worker owning stream I/O

The Linux prototype handed an authorized client connection to a local Rust
process. Python retained route ownership and settlement. A durable ticket
recorded what could be recovered after a process died. This required
coordination of socket ownership, mixed versions, cancellation, acknowledgments,
draining and recovery. The default was off. Only explicitly streaming,
single-choice plain-text Chat on a supported Fixed route was eligible.
Tools, automatic model selection, Messages and Nimbus → RouteWise were not.

| Candidate | Result | Why it matters |
| --- | --- | --- |
| [v10](data/worker-v10.csv) | 10 of 12 stream windows completed before the run stopped; 3 passed. C64 median CPU fell 7.24 → 5.43 ms/flow, but added TTFT P99 rose 26.45 → 56.95 ms. | A CPU win can fail latency acceptance. Do not impute the missing C96 or JSON controls. |
| [v2.3 RC4](data/worker-v23.csv) | C96 throughput rose from about 96 to 138 streams/s. Candidate added P99 was 86.65 and 103.50 ms. None of the four C64/C96 pairs met all gates. | Pooled IPC and receipt batching helped without clearing the service targets. |
| [v2.4](data/worker-v24.csv) and [v2.5](data/worker-v25.csv) | Moving tickets from SQLite to PostgreSQL shifted work into the database. v2.5 same-disk paired gateway **plus PG** CPU rose 17.71% at C64 and 14.28% at C96. [Five failed windows](data/worker-v25-audit.csv) contained 1,815 errors. | The [Python comparison](data/worker-gates.csv) and storage comparison answer different questions. Include stopped windows and [scaling trials](data/worker-scale.csv). |
| [v2.6 early](data/worker-v26-early.csv) | 40 low-interference windows, 33 passing delivery. Pure PG versus Python saved 51.17% and 45.21% gateway CPU/flow at C64 and C96, respectively. | The roughly 50% result refers to this specific candidate and traffic. |
| [v2.6 RC7](data/worker-v26-rc7.csv) | Revised startup, accounting and version negotiation. The 40-window series included storage, Python and worker-count controls, not 40 independent tests of one speedup. | The candidate was not merged. It changed 149 files relative to `6ae35063f`, including non-Rust optimizations. |

**RC7, same-version control.** One CPU shared by Python and Rust, 768 MiB,
disk-backed PostgreSQL 15, 64 frames at 10 ms intervals. Two 60 s windows per
arm in alternating order, gate 2. Gateway CPU includes both processes, not PG.

| Concurrency | CPU ms/flow, Python → worker | Streams/s | Added TTFT P99, ms |
| --- | ---: | ---: | ---: |
| 64 | 9.652 → 4.976 (−48.4%) | 98.31 → 96.05 | 20.45 → 35.70 |
| 96 | 8.620 → 4.806 (−44.2%) | 116.44 → 143.38 | 628.00 → 39.45 |

At C64, throughput and first output got worse. At C96 the Python reference
was saturated. At C192, even two workers in the separate shared-accounting
test saw 73.95 ms added P99 and 93.6% active occupancy. The worker was useful
evidence about I/O, not a drop-in solution for the target workload.

### 3. An in-process extension versus a different unit of work

In the [codec comparison](data/codec-bakeoff.csv), all arms shared Python
hot-path changes. The two batch arms also changed how data crossed the queue.
At C64 with tool calls and reasoning, one frame per read cost 39.10% CPU
with the original path, 33.60% with batched `msgspec` and 32.40% with batched
PyO3. With eight frames per read, the figures were 26.90%, 16.00% and 16.05%.
The native codec was faster in isolation, but these two batch arms effectively
tied on that burst workload.

One earlier integrated baseline used 35.4% CPU in the burst case. Comparing
it to 16.0% gives a roughly 55% reduction **across multiple changes**.
It is not a measurement of the JSON library alone. An early Messages
candidate also looked promising in the [C64 comparison](data/candidate-r2.csv)
(37.575 → 23.30%). Later tests found divergent disconnect accounting and
terminal-frame handling. Those results describe a rejected design.

## 🧪 What survived the correctness checks

### Separate parsing, state and delivery

An upstream read can contain `text → malformed tool arguments → more text → usage`.
An early Responses implementation advanced the session through the entire
burst before translating it. If translation threw in the middle, the client
lost the valid prefix, yet the session could include the tail. Changing only
the read boundary changed the result.

The revised [per-event candidate #2643](https://github.com/HarvardMadSys/hybridInference/pull/2643)
at `b6b0b8ae9` removed cross-chunk coalescing. It kept natural reads,
incremental UTF-8 fallback, bounded queue-size screening for common scalar
deltas and per-event Responses serialization. Splitting the bad tool call
from the prefix or delivering both together again produced the same prefix,
an incomplete stored turn, and no later usage in the session. The malformed
arguments still raise; the fix is about the events **before** the error.

Two other regressions explain the boundaries. A nullable frame counted as
276 bytes by the queue's exact function, above the old 264-byte estimate.
The revised 304-byte allowance also covers the tested 286-byte extreme.
Two 40,000-character deltas previously produced one 80,302-byte Chat yield
despite a 64 KiB threshold. The revised path yielded them separately. This
does not impose a 64 KiB limit on individual events.[^parity]

### Which optimization bought what?

| Isolated question | Gateway CPU comparison | Interpretation |
| --- | --- | --- |
| [Messages JSON and GC](data/codec-gc.csv), C64, four frames/flush | Standard library → `msgspec` only: 37.495 → 37.243% (1 worker, local); 159.335 → 157.273% (2 workers, shared, R200) | About 0.7% and 1.3% relative. Four 8 s windows per cell. The extra GC policy was not retained. |
| [Reuse translated Messages text](data/messages.csv) | One worker: 51.41 → 49.11% with single frames; 39.13 → 34.50% with four. Two workers + R200: 171.44 → 170.31%. | Reuse known text without reparsing the gateway's own output. Not tested for all native events, tools or slow readers. |
| [Early Chat fast path](data/chat-ablation.csv), C64 | Baseline → full candidate: 31.680 → 30.025%. In a **different** comparison, no merge → merge: 30.480 → 30.215%. | Full candidate −5.22%; incremental ready-only merging −0.87%. Neither establishes the speedup of the revised candidate. |
| [Stateless Rust parser](data/chat-ablation.csv) on that full candidate | 30.32 → 30.41% for long streams; 164.17 → 163.02% for mixed traffic | Small, inconsistent marginal change. This does not test a worker that owns HTTP I/O. |
| [Early Responses](data/responses-early.csv), C64 | 10.814 → 10.108 ms/request with single frames; 10.111 → 9.138 with four | Fixed routing, mock dependencies and in-memory storage. The measured coalescing was later removed. |

The [Chat mixed comparison](data/chat-ablation.csv) saved 1.51% CPU relative
to the baseline, while mean window P99 rose from 102.00 to 117.13 ms for
added TTFT and from 116.46 to 126.20 ms for short requests. Two windows per
arm are insufficient to establish a latency regression or rule one out.
Discard the earlier noisy 28.4% estimate. Comparing 31.68% with 30.48% across
two experiments is not a paired test of `b6b0b8ae9`, either.

The [single-task streaming branch](https://github.com/HarvardMadSys/hybridInference/pull/2588)
reported approximately 110 → 87 µs/frame at C250 for a subset of its changes,
and 108.2 → 73.7 µs/frame with companion optimizations. Those results are not
in the merged JSON change. Similarly, the [historical combined stack](data/stack-comparison.csv)
used 71.8 → 38.0% CPU for local R200. It included unpublished changes.
Its six-worker C1200 result (47,124 frames/s) and four-worker one-hour run
(C256 + R500) do not meet a **single-worker** target.

## 📊 Two workers with shared accounting

The most recent Chat tests used `b6b0b8ae9`, Nimbus with simulated 50%
declines to RouteWise, two pinned workers, four request-pool connections
per worker and private tmpfs PostgreSQL. These runs measure the gateway,
not durable write capacity. Both long and mixed runs requested C64, 128
frames/stream at 25 ms intervals with up to four frames per upstream flush.

The [six 8 s controls](data/chat-8s.csv) averaged 35.65% CPU for long streams,
130.20% for R200 alone, and 164.57% combined. That puts the short-only cost
near 6.51 ms of gateway CPU per offered request. It does not identify the
CPU owner of every request in the mixed run. The [sampling profile](data/profile.csv)
suggests looking beyond the codec: routing, authentication, storage and HTTP
all appear on the short path. A non-streaming Chat client can still use
[buffered upstream streaming](../../../apps/backend/serving/servers/routers/completions.py)
when a route has stream-only admission.

**Five 30 s repeats after 5 s of short-request warm-up.** Each scheduled
6,000 short requests. The table preserves the [entire series](data/chat-30s.csv),
including the failed run. Short latency is end to end.

| Repeat | Short only: CPU / P99 ms | Mixed: CPU / P99 ms | Mixed short successes | Mixed pool wait P99 ms, worse worker |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 136.39% / 31.67 | 163.09% / 33.60 | 6,000 | 0.05 |
| 2 | 139.35% / 45.30 | 164.72% / 5,104.40 | 5,105 | 3,005.00 |
| 3 | 146.07% / 54.24 | 172.89% / 84.76 | 6,000 | 3.25 |
| 4 | 132.21% / 40.55 | 164.38% / 34.88 | 6,000 | 0.05 |
| 5 | 128.55% / 23.35 | 164.87% / 38.48 | 6,000 | 0.05 |

Short-only delivery passed (30,000/30,000). Mixed delivery **failed**
(29,105/30,000 short successes). Repeat 2 had 785 short resource errors,
110 policy rejections and 31 long resource errors. Routing and accounting
passed; neither cancels the delivery failure. The failed run used about as
much gateway CPU as the successful runs but delivered far less work.

The earlier cold short-only windows had 176.84 and 226.33 ms P99.
Warm-up and longer windows reduced the observed tails, but both changed
together. CPU contention, plan selection and automatic database maintenance
are hypotheses, not established root causes. In particular, a high scan
count on a small table is not a query plan, and a diagnostic run's maintenance
counters cannot explain a spike in a different run. [Other limit controls](data/candidate-r3.csv)
also show why a run with incomplete delivery must not be ranked by CPU alone.

## 🧾 What PostgreSQL actually did

Two additional instrumented 30 s runs collected [driver operations](data/pool-operations.csv),
[application timings](data/app-operations.csv), [batch histograms](data/batches.csv),
[statement statistics](data/statements.csv), [table activity](data/table-activity.csv)
and [database totals](data/postgres.csv). Do not splice them into the five repeats.

| Diagnostic | R200 | C64 + R200 |
| --- | ---: | ---: |
| Settlement batches / members | 5,940 / 5,995 | 6,092 / 6,590 |
| Batches with just one member | 5,907 (99.44%) | 5,635 (92.50%) |
| Statement calls | 161,669 | 170,302 |
| Summed statement execution time | 9,058.89 ms | 10,097.06 ms |
| Cost increment statement | 3,604.08 ms | 3,865.76 ms |
| WAL bytes | 32,834,528 | 35,838,555 |

In the short-only run, the request and general pools recorded 41,987 and
68,626 operations. That is 18.44 operations per offered request. Allowing
one reset per general-pool return gives **about 19.81 round trips**, a model,
not a packet trace. The database recorded **26.94 statement calls** per
offered request. A single admission call includes `BEGIN` and three `SET LOCAL`
statements. General-pool reset sends multiple statements outside the proxy.
These totals include background work, not 19.81 sequential waits by the client.

The cost increment statement accounted for 39.79% of measured SQL execution
time, **not** 39.79% of gateway or database CPU. Combining three requests
may save transactions but still update three different accounts. Both workers'
distinct-user histograms matched their batch-size histograms in these runs.
Even if mean batch size reached three, keeping 11 modeled round trips per
batch would save about 1,445 trips/s, or 36.5% across the two pools. That
is a projection; the experiment did not measure such a window.

## 🧩 Where to continue

1. **Reproduce the overload first.** Compare equal warm-up and database age,
   capture CPU and lock waits on the same timeline as failures, and repeat
   with persistent storage. Keep failed windows. Test a recovery segment.
2. **Change one settlement variable.** Compare no added wait with bounded
   waits, keeping the transaction unchanged. Measure completion-to-commit
   delay and near-quota decisions in another worker. A reservation is an
   estimate: if 0.30 was held but 0.50 was charged, the other worker sees
   only 0.30 until commit. If the cost was 0.10, the direction reverses.
   A delayed write is not unconditionally conservative.[^spend]
3. **Reduce handoffs without advancing business state.** Carry only already
   available input, limit both events and bytes, and consume in order.
   Compare errors, cancellations, usage, stored output and leases before
   measuring speed. Do not implement a second billing path for a fast codec.
4. **Use a full-path acceptance test.** The proposed single-worker goals
   remain unverified: 1,000 active streams at 40,000 frames/s for one hour
   after warm-up, added TTFT P99 below 50 ms and gateway failure rate below
   0.1%; separately, 1,000 successful short requests/s.[^target]

[^progress]: [Earlier capacity checkpoint and workload limits](https://github.com/HarvardMadSys/hybridInference/issues/2118#issuecomment-8062052142).
[^gc]: [Six-run GC comparison, including interference and the router lifecycle test](https://github.com/HarvardMadSys/hybridInference/pull/2362#issuecomment-8061389674).
[^parity]: [Responses regression](https://github.com/HarvardMadSys/hybridInference/blob/b6b0b8ae9980cc4e2b538e5580c811fb8646c8d2/tests/unit/serving/protocols/test_json_codec.py) and [queue bound cases](https://github.com/HarvardMadSys/hybridInference/blob/b6b0b8ae9980cc4e2b538e5580c811fb8646c8d2/tests/unit/serving/test_stream.py).
[^spend]: [Reservation visibility across a real PostgreSQL commit](https://github.com/HarvardMadSys/hybridInference/blob/8fb3bf9561136aa163c73f11cf830e9aa6d04dd6/tests/integration/serving/storage/test_shared_spend_postgres.py#L157-L179).
[^target]: [Gateway capacity targets and scope](https://github.com/HarvardMadSys/hybridInference/issues/2118).
