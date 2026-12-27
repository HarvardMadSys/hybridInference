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

## Measure and compare

Choose an idle machine. Inspect `lscpu -e=CPU,CORE,SOCKET,ONLINE` and the process
cpuset. To pin the runner and its children, pass `--cpus` with comma-separated
logical CPU ids, one per physical core. Omit it to use the current affinity.
Keep the same selection, checkout path, browser, sample count and load conditions.
Do not run CI, other builds or stress tests on the same cores during collection.

```sh
out=$(mktemp -d)
make bench-frontend ARGS="--output $out/base"
make bench-frontend ARGS="--output $out/repeat"
make bench-frontend-compare ARGS="$out/base $out/repeat" > "$out/aa.md"
```

Start with two independent runs on the same revision. Check the absolute deltas,
the request paths and the variation across trials before attributing a difference
to an edit. For a change, run the same harness on the candidate revision and
compare the two directories. Use a new output directory for each run. If
`--output` is omitted, the tool creates a temporary directory and prints its path.

The defaults are two warm-ups and 20 measured trials. For a smoke check, use
`--warmup 1 --runs 2`. Small samples have little information about tail latency.
`make bench-frontend-bundle` skips the browser and needs only the console
dependencies. It produces a separate report comparable to other bundle-only runs.

## What a sample covers

Each trial starts with fresh mock state and a fresh Chromium context, against the
same running server. A synthetic administrator opens the first of 25 models with
10 routes each, selects the second model, opens a route editor and changes a
sibling's weight from 1 to 0. The runner reopens the first editor after saving
and checks that the default reasoning level lost its cloud route. A successful
HTTP response with stale data fails the trial.

- Initial time runs from navigation to the default model's table and controls being ready.
- Switch and editor times start at the browser click event and end at the expected DOM state.
- Save time ends when the changed row is actionable again and coverage has returned.
  The additional check in the sibling editor is outside the measured interval.
- Timings measure DOM readiness on a local mock. Network latency to a deployment,
  gateway computation and final pixel presentation require separate measurements.
- Request counts cover `/admin/*` under the four measured actions. The save includes
  the separate offload refresh. Background requests are listed separately. Sizes are
  uncompressed UTF-8 response bodies as sent by the mock. Headers and browser
  cache contents are excluded.

## Evidence

- `manifest.json` records the revision, frontend tree, dirty state, measurement code digest, environment
  and sample settings. The comparator requires matching configurations.
- `bundle-sizes.json` lists gzip bytes calculated per JS file at level 9.
  Initial counts the page and ancestor layouts once per file. Shared is the
  intersection across pages and is already included in initial. Async estimates
  the additional JS reachable through the current Next 15 Webpack loaders.
  A reachable import may never run. Inspect `unattributedImports` when upgrading Next.
- `scenarios/admin-routing.json` holds each measured trial with its timings,
  request phases, paths, statuses and response sizes. Warm-ups are excluded.
- `summary.md` reports medians, nearest-rank p95, request and byte ranges, and
  per-page bundle sizes. The comparison shows candidate minus base. Treat timing
  differences as observations, without a fixed CI threshold.
