# Architecture

This page is a map of the gateway for anyone about to change its code. It
follows one request from the moment it arrives to the moment it is logged, and
names the module that owns each step, so you can tell where a change belongs.

HybridInference is a FastAPI gateway that speaks the OpenAI and OpenRouter HTTP
APIs. It sends each request either to a local inference server (vLLM, SGLang,
Ollama or anything else OpenAI-compatible) or to a hosted API. The client names
a *model id*, and the gateway decides which *endpoint* serves it. Keeping those
two apart is what lets one client call be load-balanced, failed over, priced
and logged across machines you own and machines you rent.

The backend lives under `apps/backend/` and imports as two top-level packages
(`pyproject.toml` sets `apps/backend` as the import root):

| Directory | Responsibility |
| --- | --- |
| `apps/backend/serving/` | HTTP surface, authentication and quota, request schemas, provider adapters, storage, observability |
| `apps/backend/routing/` | Route table, router strategies, endpoint health, circuit breaker, fallback |

## Design principles

Five ideas explain most of the choices you'll meet in the code:

1. **One model id, many endpoints.** Clients name a model; the gateway picks
   the machine.
2. **Route around failure instead of retrying into it.** The gateway never
   re-sends a non-idempotent generation with the same key. Resilience comes
   from key rotation, the fallback chain and the circuit breaker instead.
3. **A caller learns nothing it isn't entitled to.** Every access failure is
   the same `404`, and upstream errors are scrubbed before they reach a client.
4. **Configuration belongs to the deployment.** Each deployment sets its model
   registry, routing policy and branding in Admin, which stores them in
   PostgreSQL. See [Configuration](#configuration).
5. **Extension points are declarative.** A new provider needs a `kind` and, if
   its API isn't OpenAI-compatible, an adapter. A new routing strategy is a
   module in `apps/backend/routing/strategies/` that registers itself. Neither
   one touches the request handler.

## The four layers

A request passes through four layers on its way to a provider:

```text
                    ┌──────────────────────────────────────────┐
   HTTP client ────▶│  Serving layer  apps/backend/serving/     │
   (OpenAI SDK,     │                                          │
    Anthropic SDK,  │  middleware → auth/quota → model gate     │
    curl, IDE)      │  servers/app.py, servers/auth.py,         │
                    │  servers/routers/completions.py           │
                    └────────────────────┬─────────────────────┘
                                         │ model id + messages
                                         ▼
                    ┌──────────────────────────────────────────┐
                    │  Routing layer  apps/backend/routing/     │
                    │                                          │
                    │  per-model router → weighted selection    │
                    │  circuit admission → automatic fallback   │
                    │  routers.py, model_router_registry.py,    │
                    │  endpoint_health.py                       │
                    └────────────────────┬─────────────────────┘
                                         │ chosen adapter
                                         ▼
                    ┌──────────────────────────────────────────┐
                    │  Adapter layer                            │
                    │  apps/backend/serving/adapters/           │
                    │                                          │
                    │  translate request/response, own the      │
                    │  API key, normalize usage + errors        │
                    └────────────────────┬─────────────────────┘
                                         │ HTTPS
                                         ▼
                    ┌──────────────────────────────────────────┐
                    │  Providers: local vLLM / SGLang / Ollama, │
                    │  OpenRouter, Anthropic, Gemini, any       │
                    │  OpenAI-compatible service                │
                    └──────────────────────────────────────────┘

  Alongside every layer, both under apps/backend/serving/:
    storage/        Postgres operational store + request log (api_logs)
    observability/  structured logs, alert rules, Slack or WeCom alerts
```

How public traffic reaches the gateway in the first place (proxy, CDN, the
console's rewrites) is covered in [The public path table](public-path-table.md).

## Request lifecycle

Chat completions (`apps/backend/serving/servers/routers/completions.py`) is the
reference path. The other inference surfaces reuse its parts, so once you know
this one you know most of them.

### 1. Middleware

`create_app()` in `apps/backend/serving/servers/app.py` registers eleven
middlewares. From the outside in:

1. `NoSniffMiddleware` adds `X-Content-Type-Options: nosniff`.
2. `HandoffMiddleware` counts requests for a release handoff and, once the
   process is sealed, refuses new ones with `503`. See
   [Handing traffic to a new gateway process](../operator/deployment.md#handing-traffic-to-a-new-gateway-process).
3. `RequestIdMiddleware` puts the request id on every log line.
4. `FallbackErrorMiddleware` shapes the errors nothing else handled.
5. `KubernetesProxyTrustMiddleware` discovers which proxies may report the
   client address, when Kubernetes discovery is configured.
6. `RequestLogMiddleware` writes one structured log record per request.
7. `TimeoutMiddleware` applies `REQUEST_TIMEOUT_SECONDS` (default 120) to
   ordinary requests, and `STREAM_REQUEST_TIMEOUT_SECONDS` (default 3600; `0`
   or less removes the cap) once the response is streaming.
8. `SettingsCORSMiddleware` handles CORS, reading `CORS_ALLOWED_ORIGINS` on
   each request.
9. `TrailingSlashRedirectMiddleware` answers `308` from a `/v1/…/` or
   `/anthropic/…/` path to the same path without the slash. See
   [The trailing-slash interaction](public-path-table.md#the-trailing-slash-interaction).
10. `RequestBodyLimitMiddleware` answers `413` for a body over
    `REQUEST_MAX_BODY_MB` (default 32 MiB). It checks `Content-Length` first
    and counts again as the bytes arrive. Some routes get a different limit:
    - Batch uploads use `BATCH_MAX_BODY_MB` instead.
    - Control routes get 256 KiB (`/auth/`, `/user/`, `/internal/`,
      `/v1/identity/`, `/v1/auth/`, `/v1/batch_webhook`) or 1 MiB (`/admin/`),
      because FastAPI decodes a body before authentication runs. The few
      routes that need a large body read it only after authentication.
    - The docs assistant (`/v1/rag/`) gets 1 MiB; its largest conversation is
      far smaller.
11. `RequestBodyUnicodeMiddleware` answers `400` for a body that holds a lone
    surrogate (U+D800 to U+DFFF without the other half of its pair, such as a
    `\ud800` escape), before the route has all of the body. UTF-8 can't encode
    a lone surrogate, so the route would fail wherever it next stored, hashed
    or repeated that text. An escaped pair, the way JSON writes an emoji, is
    one character and passes. A few details:
    - The `400` has the shape of any HTTP error on its path, even on a route
      that shapes its other errors itself.
    - It also replaces the `422` (`string_unicode`) that a field with a length
      or pattern limit answered before. If your client acts on a `422`, treat
      this `400` as a refused body too.
    - The batch routes and the alert-history ingest check their own bodies and
      answer in their own contracts.

Never add a middleware that buffers response bodies: it breaks Server-Sent
Events streaming.

`HTTP_IDLE_TIMEOUT_SECONDS` (default 600; `0` turns it off) closes an accepted
connection that sends no bytes in either direction for that long, including a
client that never finishes its headers. Uvicorn's keep-alive timer doesn't
cover that case. The value stays above the request and stream timeouts, so a
slow prefill still gets a `504` rather than a dropped connection.

### 2. Authentication and quota

`verify_api_key` (`apps/backend/serving/servers/auth.py`) runs on every
inference endpoint. It looks for a caller in this order:

1. **Agent grant tokens.** These are a separate credential namespace. A grant
   works only on inference paths; anything else gets `403 insufficient_scope`.
2. **Auth disabled.** When `USER_AUTH_ENABLED` is false, the caller is an
   anonymous admin. Authentication stays on unless you explicitly turn it off.
3. **API key.** Keys look like `hyi-<token>`, and the gateway stores only
   their HMAC-SHA256 digest, keyed by `API_KEY_SECRET`. A client sends one as
   `Authorization: Bearer …` or `X-API-Key`.

Read-only endpoints such as `/v1/models` use `optional_verify_api_key` instead.
There a missing or invalid key makes the caller anonymous, and the key only
decides what is listed.

`verify_api_key` also enforces the key's budgets and the project's and
account's quotas. Every refusal is a `429` from one shared builder
(`apps/backend/serving/quota.py`).

Next, `enforce_user_concurrency` holds a per-user in-flight slot for the whole
request. It reads the body first, because a concurrency-exempt model draws on
its own budget, and a caller may have at most four bodies being read at once.

A body that holds more JSON values than any request needs is refused with
`413` before it is decoded, the same way as one over the size limit
(`body_values_problem` in `apps/backend/serving/protocols/request_limits.py`).
The refusal tells the client that the quotes, commas, colons and brackets of
text count too, and suggests sending structured text as a file or attachment
where the API takes one.

The body is decoded only once. The handler gets the value the gate decoded, or
the error it kept, and the request is then left with no copy of the body
(`apps/backend/serving/servers/request_body.py`).

#### What a request keeps while it is served

A request can be served for minutes if it streams or its upstream is slow to
start, and it keeps part of its body in memory all that time. How much depends
on the route:

- **Chat routes** keep the validated request, which holds each message's
  content parts and the tools as they were sent, unknown keys included. They
  also keep what their log row stores, built before they dispatch
  (`served_chat_body` in `apps/backend/serving/storage/bounded_log.py`).
- **`/v1/responses`** also keeps what its answer echoes, and keeps the
  conversation only when it stores the turn. It refuses with `400` a `metadata`
  or `truncation` that the Responses API doesn't allow. Its chat request joins
  the instructions and every system or developer item into one system message.
  Where that makes a new string, the echoed instructions and the stored
  conversation keep their places in it instead of copies of their own
  (`turn_messages` in `apps/backend/serving/protocols/responses_translator.py`).
- **`/v1/messages`** keeps the body it was sent, unknown fields included,
  because a native route forwards them. It also keeps a copy of the body's
  objects and arrays for the log row, which shares its text and numbers. When
  the route translates the request for an OpenAI-style upstream, it holds the
  translated chat request as well. That request joins a system prompt, or a
  message, sent as several text blocks into a new string, so the text exists
  twice while the request is served.

The validated chat request also holds options that a route may drop:
`thinking` and `reasoning_effort` reach only a route that declares them, and
`tool_choice` only a route that takes tools. Unbounded, an option a route drops
would hold memory for nothing, so these options are bounded in size, along with
`response_format` and each stop sequence. A request past a bound is refused
with `400` before it is served
(`apps/backend/serving/protocols/request_limits.py`):

| Option | Largest size |
| --- | --- |
| `reasoning_effort` | 32 characters |
| Each stop sequence | 1,024 characters |
| `thinking` | 64 Ki characters of JSON |
| `tool_choice` | 64 Ki characters of JSON |
| `response_format` | 1 Mi characters of JSON |

A Responses request's `reasoning.effort`, `tool_choice` and `text.format`
become these options, and are bounded the same way.

#### The spend ledger

The quota check reads the counter tables (`user_daily_cost`,
`api_key_daily_cost`). Those tables don't show everything yet, so the spend
ledger (`apps/backend/serving/spend_ledger.py`) adds two things:

- **Requests in flight.** Admission reserves each request's estimated cost and
  releases it when the request ends, so concurrent requests can't all spend
  the same remaining budget. A request is refused only when not even
  `ESTIMATED_REQUEST_COST_USD` fits; an admitted one reserves up to
  `MAX_RESERVED_REQUEST_COST_USD`.
- **Costs not yet written.** One writer per store adds finished costs to the
  counters in batches. The ledger keeps counting a cost until its write is
  confirmed, so the batching delay never lets a request past a limit.

The estimate is the prompt plus the output the request allows, at its model's
prices. That output is the one limit the request's API forwards: `max_tokens`
for Chat Completions and Messages, `max_output_tokens` for Responses. A limit
field the API ignores doesn't lower the estimate, and without the forwarded one
the model's output limit counts. An auto model is estimated at the dearest
model its tier may serve the caller, because the tier chooses only after
admission. A batch request is estimated the same way as any other.

A cost the counters refuse (for example, one that would overflow) is logged as
`cost_counter_write_refused` and raises an alert so an operator can reconcile
it. One request adds at most $1,000; a larger cost is capped and logged as
`cost_above_request_ceiling`.

The ledger lives in each process, so limits hold within a worker but not across
workers. Production runs one worker. A shared spend mode keeps reservations in
PostgreSQL for all processes; it's off unless an operator turns it on. See
[Shared accounting](../operator/accounting.md#shared-accounting).

#### Billing a stream that is cut off

When the client leaves or the request timeout cuts a response off, the caller
is still billed for what the upstream already did: its reported usage, or an
estimate marked `metadata.usage_estimated`. A request the upstream fails isn't
billed.

The Gemini adapter reads the usage metadata a frame carries before it relays
the frame. A Gemini stream cut off after such a frame is therefore billed the
counts it last carried, thinking included. A frame's count can trail its
answer, so the completion billed is never less than an estimate of the output
relayed. A Gemini stream whose frames carry no usage is estimated like any
other, which leaves its thinking out.

The estimate counts the output the stream relayed, plus generated text that a
stream processor kept from the client: the `<think>` blocks the `think_block`
processor strips. A route gets that processor when its `processor` names it or,
by default, when the model name it sends upstream contains `minimax`. The
upstream bills that text as output, so it counts on a cut-off stream and on a
finished stream whose upstream reported no usage.

#### Reasoning the stream doesn't show

Some reasoning never appears in the stream, so the estimate can't count it:

- Anthropic thinking, whether omitted, summarized or redacted.
- The reasoning of an OpenAI-compatible route that has the upstream reason and
  streams no reasoning text before its answer.

The upstream bills that reasoning as output, but reports it only in the usage
that ends the stream.

A route has the upstream reason when the body it sends, its `extra_body`
included, carries any of these:

- a `reasoning_effort` other than `none`;
- a `reasoning` object that doesn't turn reasoning off with `"enabled": false`
  or `"effort": "none"` (`"exclude": true` only hides it);
- a `thinking` object whose `type` isn't `disabled`.

A control that turns reasoning on outweighs one that turns it off. When the
body carries none of these, the route's
[`hides_reasoning`](../operator/adding-models.md#route-configuration) decides.

Now suppose a stream is cut off after such reasoning and part of what it
generated (its answer, a tool call, even one that is only a name, or a summary
of its thinking), but before that final usage. The gateway then bills at least
a floor: as much output as the upstream can have generated by then. The floor
is the smaller of:

- the output cap the request was sent with;
- `HIDDEN_REASONING_TOKENS_PER_SECOND` tokens for each second the attempt had
  been running, rounded up.

The cap is the `max_tokens` the adapter sent (on an OpenAI-compatible route,
the larger of it and `max_completion_tokens`), or the route's
`max_output_length` when it sent neither. The native `/v1/messages`
passthrough forwards the client's `max_tokens` unchanged; the other routes
clamp it to `max_output_length`. Chat Completions reads a client's
`max_completion_tokens` as `max_tokens`, the smaller of the two, and sends
that. A field the client sent that the gateway doesn't forward, such as
`max_output_tokens` on Chat Completions, plays no part.

The output billed is the larger of the floor and the estimate. When the floor
is what the stream was billed at, `metadata.usage_output_floor` records the
floor, and `metadata.usage_output_floor_bound` records the bound that set it:
`output_cap` or `decode_time`.

An attempt's clock starts when the outbound limiter gives it a slot, right
before its request leaves the gateway, so time spent waiting for a slot doesn't
count. The clock that matters is the one of the attempt whose answer the client
read:

- A fallback after a failed attempt starts afresh.
- A stream from a RouteWise hedged race is billed for the leg it relayed, with
  that leg's reported usage, withheld text and floor, never the other leg's.
- An attempt with no recorded send time is floored at its cap.

You set `HIDDEN_REASONING_TOKENS_PER_SECOND` in **Admin → Settings →
Routing**, under **Advanced settings**, as **Fastest hidden reasoning**. One
value applies to every route. The gateway reads it as each cut-off stream is
billed, so a change applies within about ten seconds.

The default, 2,000 tokens a second, errs high. Public measurements put the
hosted models that hide their reasoning under about 1,000 output tokens a
second for one stream, most of them at a few hundred. Keep the value at or
above the real speed of your fastest such route. Some providers serve models on
hardware built for speed at a few thousand tokens a second, and a stream cut
off on a route faster than the setting is billed less than the upstream
charges.

The floor is the price of not reading the rest of the stream. When the client
leaves, the gateway stops the upstream instead of letting it run on to learn
the real count. A client that stops such a stream three seconds after sending
it is billed at least 6,000 output tokens at the default, or the cap if that is
less. One that stops after the upstream could have reached its cap is billed
the cap. A client that wants to stop cheaply should stop early or send a
smaller `max_tokens`.

Some cut-off streams keep the plain estimate instead of a floor:

- a stream cut off before it relayed anything generated;
- a stream whose reasoning the gateway saw as text;
- reasoning the gateway can't see happening: an OpenAI-compatible route that
  reasons with no reasoning control in its body and isn't marked
  `hides_reasoning`, or one that streams a summary of its reasoning as text.

The floor has two more limits worth knowing:

- It assumes the upstream counts its reasoning within the cap it was sent, as
  Anthropic does. An upstream whose limit leaves reasoning out can reason past
  it unbilled.
- A thinking block counts as hidden whatever it holds, so an Anthropic-format
  provider that streams its thinking in full is floored too.

#### Streams that run to their end

The floor applies only to a stream cut off before its usage. A stream that runs
to its end is billed the usage it ends with. When the upstream reports none,
it's billed the adapter's estimate of the text it read, which leaves hidden
reasoning out.

That's why a route to a provider that hides its reasoning needs stream usage
on, with `include_usage_in_stream: true`:

- The `deepseek`, `zai`, `kimi`, `minimax`, `vllm` and `sglang` kinds ask for
  it by default, and OpenRouter always does.
- Generic OpenAI-compatible routes don't. Without it, their finished streams
  are billed for their visible text alone.
- A route marked `hides_reasoning` that doesn't ask for usage is refused: by
  the model catalog, and by Admin's route editor for a route it adds or moves,
  which keeps the flag but not `include_usage_in_stream`.

### 3. Model gate

Before any provider is contacted, the handler answers `404` if the model:

- isn't in the route table;
- is unpublished;
- needs a role the caller lacks;
- was disabled for the user; or
- is outside the scope of the caller's key, project, user tags or inference
  grant.

Every case returns the same "model not found" body, so a caller can't probe
for models by comparing a `403` with a `404`. The check is
`model_access_denial` in `apps/backend/serving/model_access.py`.

### 4. Router selection

`ModelRouterRegistry` (`apps/backend/routing/model_router_registry.py`) builds
one router per model from its `router` and `router_params`, and caches it. A
model without `router` uses `default_router` from the routing policy
(`ROUTING_POLICY`).

The `fixed` router first sets aside the routes it can't use: routes with
weight `0` (an admin-disabled provider counts as `0`), routes that can't take
the request's media, and routes with an open circuit. It then draws one by
weight, biased away from endpoints busy with prefill. A 5-minute per-caller
affinity keeps a conversation on the endpoint that holds its prefix cache. An
admin can pin a request with `X-Route-Pin: <provider-or-endpoint-id>`; pinned
requests never fall back. See
[How `FixedRouter` picks an endpoint](../operator/routing.md#how-fixedrouter-picks-an-endpoint).

### 5. Dispatch, fallback, and the circuit breaker

The router calls the adapter it chose through a thin wrapper, so an admin edit
can't redirect a request that is already on its way. On success, the response
carries an internal `_routing` block (provider, base URL, `endpoint_id`).

On failure, the router tries the model's remaining routes in order. Every
attempt is recorded in `failed_attempts` for the request log, and if all of
them fail, the client gets the *primary* error.

Each `endpoint_id` has its own circuit breaker
(`apps/backend/routing/endpoint_health.py`). Client errors don't trip it, with
four exceptions: 408 and 429, which mean overload, and 401 and 407, which
reject the gateway's own credential. Thresholds and the per-caller rule are in
[Endpoint health and circuit breaking](../operator/routing.md#endpoint-health-and-circuit-breaking).

### 6. Logging

`CompletionsLogger` (`apps/backend/serving/servers/routers/completions_logging.py`)
writes the `api_logs` row in the background and hands a `RoutingObservation`
back to the router. `FixedRouter` ignores it; learning routers use it to update
their cost model.

## The routing engine in detail

This section covers the parts of `apps/backend/routing/` you need most often.
The diagrams are in
[Router types and execution boundaries](routing-internals.md#router-types-and-execution-boundaries).

### Routers and strategies

| Module in `apps/backend/routing/strategies/` | What it is |
| --- | --- |
| `fixed.py` | The `fixed` strategy: weighted-random selection with fallback, implemented by `FixedRouter` in `apps/backend/routing/routers.py` |
| `routewise.py` | The `routewise` strategy: a cost-aware router that learns from `RoutingObservation` feedback, implemented under `apps/backend/routing/routewise/` |
| `weight.py` | Not a per-model router. `FixedRatioStrategy` splits a weight budget between local and remote endpoint groups for `RoutingManager` |

A model's `router` accepts `fixed` or `routewise`; saving the catalog or
routing policy with any other name is refused. Each strategy's params model
sets `extra="forbid"`, so a typo in `router_params` is refused instead of being
ignored. To add a strategy, see
[Adding a routing strategy](routing-internals.md#adding-a-routing-strategy).

### Two layers of "strategy"

The word "strategy" means two different things in this code, so keep them
apart. One rewrites weights for the whole deployment; the other chooses which
router runs for one model:

```text
routing config          default_router: fixed
   │                    (+ local_deployment / remote_deployment pools)
   ▼
RoutingManager ──uses──▶ FixedRatioStrategy      → rewrites per-adapter WEIGHTS
   (routing/manager.py)  (strategies/weight.py)    for models whose endpoints
                                                   appear in those pools

model registry          router: fixed | routewise
   │                    router_params: {...}
   ▼
ModelRouterRegistry ──▶ build_router()           → chooses WHICH ROUTER runs
   (model_router_registry.py)                      for one model's requests
```

`RoutingManager` rewrites weights from the routing policy's local/remote split
once, at startup, and only when `default_router` is `fixed`. A gateway with a
database still runs it, but selects from the catalog weights plus Admin
overrides, so the rewrite has no effect there. See
[Routes excluded from selection](../operator/routing.md#routes-excluded-from-selection).

### Execution and composition

Every router runs its chosen endpoint through a thin wrapper called a leaf.
`HybridRouter` is an experimental composition that splits a model's routes
into a local pool and a cloud pool; a model opts in with
`router_params.hybrid_composition: true`. See
[Hybrid composition](routing-internals.md#hybrid-composition).

### `provider` versus `endpoint_id`

These two names look alike, but the code uses them for different things.

`provider` is a label on the route. It defaults to the adapter kind, and you
can override it per route. `api_logs.provider`, the per-provider dashboards and
the admin disable switch all use it. A route may not borrow a label that
belongs to an adapter kind.

`endpoint_id` identifies one endpoint of one model, as `{model_id}:{location}`.
A host of `localhost`, `127.0.0.1`, `0.0.0.0` or `host.docker.internal` gives
`local-<port>` (or `local`); any other host is named from the kind or the
hostname, for example `<model>:openrouter-api`. Latency profiles, availability
and circuit state are all keyed on it.

Don't read ownership from the suffix. A gateway-owned server on a LAN address
gets `<name>-api`, and an admin-supplied `route_id` is used as written.

## Adapters

An adapter talks to one provider. It builds the URL and headers, holds the API
key or key pool, translates the request and the response, normalizes usage,
and raises errors the router understands. `_make_adapter` in
`apps/backend/serving/servers/registry.py` builds adapters from the model
registry, checking the factories registered by
[backend extensions](backend-extensions.md) first.

| Module | Class | Covers |
| --- | --- | --- |
| `openai_compat.py` | `OpenAICompatAdapter` | Every OpenAI-compatible service, including local vLLM, SGLang, and Ollama. Local inference servers have no dedicated adapter |
| `openrouter.py` | `OpenRouterAdapter` | OpenRouter; see [OpenRouter routes](../operator/adding-models.md#openrouter-routes) |
| `anthropic.py` | `AnthropicAdapter` | The Anthropic Messages API directly |
| `claude.py` | `ClaudeAdapter` | Claude served through Google Vertex |
| `gemini.py` | `GeminiAdapter` | The Gemini API |

A route with `api_keys:` (a list) gets a key pool. When a key fails with 429,
401, 402, 403, 408, 425, a 5xx or a timeout, the request moves on to the next
key. A key is muted for 20 seconds only when no untried key is left. Request
errors such as 400 and 422 aren't rotated, since they would fail on every key.
A completion is never re-sent to the same key, because that would bill it
twice.

### Streaming timeouts

The gateway has to notice an upstream that stops sending but keeps the socket
open. Otherwise every stream on that endpoint dies together when an outer
proxy gives up. These clocks fire in order, innermost first:

| Setting | Default | Covers |
|---|---|---|
| `STREAM_IDLE_TIMEOUT_SECONDS` | 180s | Gap between two data-bearing SSE frames, after the first |
| `STREAM_MAX_IDLE_S` | 240s | Same gap on `/v1/messages`, counted in *forwarded* frames |
| `STREAM_MAX_FIRST_FRAME_IDLE_S` | 300s | First frame on `/v1/messages`; never less than `STREAM_MAX_IDLE_S` |
| `STREAM_FIRST_BYTE_TIMEOUT_SECONDS` | unset | Connect to first frame, i.e. prefill |
| `STREAM_REQUEST_TIMEOUT_SECONDS` | 3600s | The whole streaming response |

Prefill and the gaps between chunks get separate budgets, because a 1M-token
prompt can take minutes to reach its first token while later chunks arrive
milliseconds apart. `0` turns off either the first-byte or the inter-chunk
clock. `/v1/messages` is looser because a buffered XML tool call can hold back
a forwarded frame for over a minute.

An expired inter-chunk budget raises `UpstreamStreamIdleError`. That error
counts against the endpoint's circuit, instead of ending the stream with a
fake `[DONE]`.

## Configuration

Application documents are validated JSON settings in `app_config`:
`MODEL_CATALOG`, `ROUTING_POLICY`, `ALERT_RULES`, `SITE_CONFIGURATION`,
`SITE_BRANDING` and `SSO_PROVIDERS`. No YAML file is read at runtime, and a
fresh gateway serves no models until an administrator configures it.
Credentials are secret settings, and documents refer to them as `${NAME}`.

Admin route edits apply across backend processes without a restart, and
requests already in flight keep the router and feedback they started with.
Catalog, routing-policy and alert-rule changes need a restart. See
[Configuration](../operator/configuration.md) and the
{download}`accepted design <../agents/specs/2026-11-08-database-only-configuration.md>`.

## Storage

`apps/backend/serving/storage/base.py` defines two interfaces:
`OperationalStore` (accounts, API keys, roles, quotas, admin-managed providers
and routes, runtime settings) and `LogStore` (the request log). Postgres
implements both (`postgres_operational.py`, `postgres_log.py`).
`CachedOperationalStore` caches the operational store, because authentication
reads it on every request.

The schema comes only from the migrations in `apps/backend/migrations/`. A
deploy applies them before restarting the backend, and the backend refuses to
start on a database they haven't reached; see
[Database](../operator/database.md).

When you debug a request, these `api_logs` columns are the ones you'll reach
for: `request_id`, `model_id`, `provider`, `served_model_id` and
`served_endpoint_id` (what actually answered), `ttft_ms`, `latency_ms`, token
counts, `cost_usd` (what the caller is billed) and `upstream_cost_usd` (what
the upstream reported).

With `DB_ENABLED=false`, the gateway reads its documents from environment
values and still routes requests, but without request logging or accounts.
Stage 1 of the [Quickstart](../operator/router-tutorial.md) runs this way.

## Observability

There's no Prometheus exporter. Instead, the gateway reports through:

- **Structured logs**, one record per request, formatted by
  `apps/backend/serving/utils/logging.py`. Health probes and the snapshots
  OpenInfra's reporters post every second are hidden unless `LOG_LEVEL=DEBUG`;
  a refused snapshot is still logged.
- **The request log** (`api_logs`), the source for admin dashboards and usage.
- **Health endpoints.** `/health` returns 200 (`status: "degraded"` when a
  store is down) and 503 only when every store is unreachable. `/health/ready`
  returns 503 unless everything is up. `/health/deep` adds per-endpoint
  availability and circuit state. Anonymous callers see only `status`, and all
  three share one store probe for two seconds.
- **Alerts.** `alert_slack()` and `alert_on_transition()` in
  `apps/backend/serving/observability/alerts.py` post to one Slack or WeCom
  webhook, set in **Admin → Settings → Alerts**. Thresholds come from
  `ALERT_RULES`. A channel change needs a restart unless the `alerts.runtime`
  live group is active; see
  [Settings that apply without a restart](../operator/configuration.md#settings-that-apply-without-a-restart).
  The circuit breaker pages on `circuit_open` and on rejected upstream
  credentials, with a cooldown per endpoint.
- **Alert history** records every alert decision without changing what is
  sent. It's on whenever there is a database (`ALERT_HISTORY_ENABLED=false`
  turns it off); see [Alert history](../operator/alert-history.md).

## HTTP surface

| Group | Paths | Auth |
| --- | --- | --- |
| OpenAI-compatible inference | `POST /v1/chat/completions`, `POST /v1/completions`, `POST /completion`, `POST /v1/embeddings`, `POST /v1/responses`; `GET` and `DELETE /v1/responses/{id}` | API key |
| Anthropic-compatible inference | `POST /v1/messages`, `POST /anthropic/v1/messages`, `…/count_tokens` | API key |
| [Batch inference](../user/batches.md) | `POST` and `GET /v1/batches`, `GET` and `DELETE /v1/batches/{id}`, `POST /v1/batches/{id}/cancel`, `POST /v1/batches/{id}/retry-failed`, `GET /v1/batches/{id}/results`, `GET /v1/batches/{id}/output.jsonl` | API key; creating a batch needs `BATCH_MIN_ROLE` (default `internal`) |
| [Batch files](../user/batches.md#batches-from-a-file) | `POST` and `GET /v1/files`, `GET` and `DELETE /v1/files/{id}`, `GET /v1/files/{id}/content` | API key; uploading needs `BATCH_MIN_ROLE` |
| [Batch webhooks](../user/batches.md#webhooks) | `GET`, `PUT` and `DELETE /v1/batch_webhook`, `GET /v1/batch_webhook/events` | API key; changing a webhook needs `BATCH_MIN_ROLE` |
| Model catalog | `GET /v1/models`, `GET /models`, `GET /openrouter/models`, `GET /anthropic/v1/models` | Optional: a key only widens what is listed |
| Balance probes | `GET /v1/usage`, `GET /v1/dashboard/billing/subscription`, `GET /v1/dashboard/billing/usage`, `GET /v1/dashboard/billing/credit_grants`, `GET /v1/sub2api/billing`, `GET /anthropic/user/balance` | API key; answers even when the quota is spent |
| API key description | `GET /v1/key` | API key |
| Health | `GET /health`, `/health/ready`, `/health/deep` | None; upstream addresses only for an admin |
| Public routing disclosure | `GET /routing` | None; upstream addresses only for an admin |
| Admin | `GET /admin/routing`, `GET /admin/stats` and the rest of `/admin/*` | Admin |
| Accounts and console APIs | `/auth/*`, `/user/*`, `/site-config` | Mixed |

A few notes on the table:

- `BATCH_ENABLED` switches every batch, file and webhook route. When it's off,
  they answer `404` and no queued request starts.
- `GET /routing` lists each published route's provider label and weight.
  Upstream base URLs and probe results appear only with an administrator's JWT
  or `ADMIN_TOKEN` as a bearer token. `GET /admin/routing` also lists
  unpublished routes.
- `/v1/models` answers an Anthropic-family client in the Anthropic shape;
  `/models` and `/openrouter/models` always use the OpenAI shape.
- The balance probes serve the quota checks of new-api, one-api, sub2api and
  cc-switch. They report what is left under the tightest of the daily quota,
  the monthly quota and the key's and project's budgets
  (`/anthropic/user/balance`: the daily quota only). Remaining is `0` exactly
  when a request would be refused, and the answer is still HTTP 200.
- `GET /v1/key` shows the key's project, models, budgets and
  `concurrency.max_in_flight` (`null` when unlimited). A project cap is shared
  by all of the project's keys, so a key can get `429` below its own limit.

## Deployment shape

`deploy/docker/` holds `Dockerfile.backend`, `Dockerfile.frontend` (the Next.js
console in `apps/frontend/`) and `docker-compose.yml`; the systemd units are in
`deploy/systemd/`.

The console and the API share one origin. Console route handlers forward
`/v1`, `/anthropic`, `/auth`, `/user`, `/admin` and the published `/internal`
paths, and `apps/frontend/next.config.js` rewrites `/health`, `/site-config`,
`/site-updates` and `/public-stats`. Together they make up
[the public path table](public-path-table.md). The frontend has its own
quality gates, separate from the Python `make` targets.

Where to go next: [Deployment Guide](../operator/deployment.md),
[Installation](../operator/installation.md),
[Contributing](contributing.md).
