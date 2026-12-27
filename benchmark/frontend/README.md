# Frontend benchmarks

Measure the neutral production console against a loopback mock. The default run
builds every page and drives one workflow at `/dashboard/admin/routing`. It needs
no gateway, database, GPU, deployment settings or real account. Use an isolated
Linux checkout with Node 22, npm and Chromium's system libraries. The build writes
`apps/frontend/.next`, so run one build at a time per worktree.

From the repository root, install the console and benchmark dependencies separately.

```sh
make frontend-install
npm ci --prefix benchmark/frontend
(cd benchmark/frontend && npx --no-install playwright install chromium)
npm test --prefix benchmark/frontend
```

## Verification tiers (Tier 1 vs Tier 2)

Choose the verification tier that matches the PR scope:

- **Tier 1 (fast correctness & bundle check)** — required for **pure refactors**
  and non-rendering frontend PRs:
  - `make frontend-check` (lint, type-check, Vitest)
  - `make bench-frontend-bundle` (per-page gzip JS sizes without launching Chromium)
  - `make bench-frontend-smoke` (`--runs 1 --warmup 0 --strict-single-model-refresh`):
    runs 1 measured trial of `admin-routing` and strictly asserts that a
    cross-zero weight save fetches **only** the single-model path
    `/admin/routing/provider-routes/{model_id}`, failing immediately if a change
    regresses to a full-catalog `/admin/routing/provider-routes` reload.
- **Tier 2 (rendering & interaction stress diagnostic)** — run **only for
  rendering, state-colocation, memoization, or interaction optimization PRs**:
  - `make bench-frontend-stress` (`--scenario admin-routing-stress --cpu-throttle 4 --runs 6 --warmup 1`):
    drives a 40-model / 470-route catalog (target model with 80 routes, 39
    comparison models with 10 routes each) under 4x CDP CPU throttling and
    measures cold/warm editor open, 80-row weight typing, and Edit dialog typing.
  - For PR comparisons, run paired alternating runs (`base` vs `candidate`, e.g.
    6–12 measured trials each) on the same dedicated idle physical cores.

## Measure and compare

Choose an idle machine. Inspect `lscpu -e=CPU,CORE,SOCKET,ONLINE` and the process
cpuset. To pin the runner and its children, pass `--cpus` with comma-separated
logical CPU ids, one per physical core. Omit it to use the current affinity.
Keep the same selection, checkout path, browser, sample count and load conditions.
Do not run CI, other builds or stress tests on the same cores during collection.

```sh
out=$(mktemp -d)
make bench-frontend-smoke ARGS="--cpus 10,12,14,16 --output $out/smoke"
make bench-frontend-stress ARGS="--cpus 10,12,14,16 --output $out/base"
make bench-frontend-stress ARGS="--cpus 10,12,14,16 --output $out/candidate"
make bench-frontend-compare ARGS="$out/base $out/candidate" > "$out/compare.md"
```

Start with two independent runs on the same revision when validating a new
environment. Check the absolute deltas, request paths and variation across trials
before attributing a difference to an edit. Use a new output directory for each
run; if `--output` is omitted, the tool creates a temporary directory and prints
its path.

### CLI options

- `--scenario admin-routing|admin-routing-stress` (default `admin-routing`)
- `--runs <n>` (default `20`; `make bench-frontend-smoke` uses `1`, `make bench-frontend-stress` uses `6`)
- `--warmup <n>` (default `2`; `make bench-frontend-smoke` uses `0`, `make bench-frontend-stress` uses `1`)
- `--cpu-throttle <rate>` — CDP CPU slowdown multiplier (`>= 1`; default `1` for `admin-routing`, `4` for `admin-routing-stress`)
- `--net-profile loopback|realistic` — CDP network profile (`loopback` has no throttling; `realistic` emulates 40 ms latency, 20 Mbps down, 10 Mbps up)
- `--strict-single-model-refresh` — strict coverage-refresh assertion for `admin-routing` (enabled by `make bench-frontend-smoke`; omitted by default on `make bench-frontend` to stay lenient for historical F00 baseline replays)
- `--bundle-only` — build and measure per-page JS sizes without launching Chromium
- `--cpus <ids>` — pin to distinct online physical cores on Linux

## What each scenario covers

### `admin-routing` (default & Tier 1 smoke)

Each trial starts with fresh mock state and a fresh Chromium context against the
same running server. A synthetic administrator opens the first of 25 models with
10 routes each (250 routes total), selects the second model, opens a route editor,
and changes a sibling's weight from 1 to 0. The runner reopens the first editor
after saving and checks that the default reasoning level lost its cloud route. A
successful HTTP response with stale data fails the trial.

- Initial time runs from navigation to the default model's table and controls being ready.
- Switch and editor times start at the browser click event and end at the expected DOM state.
- Save time ends when the changed row is actionable again and coverage has returned.
  With `--strict-single-model-refresh`, the save must fetch only
  `/admin/routing/provider-routes/{model_id}` and never reload `/admin/routing/provider-routes`.
- Request counts cover `/admin/*` under the four measured actions. Sizes are
  uncompressed UTF-8 response bodies as sent by the mock.

### `admin-routing-stress` (Tier 2 input & dialog stress diagnostic)

Uses a 40-model / 470-route catalog where the target model has 80 routes and 39
comparison models have 10 routes each. The mock gateway also handles
`POST /admin/routing/reasoning-effort-preset` (250 ms delay) and
`GET /admin/routing/openrouter-providers` (350 ms delay) so editing exercises
realistic debounced async responses without 404s.

Each trial runs five phases on the 80-row model:

1. `initial` + `switch`: load `/dashboard/admin/routing` (10-row default model) and switch to the 80-row target model.
2. `editorCold`: first click of `Edit` until dialog inputs, reasoning coverage, and `/admin/provider-keys` options (`#route-api-key:enabled`) are ready, then close.
3. `editorWarm`: second click of `Edit` until ready, then close.
4. `weightTyping`: focus the first route's weight input on the 80-row model (pre-modified so dirty-row scans stay active), dispatch 16 alternating Backspace/digit real keyboard events at 35 ms intervals, and verify the final input value.
5. `dialogTyping`: open `Edit` on the 80-row model's OpenRouter route, focus `Provider model ID`, dispatch 20 real keyboard events at 35 ms intervals, verify the final typed value, and verify that in-flight delayed `reasoning-effort-preset` and `openrouter-providers` responses do not clobber a newer draft.

### Keystroke & frame metric boundaries

- **Keystroke Event Timing (`keydown`, `durationThreshold: 16`)**: Chromium
  quantizes `PerformanceEventTiming.duration` to 8 ms and omits entries below
  16 ms. The harness normalizes bucket counts (`unreported <16ms`, `16–24ms`,
  `>=32ms`, and `>=32ms (%)`) against the **total dispatched keystrokes**
  `totalKeys` — never computing P95 over reported-only (`>=16ms`) entries and
  never mislabeling single `keydown` durations as page-level INP.
- **`input -> rAF`**: measured for every dispatched keystroke so responsiveness
  improvements below 16 ms remain visible even when Event Timing reports zero
  entries.
- **Long Animation Frames (`long-animation-frame`)**: reports `LoAF count`,
  `LoAF max (ms)`, and `LoAF totalBlocking (ms)` directly from the browser's
  native `entry.blockingDuration`.

## Evidence

- `manifest.json` records the revision, frontend tree, dirty state, `scenario`,
  `fixture`, `cpuThrottle`, `netProfile`, `strictSingleModelRefresh`, environment,
  sample settings, and SHA-256 digests of every harness script. The comparator
  refuses mismatched configurations.
- `bundle-sizes.json` lists gzip bytes calculated per JS file at level 9.
  Initial counts the page and ancestor layouts once per file. Shared is the
  intersection across pages and is already included in initial. Async estimates
  the additional JS reachable through the current Next 15 Webpack loaders.
- `scenarios/<scenario>.json` holds each measured trial with its timings,
  typing/frame metrics (for stress), request phases, paths, statuses, and
  response sizes. Warm-ups are excluded.
- `summary.md` reports medians, nearest-rank p95, normalized keystroke buckets,
  request and byte ranges, and per-page bundle sizes. The comparison shows
  candidate minus base. Treat timing differences as observations, without a fixed
  CI threshold.
