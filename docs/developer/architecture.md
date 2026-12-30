# Architecture

HybridInference is a FastAPI gateway speaking the OpenAI and OpenRouter HTTP
APIs. Clients name a *model id*; the gateway picks the *endpoint*, a local
inference server (vLLM, SGLang, Ollama or anything OpenAI-compatible) or a
hosted API. That split lets one call be load-balanced, failed over, priced and
logged across machines you own and rent. The import root is `apps/backend`
(set in `pyproject.toml`):

| Directory | Responsibility |
| --- | --- |
| `apps/backend/serving/` | HTTP surface, authentication and quota, request schemas, provider adapters, storage, observability |
| `apps/backend/routing/` | Route table, router strategies, endpoint health, circuit breaker, fallback |

## Design principles

1. **One model id, many endpoints.**
2. **Route around failure instead of retrying into it.** A non-idempotent
   generation is never re-sent with the same key; key rotation, fallback and
   the circuit breaker cover failures.
3. **A caller learns nothing it isn't entitled to.** Every access failure is
   the same `404`, and upstream errors are scrubbed.
4. **Configuration belongs to the deployment**, set in Admin and stored in
   PostgreSQL ([Configuration](#configuration)).
5. **Extension points are declarative.** A provider needs a `kind`, plus an
   adapter if its API isn't OpenAI-compatible; a routing strategy is a
   self-registering module in `apps/backend/routing/strategies/`. Neither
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

  Alongside every layer, under apps/backend/serving/:
    routing_runtime/  LiveRoutingTable, PublishedModelBundle leases, shutdown drain
    storage/          Postgres operational store + request log (api_logs)
    observability/    structured logs, alert rules, Slack or WeCom alerts
```

Public traffic reaches the gateway through a proxy, a CDN and the console's
rewrites; see [the public path table](public-path-table.md).

## Request lifecycle

The steps follow a chat completion
(`apps/backend/serving/servers/routers/completions.py`); other inference
surfaces reuse its parts.

### 1. Middleware

`create_app()` in `apps/backend/serving/servers/app.py` registers eleven
middlewares, from the outside in:

| # | Middleware | Does |
| --- | --- | --- |
| 1 | `NoSniffMiddleware` | Sets `X-Content-Type-Options: nosniff` |
| 2 | `HandoffMiddleware` | [Release handoff](../operator/deployment.md#handing-traffic-to-a-new-gateway-process): counts requests; `503` once sealed |
| 3 | `RequestIdMiddleware` | Request id on every log line |
| 4 | `FallbackErrorMiddleware` | Shapes otherwise unhandled errors |
| 5 | `KubernetesProxyTrustMiddleware` | Discovers trusted proxies via Kubernetes, if configured |
| 6 | `RequestLogMiddleware` | One structured log record per request |
| 7 | `TimeoutMiddleware` | `REQUEST_TIMEOUT_SECONDS` (default 120); once streaming, `STREAM_REQUEST_TIMEOUT_SECONDS` (default 3600; `0` or less for none) |
| 8 | `SettingsCORSMiddleware` | CORS from `CORS_ALLOWED_ORIGINS`, read per request |
| 9 | `TrailingSlashRedirectMiddleware` | `308` from `/v1/…/` and `/anthropic/…/` to the [path without the slash](public-path-table.md#the-trailing-slash-interaction) |
| 10 | `RequestBodyLimitMiddleware` | `413` over the body limit |
| 11 | `RequestBodyUnicodeMiddleware` | `400` for a lone surrogate |

The body limit, `REQUEST_MAX_BODY_MB` (default 32 MiB), is checked on
`Content-Length` and as bytes arrive. Batch uploads use `BATCH_MAX_BODY_MB`;
`/v1/rag/` and `/admin/` get 1 MiB; `/auth/`, `/user/`, `/internal/`,
`/v1/identity/`, `/v1/auth/` and `/v1/batch_webhook` get 256 KiB, because
FastAPI decodes a body before authentication (the few routes that need a large
body read it after).

A lone surrogate (U+D800 to U+DFFF without its pair, such as a `\ud800`
escape) can't be encoded in UTF-8, so the route would fail when it next stored,
hashed or echoed the text; an escaped pair, as JSON writes an emoji, passes.
The `400` has the path's usual error shape, even on routes that shape their
own, and replaces the `422` (`string_unicode`) that limited fields used to
return: a client that acts on `422` should treat this `400` as a refused body
too. Batch routes and the
alert-history ingest check their own bodies.

Never add a middleware that buffers response bodies: it breaks SSE streaming.

`HTTP_IDLE_TIMEOUT_SECONDS` (default 600; `0` turns it off) closes a connection
silent in both directions that long, even mid-headers, which Uvicorn's
keep-alive misses. Keep it above the request and stream timeouts so a slow
prefill still gets a `504`.

### 2. Authentication and quota

`verify_api_key` (`apps/backend/serving/servers/auth.py`) runs on every
inference endpoint and identifies the caller, in order, as:

1. an agent grant token, a separate credential valid only on inference paths
   (elsewhere `403 insufficient_scope`);
2. an anonymous admin, if `USER_AUTH_ENABLED` is false (it's on by default);
3. an API key, `hyi-<token>`, sent as `Authorization: Bearer …` or
   `X-API-Key` and stored as an HMAC-SHA256 digest keyed by `API_KEY_SECRET`.

Read-only endpoints such as `/v1/models` use `optional_verify_api_key` (a bad
or missing key means anonymous). `verify_api_key` also enforces key budgets
and project and account quotas; every refusal is a `429` from
`apps/backend/serving/quota.py`.

`enforce_user_concurrency` then holds a per-user in-flight slot for the whole
request, reading the body first (concurrency-exempt models use a separate
budget; at most four bodies are read at once per caller). A body with more JSON
values than any request needs gets `413` before decoding (`body_values_problem`
in `apps/backend/serving/protocols/request_limits.py`). Only what is outside
its strings counts, so a prompt's text costs nothing however much punctuation
it holds, and the refusal gives the count. Tool-call arguments are JSON in a
string, which the conversion to a provider's format decodes, so the values in
all of a request's calls are counted the same way once the body is decoded
(`chat_limit_problem`, `messages_limit_problem`). The body is decoded once and
no raw copy is kept (`apps/backend/serving/servers/request_body.py`).

#### What a request keeps while it is served

A streaming or slow request can live for minutes, holding part of its body:

- Chat routes keep the validated request, unknown keys included, and the log
  row built before dispatch (`served_chat_body` in
  `apps/backend/serving/storage/bounded_log.py`).
- `/v1/responses` also keeps its echoed instructions, and the conversation if
  it stores the turn, as positions in the system message joined from the
  instructions and system or developer items (`turn_messages` in
  `apps/backend/serving/protocols/responses_translator.py`). It refuses a
  `metadata` or `truncation` the Responses API doesn't allow with `400`.
- `/v1/messages` keeps the body as sent (native routes forward unknown
  fields) and a log-row copy of its objects and arrays sharing its text and
  numbers. Translated for an OpenAI-style upstream, a multi-block system prompt
  or message is joined into a new string, so that text exists twice.

Options a route may drop (`thinking` and `reasoning_effort` go only to routes
that declare them, `tool_choice` only to routes with tools) are size-bounded,
including a Responses request's `reasoning.effort`, `tool_choice` and
`text.format`. Over a bound is `400`
(`apps/backend/serving/protocols/request_limits.py`):

| Option | Largest size |
| --- | --- |
| `reasoning_effort` | 32 characters |
| Each stop sequence | 1,024 characters |
| `thinking` | 64 Ki characters of JSON |
| `tool_choice` | 64 Ki characters of JSON |
| `response_format` | 1 Mi characters of JSON |

#### The spend ledger

The counter tables (`user_daily_cost`, `api_key_daily_cost`) lag, so the spend
ledger (`apps/backend/serving/spend_ledger.py`) also counts in-flight requests
and unwritten costs. Admission reserves each request's estimated cost until it
ends, refusing only when not even `ESTIMATED_REQUEST_COST_USD` fits and
reserving at most `MAX_RESERVED_REQUEST_COST_USD`. Finished costs reach the
counters in batches, one writer per store, and stay in the ledger until
written.

The estimate is the prompt plus allowed output at the model's prices. Allowed
output is the limit the API forwards (`max_tokens` for Chat Completions and
Messages, `max_output_tokens` for Responses), else the model's output limit.
Auto models are estimated at the dearest model the tier may serve the caller,
since the tier chooses after admission. Batch requests are estimated the same
way.

A cost the counters refuse, such as an overflow, is logged as
`cost_counter_write_refused` and alerts an operator to reconcile it. One request
adds at most $1,000; more is capped and logged as `cost_above_request_ceiling`.

The ledger is per process, so limits don't span workers; production runs one.
Shared spend mode (off by default) keeps reservations in PostgreSQL; see
[Shared accounting](../operator/accounting.md#shared-accounting).

#### Billing a stream that is cut off

A stream cut off by the client or a timeout is billed the upstream's reported
usage or an estimate marked `metadata.usage_estimated`. A request the upstream
fails isn't billed.

- The estimate of the prompt counts all of its text: messages, tool calls and
  their results, reasoning, documents and tool definitions. It has no cache
  counts, so all of it is priced as uncached input.
- A cut-off Gemini stream is billed the last usage its frames reported,
  thinking included, and at least an estimate of the relayed output; without
  frame usage it's estimated, without its thinking.
- A Claude stream reports the size of its prompt as it starts. Cut off after
  that, it's billed that prompt, with cache reads and writes at their own
  prices, and an estimate of the output.
- The estimate includes `<think>` blocks the `think_block` processor withheld
  from the client, here and for finished streams with no reported usage. A
  route uses that processor when its `processor` names it or, by default,
  when its upstream model name contains `minimax`.

#### Reasoning the stream doesn't show

The estimate misses Anthropic thinking (omitted, summarized or redacted) and
reasoning on an OpenAI-compatible route that has the upstream reason but
streams no reasoning text before its answer; the upstream reports it only in
the final usage. A route has the upstream reason when its outgoing body,
`extra_body` included, has a `reasoning_effort` other than `none`, a
`reasoning` object not turned off by `"enabled": false` or `"effort": "none"`
(`"exclude": true` only hides it), or a `thinking` object whose `type` isn't
`disabled`. Any control turning reasoning on wins; with none, the route's
[`hides_reasoning`](../operator/adding-models.md#route-configuration) decides.

If such a stream is cut off after some output (an answer, a tool call even if
only its name, or a thinking summary) but before the final usage, it's billed
at least a floor: the smaller of the output cap and
`HIDDEN_REASONING_TOKENS_PER_SECOND` times the seconds since the outbound
limiter granted the attempt a slot, rounded up.

- The cap is the `max_tokens` the adapter sent (on OpenAI-compatible routes,
  the larger of it and `max_completion_tokens`), else the route's
  `max_output_length`. The native `/v1/messages` passthrough forwards the
  client's `max_tokens` unchanged; other routes clamp it to
  `max_output_length`. Chat Completions reads a client's
  `max_completion_tokens` as `max_tokens`, the smaller of the two. Client
  fields the gateway doesn't forward, such as `max_output_tokens` on Chat
  Completions, don't count.
- When the floor beats the estimate, `metadata.usage_output_floor` records it
  and `metadata.usage_output_floor_bound` says which bound set it
  (`output_cap` or `decode_time`).
- Only the attempt whose answer the client read counts: a fallback starts
  afresh, a RouteWise hedged stream is billed for the leg it relayed, and an
  attempt with no recorded send time is floored at its cap.
- The rate is **Fastest hidden reasoning** (**Admin → Settings → Routing**,
  **Advanced settings**), one value for every route, applied within about ten
  seconds. The default, 2,000 tokens a second, errs high: hosted models that
  hide reasoning measure under about 1,000 per stream. Keep it at or above
  your fastest such route, or that route is underbilled.

The floor is the price of stopping the upstream when the client leaves: at the
default, stopping three seconds in bills at least 6,000 output tokens, or the
cap if less. To stop cheaply, stop early or send a smaller `max_tokens`.

There's no floor if the stream relayed nothing generated, the gateway saw the
reasoning as text, or it can't see reasoning (an OpenAI-compatible route
reasoning with no control in its body and no `hides_reasoning`, or one
streaming a reasoning summary as text). The floor assumes the upstream counts
reasoning within the cap, as Anthropic does; otherwise reasoning past it goes
unbilled. Any thinking block counts as hidden, so Anthropic-format providers
streaming full thinking are floored too.

#### Streams that run to their end

A finished stream is billed its final usage or, without one, the adapter's
estimate of the visible text. So a route to a provider that hides reasoning
needs `include_usage_in_stream: true`. The `deepseek`, `zai`, `kimi`,
`minimax`, `vllm` and `sglang` kinds ask by default, OpenRouter always does,
generic OpenAI-compatible routes don't. The catalog refuses a `hides_reasoning`
route without stream usage, and so does Admin's route editor when adding or
moving one (it keeps the flag, not `include_usage_in_stream`).

### 3. Model gate

Before any provider call, `model_access_denial`
(`apps/backend/serving/model_access.py`) returns one "model not found" `404`
if the model isn't in the route table, is unpublished, needs a role the caller
lacks, was disabled for the user, or is outside the caller's key, project, user
tags or inference grant, so callers can't probe by comparing `403` and `404`.

### 4. Router selection

Each request checks out the model's current `PublishedModelBundle` from
`LiveRoutingTable` (`apps/backend/serving/routing_runtime/`) under a
reference-counted lease. When a bundle is compiled, `ModelRouterRegistry`
(`apps/backend/routing/model_router_registry.py`) builds its router from
`router` (default: `default_router` in `ROUTING_POLICY`) and `router_params`.
The `fixed` router keeps its own `route_table`: it skips routes with weight
`0` (including admin-disabled providers), routes that can't take the request's
media and open circuits, then draws by weight, avoiding endpoints busy with
prefill. A 5-minute per-caller affinity keeps a conversation on the endpoint
holding its prefix cache. Admins can pin a request with
`X-Route-Pin: <provider-or-endpoint-id>` through the bundle's `route_table`;
pinned requests never fall back. See
[How `FixedRouter` picks an endpoint](../operator/routing.md#how-fixedrouter-picks-an-endpoint).

### 5. Dispatch, fallback, and the circuit breaker

Execution, streaming, retries, and `RoutingObservation` feedback stay bound to
the request's leased bundle and its `EndpointBinding` leaf. Live Admin or sync
updates publish a new bundle for subsequent requests while in-flight requests
finish on their leased version; retired routers and adapters drain and close
only after their active leases drop to zero. Success adds an internal
`_routing` block (provider, base URL, `endpoint_id`). On failure the router
tries the model's other routes in order, recording each in `failed_attempts`;
if all fail, the client gets the *primary* error.

Each `endpoint_id` has a circuit breaker
(`apps/backend/routing/endpoint_health.py`). Client errors don't trip it except
408 and 429 (overload) and 401 and 407 (the gateway's credential was rejected).
Thresholds and the per-caller rule:
[Endpoint health and circuit breaking](../operator/routing.md#endpoint-health-and-circuit-breaking).

### 6. Logging

`CompletionsLogger` (`apps/backend/serving/servers/routers/completions_logging.py`)
writes the `api_logs` row in the background and returns a `RoutingObservation`,
which learning routers use to update their cost model.

## The routing engine in detail

Diagrams are in
[Router types and execution boundaries](routing-internals.md#router-types-and-execution-boundaries).

### Routers and strategies

| Module in `apps/backend/routing/strategies/` | What it is |
| --- | --- |
| `fixed.py` | `fixed`: weighted-random selection with fallback (`FixedRouter` in `apps/backend/routing/routers.py`) |
| `routewise.py` | `routewise`: a cost-aware router learning from `RoutingObservation` feedback (`apps/backend/routing/routewise/`) |
| `nimbus.py` | `NimbusRouter` checks local admission and routes overflow to the cloud using Fixed or RouteWise (`apps/backend/routing/nimbus.py`) |
| `weight.py` | Not a per-model router: `FixedRatioStrategy` splits weight between local and remote endpoint groups for `RoutingManager` |

Set a model's `router` to `fixed`, `routewise`, or `nimbus`. The registry
rejects unknown router names. Each strategy's params model sets
`extra="forbid"` to reject unknown keys in `router_params`. See
[Adding a routing strategy](routing-internals.md#adding-a-routing-strategy).

### Two layers of "strategy"

One kind rewrites weights for the deployment; the other picks one model's
router.

```text
routing config          default_router: fixed
   │                    (+ local_deployment / remote_deployment pools)
   ▼
RoutingManager ──uses──▶ FixedRatioStrategy      → rewrites per-adapter WEIGHTS
   (routing/manager.py)  (strategies/weight.py)    for models whose endpoints
                                                   appear in those pools

model registry          router: fixed | routewise | nimbus
   │                    router_params: {...}
   ▼
ModelRouterRegistry ──▶ build_router()           → chooses WHICH ROUTER runs
   (model_router_registry.py)                      for one model's requests
```

`RoutingManager` rewrites weights from the policy's local/remote split once at
startup, only when `default_router` is `fixed`. With a database, selection uses
catalog weights plus Admin overrides, so the rewrite has no effect. See
[Routes excluded from selection](../operator/routing.md#routes-excluded-from-selection).

### Execution and composition

Every router runs its chosen endpoint through a thin wrapper called a leaf.
`HybridRouter`, an experimental composition, splits a model's routes into local
and cloud pools when `router_params.hybrid_composition: true`. See
[Hybrid composition](routing-internals.md#hybrid-composition).

### `provider` versus `endpoint_id`

`provider` is a route label, by default the adapter kind, used by
`api_logs.provider`, per-provider dashboards and the admin disable switch. A
route may override it but not borrow another adapter kind's label.

`endpoint_id`, `{model_id}:{location}`, keys latency profiles, availability
and circuit state. `localhost`, `127.0.0.1`, `0.0.0.0` and
`host.docker.internal` give `local-<port>` (or `local`); other hosts are named
from the kind or hostname, such as `<model>:openrouter-api`. Don't infer
ownership from it: a gateway-owned LAN server gets `<name>-api`, and an
admin-supplied `route_id` is used as written.

## Adapters

An adapter handles one provider's URL, headers, key or key pool, request and
response translation, usage, and errors. `_make_adapter` in
`apps/backend/serving/servers/registry.py` builds them from the model registry,
trying factories from [backend extensions](backend-extensions.md) first.

| Module | Class | Covers |
| --- | --- | --- |
| `openai_compat.py` | `OpenAICompatAdapter` | Every OpenAI-compatible service, including local vLLM, SGLang and Ollama, which have no adapter of their own |
| `openrouter.py` | `OpenRouterAdapter` | OpenRouter; see [OpenRouter routes](../operator/adding-models.md#openrouter-routes) |
| `opencode_go.py` | `OpenCodeGoAdapter` | OpenCode Go; see [OpenCode Go routes](../operator/adding-models.md#opencode-go-routes) |
| `anthropic.py` | `AnthropicAdapter` | The Anthropic Messages API directly |
| `claude.py` | `ClaudeAdapter` | Claude served through Google Vertex |
| `gemini.py` | `GeminiAdapter` | The Gemini API |

An `api_keys:` list gives a route a key pool. On 429, 401, 402, 403, 408, 425,
a 5xx or a timeout the request moves to the next key, muting the failed key for
20 seconds only when no untried key is left. A 402 or 403 may be about the
request, so it mutes the key for that caller alone until a second caller has met
one there. Errors such as 400 and 422 aren't rotated. A completion is never
re-sent to the same key, which would bill it twice.

### Streaming timeouts

These clocks, innermost first, catch an upstream that goes silent with the
socket open before an outer proxy drops every stream on the endpoint:

| Setting | Default | Covers |
|---|---|---|
| `STREAM_IDLE_TIMEOUT_SECONDS` | 180s | Gap between two data-bearing SSE frames, after the first |
| `STREAM_MAX_IDLE_S` | 240s | Same gap on `/v1/messages`, counted in *forwarded* frames |
| `STREAM_MAX_FIRST_FRAME_IDLE_S` | 300s | First frame on `/v1/messages`; never less than `STREAM_MAX_IDLE_S` |
| `STREAM_FIRST_BYTE_TIMEOUT_SECONDS` | unset | Connect to first frame, i.e. prefill |
| `STREAM_REQUEST_TIMEOUT_SECONDS` | 3600s | The whole streaming response |

Prefill has its own budget, since a 1M-token prompt can take minutes. `0` turns
off the first-byte or inter-chunk clock. `/v1/messages` is looser because a
buffered XML tool call can hold back a frame for over a minute. An expired
inter-chunk budget raises `UpstreamStreamIdleError`, which counts against the
endpoint's circuit rather than ending the stream with a fake `[DONE]`.

## Configuration

Application documents are validated JSON in `app_config`: `MODEL_CATALOG`,
`ROUTING_POLICY`, `ALERT_RULES`, `SITE_CONFIGURATION`, `SITE_BRANDING` and
`SSO_PROVIDERS`. No YAML is read at runtime, and a fresh gateway serves no
models until configured. Documents reference secret settings as `${NAME}`.
Admin route edits apply across processes without a restart, with in-flight
requests keeping their router and feedback; catalog, routing-policy and
alert-rule changes need a restart. See
[Configuration](../operator/configuration.md) and the
{download}`accepted design <../agents/specs/2026-11-08-database-only-configuration.md>`.

## Storage

`apps/backend/serving/storage/base.py` defines `OperationalStore` (accounts,
API keys, roles, quotas, admin-managed providers and routes, runtime settings)
and `LogStore` (the request log), implemented on Postgres in
`postgres_operational.py` and `postgres_log.py`. `CachedOperationalStore`
caches the operational store, which authentication reads on every request. The
schema comes only from `apps/backend/migrations/`; a deploy applies them before
restarting the backend, which won't start on a database they haven't reached
([Database](../operator/database.md)).

`DatabasePools` in `pools.py` opens and closes both PostgreSQL pools and
checks the erasure fence at startup. Authentication and budget checks use
the request pool. Routes that run SQL directly can use `get_db_pool` for
the general pool. Use `get_log_store` for request logs.

Useful `api_logs` columns: `request_id`, `model_id`, `provider`,
`served_model_id`, `served_endpoint_id`, `ttft_ms`, `latency_ms`, token
counts, `cost_usd` (billed) and `upstream_cost_usd` (upstream-reported).

`served_model_id` and `served_endpoint_id` name what answered. `model_id` is
the model the row is billed under, not always the name the client sent: auto
models, the Anthropic names `/v1/messages` resolves and its small-call reroute
replace it. The name sent is
`COALESCE(metadata->'auto'->>'requested', metadata->>'alias_input', model_id)`.

With `DB_ENABLED=false` the gateway reads documents from environment values and
routes without request logging or accounts, as in stage 1 of the
[Quickstart](../operator/router-tutorial.md).

## Observability

There's no Prometheus exporter. The gateway reports through:

- Structured logs, one per request (`apps/backend/serving/utils/logging.py`),
  with health probes and OpenInfra's once-a-second reporter snapshots shown
  only at `LOG_LEVEL=DEBUG` (a refused snapshot is still logged); and the
  request log (`api_logs`), which feeds admin dashboards and usage.
- `/health` (200, with `status: "degraded"` when a store is down; 503 only
  when every store is unreachable), `/health/ready` (503 unless everything is
  up) and `/health/deep` (adds per-endpoint availability and circuit state).
  Anonymous callers see only `status`; the three share one store probe for two
  seconds.
- Alerts from `alert_slack()` and `alert_on_transition()`
  (`apps/backend/serving/observability/alerts.py`) to one Slack or WeCom
  webhook set in **Admin → Settings → Alerts**, with thresholds from
  `ALERT_RULES`. Changing the channel needs a restart unless the
  `alerts.runtime`
  [live group](../operator/configuration.md#settings-that-apply-without-a-restart)
  is active. The circuit breaker pages on `circuit_open` and rejected upstream
  credentials, with a per-endpoint cooldown. With a database,
  [alert history](../operator/alert-history.md) records every decision without
  changing what is sent (`ALERT_HISTORY_ENABLED=false` turns it off).

## HTTP surface

| Group | Paths | Auth |
| --- | --- | --- |
| OpenAI-compatible inference | `POST /v1/chat/completions`, `/v1/completions` (text completions, engine routes only: `serving/protocols/text_completions.py`), `/completion`, `/v1/embeddings`, `/v1/responses`; `GET`, `DELETE /v1/responses/{id}` | API key |
| Anthropic-compatible inference | `POST /v1/messages`, `/anthropic/v1/messages`, `…/count_tokens` | API key |
| [Batch inference](../user/batches.md) | `POST`, `GET /v1/batches`; `GET`, `DELETE /v1/batches/{id}`; `POST /v1/batches/{id}/cancel`, `/retry-failed`; `GET /v1/batches/{id}/results`, `/output.jsonl` | API key; creating needs `BATCH_MIN_ROLE` (default `internal`) |
| [Batch files](../user/batches.md#batches-from-a-file) | `POST`, `GET /v1/files`; `GET`, `DELETE /v1/files/{id}`; `GET /v1/files/{id}/content` | API key; uploading needs `BATCH_MIN_ROLE` |
| [Batch webhooks](../user/batches.md#webhooks) | `GET`, `PUT`, `DELETE /v1/batch_webhook`; `GET /v1/batch_webhook/events` | API key; changing needs `BATCH_MIN_ROLE` |
| Model catalog | `GET /v1/models`, `/models`, `/openrouter/models`, `/anthropic/v1/models` | Optional: a key only widens the list |
| Balance probes | `GET /v1/usage`, `/v1/dashboard/billing/subscription`, `/v1/dashboard/billing/usage`, `/v1/dashboard/billing/credit_grants`, `/v1/sub2api/billing`, `/anthropic/user/balance` | API key; works with the quota spent |
| API key description | `GET /v1/key` | API key |
| Health | `GET /health`, `/health/ready`, `/health/deep` | None; upstream addresses for admins only |
| Public routing disclosure | `GET /routing` | None; upstream addresses for admins only |
| Admin | `GET /admin/routing` and the rest of `/admin/*` | Admin |
| Accounts and console APIs | `/auth/*`, `/user/*`, `/site-config` | Mixed |

- `BATCH_ENABLED` off makes every batch, file and webhook route return `404`
  and stops queued requests from starting.
- `GET /routing` lists published routes' provider labels and weights; base
  URLs and probe results need an admin JWT or `ADMIN_TOKEN` as bearer token.
  `GET /admin/routing` adds unpublished routes.
- `/v1/models` uses the Anthropic shape for Anthropic-family clients; `/models`
  and `/openrouter/models` always use the OpenAI shape.
- The balance probes, for new-api, one-api, sub2api and cc-switch, report what
  is left under the tightest of the daily and monthly quotas and the key and
  project budgets (`/anthropic/user/balance`: daily quota only). Remaining is
  `0` exactly when a request would be refused, still with HTTP 200.
- `GET /v1/key` shows the key's project, models, budgets and
  `concurrency.max_in_flight` (`null` when unlimited). A project's keys share
  its cap, so a key can get `429` below its own limit.

## Deployment shape

`deploy/docker/` has `Dockerfile.backend`, `Dockerfile.frontend` (the
console) and `docker-compose.yml`; systemd units are in `deploy/systemd/`.

Console and API share one origin: console route handlers forward `/v1`,
`/anthropic`, `/auth`, `/user`, `/admin` and the published `/internal` paths,
and `apps/frontend/next.config.js` rewrites `/health`, `/site-config`,
`/site-updates`, `/public-stats` and the `/public-openinfra` paths
([the public path table](public-path-table.md)).
The frontend has its own quality gates, separate from the Python `make`
targets.
