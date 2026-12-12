# OpenInfra

If your deployment runs its own GPU hosts, OpenInfra lets you show the world how
they're doing. It's a public console page, `/openinfra`, with live metrics from
the GPU hosts and inference engines you run yourself:

- GPU utilization, memory, power, temperature and interconnect;
- host CPU and memory;
- each SGLang or vLLM engine's queue, KV cache, prefix-cache hits, throughput
  and latencies.

Metrics are sampled every second, with history from 15 minutes to 7 days. The
page also shows the requests and tokens served in the last hour and day, and the
token counts and latencies of recent requests, but never prompts, completions,
addresses or request ids. This page shows operators how to turn it on, run a
reporter on each GPU host, and look after the data it keeps.

OpenInfra is off by default. You turn on collecting and publishing separately,
so you can collect for a while before you publish.

## How the data gets there

A small reporter runs on each GPU host. Every second it reads the GPUs, the host
and the engines locally, and posts one JSON snapshot to the gateway over HTTPS.
The gateway stores the snapshots in its PostgreSQL database, and the page reads
them back.

```text
GPU host: reporter ──POST /internal/openinfra/ingest──▶ edge ──▶ console ──▶ gateway ──▶ PostgreSQL
            Authorization: Bearer <OPENINFRA_INGEST_TOKEN>

browser ──/openinfra──▶ console page ──GET /public-openinfra, /public-openinfra/history──▶ gateway
```

The GPU hosts need only outbound HTTPS, because the gateway never connects to
them. A reporter can post to any address that reaches the gateway, the public
site or the backend's address on a private network, since the console only
relays the ingest route (see [The Public Path
Table](../developer/public-path-table.md)). The routing engine doesn't read
these metrics.

## Turning it on

1. **Collect.** Set `OPENINFRA_INGEST_TOKEN` to a random string of at least 32
   characters, such as the output of `openssl rand -hex 32`. While it is empty,
   `POST /internal/openinfra/ingest` answers `404` and nothing is collected.
2. **Install a reporter** on each GPU host, as described in
   [Running a reporter on a GPU host](#running-a-reporter-on-a-gpu-host).
3. **Publish.** Switch **OpenInfra fleet page** on in **Admin → Settings →
   General → Site & features**, which adds `"openinfra": true` to `features`
   in the `SITE_CONFIGURATION` document (see
   [Application documents](configuration.md#application-documents)). The
   header and footer then link to `/openinfra`, and the page's data endpoints
   answer. Without the flag they answer `404` and the page says "OpenInfra is
   not published for this site".

You'll find the OpenInfra settings in **Admin → Settings → Integrations**. They
apply within seconds:

| Setting | Default | Meaning |
|---|---|---|
| `OPENINFRA_INGEST_TOKEN` | empty (not collecting) | The bearer token reporters present, at least 32 printable characters without spaces |
| `OPENINFRA_ENGINE_ORDER` | empty | Engine names, comma-separated, in tab order. Unlisted engines follow, the one that served the most tokens in the last day first |
| `OPENINFRA_RETIRED_ENGINES` | empty | Engine ids, comma-separated, to leave out of the page, the served totals, the history and exports. Their data stays stored; remove the id to bring it back |
| `OPENINFRA_HISTORY_PASSWORD` | empty (no fine history) | The password for a history of more than 7,200 points a series, such as five-second points over more than 10 hours. See [What the page reads](#what-the-page-reads) |
| `OPENINFRA_RETENTION_DAYS` | `7` | Days the per-second samples and request events stay in the database; `0` keeps everything. See [Retention and weekly archives](#retention-and-weekly-archives) |
| `OPENINFRA_DELETE_UNARCHIVED` | off | Delete rows past the retention even without an archive directory |

An engine that stops reporting stays on the page as offline until you retire its
id. Both engine settings take the names and ids the reporters send, as the
export lists them, not the alias the page may show in their place (see the node
configuration below).

### Pointing another deployment at this page

A fleet reports to one gateway. Another deployment of the same fleet, such as a
staging site, can link to that gateway's page instead of collecting its own
copy. Set `OPENINFRA_PUBLIC_URL` in its console (frontend container) environment
to the page's HTTPS address, such as `https://gateway.example.org/openinfra`,
and recreate the console. Its header and footer then link there in a new tab,
and its `/openinfra` redirects there.

That deployment needs neither the `features.openinfra` flag nor an ingest token.
A URL that isn't HTTPS, or that contains credentials, is ignored with a warning.

## Running a reporter on a GPU host

The reporter, `ops/openinfra/reporter.py`, uses only the Python standard
library, so the host's system Python can run it. It needs `nvidia-smi`. Copy
`ops/openinfra/` to the host and write a node configuration, starting from
`ops/openinfra/node.example.json`:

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
| `sglang[].endpoint` | Optional: an address for the database to keep with the engine. The page does not show it, and without it the reporter sends none |
| `sglang[].gpu_indexes` | The GPUs it runs on; its tab shows only those |
| `sglang[].api_key_env` | For a `/v1/loads` URL on an engine started with `--api-key`: the environment variable, such as `SGLANG_API_KEY`, that holds the key. Put the variable in `reporter.env`, not the key in the node configuration |
| `sglang[].on_demand_url` | For an engine a proxy starts on demand: that proxy's model list, `GET /v1/models`. See "On-demand engines" below |
| `sglang[].on_demand_model` | The engine's model id in that list, such as `BAAI/bge-m3` |

An engine the reporter finds without the `sglang` key has no id of its own. A
local SGLang, or one that `SGLANG_METRICS_URL` names, is called by its scrape
URL, and one that `--sglang-url` names by `<node_id>:<host>:<port>`.

The page never shows an engine's id, name or model that looks like an address (a
URL, user information, an IP address, or a port after a host). It shows the
engine's alias in its place: `engine-` and 12 hex digits of a hash keyed by
`API_KEY_SECRET`, the same in every process and after a restart. The database
keeps what the reporter sent, so the engine's history goes on under the same
alias. To show names of your choosing, list the host's engines in the node
configuration, each with an `id` and a `name`.

Try one snapshot before installing the service:

```bash
OPENINFRA_URL=https://gateway.example.org OPENINFRA_TOKEN=... \
  python3 reporter.py --config node.json --once
```

Then install the service. `ops/openinfra/openinfra-reporter.service` runs the
reporter under systemd, and its header lists the install commands. The unit
reads `OPENINFRA_URL`, `OPENINFRA_TOKEN` and `OPENINFRA_NODE_CONFIG` from
`/etc/openinfra/reporter.env` (template: `ops/openinfra/reporter.env.example`).
Keep that file readable only by root and the reporter's group, because it holds
the token.

What each source needs:

- **SGLang.** Start it with `--enable-metrics`. Without it, requests per
  minute, time to first token and time per output token come only from the
  container logs, once a minute. Point `url` at `/v1/loads`: only it has the
  waiting tokens, running-batch tokens and maximum running requests, and the
  reporter reads the sibling `/metrics` beside it as well. An engine started
  with `--api-key` refuses `/v1/loads` without the key, while `/metrics` stays
  open, so name the variable holding the key in `api_key_env`. Without a key,
  or with a wrong one, the reporter logs the refusal, reads `/metrics` alone and
  asks `/v1/loads` again every five minutes; those three figures stay empty on
  the page until it answers. With `OPENINFRA_ALERT_WEBHOOK_URL` (a Slack
  incoming webhook) in `reporter.env`, the reporter also posts to Slack once
  when an engine starts refusing and once when it answers again. FreeInference's
  idle proxies derive each engine's key from `LOCAL_API_KEY`, the boot and the
  container, so the copy in `reporter.env` goes stale on a reboot or a key
  rotation, and that is what the alert is for.
- **vLLM.** It has no `/v1/loads`: point `url` at `/metrics` and set
  `"engine": "vllm"`. An engine started with KV offloading to host memory
  (`--kv-offloading-size`) fills the HiCache card and charts as SGLang's
  hierarchical cache does, in tokens, summed over a data-parallel server's
  engines: the pool's size from `vllm:kv_offload_config_info`, backups from
  `vllm:kv_offload_store_bytes_total` (or its deprecated twin,
  `vllm:kv_offload_total_bytes_total`) divided by the pool's bytes per token,
  and load-backs from the `host` tier of
  `vllm:prompt_tokens_cached_by_source_total`. vLLM's load bytes are not used:
  on an MLA model with tensor parallelism on one node, every GPU loads the
  pool's single copy, so they count each load once per GPU. vLLM exports no
  fill, so the page shows the tokens each engine has backed up since it
  started, up to its pool's size; the pool frees a block only to make room, so
  that is about what it holds. It reads high after the prefix cache is reset,
  until the engine restarts, and is approximate on hybrid and sliding-window
  models, whose pool vLLM sizes for requests of the maximum length. vLLM counts
  no evictions, so that series stays blank. Host-cache hits are every cached
  prompt token that came from outside the GPU, with or without offloading: the
  CPU tier's, and those of any other KV connector, such as LMCache.
- **Recent requests** from SGLang come only from the engine's container logs,
  read once a minute, whatever counters the engine has. This needs `docker`
  (the docker group, or `sudo -n docker`); the unit's install commands add
  `openinfra` to the docker group. Without it, everything else is still
  reported, the page's recent requests stay empty, and the reporter says why
  once in its log (`journalctl -u openinfra-reporter | grep 'engine logs'`).
- **Recent requests** from vLLM come from its `/metrics`, every flush: vLLM
  logs no request's tokens or timing, but observes them in histograms as each
  request finishes. When exactly one request finished since the previous
  scrape, each histogram grew by that request's own figure, so the reporter
  sends it: its prompt, output and computed prompt tokens, its time queued and
  in prefill, its time per output token and end-to-end time. Its time to first
  token is queue plus prefill, from scheduling rather than arrival. A second
  in which several requests finished gives only their means and lists none of
  them, so a busy engine lists the requests that finished alone in their
  second. Neither engine needs any flag for this.
- **DCGM (optional).** Tensor-core, warp-occupancy, DRAM and NVLink charts
  need NVIDIA's dcgm-exporter, installed with the field list and override in
  `ops/openinfra/dcgm/`. The reporter reads `http://127.0.0.1:9400/metrics`
  when it answers. PCIe throughput comes from DCGM too, or from
  `nvidia-smi dmon` without it. An exporter installed with an older field list
  leaves warp occupancy empty until the new list is copied over and the
  exporter restarted.
- **On-demand engines**, which a proxy stops after a spell without requests and
  starts again on the next one, read as offline while stopped unless their
  entry names the proxy in `on_demand_url` and `on_demand_model`. They then
  show as idle, with no figures, while their port refuses connections and the
  proxy lists the model with `"idle": true`, which FreeInference's idle proxies
  say only of a model they stopped for want of requests or have not started
  yet. Those proxies answer `GET /v1/models` on their own port without a key. A
  model that failed to start, died or still holds its port reads as offline,
  as does one whose proxy does not answer.

The reporter gives each engine figure the same meaning on SGLang and vLLM:

- Token rates come from counters that move as each step runs: vLLM's own, and
  SGLang's `realtime_tokens_total` and (from 0.5.20)
  `prefill_effective_tokens_total`, because SGLang's per-request counters move
  only when a request ends.
- Latencies, request shapes, the cache hit rate and retractions (vLLM's
  preemptions) cover each second alone. A second without any is blank, not the
  average since the engine started.
- The speculative accept length counts the bonus token on both.

The reporter sends a `curl` User-Agent, because some edges refuse Python's
default; `OPENINFRA_USER_AGENT` overrides it. Command-line flags can replace the
configuration file: `--dashboard` (the gateway address), `--token`, `--node-id`
and the others that `--help` lists.

## The ingest API

`POST /internal/openinfra/ingest` takes one host's snapshot. The token goes in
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

- `ts`, optional, is the snapshot time in milliseconds by the reporter's clock.
  The gateway stores the snapshot at that time while it is within a minute of
  its own clock, and at its own time otherwise.
- `sglang` lists every engine on the host, vLLM included (`engine` says which).
  An engine sends parsed `metrics`, raw `prometheus` text, or both. Prometheus
  text that exposes several models gives each model its own engine,
  `<id>:<model>`.
- An engine whose proxy has stopped it sends `"state": "idle"` in `server` and
  needs no figures. It is stored as idle, with none, and keeps no sample.
- Beside `ttft_avg_s`, the mean time to first token since the last snapshot,
  `metrics` may carry `ttft_n`, how many requests that mean is over. The
  gateway weighs the mean by it wherever it averages samples, and a mean sent
  without it, or with a count outside 0 to 100,000, as one request.
- Unknown fields and values of the wrong type are ignored, so older reporters
  keep working. A body of the wrong shape is refused whole.
- A body may carry up to 64 GPUs and 16 engines, and up to 2 MiB. Only the
  first 20 request events per engine are kept. A request event more than 15
  minutes older or more than a minute newer than the snapshot is dropped and
  counted in `requests_dropped`.

| Answer | When |
|---|---|
| `200 {"ok": true, "gpus": N, "sglang": M}` | Stored, with `"requests_dropped": K` when request events were dropped |
| `400` | The body is not JSON, or not a snapshot; the message says why |
| `401` | The token is missing or wrong. It is checked before the body is read |
| `404` | No token is configured, so this deployment does not collect |
| `408`, `413` | The body was too slow or too large |
| `503` | No database, or the write failed. The reporter sends its next snapshot as usual |

## What the page reads

The page's reads need no authentication, return only what the page shows, and
answer `404` unless the deployment publishes OpenInfra. Of each host, GPU and
engine they list named fields, never the stored row. So whatever else a reporter
sends, such as a host's `metadata`, a GPU's `uuid` and `processes` or an
engine's `endpoint`, stays in the database. An engine's `id`, `name` and model
are listed, with its alias in place of any that looks like an address (see the
node configuration above).

However many people ask, the gateway computes the dashboard at most once every 5
seconds and a history window at most once per point spacing (up to 30 seconds),
and sends a matching `Cache-Control`.

- `GET /public-openinfra`: the fleet's state (`healthy`, `busy`, `degraded` or
  `offline`), fleet-wide figures, every host, GPU and engine (engines under
  `sglang`, in tab order), the requests and tokens served in the last hour and
  day, each engine's 40 most recent requests, and under `request_shape` each
  engine's request shape over the last hour: the mean and the 10th, 50th and
  90th percentile of the input, cached and output tokens of a request
  (`input_len`, `cache_len`, `output_len`), each with the `count` of request
  events that gave it. The events are the reporter's sample, not every request,
  and only an engine's newest 200 are kept, so a busy engine's shape covers
  those, a shorter span than the hour.
- `GET /public-openinfra/requests?engine=`: every request event the gateway
  keeps for one engine (its newest 200), newest first, for the page's **Show
  every request kept**. `engine` is the id the dashboard lists: an engine shown
  by its alias is read by the alias, never by the address it stands for. An
  engine that has never reported, or a retired one, answers `404`. Reused for 5
  seconds, as the dashboard is.
- `GET /public-openinfra/history?hours=2&node=`: time series for every host, or
  for one, over the last `hours`, rounded up to one of 0.25, 0.5, 1, 2, 3, 6,
  12, 24, 48, 72 or 168. Each point is the mean of the per-second samples in
  it; `grain_ms` gives the spacing, from 5 seconds over 15 minutes to an hour
  over 2 days or more. An engine's point also has `ttft_n`, how many requests
  began answering in it, and its `ttft_avg_s` is the mean over them; a sample
  sent without a count counts as one. The page weighs the point's
  `ttft_avg_s` by it when it averages time to first token over a range, so a
  quiet minute with one slow prompt counts for less than a busy minute of
  fast ones. A `node` that has never reported answers `404`.

  `grain` chooses the spacing instead, in seconds: 1, 5, 10, 20, 60, 300, 1200
  or 3600 (`auto` or nothing keeps the window's own; anything else answers
  `400`). The page offers it as **Granularity** and records it as `?grain=`.
  One-second points are for administrators only: this read answers `403` for
  them over any window, password or not, and the page offers them only to an
  administrator, who reads them through the admin API below. Otherwise a window
  and spacing of up to 7,200 points a series is anyone's to read: five-second
  points over 6 hours, one-minute ones over a day. More than that is a fine
  history, served only with the password below, and more than 86,400 points a
  series (one-second points over a day) is never served (`400`).

  A window longer than a day comes from the 20-minute and hourly rollups, not
  from the per-second samples. A spacing finer than 20 minutes is served 20
  minutes apart, and `grain_ms` says so. The page offers only those two
  spacings there. While the rollups hold nothing yet, as in a deployment's
  first minutes, such a window shows only the samples of its last day.

  A fine history needs `OPENINFRA_HISTORY_PASSWORD` in the
  `X-OpenInfra-Password` header: `401` without it or with another, `403` while
  the deployment has set none. A wrong password counts against the reader's
  address as a wrong API key does, and once the address is blocked this read
  answers `429` whatever password comes with it; a read without one is not
  counted. The page asks for it once and keeps it for the browser tab. It is one
  shared password that anyone given it can pass on, there to keep the costly
  reads to people you told, not to protect data: the same samples are public at
  coarser spacings. A fine history is computed at most once every 30 seconds and
  sent as `Cache-Control: private`. To change the password, see
  [Changing a shared token](deployment.md#changing-a-shared-token).

The page keeps the password away from the deployment's analytics counter. The
counter never runs on this page, and a page that runs it asks for no password
and sends or keeps none. Such a page drops a kept password at three moments:

- when it loads;
- when the browser shows it from its back-forward cache;
- when Chrome activates it after prerendering it, when the tab's own
  sessionStorage replaces the copy the prerendered page ran against.

Each time, it does so before any handler the counter added on the page's window
or document for the `resume`, `visibilitychange`, `pageshow` or
`prerenderingchange` event runs, and so before `pagereveal`, which follows them.
It also keeps from the counter's handlers on the window the `storage` events for
the tab's sessionStorage, which Chrome delivers to a restored page with what
later pages in the tab kept there.

These measures have limits. None of them reaches past the page's own window and
document: a frame the counter creates gets its own copies of those events. Nor
do they hold back a timer the counter set before the page was cached or
activated, which runs when the browser chooses; Chrome runs one set as the page
was hidden or frozen only after `resume`, `visibilitychange` and `pageshow`,
once the password is gone. This is a backstop against handlers the counter adds,
not against a counter that tampers with the page, which can undo all of it.

Two more things keep the password out of a restored page. By default Chrome
restores no page served `no-store`, as the console's are. And when this page
keeps the password, it posts a message that carries nothing on a
BroadcastChannel that every page running the counter holds open. Chrome evicts a
page from its back-forward cache when such a message reaches it there, so the
tab loads that page afresh when the visitor returns to it, and the load drops
the password before the counter can be added.

As an administrator, you can download the data with the **Export** button on the
page, or with `GET /admin/openinfra/export?days=30&grain=60` (1 to 30 days). You
get one JSON file with the identities, the served totals and the history, its
engines under the ids and names the reporters sent rather than their aliases.

`grain` takes the history's spacings in seconds; without it (or with `auto`) the
points are an hour apart. The button starts from the granularity the charts are
drawn at. An export has at most 86,400 points a series (400 past that) and needs
no password. Points finer than 20 minutes come from the per-second samples of
every day exported, so they reach back only `OPENINFRA_RETENTION_DAYS`. The API
answers whether or not the page is published.

Administrators can also read the history at any of those spacings, one-second
points included, with `GET /admin/openinfra/history?hours=24&grain=1&node=`,
using their session and no password. The windows, `node`, the limit of 86,400
points a series, the engines' aliases and the 20-minute spacing of a window
longer than a day are the same as for the public read. The page uses this API
for every granularity an administrator chooses there, and it too answers whether
or not the page is published.

## Storage

The snapshots go to the `openinfra_*` tables:

- **Live rows**, one per host, GPU and engine, overwritten by each snapshot. A
  GPU is degraded at 85 °C or with ECC errors. An engine is degraded with more
  than 2000 queued requests, or when the utilization of one of its GPUs reaches
  95 %. Anything silent for 90 seconds shows as offline.
- **Samples**, at most one per host, GPU and engine each second. The first
  snapshot in each second is kept.
- **Rollups**: the means of the samples in 20-minute and hourly buckets,
  refreshed one minute past every fifth minute.
- **Request events**, from SGLang's logs or vLLM's histograms, each stored
  once. Each engine keeps only its newest 200: a snapshot deletes what its
  events push past that, and the five-minute job trims any engine still over
  it. They are the page's recent requests, not a history, so a weekly archive
  holds only those still kept when it is written.

Plan for the samples when you size the database. A sample row takes about 200
bytes for a GPU and 400 for an engine, index included, so a host with eight GPUs
and two engines adds about 200 MB a day, or 1.5 GB over the default 7-day
retention. Rollups add a few megabytes a year per host and are kept.

## Retention and weekly archives

The job that refreshes the rollups also deletes samples and request events older
than `OPENINFRA_RETENTION_DAYS`, but only once their week is archived. Live rows
and rollups are kept, so the 24-hour and 7-day views reach back past the
retention.

The archives go to `OPENINFRA_ARCHIVE_DIR`. It's an environment variable rather
than an Admin setting because it's a path on the gateway's own filesystem.
Docker Compose sets it to `/app/var/data/openinfra-archive`, which is
`var/data/openinfra-archive` in the deployment's checkout.

- To turn archiving off, set it to an empty value in the overlay. Then nothing
  is deleted unless `OPENINFRA_DELETE_UNARCHIVED` is on.
- With more than one replica, point it at storage they all share, or run one
  gateway: the job runs on whichever replica holds its lock.

At seven minutes past every hour, the archive job writes each week that ended
(Monday 00:00 UTC) more than an hour ago to a directory named for its Monday,
such as `<OPENINFRA_ARCHIVE_DIR>/2026-11-16/`. The directory holds one
gzip-compressed CSV per table, with a header row, and a `manifest.json` that
lists each file's rows and bytes. It's written under a hidden name first, so it
appears only when complete, and is then recorded in `openinfra_archives`. A week
of a host with eight GPUs and two engines compresses to about 200 MB; move old
weeks elsewhere as you would any backup.

To see the weeks archived so far, run `python -m serving.openinfra.archive`.
With `--run`, it refreshes the rollups, archives and deletes once, as the jobs
do. Run it where the gateway runs, with its `DB_*` settings and
`OPENINFRA_ARCHIVE_DIR`.

The files are plain CSV. Times are milliseconds since the Unix epoch, and a
sample's `bucket` is its `ts` divided by 1000. Read the files directly, or load
one into a table of the same shape:

```bash
gunzip -c openinfra_gpu_samples.csv.gz | psql -c "\copy openinfra_gpu_samples FROM STDIN CSV HEADER"
```

## Limitations

- A reporter keeps nothing while the gateway is unreachable: the snapshots from
  that time are lost.
- The ingest endpoint has no rate limit of its own. The token is the only gate,
  so make it long and random.
- The served totals are estimates. They add up sampled rates rather than count
  requests, and the last day is summed from 20-minute rollups. A bucket in
  which a reporter started or stopped counts as if it had reported throughout.
- The page's finest points are 5-second means. The per-second samples stay in
  the database for the retention period, and in the weekly archives.
