# Routing

A client asks for one public model id, and the gateway decides which upstream
endpoint serves each request. It retries on another endpoint when one fails,
stops sending traffic to endpoints that are down, and keeps a conversation on
the endpoint whose prefix cache is warm.

If you run a gateway, this page helps you choose a router for each model and
tune it: how the default router picks and falls back, how failing endpoints
leave rotation, how queued work is limited and offloaded, how to set up
RouteWise and Nimbus, how to reserve provider keys for a tier, and how auto
models pick a model for the client. [Configuration](configuration.md) explains
where configuration lives, and [Adding a New Model](adding-models.md) explains
a model entry and its `route:` list. If you want to change the routing code or
add a strategy of your own, read
[Routing Internals](../developer/routing-internals.md).

## Choosing a router per model

Each model can name its router in `router:`. A model that doesn't name one
uses the routing file's `default_router:`.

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

You can choose from three strategies:

- **`fixed`** (the default): weighted random selection with fallback. Its only
  setting that has an effect is `router_params.hybrid_composition` (default
  `false`), which turns on the experimental
  [hybrid composition](../developer/routing-internals.md#hybrid-composition).
- **`routewise`**: cost- and latency-aware selection; see [RouteWise](#routewise).
- **`nimbus`**: an admission process beside the engine decides whether the
  engine takes each request, and the cloud routes take the rest; see
  [Nimbus admission](#nimbus-admission).

Put the chosen strategy's settings in `router_params:`. Mistakes there are
caught before any traffic flows:

- Admin refuses a catalog whose `router:` names no registered strategy, or
  whose `router_params:` holds a key the strategy doesn't accept, and names the
  model and the problem.
- A stored catalog with either problem registers none of its models at
  startup, and logs the same message.
- A `default_router` that names no strategy is refused, with the known
  strategies listed.

`ENABLE_ROUTEWISE=true` makes `routewise` the default when the routing file
leaves `default_router` at `fixed`.

An alias shares its model's router, so a learning router sees the traffic of
the model and its aliases together.

## How `FixedRouter` picks an endpoint

For each request, the `fixed` router narrows the model's routes in this order:

1. **Published route.** A model without a published, non-empty route gets a
   404.
2. **Modalities.** A request with non-text input keeps only the routes whose
   `input_modalities` cover it. If none do, or every one that does has weight
   `0`, the router raises `UnsupportedInputModalityError`. The client gets
   `400` `invalid_request_error` with the code `unsupported_input_modality`,
   because a retry fails the same way until an administrator enables such a
   route. `routewise` and `nimbus` models answer the same way. A selection
   inside a dispatch scope (a pool, a batch item's range, an exact dispatch)
   raises `AllCircuitsOpenError` instead, so its caller can look for the route
   elsewhere.
3. **Pin.** `X-Route-Pin: <provider-or-endpoint-id>` on `/v1/chat/completions`
   selects that route and turns fallback off. The gateway honours the header
   only on an administrator's request. A pin that matches nothing raises
   `ProviderPinError`.
4. **Admission.** Routes with weight `0`, an open circuit or a half-open test
   request in flight drop out. If none is left, `AllCircuitsOpenError` names
   the endpoints it considered, and the client gets `503` with `Retry-After`
   and a message that names no endpoint. The model's offload route is held
   back unless it's the only one left (see
   [Queue-wait offload](#queue-wait-offload)).
5. **Affinity.** A live pin for this caller and model wins, unless its endpoint
   is backlogged (see [Session affinity](#session-affinity)).
6. **Weighted draw**, biased away from endpoints busy with prefill (see
   [Prefill-aware selection](#prefill-aware-selection)).

### Fallback

When the chosen adapter raises an error, `FixedRouter` records the failure,
drops the caller's affinity pin and tries the remaining routes in the order you
declared them. It skips weight-`0` routes, routes that can't take the request's
modalities, and routes the circuit breaker refuses. The first success answers.
If every route fails, the router raises the primary error with the list of
attempts attached. An offload route comes next after a timed-out wait, and last
otherwise.

Fallback stops early in four cases:

| Case | Why | Log event |
|---|---|---|
| A pinned request never falls back. | The caller asked for one endpoint. | |
| A stream never falls back once bytes have reached the client. | A second provider can't be spliced into an SSE stream that's already committed. | |
| Two routes refuse the request as malformed (400 or 422). | Otherwise every bad request would reach every route, canaries included. A context-window refusal doesn't count, and neither does a 404 or 413, which usually describes the route that answered. | `request_refusal_fallback_stopped` |
| An endpoint fails on the request (a 5xx, or a dropped connection after the request left the gateway): at most two more routes are tried, and only the first failure is charged to a breaker. | A request that crashes one engine usually crashes the next. If every route were charged, three such requests could open every circuit of a model. | `endpoint_fault_fallback_stopped`, `repeat_fault_skip_breaker` |

Every successful response carries a `_routing` block (`provider`, `base_url`,
`endpoint_id`, plus `fallback` and `failed_attempts` after a fallback) so the
gateway can attribute the request. A stream carries it in a synthetic chunk
that the completions endpoint strips. Clients see neither.

The request log keeps `failed_attempts` for operators. Each attempt's `error`
is stored the way operators are shown it: at most 500 characters, without URLs
or secrets. A user's own request history, `GET /user/recent-requests`, shows
less. Of a RouteWise decision it shows only the kind of provider chosen and
whether a hedge's backup won, because an endpoint id says where the endpoint
is, and an attempt's error can quote an internal address.

## Endpoint health and circuit breaking

Every endpoint has a circuit breaker and a running average of its success
rate, shared by all routers in a process:

- The breaker opens after `CIRCUIT_FAILURE_THRESHOLD` consecutive failures, or
  on a failure that leaves the success rate below `CIRCUIT_MIN_AVAILABILITY`.
- After `CIRCUIT_COOLDOWN_SECONDS`, it lets one test request through. A success
  closes it; a failure opens it again.
- While that test request is in flight, a request with no other route gets
  **503**.

**One caller can't open a circuit alone.** A single client whose requests keep
failing shouldn't take an endpoint away from everyone else. The breaker tells
callers apart by their affinity key (API key, inference grant or anonymous
address) and protects the endpoint in two situations:

- **The endpoint keeps serving others.** After a caller's counted failure, its
  repeat failures there are skipped (`caller_repeat_skip_breaker`) as long as
  the endpoint has served someone else since. This lasts until the endpoint
  serves that caller again or `CIRCUIT_CALLER_WINDOW_SECONDS` pass.
- **Nobody else is calling**, as on a local model with one active user. Take a
  caller's failure that its request could have caused, with no other caller
  failing there since the endpoint's last success or within
  `CIRCUIT_CALLER_WINDOW_SECONDS`. It extends the run of consecutive failures,
  but can't open the circuit or lower the success rate
  (`lone_caller_hold_breaker`). The next failure from anyone else opens it at
  once.

Neither protection hides a real outage. An outage serves nobody, so every
failure in it counts, and failures with no caller and credential rejections
(401, 407) always count. A refused or timed-out connection, a 429 on the
gateway's account, a credential rejection or a failure with no caller can
always open the circuit, so an engine that's down still leaves rotation.

| Variable | Default | Meaning |
|---|---|---|
| `CIRCUIT_FAILURE_THRESHOLD` | `3` | Consecutive failures before the circuit opens. |
| `CIRCUIT_COOLDOWN_SECONDS` | `30` | Seconds before a half-open probe is admitted. |
| `CIRCUIT_MIN_AVAILABILITY` | `0.7` | Success-rate floor: a failure that leaves the endpoint's average below it opens the circuit. |
| `ROUTER_HEALTH_EWMA_ALPHA` | `0.1` | Smoothing factor for the availability EWMA. |
| `CIRCUIT_CALLER_WINDOW_SECONDS` | `60` | How long after one caller's counted failure its repeat failures stay off the circuit, if another caller has been served since. Also how recent another caller's failure must be, unless it's part of the current run of failures, before one caller's failures can open the circuit. `0` stops telling callers apart: every failure counts, and any failure can open the circuit. |

`GET /health/deep` shows each endpoint's availability and circuit state. It
marks an endpoint degraded as soon as a provider rejects the gateway's own
credential. Health state is per process: each worker keeps its own breakers.
The routing file's `health_check:` probe only reports; it never changes
routing.

If you're writing a router, [Endpoint health and routing metadata](../developer/routing-internals.md#endpoint-health-and-routing-metadata)
explains how a router claims an endpoint and releases it.

## Routes excluded from selection

A route whose effective weight is zero is skipped by selection and by every
fallback. `GET /health/deep` lists these routes under `route_exclusions`, one
entry per (model, endpoint), with the configured weight, the effective weight
and the `reasons`:

| Reason | Set by | Undone in |
|---|---|---|
| `weight_override` | a `provider_weight_overrides` row for that (model, endpoint) | admin console → routing weights |
| `provider_disabled` | a `disabled_providers` row for that provider label | admin console → providers |
| `route_disabled` | a `provider_route_states` row that disables or removes the route | admin console → routing (enable or restore the route) |
| `routing_yaml` | the local/remote split `RoutingManager` applies once at boot | the overlay's `ROUTING_POLICY` |
| `configured_zero` | `weight: 0` in the model registry | the overlay's `MODEL_CATALOG` |

`routing_yaml` appears only on a gateway without a database; with one, the
routing file's split never reaches the weights.

Exclusions are also merged into the `providers` map (`excluded_from_models`,
`exclusion_reasons`), and they don't degrade the health verdict. A route zeroed
at runtime is logged as `route_weight_zeroed` (`WARNING`), and a re-weighted
one as `route_weight_overridden` (`INFO`), at boot and after every override
reload.

## Prefill-aware selection

Weights balance the number of requests, but one large cache-miss prompt can
occupy a replica for minutes. So the router also tracks how many un-cached
prompt tokens each endpoint is prefilling, and uses that to steer the draw:

- Once the heavier endpoint has `ROUTING_PREFILL_INTERVENE_TOKENS` queued,
  selection makes two weighted draws and keeps the endpoint with less prefill.
  Below that, weights decide alone.
- Very large prompts ("elephants") skip endpoints that are at the elephant
  limit, so they don't stack on one replica. If every endpoint is at the limit,
  the restriction is dropped: selection never refuses.
- The un-cached size is estimated from the caller's last prompt on that
  endpoint, so a warm continuation isn't mistaken for a cold one. The hint is
  forgotten when the endpoint fails with a 5xx or no answer.
- A lease is taken when selection commits and released at the first token. It
  counts toward the affinity ceiling only after the request leaves the
  gateway, and never for more than the route's context window.

| Variable | Default | Meaning |
|---|---|---|
| `ROUTING_PREFILL_AWARE_ENABLED` | `1` | Set to `0` to fall back to a plain weighted draw. |
| `ROUTING_PREFILL_INTERVENE_TOKENS` | `50000` | Backlog at which load starts overriding the weighted draw. |
| `ROUTING_PREFILL_ELEPHANT_TOKENS` | `200000` | Estimated un-cached tokens at which a prompt counts as an elephant. |
| `ROUTING_PREFILL_ELEPHANT_LIMIT` | `1` | Concurrent elephants allowed per endpoint. |
| `ROUTING_PREFILL_AFFINITY_CEILING` | `150000` | Backlog above which a request skips its affinity pin. |
| `ROUTING_PREFILL_HINT_TTL_SEC` | `1200` | Lifetime of the per-(caller, endpoint) prompt-size memory. |

## Session affinity

`FixedRouter` pins each (caller, model) pair to the endpoint it last selected,
so a conversation keeps a warm prompt cache. A pin lasts five minutes on a
sliding TTL.

The caller is the first of these that applies:

- the API key's hash;
- `grant:<grant_id>` for an inference grant;
- `ip:<bucket>` for an anonymous client, with IPv6 folded to its `/64`.

An anonymous request whose client address can't be resolved gets no pin. Chat
completions, Messages and embeddings publish the same key, so the endpoint pin
and the key pool's key binding agree.

- Any error from the pinned endpoint drops the pin, and so does the endpoint
  becoming inadmissible.
- Above `ROUTING_PREFILL_AFFINITY_CEILING` of backlog, the request skips the
  pin but keeps it, and returns to it once the queue drains.
- A pin lasts at most `ROUTING_AFFINITY_MAX_AGE_SEC` (default `86400`; `0`
  turns the cap off) from when it was made, so weight changes reach busy
  callers too.
- State is per worker and doesn't survive a restart. `X-Route-Pin` bypasses
  affinity, and `ROUTING_AFFINITY_ENABLED=0` turns it off.

## Outbound concurrency

The gateway limits how many requests it keeps open against each provider label
and API key, and queues the rest. A route with several keys uses another key
that has room before it queues.

The limit adapts to what the provider accepts:

- It starts at `UPSTREAM_CONCURRENCY_INITIAL_LIMIT`.
- It drops by one on each `429`.
- It rises by one after every `UPSTREAM_CONCURRENCY_PROBE_SUCCESS_INTERVAL`
  successes, or on the first success a minute after it last changed. That
  minute doubles, up to 32 minutes, each time a rise draws a `429`.

A request that waits longer than `UPSTREAM_CONCURRENCY_ACQUIRE_TIMEOUT_SEC`
fails over to the next route without being charged to the breaker.

Self-hosted engines schedule their own work, so they bypass this limit. Tell
the gateway which kind each route is with `deployment_type` inside `route:`
(the Admin Routing tab offers it too):

| `deployment_type` | Treated as |
|---|---|
| `self_hosted` | an engine you operate, including on a LAN or cluster DNS |
| `provider_api` | a provider account, even behind a loopback proxy |
| omitted in catalog | resolved at boot to `self_hosted` for `localhost`, `127.0.0.1`, `0.0.0.0` and `host.docker.internal`, or `provider_api` otherwise |

`deployment_type` changes outbound admission and the hybrid composition's
local/cloud split. It doesn't change the URL, adapter, provider label, endpoint
ID, credentials or RouteWise resource type.

| Variable | Default | Meaning |
|---|---|---|
| `UPSTREAM_CONCURRENCY_ENABLED` | `true` | `false` disables the provider-key limit; a configured engine queue limit still applies |
| `UPSTREAM_CONCURRENCY_INITIAL_LIMIT` | `8` | Starting limit per provider key |
| `UPSTREAM_CONCURRENCY_MAX_LIMIT` | `64` | Highest the limit can rise |
| `UPSTREAM_CONCURRENCY_PROBE_SUCCESS_INTERVAL` | `100` | Successful responses between increases |
| `UPSTREAM_CONCURRENCY_ACQUIRE_TIMEOUT_SEC` | `30` | Longest a request waits for a slot before failing over |

## Queue-wait offload

A `fixed` model can reserve one route as its **offload route**, for requests
its other routes can't start in time. Set it in the admin console
(**Routing → Queue offload**) or with
`PUT /admin/routing/offload-routes/{model_id}`. You give a route id, a wait in
seconds, and optionally an [engine queue limit](#engine-queue-limit) and a
[max offload input](#max-offload-input). The policy is stored in
`site_settings` under `model_offload_route:<model_id>`.

Here's how the offload route behaves:

- It takes no ordinary traffic: the draw, affinity and preferred targets skip
  it while another route is admissible.
- Every other attempt may wait at most the configured seconds for an outbound
  slot. Then it leaves the queue, and the offload route is tried next. Leaving
  the queue is safe because nothing was sent upstream.
- The offload route is also the last fallback, and the primary when nothing
  else is admissible. A request is offloaded at most once.
- If the offload route fails, the attempt that was cut short for it is retried
  once, last, with the full acquire timeout. An offload never fails a request
  its own route would have served.

The wait must be positive. It may exceed the acquire timeout, in which case it
bounds only the first token (see [Engine waits](#engine-waits)). The offload
route needs an effective weight above `0`: a weight override of `0`, a
disabled provider or a disabled route turns the offload off, and
`GET /admin/routing/offload-routes` reports `active: false` with an
`inactive_reason`. Deleting a runtime route that is an offload route is refused
until you clear the offload route.

A response served by the offload route carries `_routing.offload`:
`queue_wait`, `engine_wait` or `last_resort`. The request log keeps it, and
each dispatch logs `route_offload`. If the offload route fails, the marker
stays and `offload_endpoint_id` names it. The admin **Recent Requests** tab
shows an **Offloaded requests** table for the last 24 hours, served by
`GET /admin/recent-requests/offloads` (`days` defaults to `1`).

Nothing is offloaded for:

- a non-streaming request to an endpoint the gateway doesn't queue for: a
  self-hosted engine, or any provider while `UPSTREAM_CONCURRENCY_ENABLED=false`;
- a pinned request, or an attempt whose caller owns the candidate order
  (`allow_fallback` off, as in the hybrid composition);
- a prompt the offload route's `context_length` can't fit, or one over the
  max offload input;
- `/v1/messages`, which keeps the offload route out of its single pick unless
  nothing else is eligible, but never offloads on a wait;
- `routewise` models and `fixed` models with `hybrid_composition: true`. The
  admin API refuses an offload route on either, and refuses to switch a model
  that has one to `routewise`; a policy stored earlier is listed as inactive.

### Engine waits

The gateway can't see an engine's own queue. So for a model with an offload
route, each streaming attempt on its other routes also waits at most the same
number of seconds for the first token. An attempt with no token in time is
cancelled at the engine and offloaded.

- Output before the first token is held back, so the client never sees the
  abandoned attempt. The hold takes up to 1 MB; past that the stream is
  committed and `first_token_hold_cap_reached` is logged.
- The wait counts from when the request leaves the gateway and includes
  prefill, so a model with very long prompts needs a longer wait.
- Nothing is recorded against the engine.
- Once an adapter reports that it's reading output it holds back (an XML tool
  call, a `<think>` block, tool-call JSON), the request waits as long as the
  engine needs.
- Non-streaming requests aren't watched.

### Engine queue limit

With an **engine queue limit** of N (`engine_queue_limit` in the API), each
self-hosted engine of the model is sent at most N streaming requests that
haven't returned a first token yet. The rest wait in the gateway, in arrival
order. A place frees at the first token, so the limit caps how many requests
wait or prefill at the engine, not how many it runs.

- A held request that can be offloaded leaves at the wait, before the engine
  sees it.
- One that can't keeps its place for up to
  `UPSTREAM_CONCURRENCY_ACQUIRE_TIMEOUT_SEC` and is then sent anyway: the hold
  never fails a request.
- Non-streaming requests and provider routes aren't held.

A limit of `1` sends a request only once the previous one has started
answering; higher limits let the engine prefill several prompts at once. The
count is per gateway process, not a shared limit on the engine.

Use `deployment_type: self_hosted` for an engine on another machine. That alone
neither sets a limit nor reserves an offload route. Keep in mind that reserving
a route takes it out of ordinary traffic; to share traffic between two routes,
use weights.

### Max offload input

With a **max offload input** of N tokens (`max_input_tokens` in the API), a
prompt estimated at more than N tokens is never sent to the offload route. It
waits as long as its own routes need, has no last resort, and gets `503` when
no other route is admissible. A pinned request goes where it's pinned,
whatever its size.

The estimate is the router's own: 4 bytes of UTF-8 a token over everything
sent upstream, plus 85 tokens per image and 200 per audio input. No tokenizer
runs, so leave headroom when the limit stands in for the offload route's
context window.

## RouteWise

`routewise` keeps the average time to first token as low as it can within a
cost budget. It prices every usable route, measures how fast each starts
answering, and picks the fastest mix for the money. Each model with
`router: routewise` gets its own `RouteWiseRouter`.

The algorithm is the MIT-licensed
[`llm-routewise`](https://github.com/HarvardMadSys/RouteWise) package, a
required dependency that does no network I/O and reads no credentials. The
design is described in *RouteWise: Latency--Cost Optimization for
Multi-Provider LLM Routing* (EuroSys '27). If the package is missing, the
backend still starts unless a model selects `routewise` or `nimbus`.

To try it, start from
[`config/examples/models.routewise.json`](../../config/examples/models.routewise.json),
a registry you can run unedited against two loopback providers.
{download}`config/examples/routewise-options.md <../../config/examples/routewise-options.md>`
describes every option.

**Measurements.** Until RouteWise has measured an endpoint, it sends everything
to the cheapest one. It learns from live traffic, from request logs replayed at
startup (`db_bootstrap_enabled`, on by default) and from its latency prober
(`routewise_probe_enabled`, off by default). A new deployment has no logs, so
turn the prober on.

All RouteWise models in a worker share one probe limit, the lowest
`routewise_probe_max_concurrency` (default `1`) any of them sets, so two models
on one subscription don't probe it at once. A database lease
(`routewise_probe_leases`) keeps two workers from probing the same model.

**Configuration** splits by ownership:

- `router_params:` (per model) holds algorithm settings. The fields of
  `RouteWiseConfig` in `apps/backend/routing/routewise/config.py` are the
  complete list, with their defaults.
- Route entries hold resources: `provider_type: on_demand | quota |
  concurrency`, `pricing:`, `quota: {limit}` with a `quota_source:`,
  `concurrency: {limit}`, and `quota_pool:` / `concurrency_pool:` ids for
  routes that share one subscription.

A resource limit in `router_params:` fails at boot with a message naming its
route-level replacement. RouteWise doesn't use prefill load, so the retired
keys `prefill_load_routing_enabled`, `prefill_load_scale_ms_per_1k`,
`prefill_load_max_penalty_ms` and `latency_min_samples` are ignored with a
warning; remove them.

**Hedging.** With `latency_hedge_mode: probability_target`, a primary that
hasn't started answering by a checkpoint may be raced against a backup.
RouteWise expects longer prompts to start later, so a long prefill alone
doesn't trigger a hedge. A primary that refuses the request as malformed or too
long gets no backup, and RouteWise stops re-solving after two malformed
refusals. The stream race's 60-second deadline counts as a failed attempt of
each open leg, but is charged to no breaker.

**Weights don't split traffic.** Every route with a weight above `0` is a full
candidate, so a 1% canary or a last-resort route becomes a peer. To keep a
route out, set its weight to `0` (`optional: true` only controls whether a
route with unset environment is skipped). The admin console refuses to switch a
model to `routewise` while it has such a weighting, and the router logs
`routewise_route_weights_ignored` when one arrives another way.

**Quota sources.** `quota_source:` names a `provider`, `usage_label` and `unit`
that must exactly match a usage record from that provider's quota fetcher.

- The gateway ships no fetchers: a backend extension registers one with
  `register_quota_fetcher` (see
  [Quota reporting](../developer/backend-extensions.md#quota-reporting)).
- A source that never matches leaves the route unready and skipped, with no
  warning, so check a new one against its fetcher. The
  [local quota example](../../config/examples/models.routewise.quota.json)
  runs without a real supplier account.
- The `local` provider on admin-created routes is a per-worker daily request
  counter (reset at server midnight, zero after a restart). It's used when
  `route_metadata` sets `local_quota_fallback: true`, or when the route and
  upstream providers differ. Any other window or limit needs a real
  `quota_source`.

**Endpoint identity.** Latency profiles, availability and logs are keyed by
the endpoint id, `{model_id}:{location}`. The location is `local-{port}` for a
local host; otherwise it's a name from the hostname for generic kinds
(`api.minimax.io` → `minimax-api`), or `{kind}-api`. Changing the port or
vendor host renames the endpoint and restarts its latency profile.

**Startup.** A quota route needs a cost envelope calibrated from recent
traffic. Beside a non-quota route it starts masked; a model with only quota
routes raises `EnvelopeNotCalibratedError` and startup fails. RouteWise state
is per process, so a `quota` or `concurrency` route with `WEB_CONCURRENCY`,
`UVICORN_WORKERS` or `GUNICORN_WORKERS` above 1 also fails startup
(`stateful_providers_single_worker_only`, default true).

**Runtime tuning.** The model id is a query parameter because it may contain
`/`:

```text
GET    /admin/routewise/model-settings?model_id=<model-id>
PATCH  /admin/routewise/model-settings/{key}?model_id=<model-id>
DELETE /admin/routewise/model-settings/{key}?model_id=<model-id>
```

An alias reads and writes its canonical model's settings, and `DELETE` restores
the inherited value. `GET`/`PATCH /admin/routewise/settings` set the fallback
for models with neither an override nor a `router_params:` value.

## Nimbus admission

Use `router: nimbus` for a model whose engine has a Nimbus admission process
beside it. The gateway sends each request to that process, which either lets
the engine serve it or declines it with a 409. A declined request goes to the
model's cloud routes, once, and so does one that fails on the local route
before any output. The process holds the engine's queue and counts each
prompt's tokens itself, so the gateway keeps no queue for these routes.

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
          "base_url": "http://127.0.0.1:8001/v1",
          "deployment_type": "self_hosted",
          "admission": "nimbus"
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

The first route's `base_url` is the admission process, not the engine.

| `router_params` | Default | Meaning |
|---|---|---|
| `cloud_ttft` | required | The cloud's first-token time for an uncached prompt, as a line over the prompt's length: `fixed_ms` plus `per_input_token_ms` for each prompt token. The gateway sends it with the request, and the process counts the request's cutoff from it |
| `cloud_max_input_tokens` | no limit | A request whose estimated prompt is longer goes to no cloud route. The process is told so, and one it still declines gets a 503 |
| `routewise` | `{}` | Optional [RouteWise](#routewise) settings for this model's cloud pool, such as `{"budget_alpha": 0.4}`. |

When Nimbus offloads a chat completion, the model's cloud-scoped RouteWise
router chooses the provider. It selects, retries and probes within that pool.
Cloud routes support `on_demand`, `quota` and `concurrency`.

`/v1/messages` uses the same Nimbus admission plan. When every cloud route in
scope speaks the OpenAI protocol, offloaded requests go through the same
cloud-scoped RouteWise router, which records decisions, online latency
observations and reservations. Routes that use native Anthropic passthrough
(`kind: anthropic`) keep direct adapter selection, so native Anthropic blocks
are forwarded verbatim.

The first-token budget and the margin before the cutoff are the process's own
settings, not the gateway's.

The router refuses a model whose routes don't fit what the process relies on:

- at least one route sets `admission: "nimbus"`, and at least one doesn't;
- a route that sets it is self-hosted (`deployment_type: self_hosted`, or
  omitted in the catalog so boot infers `self_hosted`) and declares text input
  only;
- every other route is a cloud route, and none reaches the address of a route
  that sets it.

The gateway can't see a route that reaches the engine directly, past the
process. Make sure the engine is reachable from the process alone.

Some requests can't be served as asked by the process's route, so they go to
the cloud routes without being sent to it:

- a `tool_choice` that forces a call;
- `parallel_tool_calls: false`;
- the legacy `functions` and `function_call` fields;
- a `response_format` other than text that the route doesn't take.

A request with a JSON `response_format` (`json_object`, or `json_schema` with a
`name` and a `schema`) goes to a route that sets `admission_json_formats: true`
beside `admission`. The field needs the model's `supports_structured_output`,
which makes the adapter send the route the format. Nimbus passes such a format
on to its engine where the engine holds the reply to it (SGLang with a grammar
backend), and its `/router/state` then reports `json_formats: true`. Set the
field once it does. It's off by default because an older process refuses the
format with a 400. The design is in the
[Nimbus admission design record](https://github.com/HarvardMadSys/hybridInference/blob/dev/docs/agents/specs/2026-11-26-nimbus-admission-design.zh.md).

## Reserving upstream keys for a tier

You can reserve a provider key for a role and above with its `min_role`:
`free` (the default, meaning no reservation), then `pro`, `internal`, `admin`.
The two role settings answer different questions. The catalog's
`required_role` decides what a user may call; a key's `min_role` decides whose
requests may spend it.

- The key pool hides reserved keys from callers below their role, and offers
  the most reserved keys first.
- A caller with no usable key gets `KeyPoolExhausted`, and the router fails
  over; with no route left, the client gets 429. When the pool could still
  serve a higher tier, the refusal is `KeyPoolRoleRestricted`. Neither counts
  against the endpoint's health, since nothing was sent.
- A route left with no key at all, because its provider's last key or the one
  key the route pins was deleted or disabled, refuses every caller with
  `KeyPoolEmpty`. The router fails over the same way and health isn't charged
  either, but with no route left the client gets 503, since waiting won't help.
  Unlike the 429, it counts toward the failed-request and 5xx alerts. The
  refusal is logged as `key_pool_empty_skip_breaker`.
- Such a route serves again, without a restart, as soon as it holds a key. A
  key added or re-enabled for its provider in **Admin → Routing → Providers**
  reaches it, unless the route is pinned to one key. A pinned route takes only
  that key, so re-enable it, or set another key on the route in
  **Admin → Routing → Routes**.
- `/v1/messages` picks the first adapter holding a key the caller may spend.
- Requests with no user identity (probes, warmups) are unrestricted.

Set reservations through the admin API; they apply immediately:

| Source | Endpoint | Where the reservation lives |
|---|---|---|
| Database (dashboard-added) | `POST /admin/provider-keys/{key_id}/min-role` | `provider_api_keys.min_role` |
| Environment (`<PROVIDER>_API_KEY`, registry `api_keys`) | `POST /admin/provider-keys/min-role-env` | `provider_env_key_min_roles`, keyed by the key's hash |

New keys accept `min_role` on `POST /admin/provider-keys`. An environment key's
reservation is keyed by hash, so it survives the key leaving rotation. When one
credential is configured twice, the most restrictive declaration wins.

To remove an environment key for good, use
`POST /admin/provider-keys/remove-env` (same body as disable). It blanks the
saved settings that hold the key, and refuses to re-enable it until it's
configured again. What happens to the routes that used it:

- A catalog route that names a removed key setting (`api_key: ${DEEPSEEK_API_KEY}`
  or an `api_keys` entry) keeps serving after a restart, on the provider's
  other key settings and the Keys-tab keys present at boot.
- With neither, the route isn't registered, and a model left with no route is
  skipped. The same happens to a model whose key setting is blank in the
  environment or was never set.
- Remove returns 409 when a route would be left with no key (the provider has
  no other key, or the route draws keys from a provider that doesn't own the
  setting). Disable the key instead, or add another first.

Reservations work only through the key pool: on `openai_compat` and
`openrouter` routes, and single-key routes once a reservation applies. The
`anthropic`, `claude` and `gemini` adapters ignore them; gate those models with
`required_role`.

## Auto models

An auto model picks the model, not the endpoint. A client names a tier, such
as `auto-balance`, and each request goes to one of the tier's candidate models
and is served as a request for that model. You define tiers in an `auto:`
section of the model registry, next to `models:`:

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

Each profile is served as `auto-<name>`, and bare `auto` serves
`default_profile`. Auto models exist only while the `auto_mode_enabled` runtime
setting is on. It's off by default, and the Settings tab offers it once the
backend has started with a valid `auto:` section. While it's off, auto models
get 404 and aren't listed.

**Which candidate serves:** the first one that can. A candidate is skipped
when:

- the caller may not use its model;
- none of its endpoints is admitted;
- the request needs tools or an input kind the model lacks;
- the prompt estimate (times 1.25, plus `max_tokens`) doesn't fit its smallest
  context window;
- the model doesn't accept the candidate's `reasoning_effort` (applied only
  when the request sets none).

**Sessions.** A conversation in its tool loop (the last message carries a tool
result) stays on its model until that model can't serve; a new user turn ranks
the candidates again. A conversation is identified by the caller, the declared
session and its opening messages. Sessions live in the process for
`idle_timeout_seconds`, at most `max_sessions` of them. When a session has
changed models and goes to an Anthropic-native endpoint, earlier thinking
blocks are removed first.

**Errors:** 404 when the caller can use none of the tier's models, 503 when a
usable model has no endpoint admitted, and 400 when every usable model is
unable to take the request.

**What the client sees** is always the auto model: in responses, stream chunks,
error messages, request history and grant ledgers. `/v1/models` lists an auto
model to callers who may use any of its models. The log row's `model_id` is the
model that served the request, with the decision in `metadata.auto`.

An invalid `auto:` section, or a tier named like a registered model, turns auto
off and logs why. The admin API refuses models named `auto` or
`auto-<anything>`, and the admin playground doesn't offer auto models.

## API endpoints

| Endpoint | Purpose |
|---|---|
| `GET /v1/models` | List published models. |
| `POST /v1/chat/completions` | Chat completion with automatic routing. |
| `GET /health` | Liveness: `status` for anyone; an administrator also sees the `routes_configured` count and each store's state. |
| `GET /health/deep` | Per-endpoint availability, circuit state, and `route_exclusions`. |
| `GET /routing` | Current weight distribution per model; for an administrator, also each route's `base_url` and the probe's `endpoint_health` map. |

The three status endpoints, `/health`, `/health/deep` and `/routing`, need no
authentication. Anonymous callers see no upstream addresses: `/routing` shows
each route's `provider` and weight, and `/health/deep` keys `providers` by
`endpoint_id`. Only an administrator's JWT or `ADMIN_TOKEN`, sent as
`Authorization: Bearer ...`, shows base URLs and the probe's `endpoint_health`
map; any other credential gets the anonymous answer. An `endpoint_id` can still
reveal a local port or a host's first label (`local-12003`, `10-api`). If
that's too much, gate these paths at your reverse proxy.

These admin endpoints manage routing. All of them need admin authentication:

| Endpoint | Purpose |
|---|---|
| `GET /admin/routing` | The weight distribution, including unpublished routes. |
| `GET /admin/routing/provider-routes` | Every route the gateway serves, per model, tagged `source: yaml`, `override` or `runtime`; `.../{model_id}` for one model. |
| `POST /admin/routing/provider-route-models` | Create a runtime model with its first route. |
| `POST /admin/routing/provider-route-candidates/{model_id}` | Add a route to a model; `PATCH` and `DELETE` on `.../{model_id}/{route_id}` edit or remove it. |
| `PUT /admin/routing/provider-routes/{model_id}/{route_id}` | Retarget a registry route; `DELETE` restores the YAML route. |
| `PATCH /admin/routing/provider-route-states/{model_id}/{route_id}` | Disable or enable a route of either source; a disabled route keeps its weights but takes no request, retry, fallback or offload. |
| `PATCH /admin/routing/provider-route-batch/{model_id}/{route_id}` | Allow or forbid batch work on a route, or let it follow its locality (`null`): see [Which routes batch work may use](batches.md#which-routes-batch-work-may-use). |
| `POST` / `DELETE /admin/routing/provider-route-removals/{model_id}/{route_id}` | Delete a registry route from this deployment, or restore it; the catalog baseline is not changed. |
| `PUT` / `DELETE /admin/routing/weights/{model_id}/{endpoint_id}` | Set or clear a weight override. |
| `PATCH /admin/routing/provider-route-strategies/{model_id}` | Switch a model's router. |
| `GET /admin/routing/offload-routes` | Every model's offload route and whether routing applies it; `PUT` / `DELETE .../{model_id}` sets or clears one — see [Queue-wait offload](#queue-wait-offload). |
| `/admin/provider-definitions` | The provider registry: `GET` lists every provider, `POST` adds a custom one, its API key optional, and `PATCH` / `DELETE .../{provider}` edit or delete one. `POST .../verify` probes a server and `POST .../discover` lists its models; neither saves anything. |
| `/admin/experiments` | Experiments, which run a sampled share of a model's requests again in shadow on another route, model or router and compare the outcomes — see [Experiments](experiments.md). |
| `/admin/routewise/model-settings` | Per-model RouteWise tuning — see [RouteWise](#routewise). |

[Runtime configuration from the admin console](configuration.md#runtime-configuration-from-the-admin-console)
describes the console tabs behind these endpoints.

### Checks and confirmations on route changes

Each `POST` or `PUT` that changes a route has a `...-verifications` twin that
tries the upstream without saving. A save tries it the same way before it
writes anything. The audit log records each check, a failed one too, as
`routing.provider_routes.verify`.

A check sends the provider's stored API keys to the route's base URL, so verify
sends them only where they already go: the scheme, host and port of the
provider's own base URL or of one its routes uses. Plain `http`, or another
port on the provider's host, counts as somewhere else. A custom provider's own
base URL counts only for the keys added to it in Admin; a key from the
environment or the model catalog counts only where one of its live routes
already sends it.

A save that would send the keys anywhere else answers `403` with `error_code`
`ADMIN_CONFIRMATION_REQUIRED` until the body carries the signed-in
administrator's `password`, or `""` when the account confirms with an
authenticator code or a fresh single sign-on instead. The console asks for it.
`ADMIN_TOKEN` can't confirm, so it can't point a route there. A refused
confirmation (the admin token, a wrong password, too many attempts) is audited
as a failed `routing.provider_routes.verify`, without the password; the `403`
that only asks isn't.

Two other writes need the same confirmation:

- **Creating a model that more accounts can reach.** A `required_role` other
  than `admin` opens the model to accounts other than administrators, as
  changing who may use a model does. So does creating a model, whatever its
  role, under an id that `API_KEY_AUTHORIZATION_RESERVED_MODELS` reserves for
  an application, because every user of that application reaches it (the
  audit row's `reserved_for` names the applications). When the model's route
  would also send the keys somewhere new, one confirmation covers both.
- **Deleting a catalog model's last route**, with
  `POST .../provider-route-removals/{model_id}/{route_id}` or
  `DELETE .../provider-route-candidates/{model_id}/{route_id}`. This takes the
  model out of `MODEL_CATALOG` with its overrides, its required role among
  them; the optional body carries the `password`. The last route of a model
  created in Admin is deleted without one.

A refused confirmation is audited as a failed
`routing.provider_routes.model.create` or
`routing.provider_routes.model.delete`.

A created model is open to exactly its `required_role`, and to the users of an
application that has its id reserved. A visibility override
(`PATCH /admin/models/{model_id}/visibility`) is kept by the model's id, so an
override that an earlier model of the id left is dropped when the model is
created; the audit row's `discarded_override_required_role` names it. While
`MODEL_CATALOG` lists the id, or can't be read, such an override may belong to
a catalog model, so the create answers `409` instead, before anything is
confirmed. A catalog model that leaves `MODEL_CATALOG` loses an override that
let more accounts use it than its catalog entry did, when each process stops
serving it.
