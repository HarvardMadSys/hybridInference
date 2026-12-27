# Gateway benchmarks

For the separate console benchmark, see [Frontend benchmarks](frontend/README.md).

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

# Two-worker mixed (long streams + short open-loop) smoke with same-config single-side controls
out=$(mktemp -d)/mixed-smoke
make bench ARGS="--suite mixed-smoke --output $out"

# Protocol parity, 3 input profiles, tool/reasoning, and anomaly/fault smoke (Chat & Messages)
out=$(mktemp -d)/protocol-smoke
make bench ARGS="--suite protocol-smoke --output $out"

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
  active stream (`null` when sampling conditions are insufficient), separate
  measurement/network-drain/backend-drain timings, per-request reconciliation
  audit, streaming disconnect check (`passed` / `failed` / `skipped` /
  `not_applicable`), and layered verdict (`valid`, `delivery_pass`, `accounted`,
  `legacy_pass`, `target_pass`).
- `timeline.ndjson` — timestamped RSS, load, and probe samples.
- `histograms.json` — histogram bucket specification and summaries.
- `summary.md` — human-readable summary table, reconciliation audit totals,
  disconnect-check status, and failure reasons linked to each trial.

### Request tracing, Mock attempts, pricing, and reconciliation

Both streaming (`load`) and throughput (`requests` — short JSON and short
streaming) emit a short, unique ASCII `bench_id` in the synthetic message tag,
`X-Request-ID`, and `User-Agent`. The Go mock records every upstream arrival as
an independent attempt event `(bench_id, endpoint_alias, attempt_seq)` readable
non-destructively via `GET /__mock__/events?after=<cursor>` (while preserving
`/__mock__/timings`, `/__mock__/drain`, and `/__mock__/stats` for compatibility).
Single-attempt `Added TTFT` pairs client and mock timings per request, flags
negative deltas and missing pairs instead of clamping silently, and excludes
multi-attempt retries from single-attempt latency distributions.

The standard synthetic fixture uses `prompt_tokens=16`,
`completion_tokens=max(1, frames)` (1 for JSON, `N` for `N`-frame streams),
`price_per_million="1"` ($1 / 1M prompt and completion tokens), and
`include_usage_in_stream=true`, so a complete 400-frame stream costs
416 micro-USD and a short JSON request costs 17 micro-USD. Per-request
reconciliation (`benchmark/common/reconcile.py`) audits every logical request
from ramp/warm through drain across `api_logs`, in-process charges,
period-bucketed `user_daily_cost` / `api_key_daily_cost` / `spend_counters`
deltas, `spend_reservations`, ledger confirmation, and mock active streams.

`accounted` is `true` only when all required evidence is present and zero
discrepancies exist; missing evidence or `no-log` mode records `null` (never
`true`), while concrete discrepancies record `false`. `legacy_pass` preserves
the historical 95%/98% slot-tolerance check alongside the strict `#2118`
`target_pass` gate (`>=1,000` average active streams, `>=40,000` frames/s,
`<50 ms` added TTFT P99, strictly `<0.1%` error rate, `>=3,600 s` measured
duration, and `accounted=true` for streaming; `>=1,000` complete RPS with
`accounted=true` and zero reservations for short requests).

### Multi-worker `ports` topology and shared-state contention checks

Run multiple independent single-worker gateway processes on distinct loopback
ports (`--topology ports`) sharing one isolated PostgreSQL database and one
loopback Go mock upstream:

```sh
# Multi-worker streaming (2 real gateway PIDs on independent ports, shared accounting)
out=$(mktemp -d)/mw-stream
make bench ARGS="--scenario streaming --workers 2 --topology ports --accounting shared --concurrencies 8 --frames 100 --frame-interval-ms 20 --ramp-sec 1 --duration-sec 6 --cpu-plan $CPU_PLAN --output $out"

# Multi-worker throughput sweep (W=1,2 on independent ports with scaling comparison)
out=$(mktemp -d)/mw-tp
make bench ARGS="--scenario throughput --workers 1,2 --topology ports --accounting shared --rates 20 --frames 0 --warm-sec 1 --duration-sec 3 --direct-rate 50 --direct-seconds 2 --cpu-plan $CPU_PLAN --output $out"

# Multi-worker shared-state contention, cross-PID overlap, and disconnect slot-release checks
uv run python -m benchmark.common.contention --workers 2 --accounting shared --output "$out/contention.json"
```

- For a worker sweep, `--contention-checks` applies only to the largest worker
  count, independent of order. Only that run's reproduction command includes it.
  With the light probe, dispatch counts remain available, but per-worker
  execution counts are unknown.
- Scaling comparisons require bounded queue evidence during the measurement
  window. A missing or failing `steady_queue_pass` or a failed disconnect check
  limits the comparison to fixed workloads.
- **Per-worker identity & control plane**: Every worker process carries a unique
  `worker_id`, real OS `pid`, `generation`, `config_version`, and live
  `accounting_mode` reported by `/__bench__/telemetry`, `/__bench__/begin`,
  `/__bench__/progress`, and `/__bench__/samples`. Missing worker snapshots,
  duplicate PIDs, generation mismatches, or accounting-mode mismatches invalidate
  the trial (`valid=false`).
- **Deterministic anti-aliased distribution**: The Go engine preserves exact
  single-worker account sequencing (`seq % K` for open-loop requests and
  `slotID % K` for closed-loop long streams) on every finite window while
  rotating target worker ports with a coprime cycle stride so workers stay
  balanced and accounts are not pinned to a single PID when `gcd(W, K) > 1`.
- **Exact aggregation**: White-box latencies (`event_loop_lag_ms`,
  `request_pool_timings`) are merged from raw `piecewise-v1` bucket histograms
  before computing percentiles (never averaged P99s). Cluster queue depth and
  RSS peaks are computed after aligning per-worker samples on one shared clock
  (RSS totals explicitly note that summed process RSS may double-count shared
  pages). Shared PostgreSQL counters and deltas are read once per trial, never
  multiplied by `W`.
- **Shared-state scopes**: Under `shared` accounting, user daily quotas, project
  daily budgets, and key daily budgets enforce global reservation caps across
  distinct PIDs (verified with Mock barrier/hold overlap intervals across
  `>= 2` PIDs). User and project concurrency limits (`UserConcurrencyLimiter`)
  are per-process in-memory counters and are explicitly reported with
  `enforcement_scope="process_local"` rather than claimed as global caps.
  Mid-stream disconnect checks verify that the same account can re-acquire a
  slot on the exact same worker PID after cancellation.

### Mixed workload (`--scenario mixed` / `--suite mixed-smoke`)

Run long-running closed-loop SSE streams and open-loop short requests under a
single Go coordinator (`gateway_bench_engine mixed`), one monotonic clock
`[T0, T1)`, independent HTTP connection pools, independent account slices, and
independent Mock response plans (`[plan:long][ttft_ms:...]` vs
`[plan:short][ttft_ms:...]`):

```sh
# Dry-run plan for mixed-smoke (W=2 ports, shared accounting, auto single-side controls)
make bench ARGS="--suite mixed-smoke --plan-only"

# Bidirectional sweep with automatic same-config (C,0) and (0,R) single-side controls
# (default long stream is 400 frames x 25 ms + 200 ms ~= 10.2 s, so ramp + duration > 10.2 s)
out=$(mktemp -d)/mixed-sweep
make bench ARGS="--scenario mixed --workers 2 --topology ports --cpu-plan $CPU_PLAN --streams 4,8 --rates 0,10,25 --sweep-direction bidirectional --long-ttft-ms 200 --short-ttft-ms 10 --ramp-sec 6 --duration-sec 15 --accounting shared --db private-tmpfs --output $out"

# Smooth vs synchronized burst completion comparison (same total workload parameters)
out=$(mktemp -d)/mixed-burst
make bench ARGS="--scenario mixed --workers 2 --topology ports --cpu-plan $CPU_PLAN --mixed-mode burst-compare --streams 8 --rates 20 --ramp-sec 6 --duration-sec 15 --output $out"

# Segmented recovery (low -> overload -> recovery reported per stage without diluting peaks)
out=$(mktemp -d)/mixed-recovery
make bench ARGS="--scenario mixed --workers 2 --topology ports --cpu-plan $CPU_PLAN --mixed-mode recovery --streams 4 --ramp-sec 6 --short-stages low:10:6,overload:60:6,recovery:10:6 --output $out"
```

- **Independent scheduling & response plans**: Long streams and short requests
  carry disjoint `bench_id` prefixes (`<prefix>-L-...` vs `<prefix>-S-...`),
  independent connection pools, and explicit per-request Mock plan tags so long
  TTFT (e.g., 200 ms) and short latency (e.g., 10 ms) coexist on the same Mock
  and gateway model without cross-contamination. Direct mixed calibration
  automatically uses a window long enough for replacement long streams to start
  inside `[T0, T1)` so paired TTFT is actually measured without relaxing gates.
- **Single coordinator & post-drain catch-up**: Only the coordinator resets Mock
  once before ramp and reads `/__mock__/events?after=<cursor>` incrementally.
  After cluster drain, the orchestrator catches up late-arriving Mock events
  (deduplicating by `seq`) and propagates `dropped_events` high-water marks.
  Any drain timeout invalidates the trial and stops subsequent trials rather
  than reusing an undrained cluster.
- **Account contention modes**: Choose `--account-contention disjoint` (default,
  distinct users/projects/keys; incompatible with `--single-project`),
  `same-project` (distinct API keys sharing one project and its owner `user_id`
  under the current single-owner project schema; requires `--accounts >= 2`),
  or `same-account` (single shared user/project/key). Seeded DB owners are
  verified at runtime and recorded in `manifest.json`. Policy rejections
  (`401`/`429`), resource errors (`503`/5xx/timeouts), and client drops are
  evaluated separately.
- **Silence, T1 cutoff & missed-dispatch guards**: Active stream silence is
  sampled live and intersected with `[T0, T1)` so stalled streams cannot
  disappear from ITL; short open-loop scheduling stops dispatching at `T1`
  (flagging `late_cutoff` / `late_writes`), checks `scheduled == expected_scheduled`
  and `schedule_miss_count == 0`, and rebases `rss` and `probe` timelines onto
  Go's exact `T0 = 0.0s` anchor.
- **Reconciliation & Section 6.2 capacity table**: `reconcile_mixed_trial`
  audits long streams, short requests, and combined DB counter deltas + resource
  release independently and together (marking non-disjoint per-class charged
  totals as `null` while reporting the exact combined total). `summary.md`
  renders the Section 6.2 capacity table with valid same-config, same-repeat
  degradation deltas (`(mixed - base) / base`, abs-diff only when `base == 0`),
  per-repeat smooth-vs-burst workload comparability, and sustained per-stage
  recovery breakdowns. Every active side requires an explicit applicable budget
  before `target_pass=true`; unbudgeted runs emit `target_pass=null`.

### Protocols, input profiles, and anomaly/fault checks (`--protocol`, `--input-profile`, `--protocol-checks`)

Select client wire protocol (`--protocol chat|messages`; `responses` is deferred
to a follow-up PR and rejected during preflight) and representative input
profiles (`--input-profile custom|short_en_1k|zh_multi_turn_100k|long_tools_300k`)
across `streaming`, `throughput`, and `mixed` workloads, or run the dedicated
end-to-end protocol parity and anomaly/fault verification suite:

```sh
# Dry-run plan for protocol-smoke
make bench ARGS="--suite protocol-smoke --plan-only"

# Unified Messages streaming run + full Chat/Messages parity, 3 input profiles, tool/reasoning & fault checks
# (exits non-zero unless both protocol_checks and the main Messages trial pass delivery & per-request reconciliation)
out=$(mktemp -d)/protocol-smoke
make bench ARGS="--suite protocol-smoke --db private-tmpfs --compare-full-content --cpu-plan $CPU_PLAN --output $out"

# Standalone protocol parity + 3 input profiles + metadata vs full-content + anomaly/fault matrix
out=$(mktemp -d)/protocol-suite
uv run python -m benchmark.common.protocol_suite --db private-tmpfs --accounting local --compare-full-content --cpu-plan "$CPU_PLAN" --output "$out/protocol_checks.json"

# Direct Chat vs Messages streaming comparison on identical synthetic input profiles
make bench ARGS="--scenario streaming --protocol chat --input-profile zh_multi_turn_100k --concurrencies 4 --frames 40 --ttft-ms 50 --frame-interval-ms 20 --ramp-sec 2 --duration-sec 8 --cpu-plan $CPU_PLAN --output $out/chat-100k"
make bench ARGS="--scenario streaming --protocol messages --input-profile zh_multi_turn_100k --concurrencies 4 --frames 40 --ttft-ms 50 --frame-interval-ms 20 --ramp-sec 2 --duration-sec 8 --cpu-plan $CPU_PLAN --output $out/messages-100k"
uv run python -m benchmark.compare "$out/chat-100k" "$out/messages-100k" --allow-diff git.commit,protocol
```

- **Real Messages -> OpenAI translation path**: The loopback Go Mock serves only
  `/v1/chat/completions` (returning `404` on `/v1/messages`). Messages traffic
  always traverses `/v1/messages` -> `anthropic_translator` -> `openai_compat`,
  verified by both Mock `request_path == "/v1/chat/completions"` and
  `api_logs.metadata->>'surface' == "anthropic_messages"`. Direct baseline
  calibration uses the equivalent OpenAI `chat` upstream request rather than
  sending `/v1/messages` to a Chat-only server.
- **Go engine real-time measurement & stream integrity**: Excludes empty
  `role` frames, `message_start`, and `content_block_start` from TTFT; tracks
  `wire_sse_events`, `wire_bytes`, and post-replacement
  `request_bytes_avg`/`request_bytes_max` across long and short workloads;
  enforces numbered frame ordering/deduplication (without double-counting
  duplicate markers into logical frames), exact Chat/Messages terminal stop
  markers and stop reasons (`stop`/`end_turn`), Anthropic block lifecycle
  ordering, clean disconnect-prefix stops, and rejects mid-stream error or
  corrupt SSE frames.
- **Python controlled smoke suite (`benchmark/common/protocol_suite.py`)**:
  Verifies real-gateway Chat vs Messages stream and JSON parity (including
  translation path evidence), Mock-received tool definition SHA-256 schemas,
  separate tool first-delta and reasoning first-delta latencies, tool-call
  argument JSON completeness (and truncated-argument rejection plus rejecting
  unexpected text when `expected_frames=0`), reasoning-before-text event
  ordering, exact upstream truncation and trailing-fulltext fault sequences,
  clean HTTP transport completion (rejecting chunk/timeout errors), and
  controlled mid-stream disconnect estimation/re-acquire. Deep translator and
  SSE parser edge cases live in `tests/unit/serving/`.
- **Per-request reconciliation & ID separation**: All protocol suite cases and
  main benchmark trials reconcile per-request `api_logs` (rejecting duplicates),
  in-process ledger charges, `request_id_map`/`writes`, identity (`user_id`,
  `api_key_id`, `project_id`), and all 4 PostgreSQL counter scopes per entity.
  Messages transport IDs (`X-Request-ID`) and server log IDs (`amsg_*`) are
  verified separately via per-request scope linking without relaxing Chat
  `req_*` mismatch detection. Mid-stream disconnects reconcile `499` logs,
  estimated prompt/output usage across protocol templates, ledger charges, and
  zero leftover reservations.
- **Isolated single-gateway protocol suite scope & flag guards**:
  `--protocol-checks` (and `--suite protocol-smoke`) runs
  `benchmark/common/protocol_suite.py` against an isolated single-worker gateway
  and private PostgreSQL instance, writing `protocol_checks.json` with an
  explicit `execution_scope` (`topology="single_gateway_isolated"`, `workers=1`,
  `shared_with_main_trial=false`). `--compare-full-content` requires
  `--protocol-checks` (or `--suite protocol-smoke`), and `--protocol-checks`
  cannot be combined with `--skip-direct` (non-protocol workloads keep their
  existing `--skip-direct` behavior). Its pass/fail status is reported
  separately from every main trial's `trial.json` verdict (never folded into a
  multi-worker bundle's verdict), while the CLI still enforces strict
  calibration, per-request accounting, non-aborted runtime, and exit-code gating
  across every worker-sweep bundle and the protocol suite alike. Python SSE
  framing in the smoke checker reuses `serving.servers.sse.SSEParser` (failing
  closed on truncated/unterminated EOF frames), while deep translator/SSE
  edge-case semantics live in `tests/unit/serving/`.
- **Three representative input profiles & smoke-sample boundaries**:
  `short_en_1k` (~1 KiB English), `zh_multi_turn_100k` (~100 KiB Chinese
  multi-turn), and `long_tools_300k` (~300 KiB long context with 12 tool
  definitions). Requests are transmitted as exact compact UTF-8 JSON matching
  `serialized_request_bytes` alongside `content_utf8_bytes`, `estimated_tokens`,
  and Go's post-replacement observed request bytes. `--compare-full-content`
  runs a targeted single-sample smoke pass (`sample_count_per_cell=1`,
  `scope="smoke_sample_not_overhead_benchmark"`) over the 3 input profiles with
  `--store-full-content` enabled to verify reconciled `has_content` flags and
  basic latency visibility; treat those single-sample numbers as smoke
  observations rather than statistical overhead conclusions.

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
