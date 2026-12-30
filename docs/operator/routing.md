# Routing

A client asks for one public model id, and the gateway picks the upstream
endpoint for each request. It retries elsewhere when an endpoint fails, takes
dead endpoints out of rotation, and keeps a conversation where its prefix cache
is warm.

See also [Configuration](configuration.md), [Adding a New Model](adding-models.md)
and [Routing Internals](../developer/routing-internals.md).

## Choosing a router per model

Set a model's router in `router:`; otherwise it uses `default_router` from
`ROUTING_POLICY`.

```json
{
  "models": [
    {
      "id": "<model-id>",
      "provider": "openai_compat",
      "router": "fixed",
      "route": [
        {
          "kind": "openai_compat",
          "weight": 0.7,
          "base_url": "http://localhost:8000/v1",
          "provider_model_id": "<served-model-name>"
        },
        {
          "kind": "openai_compat",
          "weight": 0.3,
          "base_url": "https://api.your-provider.example/v1",
          "api_key": "${YOUR_PROVIDER_API_KEY}",
          "provider_model_id": "<upstream-model-id>"
        }
      ]
    }
  ]
}
```

| Router | Behaviour |
|---|---|
| `fixed` (default) | Weighted random choice with fallback. Its only effective setting is `router_params.hybrid_composition` (default `false`), the experimental [hybrid composition](../developer/routing-internals.md#hybrid-composition) |
| `routewise` | Cost- and latency-aware choice; see [RouteWise](#routewise) |
| `nimbus` | Nimbus decides whether SGLang can serve a request. The gateway sends declined requests to the cloud. See [Nimbus admission](#nimbus-admission) |

Strategy settings go in `router_params:`. Admin refuses a catalog with an
unknown `router:` or `router_params:` key; a stored invalid model entry is
skipped while valid models continue to register. An
unknown `default_router` is refused too. `ENABLE_ROUTEWISE=true` makes
`routewise` the default when `default_router` is `fixed`. Aliases share their
model's router.

## How `FixedRouter` picks an endpoint

The `fixed` router narrows a model's routes in this order:

1. A model with no published, non-empty route gets a 404.
2. Non-text input keeps only routes whose `input_modalities` cover it. If none
   do, or all of them have weight `0`, the client gets `400`
   `invalid_request_error` with code `unsupported_input_modality`
   (`UnsupportedInputModalityError`), since retrying can't help until an
   administrator enables such a route. `routewise` and `nimbus` models answer
   the same way. Inside a dispatch scope (a pool, a batch item's range, an exact
   dispatch) it's `AllCircuitsOpenError` instead, so the caller can look
   elsewhere. On `/v1/messages`, a `fixed` model's Anthropic-format route that
   doesn't declare the media still gets the request when no other route can take
   it, because it forwards the media.
3. An administrator's `X-Route-Pin: <provider-or-endpoint-id>` on
   `/v1/chat/completions` selects that route with no fallback; a pin that
   matches nothing raises `ProviderPinError`.
4. Routes with weight `0`, an open circuit or a half-open probe in flight drop
   out. If none remain, `AllCircuitsOpenError`: the client gets `503` with
   `Retry-After` and a message that names no endpoint. The offload route is held back
   unless it's the only one left (see [Queue-wait offload](#queue-wait-offload)).
5. A live [affinity pin](#session-affinity) wins unless its endpoint is
   backlogged.
6. A weighted draw picks the rest, steered away from endpoints busy with
   [prefill](#prefill-aware-selection).

### Fallback

On an error, `FixedRouter` records the failure, drops the caller's affinity pin
and tries the remaining routes in declared order, skipping weight-`0` routes,
routes that can't take the request's modalities and routes the circuit breaker
refuses. If all fail, the primary error is raised with every attempt attached.
An offload route comes next after a timed-out wait, and last otherwise.

Fallback stops early when:

| Case | Why | Log event |
|---|---|---|
| The request is pinned. | The caller asked for one endpoint. | |
| A stream has sent bytes to the client. | A second provider can't be spliced into a committed SSE stream. | |
| Two routes refuse the request as malformed (400 or 422; not a context-window refusal, 404 or 413). | Otherwise every bad request would reach every route, canaries included. | `request_refusal_fallback_stopped` |
| An endpoint fails on the request (a 5xx, or a dropped connection after sending): at most two more routes are tried, and only the first failure counts against a breaker. | A request that crashes one engine usually crashes the next. | `endpoint_fault_fallback_stopped`, `repeat_fault_skip_breaker` |

The request log keeps `failed_attempts`, each error cut to 500 characters
without URLs or secrets. Users' own history (`GET /user/recent-requests`)
omits endpoint ids and errors.

## Endpoint health and circuit breaking

Each endpoint has a circuit breaker and a success-rate average, per process
and shared by all routers in it:

- The breaker opens after `CIRCUIT_FAILURE_THRESHOLD` consecutive failures, or
  when a failure drops the success rate below `CIRCUIT_MIN_AVAILABILITY`.
- After `CIRCUIT_COOLDOWN_SECONDS` it lets one probe request through, which
  closes or reopens it. Meanwhile a request with no other route gets **503**.

One failing client can't open a circuit for everyone. Callers are told apart
by account, whichever of its API keys or inference grants they use, and
anonymous clients by address:

- while the endpoint serves others, a caller's repeat failures after its first
  counted one are ignored (`caller_repeat_skip_breaker`);
- when no one else has failed there recently (a local model with one user,
  say), a caller's failures extend the failure run but can't open the circuit
  or lower the success rate (`lone_caller_hold_breaker`), until anyone else
  fails.

Each lasts `CIRCUIT_CALLER_WINDOW_SECONDS`, the first also ending when the
endpoint serves that caller again. They never hide a real outage:
failures with no caller and credential rejections (401, 407) always count, and
those, refused or timed-out connections and a 429 on the gateway's account can
always open the circuit.

| Variable | Default | Meaning |
|---|---|---|
| `CIRCUIT_FAILURE_THRESHOLD` | `3` | Consecutive failures before the circuit opens. |
| `CIRCUIT_COOLDOWN_SECONDS` | `30` | Seconds before a half-open probe is admitted. |
| `CIRCUIT_MIN_AVAILABILITY` | `0.7` | Success-rate floor below which a failure opens the circuit. |
| `ROUTER_HEALTH_EWMA_ALPHA` | `0.1` | Smoothing factor for the availability EWMA. |
| `CIRCUIT_CALLER_WINDOW_SECONDS` | `60` | Window for both per-caller protections. `0` stops telling callers apart. |

`GET /health/deep` shows each endpoint's availability and circuit state, and
marks an endpoint degraded as soon as a provider rejects the gateway's own
credential. The `health_check:` probe in `ROUTING_POLICY` only reports.

## Routes excluded from selection

Routes with zero effective weight are never selected. `GET /health/deep` lists
them under `route_exclusions` (also merged into the `providers` map as
`excluded_from_models` and `exclusion_reasons`), per (model, endpoint), with
configured weight, effective weight and `reasons`. Exclusions don't make the
health verdict degraded.

| Reason | Set by | Undone in |
|---|---|---|
| `weight_override` | a `provider_weight_overrides` row for that (model, endpoint) | admin console → routing weights |
| `provider_disabled` | a `disabled_providers` row for that provider label | admin console → providers |
| `route_disabled` | a `provider_route_states` row that disables or removes the route | Enable a disabled route in Admin → Routing. For a removed catalog route, use the [provider-route-removals API](#api-endpoints). |
| `routing_yaml` | the local/remote split `RoutingManager` applies once at boot, only without a database | the overlay's `ROUTING_POLICY` |
| `configured_zero` | `weight: 0` in the model registry | the overlay's `MODEL_CATALOG` |

At boot and after each override reload, zeroed routes log `route_weight_zeroed`
(`WARNING`) and re-weighted ones `route_weight_overridden` (`INFO`).

## Prefill-aware selection

One large cache-miss prompt can tie up a replica for minutes, so the router
tracks each endpoint's un-cached prefill tokens. Once the busier endpoint has
`ROUTING_PREFILL_INTERVENE_TOKENS` queued, selection draws twice and keeps the
less loaded one. Very large prompts ("elephants") avoid endpoints at the
elephant limit, unless every endpoint is at it; selection never refuses.

| Variable | Default | Meaning |
|---|---|---|
| `ROUTING_PREFILL_AWARE_ENABLED` | `1` | Set to `0` to fall back to a plain weighted draw. |
| `ROUTING_PREFILL_INTERVENE_TOKENS` | `50000` | Backlog at which load starts overriding the weighted draw. |
| `ROUTING_PREFILL_ELEPHANT_TOKENS` | `200000` | Estimated un-cached tokens at which a prompt counts as an elephant. |
| `ROUTING_PREFILL_ELEPHANT_LIMIT` | `1` | Concurrent elephants allowed per endpoint. |
| `ROUTING_PREFILL_AFFINITY_CEILING` | `150000` | Backlog above which a request skips its affinity pin. |
| `ROUTING_PREFILL_HINT_TTL_SEC` | `1200` | Lifetime of the per-(caller, endpoint) prompt-size memory. |

## Session affinity

`FixedRouter` pins each (caller, model) to the endpoint it last used, for five
minutes on a sliding TTL, so a conversation keeps a warm cache. The caller is
the API key's hash, `grant:<grant_id>` for an inference grant, or
`ip:<bucket>` for an anonymous client (IPv6 by `/64`); with no resolvable
address there's no pin.

- Any error from the endpoint, or the endpoint becoming inadmissible, drops the
  pin.
- Above `ROUTING_PREFILL_AFFINITY_CEILING` of backlog, requests skip the pin
  without dropping it.
- Pins expire after `ROUTING_AFFINITY_MAX_AGE_SEC` (default `86400`; `0` for no
  cap), so weight changes reach busy callers.
- Pins are per worker and lost on restart. `X-Route-Pin` bypasses them, and
  `ROUTING_AFFINITY_ENABLED=0` turns them off.

## Outbound concurrency

The gateway caps open requests per provider label and API key and queues the
rest, trying another key with room first. The cap starts at
`UPSTREAM_CONCURRENCY_INITIAL_LIMIT`, drops by one per `429` (or per `403` that
names a concurrency limit), and rises by one every
`UPSTREAM_CONCURRENCY_PROBE_SUCCESS_INTERVAL` successes or on the first success
a minute after it last changed. That minute doubles, up to 32, each time a rise
draws a `429`. A request queued past `UPSTREAM_CONCURRENCY_ACQUIRE_TIMEOUT_SEC`
fails over without counting against the breaker.

A key's queue is shared fairly, so one caller who sends hundreds of requests at
once doesn't hold everyone else back. Each slot that comes free goes to the
waiting caller who has had the least time on that key, counting how long each
caller's requests hold slots. `UPSTREAM_CONCURRENCY_FAIR_QUEUE=false` serves the
queue in arrival order instead; a change needs a restart.

- A caller is an account, whatever API key it uses, or a client address when
  sign-in is off. Batch items count against their owner.
- Only time spent competing counts. A new or returning caller starts level with
  the others, and one who had the key to itself starts at most 30 seconds behind.
- No slot is kept idle: with room on the key, every request goes at once.
- Heavy callers wait longer, so more of their requests time out, or go to the
  [offload route](#queue-wait-offload) if there is one.
- It orders the queue of a provider key only. The line at a self-hosted engine
  with an [engine queue limit](#engine-queue-limit) stays in arrival order.
- Time is counted per gateway process and lost on restart.

Self-hosted engines schedule their own work and bypass the cap. Mark each
route with `deployment_type` in `route:` or the Admin Routing tab. It affects
only outbound admission and the hybrid composition's local/cloud split:

| `deployment_type` | Treated as |
|---|---|
| `self_hosted` | an engine you operate, including on a LAN or cluster DNS |
| `provider_api` | a provider account, even behind a loopback proxy |
| omitted in catalog (invalid for Nimbus admission routes) | resolved at boot to `self_hosted` for `localhost`, `127.0.0.1`, `0.0.0.0` and `host.docker.internal`, or `provider_api` otherwise |

| Variable | Default | Meaning |
|---|---|---|
| `UPSTREAM_CONCURRENCY_ENABLED` | `true` | `false` disables the provider-key limit; a configured engine queue limit still applies |
| `UPSTREAM_CONCURRENCY_INITIAL_LIMIT` | `8` | Starting limit per provider key |
| `UPSTREAM_CONCURRENCY_MAX_LIMIT` | `64` | Highest the limit can rise |
| `UPSTREAM_CONCURRENCY_PROBE_SUCCESS_INTERVAL` | `100` | Successful responses between increases |
| `UPSTREAM_CONCURRENCY_ACQUIRE_TIMEOUT_SEC` | `30` | Longest a request waits for a slot before failing over |
| `UPSTREAM_CONCURRENCY_FAIR_QUEUE` | `true` | Serves a full key's queue by who has had the least time on it; `false` serves it in arrival order |

## Queue-wait offload

A `fixed` model can reserve one route as its **offload route**, for requests
its other routes can't start in time. Set it in **Routing → Queue offload** or
with `PUT /admin/routing/offload-routes/{model_id}`: a route id, a wait in
seconds, and optionally an [engine queue limit](#engine-queue-limit) and a
[max offload input](#max-offload-input). It's stored in `site_settings` as
`model_offload_route:<model_id>`.

- The offload route gets no ordinary traffic while another route is
  admissible. It is also the last fallback.
- Other attempts wait at most the configured seconds for an outbound slot, then
  leave the queue (nothing was sent yet) and go to the offload route. A request
  is offloaded at most once.
- If the offload route fails, the interrupted attempt is retried last with the
  full acquire timeout, so offloading never fails a request.
- The wait must be positive. If it exceeds the acquire timeout, it bounds only
  the first token (see [Engine waits](#engine-waits)).
- A weight of `0`, a disabled provider or a disabled route deactivates the
  offload; `GET /admin/routing/offload-routes` then shows `active: false` and
  an `inactive_reason`. Clear the offload before deleting its route.

An offloaded response carries `_routing.offload`: `queue_wait`,
`engine_wait` or `last_resort`. The request log keeps it with
`offload_endpoint_id`, and each dispatch logs `route_offload`. **Recent
Requests → Offloaded requests** shows the last 24 hours
(`GET /admin/recent-requests/offloads`, `days` defaults to `1`).

Nothing is offloaded for:

- a non-streaming request to an endpoint without a gateway queue: a
  self-hosted engine, or any provider while `UPSTREAM_CONCURRENCY_ENABLED=false`;
- a pinned request, or an attempt whose caller owns the candidate order
  (`allow_fallback` off, as in the hybrid composition);
- a prompt that doesn't fit the offload route's `context_length` or the max
  offload input;
- `/v1/messages`, which uses the offload route only when nothing else is
  eligible;
- models using `routewise`, `nimbus` or `hybrid_composition: true`. Offload
  requires the shared Fixed router, even when Nimbus uses Fixed for cloud
  traffic. Clear the offload route before switching to RouteWise or Nimbus.
  If routing changes during an offload edit, the API returns `409`. Reload
  the model before trying again.

### Engine waits

The gateway can't see an engine's queue, so for a model with an offload route,
each streaming attempt on its other routes also gets the same number of seconds
to produce a first token. If it doesn't, it's cancelled and offloaded; nothing
is recorded against the engine.

- Output before the first token is held back (up to 1 MB, then the stream
  commits and logs `first_token_hold_cap_reached`).
- The wait includes prefill, so models with very long prompts need longer.
- Once the adapter reports it's buffering held-back output (an XML tool call, a
  `<think>` block, tool-call JSON), the wait no longer applies.
- Non-streaming requests aren't watched.

### Engine queue limit

An **engine queue limit** of N (`engine_queue_limit`) lets each self-hosted
engine of the model hold at most N streaming requests without a first token;
the rest wait in the gateway in arrival order. It limits queueing and prefill
at the engine, not how many requests run. The count is per gateway process.

- Requests that can be offloaded leave at the wait, before the engine sees
  them. Others are sent anyway after `UPSTREAM_CONCURRENCY_ACQUIRE_TIMEOUT_SEC`.
- Non-streaming requests and provider routes aren't held.
- `1` sends a request only after the previous one starts answering.

`deployment_type: self_hosted` alone sets no limit and reserves no offload
route. To share traffic between routes, use weights.

### Max offload input

With a **max offload input** of N tokens (`max_input_tokens`), larger prompts
never go to the offload route: they wait for their own routes and get `503` if
none is admissible. Pinned requests ignore it. The estimate is 4 bytes of UTF-8
per token over everything sent, plus 85 tokens per image and 200 per audio
input, with no tokenizer, so leave headroom if it stands in for a context
window.

## RouteWise

`routewise` minimises average time to first token within a cost budget, using
each route's price and measured latency. Each `router: routewise` model gets
its own `RouteWiseRouter`.

The algorithm is the MIT-licensed
[`llm-routewise`](https://github.com/HarvardMadSys/RouteWise) package, which
does no network I/O and reads no credentials (paper: *RouteWise:
Latency--Cost Optimization for Multi-Provider LLM Routing*, EuroSys '27).
The package is required for `router: routewise` and for Nimbus models that
enable RouteWise on the remote pool. Start from
[`config/examples/models.routewise.json`](../../config/examples/models.routewise.json),
which runs unedited against two loopback providers;
{download}`config/examples/routewise-options.md <../../config/examples/routewise-options.md>`
lists every option.

**Measurements.** Until it has measurements, RouteWise sends everything to the
cheapest endpoint. It learns from live traffic, request logs replayed at
startup (`db_bootstrap_enabled`, on by default) and its latency prober
(`routewise_probe_enabled`, off by default), so turn the prober on for a new
deployment. Models in one worker share the lowest
`routewise_probe_max_concurrency` (default `1`) any of them sets, and a
database lease (`routewise_probe_leases`) keeps two workers from probing the
same model.

**Configuration.** Algorithm settings go in `router_params:` (the fields of
`RouteWiseConfig` in `apps/backend/routing/routewise/config.py`). Resources go
on routes: `provider_type: on_demand | quota | concurrency`, `pricing:`,
`quota: {limit}` with a `quota_source:`, `concurrency: {limit}`, and
`quota_pool:` / `concurrency_pool:` ids for routes that share a subscription.
A model with a resource limit in `router_params:` is skipped at startup and
logged. The retired keys
`prefill_load_routing_enabled`, `prefill_load_scale_ms_per_1k`,
`prefill_load_max_penalty_ms` and `latency_min_samples` are ignored with a
warning; remove them.

**Hedging.** With `latency_hedge_mode: probability_target`, RouteWise uses
each endpoint's observed TTFT distribution directly, without adjusting it for
prompt length. If the primary is still waiting for its first token, RouteWise
sends the cheapest eligible backup at the last checkpoint where the pair can
still meet the target probability. A long prompt may incur prefill costs on
both endpoints. A primary that refuses the request as malformed or too long
gets no backup, and two malformed refusals stop re-solving. The stream race's
60-second deadline counts as a failed attempt for each open leg but against
no breaker.

**Weights don't split traffic.** Every route with weight above `0` is a full
candidate, so a 1% canary becomes a peer; set a weight to `0` to exclude a
route (`optional: true` only skips routes with unset environment). The console
won't switch such a model to `routewise`, and the router logs
`routewise_route_weights_ignored` otherwise.

**Quota sources.** `quota_source:` gives a `provider`, `usage_label` and `unit`
that must exactly match a usage record from that provider's quota fetcher.

- A backend extension registers a fetcher with `register_quota_fetcher` (see
  [Quota reporting](../developer/backend-extensions.md#quota-reporting)). The
  gateway's only built-in one, for OpenCode Go, reports percentages, which
  RouteWise refuses.
- A source that never matches silently leaves the route unready and skipped,
  so check it against its fetcher. The
  [local quota example](../../config/examples/models.routewise.quota.json)
  needs no supplier account.
- On admin-created routes, the `local` provider is a per-worker daily request
  counter (reset at server midnight and on restart), used when
  `route_metadata` sets `local_quota_fallback: true` or the route and upstream
  providers differ. Other windows need a real `quota_source`.

**Endpoint identity.** Latency profiles are keyed by `{model_id}:{location}`
(`local-{port}`, a hostname-derived name such as `api.minimax.io` →
`minimax-api`, or `{kind}-api`), so changing the port or vendor host starts a
new profile.

**Startup.** A quota route needs a cost envelope calibrated from recent
traffic. Next to a non-quota route it starts masked; with only quota routes,
startup fails with `EnvelopeNotCalibratedError`. RouteWise state is per
process, so a `quota` or `concurrency` route with `WEB_CONCURRENCY`,
`UVICORN_WORKERS` or `GUNICORN_WORKERS` above 1 also fails startup
(`stateful_providers_single_worker_only`, default true).

**Runtime tuning.** The model id is a query parameter because it may contain
`/`:

```text
GET    /admin/routewise/model-settings?model_id=<model-id>
PATCH  /admin/routewise/model-settings/{key}?model_id=<model-id>
DELETE /admin/routewise/model-settings/{key}?model_id=<model-id>
```

Aliases use their canonical model's settings, and `DELETE` restores the
inherited value. `PATCH /admin/routewise/settings/{key}` sets the fallback for
models with no override or `router_params:` value;
`GET /admin/routewise/settings` lists the fallbacks.

## Nimbus admission

With `router: nimbus`, the gateway requests a lease over a Unix socket.
If Nimbus grants the lease, the gateway streams directly from SGLang.
On a decline, it sends the request to the cloud pool. Chat Completions
can also fall back on a local failure before output starts. Messages
only switches pools on a decline.

To add a local engine without a gateway restart, follow
[Managing Nimbus in Admin](#managing-nimbus-in-admin). The example below
uses a static catalog entry and an external socket.

```json
{
  "models": [
    {
      "id": "<model-id>",
      "provider": "sglang",
      "router": "nimbus",
      "router_params": {
        "cloud_ttft": {"fixed_ms": 800, "per_input_token_ms": 0.04}
      },
      "route": [
        {
          "kind": "sglang",
          "base_url": "http://127.0.0.1:30000/v1",
          "deployment_type": "self_hosted",
          "admission": "nimbus",
          "admission_lease_socket": "/run/nimbus/lease.sock"
        },
        {
          "kind": "openai_compat",
          "base_url": "https://api.your-provider.example/v1",
          "api_key": "${YOUR_PROVIDER_API_KEY}",
          "deployment_type": "provider_api"
        }
      ]
    }
  ]
}
```

Install `llm-nimbus[server]>=0.4.0,<0.5` on the gateway host and run it with
`--engine sglang`, `--engine-url http://127.0.0.1:30000`, the engine's `--profile` and
`--lease-socket /run/nimbus/lease.sock`. Give all gateway workers access to
the same socket, including old and new instances during a rolling update.
Only one Nimbus process can manage a given engine's queue.

`--policy` is `certified_commit` by default, or `eager` or `lazy`. If you
upgrade from a release before 0.3.0, rename `fcfs_spillover` to `eager` and
`fcfs_cutoff` to `lazy`. That release removed `fcfs`, `greedy` and
`all_remote`: if you used one, review the
[Nimbus upgrade notes](https://github.com/HarvardMadSys/Nimbus/releases/tag/v0.3.0)
before restarting.

SGLang can run on another host. Use its address in both `--engine-url` and
`base_url`, adding `/v1` to `base_url`. If Nimbus cannot reach the cache event
address advertised by SGLang, set `--kv-events-endpoint` to a reachable
ZeroMQ endpoint. For `GET /router/state`, use Nimbus's separate HTTP listener
(`--listen`, default `127.0.0.1:8000`).

The socket must belong to the Nimbus process managing that exact SGLang
endpoint. Match the engine model, tokenizer and chat template. The gateway
sends the conversation to Nimbus for admission and to SGLang for generation.
A lease frame can carry at most 16 MiB. Set an explicit output limit for
comparable runs. Without a limit the direct route uses SGLang's default.

**Migrating from the HTTP proxy** requires a manual catalog update. In one
edit, point `base_url` at SGLang's `/v1` endpoint and add the corresponding
`admission_lease_socket`. The gateway rejects `admission: "nimbus"` routes
without a socket path. If the socket is unavailable, the gateway never
bypasses admission to reach SGLang.

| `router_params` | Default | Meaning |
|---|---|---|
| `cloud_ttft` | required | Cloud first-token time for an uncached prompt: `fixed_ms` plus `per_input_token_ms` per prompt token. The process derives each request's cutoff from it |
| `cloud_max_input_tokens` | no limit | Longer prompts go to no cloud route; if the process still declines one, it gets a 503 |
| `routewise` | `null` | An object enables [RouteWise](#routewise) for the remote pool. Use `{}` for defaults or supply settings such as `{"budget_alpha": 0.4}`. |

Set `cloud_ttft` to the expected first-token latency of your cloud provider.
For local requests, [`llm-nimbus`](https://github.com/HarvardMadSys/Nimbus)
uses a timing profile of your engine. See the
[Nimbus documentation](https://harvardmadsys.github.io/Nimbus/) to calibrate
the profile and set targets for time to first token and time per output token.

In the model editor, **Remote router** controls `router_params.routewise`.
Omit the key or set it to `null` for **Fixed** (the default).
`FixedCloudBackend` uses the shared `FixedRouter` to split traffic by weight
among `on_demand` cloud routes and creates no RouteWise instance.
To keep using **RouteWise** on an existing Nimbus model, set the key to
`{}` or keep your settings object. This selects `RouteWiseCloudBackend`,
which also supports `quota` and `concurrency` cloud routes, hedging, probes
and RouteWise settings in Admin.

`/v1/messages` follows the same admission plan. When all eligible cloud routes
speak the OpenAI protocol, Fixed selects by weight and handles fallback, or
RouteWise selects the endpoint if enabled. If the pool includes a native
Anthropic route (`kind: anthropic`), Messages keeps direct adapter selection
to preserve native content blocks. The admission process sets the first-token
budget and cutoff margin.

The router validates the following requirements at startup.

- Configure at least one route with `admission: "nimbus"` and one cloud route.
- Each admission route must serve text-only chat with `provider_type: on_demand`,
  `deployment_type: self_hosted`, `kind: sglang` or `kind: openai_compat`,
  and an absolute path in `admission_lease_socket`.
- All other routes must be cloud routes with addresses distinct from the
  admission routes.

Keep all traffic to the engine under the same Nimbus process. A route
that bypasses admission invalidates its view of the queue.

These requests go straight to the cloud routes:

- a `tool_choice` that forces a call;
- `parallel_tool_calls: false` with nonempty `tools` and `tool_choice` other than `none`;
- the legacy `functions` and `function_call` fields;
- a `response_format` other than text that the route doesn't take.

JSON `response_format` requests (`json_object`, or `json_schema` with a `name`
and `schema`) can use a route with `admission_json_formats: true`, which needs
the model's `supports_structured_output`. Enable it only after SGLang
can enforce the format and Nimbus reports `json_formats: true` at
`/router/state`. See the
[Nimbus admission design record](https://github.com/HarvardMadSys/hybridInference/blob/dev/docs/agents/specs/2026-11-26-nimbus-admission-design.zh.md).

### Managing Nimbus in Admin

Use **Admin → Routing → Routes** to configure Nimbus for a model. The
optional `nimbus-manager` service runs one Nimbus process per SGLang engine
and keeps it running across gateway rollouts. If you run Nimbus yourself,
skip to **Connect an engine** and use an external socket.

Expand **Nimbus decisions** under **Local** to see how many requests the
local engines and the remote pool served over the last 24 hours, 7 days or
30 days. Each successful request counts once, even after a retry or a hedge.
The chart excludes probes, cancellations, failures and older logs without a
recorded Nimbus destination. Both Fixed and RouteWise cloud pools count as
**Remote**. For the provider breakdown with RouteWise, expand
**RouteWise decisions** under **Remote**.

**Before upgrading**, check the socket paths. Under `NIMBUS_RUNTIME_DIR`
(default `/run/nimbus`), `<id>/lease.sock` is reserved for managed instances.
Move any external socket using that layout and update its catalog entry first.

Run the manager and workers on one host with the same UID and local runtime
directory. During a rolling upgrade, workers that predate the live Nimbus
settings use the model's cloud pool only for routes added here. Workers with
the new settings check leases and share the file locks used for draining.
Wait until all workers have upgraded and applied the policy before relying
on its cloud input limit.

#### Start the manager

On a standard source checkout, `make up` starts the manager and waits for its control socket. It starts no engine until you enable one in Admin. Use `make up NIMBUS_MANAGER=0` to skip startup. This leaves a running manager alone. `make down` stops it with the stack.

Example, distribution and pinned-image deployments manage this service separately. For a prebuilt image, pin `ghcr.io/harvardmadsys/nimbus` via `NIMBUS_MANAGER_IMAGE` to the signed digest in the Nimbus release job summary. Keep that pin across gateway upgrades. Drain active leases before replacing the manager to avoid interrupting streams.

To migrate an existing manager, disable its engines in Admin and wait for them to stop. Reuse the same volume and run `docker compose -f deploy/docker/docker-compose.yml up -d --no-deps --wait nimbus-manager` with the new image. Verify its state before enabling engines again. For rollback, drain again and restore the previous Compose service definition and image. Never start a second manager on another volume for the same engine.

With Docker Compose, recreate existing gateway containers during the upgrade
to mount `nimbus_run` read-only. For rollouts across Compose projects, set
`NIMBUS_RUN_VOLUME` to the same name in both `.env` files. Start a single
manager from the repository root.

```sh
docker compose -f deploy/docker/docker-compose.yml --env-file .env \
  --profile nimbus up -d --no-recreate --wait nimbus-manager
```

With systemd, run these commands from `/srv/hybridInference`. The supplied
unit runs as `hybridinference` and creates `/run/nimbus`.

```sh
UV_PROJECT_ENVIRONMENT=/srv/hybridInference/.venv-nimbus \
  uv sync --locked --no-dev --extra nimbus-manager
sudo install -m 0644 deploy/systemd/hybrid_inference_nimbus_manager.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now hybrid_inference_nimbus_manager.service
```

#### Connect an engine

1. In **Admin → Routing → Routes**, select a model with a working cloud
   route. Clear any [queue-wait offload](#queue-wait-offload) setting.
   Choose **Nimbus** under **Routing policy**. In **Local**, click **Add local engine**.
2. Enter the **SGLang Engine URL** as an HTTP or HTTPS origin, optionally
   ending in `/v1`. Both the gateway and manager must reach it. For SGLang on
   the Docker host, try `http://host.docker.internal:30000`.
3. Choose **Managed process** to upload a profile calibrated for this model,
   hardware and engine configuration. Set the policy and optional SLO
   overrides. For **External socket**, enter the absolute path of the lease
   socket for this exact engine.
4. Set **Provider model ID** to the name SGLang serves. If needed, enter the
   stored **API key ID**. The gateway uses these for generation. Nimbus uses
   the profile's `name` for its tokenizer and probes SGLang independently.
   Ensure its probes can reach the engine without the gateway's key.
5. Click **Add engine** and confirm the destination. Saving creates the local
   route and any managed instance together. Each model supports at most one
   local Nimbus engine. Turn on **Enabled** and wait for **Running**.
6. In **Remote**, choose **Fixed** or **RouteWise**. Enter both cloud TTFT
   estimates in milliseconds, the fixed delay and the delay per input token.
   The example values are placeholders. Set a maximum cloud input length if
   needed, then save the routing policy. Workers pick up the change without
   a gateway restart.

For a managed process, use a Hugging Face model ID in the profile's `name`.
Store `HF_TOKEN` as a gateway secret setting for gated tokenizers. KV events
default to port `5557` on the engine host. To override it, enter
`tcp://host:port`. With `ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0`, enter
the KV endpoint explicitly and use public addresses for both connections.

Only one managed process can own an engine URL. Drain and stop any external
Nimbus for the same engine first. To move to another host, turn off
**Enabled**, wait for **Stopped**, remove the old engine, and add the new
engine with its own profile. A bound engine's URL is fixed, including during
backup restores.

The **Enabled** switch starts or drains and stops a managed process (or toggles
an external socket route). Switching the routing policy back to **Fixed** or
**RouteWise** leaves the local route inactive while keeping a warm managed
process running. External processes remain under your control.

#### Stop or restart an instance

The engine card refreshes every five seconds for managed processes and surfaces
warnings only when ZMQ KV events disconnect, SGLang load polling fails, or
reported engine load diverges.

Turning off **Enabled**, clicking **Restart**, or changing launch settings
drains the instance and shows `Draining (N in flight)` until active streams
finish. New requests can use eligible cloud routes. Requests pinned to this
engine or without an eligible cloud route get a 503. The offload reason is
`nimbus_draining` during a drain and `nimbus_disabled` while stopped.

Workers hold a shared lock from before tokenization through the end of each
stream. The manager waits for an exclusive lock and an idle Nimbus router,
even when the active lease count is already zero. Normal drains have no
timeout. **Force Stop** and **Force Restart** can interrupt active requests.
Drain instances before stopping the manager service itself.

Before removing a local engine from an active Nimbus model, switch the routing
policy to **Fixed** or **RouteWise**. Turn off **Enabled** and wait for
**Stopped** before removing a managed engine. Removal also deletes the managed
configuration. Removing an external socket leaves its process running.

A backup must include a model binding for each managed instance. A restore
that removes an instance requires the same stop confirmation. Each worker
applies the model's routes and Nimbus policy together. If SGLang is disabled
or its hostname cannot be resolved, the cloud input limit still applies.
If the worker cannot enforce that limit, new requests for the model receive
a 503 until the worker can apply the policy.

## Reserving upstream keys for a tier

A provider key's `min_role` reserves it for a role and above: `free` (default,
no reservation), `pro`, `internal`, `admin`. The catalog's `required_role`
controls who may call a model; `min_role` controls whose requests may spend a
key.

- Callers below a key's role can't use it; the most reserved keys go first.
- A caller with no usable key gets `KeyPoolExhausted` (`KeyPoolRoleRestricted`
  when a higher tier could be served), and the router fails over; with no route
  left, the client gets 429. Neither counts against health.
- A route with no key at all (its provider's last key, or its pinned key, was
  deleted or disabled) refuses everyone with `KeyPoolEmpty`, logged as
  `key_pool_empty_skip_breaker`. With no route left the client gets 503, which
  counts toward failed-request and 5xx alerts.
- The route recovers without a restart once its provider gets a key in
  **Admin → Routing → Providers**. A route pinned to one key needs that key
  re-enabled, or another key set in **Admin → Routing → Routes**.
- `/v1/messages` picks the first adapter with a key the caller may spend.
  Requests with no user identity (probes, warmups) are unrestricted.

| Source | Endpoint | Where the reservation lives |
|---|---|---|
| Database (dashboard-added) | `POST /admin/provider-keys/{key_id}/min-role` | `provider_api_keys.min_role` |
| Environment (`<PROVIDER>_API_KEY`, registry `api_keys`) | `POST /admin/provider-keys/min-role-env` | `provider_env_key_min_roles`, keyed by the key's hash |

Reservations apply immediately. New keys accept `min_role` on
`POST /admin/provider-keys`. Environment reservations survive the key leaving
rotation, and the most restrictive one wins for a credential configured twice.
When you disable or delete its database key, the environment key stays in use
and takes over the reservation. Reservations work only through the key pool
(`openai_compat`, `openrouter`, and single-key routes once reserved); the
`anthropic`, `claude` and `gemini` adapters ignore them, so gate those models
with `required_role`.

`POST /admin/provider-keys/remove-env` (same body as disable) removes an
environment key for good: it blanks the settings that contain it and blocks
re-enabling until it's configured again.

- Adding the same key in the Keys tab creates a database key with its own
  `min_role`. The environment key stays removed, so no request uses the
  credential once that database key is disabled or deleted.
- Catalog routes that referenced it (`api_key: ${DEEPSEEK_API_KEY}` or an
  `api_keys` entry) keep serving after a restart on the provider's other key
  settings and Keys-tab keys. With neither, the route isn't registered and a
  model left without routes is skipped, as with a setting never set.
- It returns 409 if a route would be left with no key; disable the key or add
  another first.
- Restoring a [backup](configuration.md#backup-and-restore) from before the
  removal brings the key back. The preview names the key, and an administrator
  has to confirm the restore.

## Auto models

An auto model picks a model rather than an endpoint: a client asks for a tier
such as `auto-balance`, and each request is served as a request for one of the
tier's candidates. Define tiers in an `auto:` section next to `models:`:

```json
{
  "auto": {
    "default_profile": "balance",
    "session": {
      "idle_timeout_seconds": 1800,
      "max_sessions": 10000
    },
    "profiles": {
      "intelligence": {
        "candidates": [
          {
            "model": "<frontier-model>",
            "reasoning_effort": "high"
          },
          {
            "model": "<mid-model>",
            "reasoning_effort": "high"
          }
        ]
      },
      "balance": {
        "candidates": [
          {
            "model": "<mid-model>"
          },
          {
            "model": "<frontier-model>"
          }
        ]
      },
      "fast": {
        "candidates": [
          {
            "model": "<small-model>"
          },
          {
            "model": "<mid-model>",
            "reasoning_effort": "low"
          }
        ]
      }
    }
  }
}
```

Profiles are served as `auto-<name>`, and `auto` serves `default_profile`. They
exist only while the `auto_mode_enabled` setting is on (off by default; the
Settings tab offers it once the backend has started with a valid `auto:`
section). Otherwise they get 404 and aren't listed.

**Which candidate serves:** the first one that can. A candidate is skipped
when:

- the caller may not use its model;
- its model is a `model_type: completion` model, which takes no chat request
  (boot logs a warning for it);
- none of its endpoints is admitted;
- the request needs tools or an input kind the model lacks;
- the prompt estimate (times 1.25, plus `max_tokens`) doesn't fit its smallest
  context window;
- the model doesn't accept the candidate's `reasoning_effort` (applied only
  when the request sets none).

**Reasoning defaults.** Auto applies a candidate's effort only when the
caller leaves reasoning unspecified. For example, setting
`chat_template_kwargs.enable_thinking` to `false` in Chat or
`reasoning.effort` to `none` in Responses prevents Auto from adding an
effort. Messages requests with explicit reasoning controls also skip the
small-budget reroute. Conflicting controls return HTTP 400. Disabled thinking
alongside `output_config.effort`, which Claude Code sends, is no conflict in
Messages: a native Anthropic endpoint gets both as sent, and for any other
endpoint the request counts as thinking off and its effort is left out. When a
candidate model enables `strict_reasoning` (see
[Strict reasoning selection](adding-models.md#strict-reasoning-selection)),
Auto rechecks the chosen level after leasing the candidate's published bundle
and skips candidates that cannot satisfy both the requested level and the
request's other constraints.

**Sessions.** A conversation in a tool loop (last message is a tool result)
stays on its model while it can serve; a new user turn re-ranks. Conversations
are identified by caller, declared session and opening messages, and kept in
the process for `idle_timeout_seconds`, up to `max_sessions`. A session that
switched models has earlier thinking blocks removed before it reaches an
Anthropic-native endpoint.

**Errors:** 404 if the caller can use none of the tier's models, 503 if no
usable model has an admitted endpoint, 400 if none can take the request.

**What the client sees** is always the auto model, including in request
history and grant ledgers; `/v1/models` lists it to callers who may use any of
its models. The log row's `model_id` is the serving model, with the decision in
`metadata.auto`.

An invalid `auto:` section, or a tier named like a registered model, turns auto
off with a log message. The admin API refuses models named `auto` or
`auto-<anything>`.

## API endpoints

| Endpoint | Purpose |
|---|---|
| `GET /v1/models` | List published models. |
| `POST /v1/chat/completions` | Chat completion with automatic routing. |
| `GET /health` | Liveness: `status` for anyone; an administrator also sees the `routes_configured` count and each store's state. |
| `GET /health/deep` | Per-endpoint availability, circuit state, and `route_exclusions`. |
| `GET /routing` | Current weight distribution per model; for an administrator, also each route's `base_url` and the probe's `endpoint_health` map. |

The three status endpoints need no authentication, but only an administrator's
JWT or `ADMIN_TOKEN` (as `Authorization: Bearer ...`) sees base URLs and
`endpoint_health`; anonymous `/health/deep` keys `providers` by `endpoint_id`.
An `endpoint_id` can still reveal a local port or host label (`local-12003`,
`10-api`); if that matters, gate these paths at your reverse proxy.

Admin routing endpoints, all requiring admin authentication:

| Endpoint | Purpose |
|---|---|
| `GET /admin/routing` | The weight distribution, including unpublished routes. |
| `GET /admin/routing/provider-routes` | Every served route per model, tagged `source: yaml`, `override` or `runtime`; `.../{model_id}` for one model. |
| `POST /admin/routing/provider-route-models` | Create a runtime model with its first route. |
| `POST /admin/routing/provider-route-candidates/{model_id}` | Add a route to a model; `PATCH` and `DELETE` on `.../{model_id}/{route_id}` edit or remove it. `DELETE` also removes a stored route that can't be built, its key or provider gone, which the route list leaves out. |
| `PUT /admin/routing/provider-routes/{model_id}/{route_id}` | Retarget a registry route; `DELETE` restores the YAML route. |
| `PATCH /admin/routing/provider-route-states/{model_id}/{route_id}` | Disable or enable a route; a disabled route keeps its weights but gets no traffic. |
| `PATCH /admin/routing/provider-route-batch/{model_id}/{route_id}` | Allow or forbid batch work on a route, or follow its locality (`null`); see [Which routes batch work may use](batches.md#which-routes-batch-work-may-use). |
| `POST` / `DELETE /admin/routing/provider-route-removals/{model_id}/{route_id}` | Delete or restore a registry route in this deployment, leaving the catalog unchanged. |
| `PUT` / `DELETE /admin/routing/weights/{model_id}/{endpoint_id}` | Set or clear a weight override. |
| `PATCH /admin/routing/provider-route-strategies/{model_id}` | Switch a model's router. |
| `GET /admin/nimbus/instances?model_id={id}` | Read a model's Nimbus settings, current strategy, managed process status, epoch and revision. |
| `GET /admin/nimbus/decisions?model_id={id}&range=24h` | Read local and remote request counts by time bucket. The range defaults to `24h` and also accepts `7d` and `30d`. |
| `PUT /admin/nimbus/model?model_id={id}` | Save local engines and the remote policy together. Supply the epoch, revision and strategy you read as `expected_epoch`, `expected_revision` and `expected_strategy`. |
| `POST /admin/nimbus/instances/{id}/start` | Start a managed process. Use `/stop` or `/restart` for the other actions. |
| `GET /admin/routing/offload-routes` | Every model's offload route and whether routing applies it; `PUT` / `DELETE .../{model_id}` sets or clears one. See [Queue-wait offload](#queue-wait-offload). |
| `/admin/provider-definitions` | The provider registry: `GET`, `POST` (custom, key optional), `PATCH` / `DELETE .../{provider}`. `POST .../verify` and `POST .../discover` probe a server or list its models without saving. |
| `/admin/experiments` | Shadow experiments on another route, model or router. See [Experiments](experiments.md). |
| `/admin/routewise/model-settings` | Per-model RouteWise tuning. See [RouteWise](#routewise). |

The console tabs behind these are described in
[Runtime configuration from the admin console](configuration.md#runtime-configuration-from-the-admin-console).

### Checks and confirmations on route changes

The strategy and Nimbus model endpoints check the same committed routes,
weights and exclusions. When switching to RouteWise, unequal positive
weights in its candidate pool return `422`. For Nimbus this check covers
only the cloud pool. If another edit changes the model or shared provider
configuration during validation, the save returns `409`. Reload the model
and review the changes before saving again.

Provider route edits have a `...-verifications` endpoint that tests the
upstream without saving. A save runs the same test first. Each
test, failed or not, is audited as `routing.provider_routes.verify`.

The test sends the provider's stored keys to the route's base URL, so it's only
allowed where the keys already go: the scheme, host and port of the provider's
base URL or one of its routes (plain `http` or another port is elsewhere). A
custom provider's base URL counts only for keys added to it in Admin;
environment and catalog keys count only where one of their live routes already
sends them.

Anywhere else, the save returns `403` with `error_code`
`ADMIN_CONFIRMATION_REQUIRED` until the body includes the administrator's
`password`, or `""` for accounts that confirm with an authenticator code or a
fresh single sign-on. `ADMIN_TOKEN` can't confirm. Refused confirmations (admin
token, wrong password, too many attempts) are audited as failed
`routing.provider_routes.verify`, without the password; the initial `403`
isn't.

The same confirmation is needed for:

- creating a model with a `required_role` other than `admin`, or under an id
  that `API_KEY_AUTHORIZATION_RESERVED_MODELS` reserves for an application
  (the audit row's `reserved_for` lists them). One confirmation also covers a
  new key destination on its route;
- deleting a catalog model's last route (`POST .../provider-route-removals/{model_id}/{route_id}`
  or `DELETE .../provider-route-candidates/{model_id}/{route_id}`), which
  removes the model and its overrides from `MODEL_CATALOG`; the optional body
  takes the `password`. Models created in Admin need none.

Refusals are audited as failed `routing.provider_routes.model.create` or
`routing.provider_routes.model.delete`.

Visibility overrides (`PATCH /admin/models/{model_id}/visibility`) are stored
by model id. Creating a model drops one left by an earlier model of that id
(recorded as `discarded_override_required_role`), but while `MODEL_CATALOG`
lists the id or can't be read, the create returns `409` before any
confirmation. See [Routing tab](configuration.md#routing-tab).
