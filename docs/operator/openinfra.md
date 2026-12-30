# OpenInfra

OpenInfra is a public console page, `/openinfra`, with live metrics from the
GPU hosts and inference engines your deployment runs itself: GPU utilization,
memory, power, temperature and interconnect; host CPU and memory; and each
SGLang or vLLM engine's queue, KV cache, prefix-cache hits, throughput and
latencies. Metrics are sampled every second, with history from 15 minutes to 7
days, plus requests and tokens served in the last hour and day and the token
counts and latencies of recent requests. It never shows prompts, completions,
addresses or request ids.

OpenInfra is off by default, and collecting and publishing are turned on
separately, so you can collect for a while before you publish.

## How the data gets there

A reporter on each GPU host reads the GPUs, the host and the engines every
second and posts one JSON snapshot to the gateway over HTTPS, which stores it
in PostgreSQL for the page.

```text
GPU host: reporter ──POST /internal/openinfra/ingest──▶ edge ──▶ console ──▶ gateway ──▶ PostgreSQL
            Authorization: Bearer <OPENINFRA_INGEST_TOKEN>

browser ──/openinfra──▶ console page ──GET /public-openinfra, /public-openinfra/history──▶ gateway
```

GPU hosts need only outbound HTTPS. A reporter can post to the public site or
to the backend's private address, since the console only relays the ingest
route ([The Public Path Table](../developer/public-path-table.md)). Routing
doesn't use these metrics.

## Turning it on

1. **Collect.** Set `OPENINFRA_INGEST_TOKEN` to a random string of at least 32
   characters, such as the output of `openssl rand -hex 32`. While it's empty,
   `POST /internal/openinfra/ingest` returns `404` and nothing is collected.
2. **Install a reporter** on each GPU host
   ([Running a reporter on a GPU host](#running-a-reporter-on-a-gpu-host)).
3. **Publish.** Switch **OpenInfra fleet page** on in **Admin → Settings →
   General → Site & features**, which adds `"openinfra": true` to `features`
   in the `SITE_CONFIGURATION` document
   ([Application documents](configuration.md#application-documents)). The
   header and footer then link to `/openinfra`; until then its data endpoints
   return `404`.

The settings are in **Admin → Settings → Integrations** and apply within
seconds:

| Setting | Default | Meaning |
|---|---|---|
| `OPENINFRA_INGEST_TOKEN` | empty (not collecting) | The bearer token reporters present, at least 32 printable characters without spaces |
| `OPENINFRA_ENGINE_ORDER` | empty | Engine names, comma-separated, in tab order. Unlisted engines follow, the one that served the most tokens in the last day first |
| `OPENINFRA_RETIRED_ENGINES` | empty | Engine ids, comma-separated, to leave out of the page, the served totals, the history and exports. Their data stays stored; remove the id to bring it back |
| `OPENINFRA_HISTORY_PASSWORD` | empty (no fine history) | The password for a history of more than 7,200 points a series, such as five-second points over more than 10 hours. See [What the page reads](#what-the-page-reads) |
| `OPENINFRA_RETENTION_DAYS` | `7` | Days the per-second samples and request events stay in the database; `0` keeps everything. See [Retention and weekly archives](#retention-and-weekly-archives) |
| `OPENINFRA_DELETE_UNARCHIVED` | off | Delete rows past the retention even without an archive directory |

An engine that stops reporting stays on the page as offline until you retire
its id. Both engine settings use the names and ids reporters send (as exports
list them), not the aliases the page may show.

### Pointing another deployment at this page

Another deployment of the same fleet, such as staging, can link to this page
instead of collecting its own copy: set `OPENINFRA_PUBLIC_URL` in its console
(frontend container) environment to the page's HTTPS address, such as
`https://gateway.example.org/openinfra`, and recreate the console. Its header
and footer then link there in a new tab and its `/openinfra` redirects there;
it needs no `features.openinfra` flag or ingest token. A URL that isn't HTTPS
or contains credentials is ignored with a warning.

## Running a reporter on a GPU host

The reporter, `ops/openinfra/reporter.py`, needs only the host's system Python
and `nvidia-smi`. Copy `ops/openinfra/` to the host and write a node
configuration from `ops/openinfra/node.example.json`:

| Field | Meaning |
|---|---|
| `node_id` | The host's id. GPU ids are `<node_id>:<index>`, so each host needs its own |
| `hostname`, `region`, `cluster` | Shown on the page |
| `flush_interval` | Seconds between snapshots; 1 by default. The gateway keeps at most one sample a second |
| `log_interval` | Seconds between log lines for flushes and for a repeating failure; 60 by default, 0 logs every flush |
| `sglang` | The host's engines, SGLang and vLLM alike. `[]` means none; without the key the reporter scrapes a local SGLang on port 30000 |
| `sglang[].url` | Where to scrape the engine: SGLang's `/v1/loads` (preferred) or `/metrics`, or vLLM's `/metrics` |
| `sglang[].id` | The engine's id, unique across the fleet. The page shows it, or an alias if it looks like an address; without one the reporter uses the engine's `url` |
| `sglang[].name` | Its tab on the page; without one, the id |
| `sglang[].engine` | `sglang` or `vllm` |
| `sglang[].endpoint` | Optional: an address for the database to keep with the engine. The page doesn't show it, and without it the reporter sends none |
| `sglang[].gpu_indexes` | The GPUs it runs on; its tab shows only those |
| `sglang[].api_key_env` | For a `/v1/loads` URL on an engine started with `--api-key`: the environment variable, such as `SGLANG_API_KEY`, that contains the key. Put the variable in `reporter.env`, not the key in the node configuration |
| `sglang[].on_demand_url` | For an engine a proxy starts on demand: that proxy's model list, `GET /v1/models`. See "On-demand engines" below |
| `sglang[].on_demand_model` | The engine's model id in that list, such as `BAAI/bge-m3` |

Without the `sglang` key, a local SGLang or one at `SGLANG_METRICS_URL` is
identified by its scrape URL, and one given by `--sglang-url` by
`<node_id>:<host>:<port>`.

The page never shows an engine id, name or model that looks like an address (a
URL, user information, an IP address, or a host with a port). It shows an
alias instead, `engine-` and 12 hex digits of a hash keyed by
`API_KEY_SECRET`, stable across processes and restarts; the database keeps
what the reporter sent. To show names you choose, list the engines in the node
configuration with an `id` and a `name`.

Try one snapshot, then install the systemd unit,
`ops/openinfra/openinfra-reporter.service`, whose header lists the install
commands:

```bash
OPENINFRA_URL=https://gateway.example.org OPENINFRA_TOKEN=... \
  python3 reporter.py --config node.json --once
```

The unit reads `OPENINFRA_URL`, `OPENINFRA_TOKEN` and `OPENINFRA_NODE_CONFIG`
from `/etc/openinfra/reporter.env` (template:
`ops/openinfra/reporter.env.example`). It contains the token, so keep it
readable only by root and the reporter's group.

What each source needs:

- **SGLang.** Start it with `--enable-metrics`, or requests per minute, time
  to first token and time per output token come only from container logs,
  once a minute. Point `url` at `/v1/loads`, the only source of waiting
  tokens, running-batch tokens and maximum running requests; the reporter also
  reads `/metrics` beside it. An engine started with `--api-key` refuses
  `/v1/loads` without the key (`/metrics` stays open), so set `api_key_env`.
  Without a valid key the reporter logs the refusal, reads `/metrics` alone and
  retries `/v1/loads` every five minutes, leaving those three figures empty.
  With `OPENINFRA_ALERT_WEBHOOK_URL` (a Slack incoming webhook) in
  `reporter.env`, it posts once when an engine starts refusing and once when
  it recovers: FreeInference's idle proxies derive each engine's key from
  `LOCAL_API_KEY`, the boot and the container, so the copy in `reporter.env`
  goes stale on a reboot or key rotation.
- **vLLM.** Point `url` at `/metrics` and set `"engine": "vllm"`. With KV
  offloading to host memory (`--kv-offloading-size`) it fills the HiCache
  card in tokens, summed over a data-parallel server's engines: the pool's
  size from `vllm:kv_offload_config_info`, backups from
  `vllm:kv_offload_store_bytes_total` (or its deprecated twin
  `vllm:kv_offload_total_bytes_total`) divided by the pool's bytes per token,
  and load-backs from the `host` tier of
  `vllm:prompt_tokens_cached_by_source_total`. vLLM exports no
  fill level, so the card shows tokens backed up since the engine started,
  capped at the pool's size, which is roughly what the pool holds; it reads
  high after a prefix-cache reset until a restart, is approximate on hybrid
  and sliding-window models, and has no evictions series. Host-cache hits are
  every cached prompt token from outside the GPU, including other KV
  connectors such as LMCache.
- **Recent requests.** From SGLang, they come only from the container logs,
  read once a minute, which needs `docker` (the docker group, which the
  install commands add `openinfra` to, or `sudo -n docker`). Without it the
  page's recent requests stay empty and the reporter logs why once
  (`journalctl -u openinfra-reporter | grep 'engine logs'`). Keep SGLang's
  default log format: the reporter reads a line only if its message comes
  first or right after the `[time]` prefix. From vLLM, they come from
  `/metrics` histograms, which show a request's figures only when it finished
  alone in its second, so a busy engine lists only those; time to first token
  is queue plus prefill, from scheduling rather than arrival.
- **DCGM (optional).** Tensor-core, warp-occupancy, DRAM and NVLink charts
  need NVIDIA's dcgm-exporter, installed with the field list and override in
  `ops/openinfra/dcgm/`; the reporter reads `http://127.0.0.1:9400/metrics`.
  PCIe throughput comes from DCGM, or else `nvidia-smi dmon`. An exporter with
  an older field list leaves warp occupancy empty until you copy the new list
  over and restart it.
- **On-demand engines**, which a proxy stops when idle and starts on the next
  request, show as offline while stopped unless their entry sets
  `on_demand_url` and `on_demand_model`. They then show as idle, without
  figures, while their port refuses connections and the proxy lists the model
  with `"idle": true`, which FreeInference's idle proxies report (keylessly, on
  their own port) only for a model stopped for lack of requests or not yet
  started. A model that failed to start, died or still holds its port, or
  whose proxy doesn't respond, shows as offline.

Figures mean the same on SGLang and vLLM. Token rates come from counters that
move with each step (on SGLang, `realtime_tokens_total` and, from 0.5.20,
`prefill_effective_tokens_total`). Latencies, request shapes, the cache hit
rate and retractions (vLLM's preemptions) cover each second alone, so a
quiet second is blank. The speculative accept length includes the bonus token.

The reporter sends a `curl` User-Agent, since some edges refuse Python's
(`OPENINFRA_USER_AGENT` overrides it). Flags such as `--dashboard` (the
gateway address), `--token` and `--node-id` can replace the configuration
file; see `--help`.

## The ingest API

`POST /internal/openinfra/ingest` takes one host's snapshot, with the token in
`Authorization: Bearer <token>` or `x-ingest-token: <token>`:

```json
{
  "ts": 1767225600000,
  "node": {
    "id": "node-a",
    "hostname": "node-a",
    "region": "lab",
    "cpu": {"cpu_util_pct": 12.5, "load1": 0.8, "mem_used_mb": 20480, "mem_total_mb": 515000}
  },
  "gpus": [
    {"index": 0, "name": "Example GPU", "utilization_pct": 91.2,
     "memory_used_mb": 72010, "memory_total_mb": 81559, "temperature_c": 68, "power_w": 612}
  ],
  "sglang": [
    {
      "server": {"id": "node-a-chat", "node_id": "node-a", "name": "chat-model",
                 "engine": "sglang", "gpu_indexes": "0,1"},
      "metrics": {"num_running_reqs": 148, "num_queue_reqs": 12, "gen_throughput": 4120.4,
                  "token_usage": 0.86},
      "requests": [{"ts": 1767225600000, "input_len": 812, "output_len": 230, "ttft_s": 0.41}]
    }
  ]
}
```

- `ts` (optional) is the snapshot time in milliseconds by the reporter's
  clock, used if it's within a minute of the gateway's.
- `sglang` lists every engine, vLLM included (`engine` says which), with
  parsed `metrics`, raw `prometheus` text, or both. Prometheus text exposing
  several models becomes one engine per model, `<id>:<model>`. A text naming
  more than 16 models is refused with the whole body.
- An engine its proxy stopped sends `"state": "idle"` in `server` and no
  figures; it's stored as idle with no sample.
- `metrics` may include `ttft_n`, the number of requests behind `ttft_avg_s`
  (the mean time to first token since the last snapshot). Averages weight by
  it; a mean without it, or with a count outside 0 to 100,000, counts as one
  request.
- Unknown fields and wrongly typed values are ignored, so older reporters keep
  working, but a body of the wrong shape is refused whole.
- A body may have up to 64 GPUs, 16 engines and 2 MiB. Only the first 20
  request events per engine are kept; events more than 15 minutes older or a
  minute newer than the snapshot are dropped and counted in
  `requests_dropped`.

| Response | When |
|---|---|
| `200 {"ok": true, "gpus": N, "sglang": M}` | Stored, with `"requests_dropped": K` when request events were dropped |
| `400` | The body isn't JSON, or isn't a snapshot; the message says why |
| `401` | The token is missing or wrong. It is checked before the body is read |
| `404` | No token is configured, so this deployment doesn't collect |
| `408`, `413` | The body was too slow or too large |
| `503` | No database, or the write failed. The reporter sends its next snapshot as usual |

## What the page reads

The page's reads need no authentication and return `404` unless the
deployment publishes OpenInfra. They return only named fields, so anything
else a reporter sends (a host's `metadata`, a GPU's `uuid` and `processes`, an
engine's `endpoint`) stays in the database, and engine ids, names and models
that look like addresses appear as aliases. The dashboard is computed at most
every 5 seconds and a history window at most once per point spacing (up to 30
seconds), with a matching `Cache-Control`.

Each gateway process computes at most two histories at a time, an
administrator's included, because a long one holds a database connection for
seconds. A history that waits more than 5 seconds for its turn gets a `503`
with `Retry-After`, and the page asks again at its next refresh.

- `GET /public-openinfra`: the fleet's state (`healthy`, `busy`, `degraded` or
  `offline`), fleet-wide figures, every host, GPU and engine (engines under
  `sglang`, in tab order), requests and tokens served in the last hour and
  day, each engine's 40 most recent requests, and `request_shape`: each
  engine's mean and 10th, 50th and 90th percentile of `input_len`,
  `cache_len` and `output_len` over the last hour, each with its `count` of
  request events. Those are the reporter's sample, capped at an engine's newest
  200, so a busy engine's shape spans less than the hour.
- `GET /public-openinfra/requests?engine=`: all of one engine's kept request
  events (its newest 200), newest first, for **Show every request kept**.
  `engine` is the id the dashboard lists, so an aliased engine is read by its
  alias. An engine that never reported, or a retired one, returns `404`.
  Cached for 5 seconds.
- `GET /public-openinfra/history?hours=2&node=`: time series for every host,
  or one, over `hours` rounded up to 0.25, 0.5, 1, 2, 3, 6, 12, 24, 48, 72 or
  168. Each point is the mean of its per-second samples, spaced (`grain_ms`)
  from 5 seconds over 15 minutes to an hour over 2 days or more. An engine's
  point has `ttft_n`, the requests that began answering in it, which the page
  uses to weight `ttft_avg_s` over a range. A `node` that never reported
  returns `404`.

  `grain` sets the spacing in seconds: 1, 5, 10, 20, 60, 300, 1200 or 3600
  (`auto` or nothing for the default; anything else returns `400`); the page
  calls it **Granularity** and records it as `?grain=`. One-second points are
  admin-only: this read returns `403` for them, and the page fetches them
  through the admin API. Up to 7,200 points a series (five-second points over
  6 hours, one-minute ones over a day) is public. More is a fine history,
  which needs the password, and over 86,400 points a series (one-second points
  over a day) is never served (`400`).

  A window longer than a day comes from the 20-minute and hourly rollups:
  finer spacings are served 20 minutes apart, `grain_ms` says so, and the page
  offers only those two. Until the rollups hold data, as in a deployment's
  first minutes, such a window shows only its last day of samples.

  A fine history needs `OPENINFRA_HISTORY_PASSWORD` in `X-OpenInfra-Password`:
  `401` without it or if wrong, `403` if none is set. Wrong passwords count
  against the reader's address like wrong API keys, and a blocked address gets
  `429` whatever it sends; reads without a password aren't counted. The page
  asks once and keeps the password for the tab. It's a shared password that
  limits costly reads to people you told, not a data protection: the same
  samples are public at coarser spacings. A fine history is computed at most
  every 30 seconds and sent `Cache-Control: private`. To change the password,
  see [Changing a shared token](deployment.md#changing-a-shared-token).

The deployment's analytics counter never runs on this page, and pages that run
it never ask for, send or keep the password: they drop a kept one on load,
back-forward-cache restore and prerender activation, before the counter's
handlers run. That doesn't reach frames the counter creates or timers it set
earlier, and can't stop a counter that tampers with the page.

Administrators can download the data with the page's **Export** button or
`GET /admin/openinfra/export?days=30&grain=60` (1 to 30 days): one JSON file
with the identities, served totals and history, under the ids and names
reporters sent rather than aliases. `grain` takes the history's spacings
(hourly by default or with `auto`; the button starts from the charts'
granularity), up to 86,400 points a series (`400` beyond), with no password.
Points finer than 20 minutes come from the per-second samples of every day
exported, so they reach back only `OPENINFRA_RETENTION_DAYS`.

`GET /admin/openinfra/history?hours=24&grain=1&node=` reads the history at any
spacing, one-second points included, with an admin session and no password;
windows, `node`, the 86,400-point limit and aliases are as for the public
read. The page uses it for every granularity an administrator picks. Both admin
APIs work whether or not the page is published.

## Storage

Snapshots go to the `openinfra_*` tables:

- **Live rows**, one per host, GPU and engine, overwritten by each snapshot. A
  GPU is degraded at 85 °C or with ECC errors, and an engine with more than
  2000 queued requests or one of its GPUs at 95 %. Anything silent for 90
  seconds shows as offline.
- **Samples**: the first snapshot in each second, per host, GPU and engine.
- **Rollups**: 20-minute and hourly means of the samples, refreshed one minute
  past every fifth minute.
- **Request events**, from SGLang's logs or vLLM's histograms, each stored
  once and capped at an engine's newest 200 (by each snapshot and by the
  five-minute job). They're the page's recent requests, not a history, so a
  weekly archive has only those still kept when it's written.

A sample row takes about 200 bytes for a GPU and 400 for an engine, index
included, so a host with eight GPUs and two engines adds about 200 MB a day,
or 1.5 GB over the default 7-day retention. Rollups add a few megabytes a year
per host and are kept.

## Retention and weekly archives

The rollup job also deletes samples and request events older than
`OPENINFRA_RETENTION_DAYS`, once their week is archived. Live rows and rollups
are kept, so the 24-hour and 7-day views reach past the retention.

Archives go to `OPENINFRA_ARCHIVE_DIR`, an environment variable because it's a
path on the gateway's filesystem. Docker Compose sets it to
`/app/var/data/openinfra-archive` (`var/data/openinfra-archive` in the
deployment's checkout). Set it empty in the overlay to turn archiving off;
then nothing is deleted unless `OPENINFRA_DELETE_UNARCHIVED` is on. With
several replicas, point it at shared storage or run one gateway: the job runs
on whichever replica holds its lock.

At seven minutes past every hour, each week that ended (Monday 00:00 UTC) more
than an hour ago is written to a directory named for its Monday, such as
`<OPENINFRA_ARCHIVE_DIR>/2026-11-16/`: one gzipped CSV per table with a header
row, and a `manifest.json` of each file's rows and bytes. It's written under a
hidden name and renamed when complete, then recorded in `openinfra_archives`.
A week of a host with eight GPUs and two engines compresses to about 200 MB;
move old weeks elsewhere like any backup.

`python -m serving.openinfra.archive` lists archived weeks; `--run` refreshes
the rollups, archives and deletes once, as the jobs do. Run it where the
gateway runs, with its `DB_*` settings and `OPENINFRA_ARCHIVE_DIR`.

Times in the CSVs are milliseconds since the Unix epoch, and a sample's
`bucket` is its `ts` divided by 1000. To load a file into a table of the same
shape:

```bash
gunzip -c openinfra_gpu_samples.csv.gz | psql -c "\copy openinfra_gpu_samples FROM STDIN CSV HEADER"
```

## Limitations

- A reporter keeps nothing while the gateway is unreachable; those snapshots
  are lost.
- The ingest endpoint has no rate limit of its own, so the token is the only
  gate: make it long and random.
- Served totals are estimates: they sum sampled rates, the last day from
  20-minute rollups. An engine that stopped and came back inside one
  20-minute bucket counts there as if it had served in between.
- The page's finest points are 5-second means; per-second samples stay
  in the database for the retention period and in the weekly archives.
