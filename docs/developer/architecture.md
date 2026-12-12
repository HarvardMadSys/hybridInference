# Architecture

HybridInference is a FastAPI gateway that speaks the OpenAI and OpenRouter HTTP
APIs. It sends each request to a local inference server (vLLM, SGLang, Ollama
or anything else OpenAI-compatible) or to a hosted API. The client names a
*model id*; the gateway decides which *endpoint* serves it. That split lets
one client call be load-balanced, failed over, priced and logged across
machines you own and machines you rent.

The backend lives under `apps/backend/` and imports as two top-level packages
(`pyproject.toml` sets `apps/backend` as the import root):

| Directory | Responsibility |
| --- | --- |
| `apps/backend/serving/` | HTTP surface, authentication and quota, request schemas, provider adapters, storage, observability |
| `apps/backend/routing/` | Route table, router strategies, endpoint health, circuit breaker, fallback |

## Design principles

1. **One model id, many endpoints.** Clients name a model; the gateway picks
   the machine.
2. **Route around failure instead of retrying into it.** A non-idempotent
   generation is never re-sent with the same key. Resilience comes from key
   rotation, the fallback chain and the circuit breaker.
3. **A caller learns nothing it is not entitled to.** Every access failure is
   the same `404`, and upstream errors are scrubbed before they reach a client.
4. **Configuration belongs to the deployment.** A deployment configures its
   model registry, routing policy and branding in Admin, which stores them in
   PostgreSQL. See [Configuration](#configuration).
5. **Extension points are declarative.** A new provider needs a `kind` and, if
   its API is not OpenAI-compatible, an adapter. A new routing strategy is a
   module in `apps/backend/routing/strategies/` that registers itself. Neither
   touches the request handler.

## The four layers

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

How public traffic reaches the gateway (proxy, CDN, the console's rewrites) is
in [The public path table](public-path-table.md).

## Request lifecycle

`apps/backend/serving/servers/routers/completions.py` (chat completions) is the
reference path; the other inference surfaces reuse its parts.

### 1. Middleware

`create_app()` in `apps/backend/serving/servers/app.py` registers eleven
middlewares. From the outside in:

1. `NoSniffMiddleware`: adds `X-Content-Type-Options: nosniff`.
2. `HandoffMiddleware`: counts requests for a release handoff and refuses new
   ones with `503` once the process is sealed; see
   [Handing traffic to a new gateway process](../operator/deployment.md#handing-traffic-to-a-new-gateway-process).
3. `RequestIdMiddleware`: the request id on every log line.
4. `FallbackErrorMiddleware`: shapes errors nothing else handled.
5. `KubernetesProxyTrustMiddleware`: discovers which proxies may report the
   client address, when Kubernetes discovery is configured.
6. `RequestLogMiddleware`: one structured log record per request.
7. `TimeoutMiddleware`: `REQUEST_TIMEOUT_SECONDS` (default 120) for ordinary
   requests, `STREAM_REQUEST_TIMEOUT_SECONDS` (default 3600; `0` or less
   removes the cap) once the response is streaming.
8. `SettingsCORSMiddleware`: CORS, reading `CORS_ALLOWED_ORIGINS` per request.
9. `TrailingSlashRedirectMiddleware`: `308` from a `/v1/…/` or
   `/anthropic/…/` path to the same path without the slash; see
   [The trailing-slash interaction](public-path-table.md#the-trailing-slash-interaction).
10. `RequestBodyLimitMiddleware`: `413` for a body over `REQUEST_MAX_BODY_MB`
    (default 32 MiB), checked against `Content-Length` and again as bytes
    arrive. Batch uploads use `BATCH_MAX_BODY_MB` instead. Control routes get
    256 KiB (`/auth/`, `/user/`, `/internal/`, `/v1/identity/`, `/v1/auth/`,
    `/v1/batch_webhook`) or 1 MiB (`/admin/`), because FastAPI decodes a body
    before authentication runs. The few routes that need a large body read it
    only after authentication. The docs assistant (`/v1/rag/`) gets 1 MiB, its
    largest conversation being far smaller.
11. `RequestBodyUnicodeMiddleware`: `400` for a body that holds a lone
    surrogate (U+D800 to U+DFFF without the other half of its pair, such as a
    `\ud800` escape), before the route has all of it. UTF-8 cannot encode one,
    so the route would fail wherever it next stored, hashed or repeated that
    text. An escaped pair, as JSON writes an emoji, is one character and
    passes. The `400` has the shape of any HTTP error on its path, even on a
    route that shapes its other errors itself, and it also replaces the `422`
    (`string_unicode`) that a field with a length or pattern limit answered
    before: a client that acts on a `422` should take this `400` as a refused
    body too. The batch routes and the alert-history ingest check their own
    bodies and answer in their own contracts.

Never add a middleware that buffers response bodies: it breaks Server-Sent
Events streaming.

`HTTP_IDLE_TIMEOUT_SECONDS` (default 600; `0` turns it off) closes an accepted
connection that sends no bytes in either direction for that long, including a
client that never finishes its headers. Uvicorn's keep-alive timer does not
cover that case. The value stays above the request and stream timeouts, so a
slow prefill still gets a `504`, not a dropped connection.

### 2. Authentication and quota

`verify_api_key` (`apps/backend/serving/servers/auth.py`) runs on every
inference endpoint and checks, in order:

1. **Agent grant tokens**, a separate credential namespace. A grant works only
   on inference paths; anything else gets `403 insufficient_scope`.
2. **Auth disabled.** With `USER_AUTH_ENABLED` false, the caller is an
   anonymous admin. Authentication is on unless explicitly turned off.
3. **API key.** Keys look like `hyi-<token>` and are stored only as an
   HMAC-SHA256 digest keyed by `API_KEY_SECRET`. Send one as
   `Authorization: Bearer …` or `X-API-Key`.

It also enforces the key's budgets and the project's and account's quotas,
answering `429` from one shared builder (`apps/backend/serving/quota.py`).
`enforce_user_concurrency` then holds a per-user in-flight slot for the whole
request. It reads the body first (a concurrency-exempt model draws on its own
budget), and a caller may have at most four bodies being read at once. A body
that holds more JSON values than any request needs is refused with `413` before
it is decoded, as one over the size limit is (`body_values_problem` in
`apps/backend/serving/protocols/request_limits.py`). The refusal says that the
quotes, commas, colons and brackets of text count too, and to send structured
text as a file or attachment where the API takes one. The body is decoded once:
the handler gets the value the gate decoded, or the error it kept, and then
leaves the request no copy of the body
(`apps/backend/serving/servers/request_body.py`).

What the request keeps of the body while it is served, for minutes if it
streams or its upstream is slow to start, depends on the route. The chat routes
keep the validated request, which holds a message's content parts and the tools
as they were sent, unknown keys included, and what their log row stores, built
before they dispatch (`served_chat_body` in
`apps/backend/serving/storage/bounded_log.py`). `/v1/responses` keeps besides
what its answer echoes, and the conversation only when it stores the turn; it
refuses with `400` a `metadata` or `truncation` that the Responses API does not
allow. Its chat request joins the instructions and every system or developer
item into one system message, and where that makes a new string, the echoed
instructions and the stored conversation keep their places in it rather than
copies of their own (`turn_messages` in
`apps/backend/serving/protocols/responses_translator.py`).

`/v1/messages` keeps the body it was sent, unknown fields included, since a
native route forwards them, and a copy of its objects and arrays for the log
row, which shares its text and numbers. A route that translates the request for
an OpenAI-style upstream also holds the translated chat request, which joins a
system prompt, or a message, sent as several text blocks into a new string: a
second copy of that text while the request is served.

The validated chat request also holds options that a route may drop: `thinking`
and `reasoning_effort` reach only a route that declares them, and `tool_choice`
only one that takes tools. So they are bounded in size, as are `response_format`
and each stop sequence, and a request past a bound is refused with `400` before
it is served: `reasoning_effort` holds at most 32 characters, a stop sequence at
most 1,024, `thinking` and `tool_choice` at most 64 Ki characters of JSON each,
and `response_format` at most 1 Mi
(`apps/backend/serving/protocols/request_limits.py`). A Responses request's
`reasoning.effort`, `tool_choice` and `text.format` become these options, and
are bounded alike.

The quota check reads the counter tables (`user_daily_cost`,
`api_key_daily_cost`). The spend ledger (`apps/backend/serving/spend_ledger.py`)
adds what they do not show yet:

- **Requests in flight.** Admission reserves each request's estimated cost and
  releases it when the request ends. The estimate is the prompt and the output
  the request allows, at its model's prices. The output is the one limit the
  request's API forwards: `max_tokens` for Chat Completions and Messages,
  `max_output_tokens` for Responses. A limit field the API ignores does not
  lower the estimate, and without the forwarded one the model's output limit
  counts. An auto model's is at the dearest model its tier may serve the
  caller, because the tier chooses only after admission, and a batch request
  is estimated the same way as any other. A request is refused only when not
  even `ESTIMATED_REQUEST_COST_USD` fits; an admitted one reserves up to
  `MAX_RESERVED_REQUEST_COST_USD`, so concurrent requests cannot all spend the
  same remaining budget.
- **Costs not yet written.** One writer per store adds finished costs to the
  counters in batches. The ledger keeps counting a cost until its write is
  confirmed, so the delay never lets a request past a limit.

A cost the counters refuse (for example one that would overflow) is logged as
`cost_counter_write_refused` and alerted for an operator to reconcile. One
request adds at most $1,000; a larger cost is capped and logged as
`cost_above_request_ceiling`.

The ledger is per process, so limits hold within each worker but not across
workers; production runs one. A shared spend mode, off unless an operator turns
it on, keeps reservations in PostgreSQL for all processes; see
[Shared accounting](../operator/accounting.md#shared-accounting).

A response cut off by the client or the request timeout is billed for what the
upstream already did: its reported usage, or an estimate marked
`metadata.usage_estimated`. The Gemini adapter reads the usage metadata a frame
carries before it relays the frame, so a Gemini stream cut off after such a
frame is billed the counts it last carried, thinking included. In case a
frame's count trails its answer, the completion billed is at least an estimate
of the output relayed. A Gemini stream whose frames carry no usage is estimated
like any other, which leaves its thinking out. A request the upstream fails is
not billed.

The estimate counts the output the stream relayed, and generated text a stream
processor kept from the client: the `<think>` blocks the `think_block` processor
strips, which a route gets when its `processor` names it or, by default, when
the model name it sends upstream contains `minimax`. The upstream bills that
text as output, so it counts on a cut-off stream and on a finished stream whose
upstream reported no usage.

Reasoning a stream does not show at all is not in the estimate: Anthropic
thinking, whether omitted, summarized or redacted, and the reasoning of an
OpenAI-compatible route that has the upstream reason and streams no reasoning
text before its answer. A route has the upstream reason when the body it sends,
its `extra_body` included, carries a `reasoning_effort` other than `none`, a
`reasoning` object that does not turn reasoning off with `"enabled": false` or
`"effort": "none"` (`"exclude": true` only hides it), or a `thinking` object
whose `type` is not `disabled`; a control that turns reasoning on outweighs one
that turns it off. When the body carries none of these, the route's
[`hides_reasoning`](../operator/adding-models.md#route-configuration) decides. The upstream
bills that reasoning as output but reports it only in the usage that ends the
stream.

A stream cut off after such reasoning and part of what it generated (its
answer, a tool call, even one that is only a name, or a summary of its
thinking), before that usage, is therefore billed at least a floor: as much
output as the upstream can have generated by then. The floor is the output cap
the request was sent with, or, when less, `HIDDEN_REASONING_TOKENS_PER_SECOND`
tokens for each second the attempt had been running, rounded up. The cap is the
`max_tokens` the adapter sent (on an OpenAI-compatible route, the larger of it
and `max_completion_tokens`), or the route's `max_output_length` when it sent
neither. The native `/v1/messages` passthrough forwards the client's
`max_tokens` unchanged; the other routes clamp it to `max_output_length`. A
field the client sent that the gateway does not forward, such as its
`max_completion_tokens`, plays no part. The output billed is the larger of the
floor and the estimate. When the floor is what it was billed at,
`metadata.usage_output_floor` records the floor, and
`metadata.usage_output_floor_bound` the bound that set it: `output_cap` or
`decode_time`.

An attempt's time runs from when the outbound limiter gave it a slot, right
before its request left the gateway, so time spent waiting for one is not
counted. It is the time of the attempt whose answer the client read: a fallback
after a failed attempt starts afresh, and a stream from a RouteWise hedged race
is billed for the leg it relayed, with that leg's reported usage, withheld text
and floor, never the other leg's. An attempt with no recorded send time is
floored at its cap.

`HIDDEN_REASONING_TOKENS_PER_SECOND` is set in **Admin → Settings → Routing**,
under **Advanced settings**, as **Fastest hidden reasoning**. It is read as each
cut-off stream is billed, so a change applies within about ten seconds, and one
value applies to every route. The default, 2,000 tokens a second, errs high:
public measurements put the hosted models that hide their reasoning under about
1,000 output tokens a second for one stream, most of them at a few hundred.
Keep it at or above the real speed of the fastest such route. Some providers
serve models on hardware built for speed at a few thousand tokens a second, and
below a route's speed a stream cut off there is billed less than the upstream
charges.

The floor is the price of not reading the rest of the stream: when the client
leaves, the gateway stops the upstream rather than let it run on to learn the
real count. A client that stops such a stream three seconds after it was sent
is billed at least 6,000 output tokens at the default, or the cap if that is
less, and one that stops after the upstream could have reached its cap is
billed the cap. A client that wants to stop cheaply stops early or sends a
smaller `max_tokens`.

A stream cut off before it relayed anything generated, or whose reasoning the
gateway saw as text, keeps the estimate. So does reasoning the gateway cannot
see happening: an OpenAI-compatible route that reasons with no reasoning
control in its body and is not marked `hides_reasoning`, or one that streams a
summary of its reasoning as text. The floor also assumes the upstream counts
its reasoning within the cap it was sent, as Anthropic does; one whose limit
leaves reasoning out can reason past it unbilled. A thinking block counts as
hidden whatever it holds, so an Anthropic-format provider that streams its
thinking in full is floored too.

The floor applies only to a stream cut off before its usage. A stream that
runs to its end is billed the usage it ends with or, when the upstream reports
none, the adapter's estimate of the text it read, which leaves hidden reasoning
out. A route to a provider that hides its reasoning therefore needs stream
usage on, with `include_usage_in_stream: true`. The `deepseek`, `zai`, `kimi`,
`minimax`, `vllm` and `sglang` kinds ask for it by default and OpenRouter always
does; generic OpenAI-compatible routes do not, and without it their finished
streams are billed for their visible text alone. A route marked
`hides_reasoning` that does not ask for usage is refused: by the model catalog,
and by Admin's route editor for a route it adds or moves, which keeps the flag
but not `include_usage_in_stream`.

Read-only endpoints such as `/v1/models` use `optional_verify_api_key`: a
missing or invalid key is anonymous, and the key only decides what is listed.

### 3. Model gate

Before any provider is contacted, the handler answers `404` if the model is not
in the route table, is unpublished, needs a role the caller lacks, was disabled
for the user, or is outside the scope of the caller's key, project, user tags
or inference grant. All cases return the same "model not found" body, so a
caller cannot probe for models by comparing `403` with `404`. The check is
`model_access_denial` in `apps/backend/serving/model_access.py`.

### 4. Router selection

`ModelRouterRegistry` (`apps/backend/routing/model_router_registry.py`) builds
and caches one router per model from its `router` and `router_params`. A model
without `router` uses `default_router` from the routing policy
(`ROUTING_POLICY`).

The `fixed` router drops routes with weight `0` (an admin-disabled provider
counts as `0`), routes that cannot take the request's media and routes with an
open circuit, then draws one by weight, biased away from endpoints busy with
prefill. A 5-minute per-caller affinity keeps a conversation on the endpoint
that holds its prefix cache. An admin can pin a request with `X-Route-Pin:
<provider-or-endpoint-id>`; pinned requests never fall back. See
[How `FixedRouter` picks an endpoint](../operator/routing.md#how-fixedrouter-picks-an-endpoint).

### 5. Dispatch, fallback, and the circuit breaker

The router calls the adapter it chose through a thin wrapper, so an admin edit
cannot redirect a request already on its way. On success the response carries
an internal `_routing` block (provider, base URL, `endpoint_id`). On failure the
router tries the model's remaining routes in order; every attempt is recorded
in `failed_attempts` for the request log, and if all fail the client gets the
*primary* error.

Each `endpoint_id` has a circuit breaker
(`apps/backend/routing/endpoint_health.py`). Client errors other than 408, 429,
401 and 407 never trip it: 408 and 429 mean overload, and 401 and 407 reject the
gateway's own credential. Thresholds and the per-caller rule are in
[Endpoint health and circuit breaking](../operator/routing.md#endpoint-health-and-circuit-breaking).

### 6. Logging

`CompletionsLogger` (`apps/backend/serving/servers/routers/completions_logging.py`)
writes the `api_logs` row in the background and hands a `RoutingObservation`
back to the router. `FixedRouter` ignores it; learning routers update their
cost model.

## The routing engine in detail

Diagrams are in
[Router types and execution boundaries](routing-internals.md#router-types-and-execution-boundaries).

### Routers and strategies

| Module in `apps/backend/routing/strategies/` | What it is |
| --- | --- |
| `fixed.py` | The `fixed` strategy: weighted-random selection with fallback, implemented by `FixedRouter` in `apps/backend/routing/routers.py` |
| `routewise.py` | The `routewise` strategy: a cost-aware router that learns from `RoutingObservation` feedback, implemented under `apps/backend/routing/routewise/` |
| `weight.py` | Not a per-model router. `FixedRatioStrategy` splits a weight budget between local and remote endpoint groups for `RoutingManager` |

`router` accepts `fixed` or `routewise`; any other name is refused when the
catalog or routing policy is saved. Each strategy's params model sets
`extra="forbid"`, so a typo in `router_params` is refused rather than ignored.
To add one, see [Adding a routing strategy](routing-internals.md#adding-a-routing-strategy).

### Two layers of "strategy"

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
once at startup, and only when `default_router` is `fixed`. A gateway with a
database still runs it, but selects from the catalog weights plus Admin
overrides, so the rewrite has no effect there; see
[Routes excluded from selection](../operator/routing.md#routes-excluded-from-selection).

### Execution and composition

Every router runs its chosen endpoint through a thin wrapper called a leaf. An
experimental composition, `HybridRouter`, splits a model's routes into a local
and a cloud pool; a model opts in with `router_params.hybrid_composition: true`.
See [Hybrid composition](routing-internals.md#hybrid-composition).

### `provider` versus `endpoint_id`

`provider` is a label on the route. It defaults to the adapter kind and can be
overridden per route. `api_logs.provider`, per-provider dashboards and the
admin disable switch all use it. A route may not borrow a label that belongs to
an adapter kind.

`endpoint_id` identifies one endpoint of one model: `{model_id}:{location}`.
A host of `localhost`, `127.0.0.1`, `0.0.0.0` or `host.docker.internal` gives
`local-<port>` (or `local`); anything else is named from the kind or hostname,
for example `<model>:openrouter-api`. Latency profiles, availability and
circuit state are keyed on it. Do not read ownership from the suffix: a
gateway-owned server on a LAN address gets `<name>-api`, and an admin-supplied
`route_id` is used as written.

## Adapters

An adapter talks to one provider: it builds the URL and headers, holds the API
key or key pool, translates the request and response, normalizes usage and
raises errors the router understands. `_make_adapter` in
`apps/backend/serving/servers/registry.py` builds adapters from the model
registry, first checking factories registered by
[backend extensions](backend-extensions.md).

| Module | Class | Covers |
| --- | --- | --- |
| `openai_compat.py` | `OpenAICompatAdapter` | Every OpenAI-compatible service, including local vLLM, SGLang, and Ollama. Local inference servers have no dedicated adapter |
| `openrouter.py` | `OpenRouterAdapter` | OpenRouter; see [OpenRouter routes](../operator/adding-models.md#openrouter-routes) |
| `anthropic.py` | `AnthropicAdapter` | The Anthropic Messages API directly |
| `claude.py` | `ClaudeAdapter` | Claude served through Google Vertex |
| `gemini.py` | `GeminiAdapter` | The Gemini API |

A route with `api_keys:` (a list) gets a key pool. A key that fails with 429,
401, 402, 403, 408, 425, a 5xx or a timeout hands the request to the next key;
a key is muted for 20 seconds only when no untried key is left. Request errors
such as 400 and 422 are not rotated, since they fail on every key. A completion
is never re-sent to the same key, because that would bill it twice.

### Streaming timeouts

The gateway has to notice an upstream that stops sending but keeps the socket
open; otherwise every stream on that endpoint dies together when an outer
proxy gives up. These clocks fire in order, innermost first:

| Setting | Default | Covers |
|---|---|---|
| `STREAM_IDLE_TIMEOUT_SECONDS` | 180s | Gap between two data-bearing SSE frames, after the first |
| `STREAM_MAX_IDLE_S` | 240s | Same gap on `/v1/messages`, counted in *forwarded* frames |
| `STREAM_MAX_FIRST_FRAME_IDLE_S` | 300s | First frame on `/v1/messages`; never less than `STREAM_MAX_IDLE_S` |
| `STREAM_FIRST_BYTE_TIMEOUT_SECONDS` | unset | Connect to first frame, i.e. prefill |
| `STREAM_REQUEST_TIMEOUT_SECONDS` | 3600s | The whole streaming response |

Prefill and inter-chunk time have separate budgets because a 1M-token prompt
can take minutes to reach its first token while later chunks arrive
milliseconds apart. `0` turns off either of the first-byte and inter-chunk
clocks. `/v1/messages` is looser because a buffered XML tool call can hold back
a forwarded frame for over a minute. An expired inter-chunk budget raises
`UpstreamStreamIdleError`, which counts against the endpoint's circuit instead
of ending the stream with a fake `[DONE]`.

## Configuration

Application documents are validated JSON settings in `app_config`:
`MODEL_CATALOG`, `ROUTING_POLICY`, `ALERT_RULES`, `SITE_CONFIGURATION`,
`SITE_BRANDING` and `SSO_PROVIDERS`. No YAML file is read at runtime, and a
fresh gateway serves no models until an administrator configures it.
Credentials are secret settings that documents reference as `${NAME}`.

Admin route edits apply across backend processes without a restart, and
requests in flight keep the router and feedback they started with. Catalog,
routing-policy and alert-rule changes need a restart. See
[Configuration](../operator/configuration.md) and the
{download}`accepted design <../agents/specs/2026-11-08-database-only-configuration.md>`.

## Storage

`apps/backend/serving/storage/base.py` defines `OperationalStore` (accounts,
API keys, roles, quotas, admin-managed providers and routes, runtime settings)
and `LogStore` (the request log). Postgres implements both
(`postgres_operational.py`, `postgres_log.py`); `CachedOperationalStore` caches
the operational store because authentication reads it on every request.

The schema comes only from the migrations in `apps/backend/migrations/`. A
deploy applies them before restarting the backend, and the backend refuses to
start on a database they have not reached; see [Database](../operator/database.md). Useful
`api_logs` columns: `request_id`, `model_id`, `provider`, `served_model_id` and
`served_endpoint_id` (what actually answered), `ttft_ms`, `latency_ms`, token
counts, `cost_usd` (what the caller is billed) and `upstream_cost_usd` (what
the upstream reported).

With `DB_ENABLED=false` the gateway reads its documents from environment
values and still routes requests, without request logging or accounts. Stage 1
of the [Quickstart](../operator/router-tutorial.md) runs this way.

## Observability

There is no Prometheus exporter. The gateway reports through:

- **Structured logs**, one record per request, formatted by
  `apps/backend/serving/utils/logging.py`. Health-probe noise is hidden unless
  `LOG_LEVEL=DEBUG`.
- **The request log** (`api_logs`), the source for admin dashboards and usage.
- **Health endpoints.** `/health` returns 200 (`status: "degraded"` when a
  store is down) and 503 only when every store is unreachable. `/health/ready`
  returns 503 unless everything is up. `/health/deep` adds per-endpoint
  availability and circuit state. Anonymous callers see only `status`; all
  three share one store probe for two seconds.
- **Alerts.** `alert_slack()` and `alert_on_transition()` in
  `apps/backend/serving/observability/alerts.py` post to one Slack or WeCom
  webhook, set in **Admin → Settings → Alerts**. Thresholds come from
  `ALERT_RULES`. A channel change needs a restart unless the `alerts.runtime`
  live group is active; see
  [Settings that apply without a restart](../operator/configuration.md#settings-that-apply-without-a-restart).
  The circuit breaker pages on `circuit_open` and on rejected upstream
  credentials, with a cooldown per endpoint.
- **Alert history**, on when there is a database (`ALERT_HISTORY_ENABLED=false`
  turns it off), records every alert decision without changing what is sent;
  see [Alert history](../operator/alert-history.md).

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

- `BATCH_ENABLED` switches every batch, file and webhook route; when it is off
  they answer `404` and no queued request starts.
- `GET /routing` lists each published route's provider label and weight.
  Upstream base URLs and probe results appear only with an administrator's JWT
  or `ADMIN_TOKEN` as a bearer token; `GET /admin/routing` also lists
  unpublished routes.
- `/v1/models` answers an Anthropic-family client in the Anthropic shape;
  `/models` and `/openrouter/models` always use the OpenAI shape.
- The balance probes serve the quota checks of new-api, one-api, sub2api and
  cc-switch. They report what is left under the tightest of the daily quota,
  the monthly quota and the key's and project's budgets (`/anthropic/user/balance`:
  the daily quota only). Remaining is `0` exactly when a request would be
  refused, and the answer is still HTTP 200.
- `GET /v1/key` shows the key's project, models, budgets and
  `concurrency.max_in_flight` (`null` when unlimited). A project cap is shared
  by all the project's keys, so a key can get `429` below its own limit.

## Deployment shape

`deploy/docker/` holds `Dockerfile.backend`, `Dockerfile.frontend` (the Next.js
console in `apps/frontend/`) and `docker-compose.yml`; systemd units are in
`deploy/systemd/`. The console and the API share one origin: console route
handlers forward `/v1`, `/anthropic`, `/auth`, `/user`, `/admin` and the
published `/internal` paths, and `apps/frontend/next.config.js` rewrites
`/health`, `/site-config`, `/site-updates` and `/public-stats`. Together they
are [the public path table](public-path-table.md). The frontend has its own
quality gates, separate from the Python `make` targets.

Next: [Deployment Guide](../operator/deployment.md), [Installation](../operator/installation.md),
[Contributing](contributing.md).
