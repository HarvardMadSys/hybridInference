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

- **Tier 1 (pure refactors & non-rendering PRs)**: run `make frontend-check` and
  `make bench-frontend-smoke` (`--runs 1 --warmup 0 --strict-single-model-refresh`).
  `smoke` builds the console once, writes `bundle-sizes.json`, and asserts that
  cross-zero weight save fetches **only** `/admin/routing/provider-routes/{model_id}`
  (failing if it regresses to full-catalog `/admin/routing/provider-routes`).
  Use `make bench-frontend-bundle` (`--bundle-only`) **only** when skipping
  browser checks — do not run it before `smoke`, which already builds and writes
  the same bundle report.
- **Tier 2 (rendering / interaction optimization PRs only)**: run
  `make bench-frontend-stress` (`--scenario admin-routing-stress --cpu-throttle 4 --runs 6 --warmup 1`)
  in paired alternating runs (`base` vs `candidate`) on the same idle physical cores.

## Measure and compare

Inspect `lscpu -e=CPU,CORE,SOCKET,ONLINE` and pass `--cpus` with comma-separated
logical CPU ids, one per physical core. Keep the same CPU set, checkout path,
browser, sample count and load conditions across runs.

```sh
out=$(mktemp -d)
make bench-frontend-smoke ARGS="--cpus 10,12,14,16 --output $out/smoke"
make bench-frontend-stress ARGS="--cpus 10,12,14,16 --output $out/base"
make bench-frontend-stress ARGS="--cpus 10,12,14,16 --output $out/candidate"
make bench-frontend-compare ARGS="$out/base $out/candidate" > "$out/compare.md"
```

CLI options: `--scenario admin-routing|admin-routing-stress`, `--runs <n>`,
`--warmup <n>`, `--cpus <ids>`, `--cpu-throttle <rate>` (`>= 1`; default `1` for
`admin-routing`, `4` for `admin-routing-stress`), `--net-profile loopback|realistic`
(`realistic`: 40 ms latency, 20 Mbps down, 10 Mbps up),
`--strict-single-model-refresh` (enabled by `smoke`, off by default for F00
baseline replays), `--bundle-only`, `--output <dir>`.

## Scenarios

### `admin-routing` (default & Tier 1 smoke)

Each trial starts with fresh mock state and a fresh Chromium context. A synthetic
admin loads 25 models × 10 routes (250 total), selects model 2, opens a sibling
route editor, saves a sibling's weight from 1 to 0, and reopens the editor to
confirm default reasoning coverage updated. With `--strict-single-model-refresh`,
save must fetch only `/admin/routing/provider-routes/{model_id}`.

### `admin-routing-stress` (Tier 2 80-row input diagnostic)

Uses 40 models / 470 routes (target model `bench-02` with 80 routes including an
OpenRouter route; 39 comparison models with 10 routes each). The mock gateway
serves `GET /admin/provider-keys` (with a fixture-specific label absent from the
route list), `POST /admin/routing/reasoning-effort-preset`, and
`GET /admin/routing/openrouter-providers`.

Each trial runs five phases on the 80-row model:

1. `initial` + `switch`: load the 10-row default model and switch to the 80-row model.
2. `editorCold`: first `Edit` click until dialog inputs, reasoning coverage, and
   the fetched `/admin/provider-keys` option label are committed into an enabled
   `#route-api-key` control (selectability verified in the listbox outside timing).
3. `editorWarm`: second `Edit` click until the same ready state, then close.
4. `weightTyping`: 16 alternating Backspace/digit keystrokes (35 ms interval) on
   the first route's pre-modified weight input, verifying the final value.
5. `dialogTyping`: 20 real keystrokes (35 ms interval) in `Provider model ID`,
   verifying the typed value and HTTP 200 on the debounced preset preview and
   OpenRouter discovery calls (out-of-order stale-response correctness belongs
   in `ProviderRoutesTab.test.tsx` Vitest, not browser stress timings).

## Metric boundaries & evidence

- **Event Timing (`keydown`, `durationThreshold: 16`)**: durations are quantized
  to 8 ms and keys `<16 ms` are unreported. Bucket counts (`unreported <16ms`,
  `16–24ms`, `>=32ms`, `>=32ms (%)`) are normalized by **total dispatched keys**
  `totalKeys` — never compute P95 over reported-only entries or mislabel single
  `keydown` duration as page-level INP.
- **`keydown proc median (reported >=16ms only, ms)`**: covers only reported
  `>=16 ms` Event Timing entries (not all keystrokes); use buckets and
  `input -> rAF` for full-population comparisons.
- **`input -> rAF` & LoAF**: `input -> rAF` tracks every keystroke (including
  `<16 ms`); LoAF reports native `entry.blockingDuration`.
- **Small samples (`runs < 20`)**: for small run counts (e.g. 4–6 runs),
  nearest-rank `p95` equals the sample `max`.
- **Evidence**: `manifest.json` pins revision, `scenario`, `fixture`,
  `cpuThrottle`, `netProfile`, `strictSingleModelRefresh`, environment, and
  SHA-256 digests of every harness script (`compare.mjs` refuses mismatches).
  `bundle-sizes.json`, `scenarios/<scenario>.json`, and `summary.md` store the
  raw and summarized results.
