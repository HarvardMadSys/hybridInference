# Adding a New Model

Most models start in **Admin → Routing → Create model**: choose the router,
pricing, limits, input capabilities, required role and first provider route,
verify the route and save. A provider with its own protocol needs an
[adapter](../developer/provider-adapters.md) first, and a local server is
quicker through **Connect GPU server**
([Adding a New Local Model](add-local-model.md)). Before users can call a new
model or route, work through the
[Checklist for a new model](#checklist-for-a-new-model).

## Where your model registry lives

Models live in the `MODEL_CATALOG` setting, edited in
**Admin → Routing → Models** ([The model registry](configuration.md#the-model-registry)
shows a minimal entry). A fresh gateway has none. Use the catalog for aliases
and other metadata **Create model** doesn't offer.

A catalog change applies after `make restart s=backend`. A route's context,
output limit, image input, tool support and reasoning-effort map, edited in
**Admin → Routing → Routes**, apply live in every gateway process; the catalog
only sets their defaults ([Routing tab](configuration.md#routing-tab)).
Reference credentials, browser session cookies included, as `${NAME}` secret
settings: the catalog refuses inline ones.

## Checklist for a new model

Run it for every new model, and for every new route on a model users already
call. **Verify** in Admin and `make smoke MODEL=<id>` only prove that a reply
arrives, and nothing checks declared limits or capabilities against the
upstream, so a misconfigured model still loads and answers.

For a `model_type: embedding` model, skip the reasoning, tool, output-quality
and window items. Check instead that vectors have the expected length and
differ between inputs. Test each route as the only route of a separate
admin-only model, because embedding models try routes in order and ignore
`X-Route-Pin`.

For a `model_type: completion` model, skip the reasoning items and the tool,
image and structured-output tests. Run the other checks through
`/v1/completions` with prompts to continue, such as `The capital of France is`,
and check that `/v1/chat/completions` answers `400`.

### Before you test

- Use a test deployment if you have one.
- Keep `required_role: admin` until every item passes. **Create model** and
  **Connect GPU server** start models that way; a catalog entry without
  `required_role` is open at once ([defaults](#model-fields)).
- Use an id that `API_KEY_AUTHORIZATION_RESERVED_MODELS` doesn't reserve. A
  reserved id reaches that application's users regardless of role, so they could
  call the model before it passes.
- Batch catalog edits and restart once per round of tests. Only route edits in
  **Routes** apply live, and a restart can cut requests in flight.
- Test one route at a time, because fallback hides a dead route. With an admin
  key, send `X-Route-Pin: <endpoint id>` to `/v1/chat/completions` or
  `/v1/responses`, or pick the route in the playground. Other keys and
  `/v1/messages` ignore the header, and disabled or weight-`0` routes can't be
  pinned.
- Test a new route's upstream on a separate admin-only model first. On a
  model users call, a route joins the weighted draw when it's saved in
  **Routes** or by **Connect GPU server**, or at the next restart if added in
  the catalog. A route serving an already-validated checkpoint on the same
  engine needs only the window test and the [Output quality](#output-quality)
  checks.

### If you run the server

- Serve complete weights: every shard in the index, with sizes or hashes
  matching the source.
- Pin the engine image by digest. A newer engine can fail to load a model an
  older one served.
- Start with the flags the model card names, including the reasoning and
  tool-call parsers, or reasoning and tool calls arrive as plain text.
- Watch the first start until it reports ready, read the warnings, and check
  that no failed instance still holds GPUs.
- Flags are fixed at start: restart after changing them, and confirm the
  running instance has them.
- Set `provider_model_id` to the served name (`--served-model-name`, or the
  Ollama tag) as the server's `/v1/models` lists it.
- Set `kind` to the engine: `vllm`, `sglang` or `ollama`, else
  `openai_compat`. `vllm` and `sglang` request stream usage, and `vllm` turns
  on structured outputs. Providers added in the dashboard (**Connect GPU
  server**, **Add provider**) are always `openai_compat`; declare the route in
  the catalog to get these.
- A model that needs `--trust-remote-code` runs code from its checkpoint. Keep
  its weights at a pinned revision where only administrators can write.

### Context and output limits

- Declare both limits, per route in **Routes** or as the catalog's
  `context_length` and `max_output_length`. Unset, they silently become 8,192
  and 4,096, and a request that sets no output limit is sent none, so it can
  run until the window is full. Unlike the forms, the catalog JSON accepts an
  output limit above the context.
- Declare the window the upstream accepts, because the gateway never reads it.
  On your server that's the window it started with (`--max-model-len` on vLLM,
  `--context-length` on SGLang, `num_ctx` on Ollama), even if the card
  documents more; on a hosted route, the provider's documented window for that
  endpoint. Too large, and clients send prompts the upstream refuses while the
  router skips fallbacks that could have served them; the gateway may also
  send an output limit the real window has no room for, which the upstream
  refuses with `400`.
- Aim for the native window: `max_position_embeddings`, or the card's
  rope-scaled window. On your server, check that the KV cache holds at least
  one full-window request (startup log or `/metrics`: the
  `kv_cache_size_tokens` label of `vllm:cache_config_info`, or
  `sglang:max_total_num_tokens`) and record how many it holds. If it's short,
  add GPU memory share, an FP8 KV cache (then redo
  [Output quality](#output-quality)), offloading or GPUs before you shrink the
  window.
- Test the window. Stream a prompt just under it, with a fact hidden in the
  middle and a question about it at the end, and check the answer. Time the
  first token: a non-streamed request gets `504` after 120 seconds
  (`REQUEST_TIMEOUT_SECONDS`), and a streamed `/v1/messages` request waits 300
  seconds for its first frame. A prompt just over the window must get a clean
  `400`. Ollama truncates to `num_ctx` instead, so only the hidden fact shows
  it.
- Set `max_output_length` to what the model can generate, reasoning included:
  `/v1/messages` clients such as Claude Code always send `max_tokens`. A
  request at the highest [reasoning level](#reasoning-levels) with a realistic
  `max_tokens` must not end with `finish_reason` `length`.
- On an OpenAI-compatible route with both limits declared, a chat request that
  sets neither `max_tokens` nor `max_completion_tokens` is sent `max_tokens`
  equal to the output limit, so a model stuck in a loop stops there. No limit
  is sent when the prompt (estimated with a margin) leaves too little room for
  it, or when the prompt holds audio, video or a file. A route whose
  `extra_body` sets either field sends that instead; put
  `max_completion_tokens` there for an upstream that refuses `max_tokens`.

### Output quality

- Ask about twenty known-answer questions (arithmetic, short facts) at
  temperature 0 and read every reply. A broken deployment repeats a token,
  misreads the prompt or gets trivia wrong, all with HTTP `200`.
- If answers are wrong, ask a reference the same questions: the same weights at
  another precision or engine, or a hosted copy. Accept a weak model only if it
  matches, and record the comparison.
- Treat a quantized checkpoint as unproven. Prefer the engine and version it was
  validated on, read the startup log for quantization and KV-scale warnings,
  and try another quantization before tuning engine flags.
- Streamed, non-streamed and over several turns, the answer must be in
  `content` and the reasoning in `reasoning_content`, with no `<think>` tags,
  template tokens or tool-call markup left in `content`. The server's parsers
  fix this; on other routes, set `processor`. `think_block` deletes the
  reasoning, so those replies have no `reasoning_content`.

### Reasoning levels

- Let levels through: list `reasoning_effort` in `supported_params` and the
  levels in `reasoning_efforts`, or give the route a `reasoning_effort_map`.
  With neither, the level is silently dropped. On a route without a map,
  `/v1/messages` also drops levels `reasoning_efforts` doesn't list, except
  `xhigh`: when every route that may serve the request lists `high`, it sends
  `high` and records both levels in the `api_logs` metadata.
- Pin each route and send `none`, `minimal`, `low`, `medium`, `high`, `xhigh`,
  `max`, a made-up level and no level through `/v1/chat/completions`, which
  passes any level on while the route has no map. Record which are accepted and
  the median reasoning length over a few samples of a question that needs
  thought.
- In the default mode, set `reasoning_efforts` to the levels every route accepted; `/v1/models`
  lists only those. `/v1/chat/completions` and `/v1/responses` don't enforce
  the list, so to refuse other levels or rename them, use a
  `reasoning_effort_map` that includes `medium` (OpenAI's default) and `high`
  (what Claude Code sends when its user chose nothing).
- Record what `none` and no level do. Servers differ, and a request without a
  level gets the server's default unless the route's `extra_body` sets one.
- Switch reasoning with `reasoning_effort`, because some engines ignore
  `thinking`. A route whose `extra_body` turns thinking off belongs on a model
  that lists no levels, since every route without a map must deliver the
  model's `reasoning_efforts`.

### Tools, images and parameters

Test each of these while the model is still admin-only:

- Tool support, on every route in **Routes**. Streamed and not, the reply needs
  `tool_calls` with JSON-parsable arguments and `finish_reason` `tool_calls`,
  and the next turn with the tool's result needs a sensible answer. If any
  route fails, turn tools off on all of them; OpenAI-compatible routes then
  silently drop tools.
- Image input, on every route. Keep it only if the model describes a known
  image sent both as a `data:` URL and as an `https` link. In the catalog's
  `input_modalities`, check the spelling of `image`: any word is accepted.
- `supports_structured_output`, with `json_object` and `json_schema`. On
  non-streamed requests the gateway extracts JSON from wrapped replies and
  retries up to twice, hiding failures, so keep it only if `structured_output`
  in the `api_logs` metadata shows one attempt for every request.

`temperature`, `top_p`, `max_tokens` (capped at `max_output_length`) and `stop`
are always forwarded. Chat Completions also takes `max_completion_tokens`,
OpenAI's newer name for `max_tokens`, and forwards the smaller of the two as
`max_tokens`. On OpenAI-compatible routes, `seed`, `top_k`, `min_p`,
the penalties, `logprobs` with `top_logprobs` or vLLM's `logprob_token_ids`,
`reasoning_effort`, `thinking` and `parallel_tool_calls` (with `tools`) are
forwarded only when `supported_params` lists them, except that a route with a
[map](#mapping-reasoning-effort-levels-on-a-route) always forwards
`reasoning_effort`. Unlike the others, `logprob_token_ids` is never dropped. A
Chat Completions request that carries it gets a 400 unless the model lists it
and every route that may serve the request is OpenAI-compatible, because a reply
without the ids still carries logprobs that the client would take for the ones
it asked for. `supported_params` covers all of a model's routes (a route
can narrow only its own `input_modalities`), so list only what every route
honors, and test it, for example that `logprobs` come back. Server settings
clients can't send, such as a chat-template switch, go in `extra_body`.

### Every route

- Confirm which route answered with `served_endpoint_id` in `api_logs` or the
  playground's routing badge, and give same-kind routes distinct `provider`
  labels so the dashboard separates them.
- Copy a working route of the same kind, change only what differs, and compare
  the two before you save.
- Mark a route whose key may be missing `optional: true`, so a missing key drops
  the route instead of the model.
- Remove or disable routes that never connect or return `410` (model retired).
  On `401` or `403`, check the key first.
- Test routes on one-request-at-a-time plans one request at a time, and note
  the limit.

### Price, usage and access

- Set real prices, using a provider's long-prompt rate if it has one: the
  gateway bills catalog prices, never the upstream's
  ([billing](#model-fields)).
- Set `required_role` explicitly. A zero price doesn't decide the tier
  ([defaults](#model-fields)).
- Make sure the route asks for stream usage. Without it, the gateway estimates
  a finished stream from its visible text and misses cached and reasoning
  tokens, and `api_logs` doesn't flag the estimate. A non-streaming reply
  without usage is estimated the same way.
  `include_usage_in_stream` is on for `deepseek`, `zai`, `kimi`, `minimax`,
  `vllm` and `sglang`, and OpenRouter always asks. For any other kind, stream
  one request straight to the upstream with
  `stream_options: {"include_usage": true}`; if the last chunk has usage, set
  `include_usage_in_stream: true` on the route in the catalog (the route
  editor can't).
- Set `quantization`, or the listing shows `bf16`.
- Name the model, never a host, cluster or machine.
- Check ids and aliases against every existing one. A clash serves whichever
  model loads last, with only a warning in the log. Avoid `auto` and `auto-*`: a name
  matching an [auto model](routing.md#auto-models) tier turns auto mode off at
  the next start.

### Opening the model

- After the restart, look in the gateway log for `Registered N routes` and any
  warning about the model; the line appears even when a model is skipped. Read
  the model's `/v1/models` entry with an admin key. It shows the smallest
  context and output limit across routes, tools if any route has them, and
  modalities from the first route, so check tools and modalities per route.
- Admin asks you to confirm, with a code, your password or a fresh single
  sign-on, any save that opens a model to other accounts: a required role
  other than admin, or an id `API_KEY_AUTHORIZATION_RESERVED_MODELS` reserves
  for an application. Right after you widen `required_role`, send one request
  per declared feature with a key of that role, and narrow it again if any
  fails.
- Record the launch command, engine version, test results and date in the pull
  request or your deployment's notes.

## Removing a model

For a model with [managed Nimbus engines](routing.md#managing-nimbus-in-admin),
stop each process in **Admin → Routing → Routes**, wait for **Stopped**
and remove the local engines first.

Delete the model's last route in **Admin → Routing**. The model leaves
`MODEL_CATALOG`, stops serving at once, drops out of other processes at their
next refresh and isn't registered at the next start. Admin asks you to confirm
with a code, your password or a fresh single sign-on; `ADMIN_TOKEN` can't.

When other routes remain, deleting a catalog route stops traffic to it and
hides it from both the route list and **Add provider**. The gateway still
reserves its IDs. The console cannot undo this deletion. For a temporary
pause, use **Disable** and then **Enable**. Runtime-added routes are deleted
permanently and can be added again.

## Verify it through the gateway

```bash
make doctor
make smoke MODEL=your-model-id
```

Set `GATEWAY_API_KEY` first if authentication is on. The smoke test uses the
real inference path and quota. Check streaming separately if your clients
stream. Both commands pass wrong, empty or truncated replies, so they don't
replace the [Checklist for a new model](#checklist-for-a-new-model).

## Configuration Reference

### Model fields

A route in the catalog can override `base_url`, `api_key`,
`provider_model_id`, `input_modalities`, the pricing fields, `processor` and
`priority_scheduling`, and merges its `extra_body` and `route_metadata` over
the model's. It ignores other model fields without an error. Route-only fields
are in [Route configuration](#route-configuration).

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `id` | string | required | The name clients send |
| `name` | string | `id` | Display name |
| `provider` | string | required | Adapter kind, and the default `route[].kind`. On a route, only a dashboard label |
| `base_url` | string | required here or on every route | API base URL |
| `api_key` | string | | API key, as a `${NAME}` reference |
| `provider_model_id` | string | `id` | Model name sent upstream |
| `model_type` | string | `chat` | `chat`, `completion` or `embedding` (alias `type`). A `completion` model, such as a base model, has no chat template. It's served on `/v1/completions` only, which needs a `vllm` or `sglang` route without `admission`. Chat Completions, Responses and Messages requests for it are refused with `400`, batched or not. Embedding models skip the weighted router and try their routes in order, until one serves the request or rejects its input (`400` or `422`) |
| `aliases` | list[string] | | Other names for the model |
| `quantization` | string | `bf16` | Quantization format |
| `input_modalities` | list[string] | `["text"]` | `text`, `image` |
| `output_modalities` | list[string] | `["text"]` | `text` |
| `context_length` | int | 8192 | Context window. Only a route that declares both this and `max_output_length` sends its output limit with a request that sets none |
| `max_output_length` | int | 4096 | `max_tokens` (on Chat Completions, the smaller of it and `max_completion_tokens`) is clamped to it, except on the native Anthropic `/v1/messages` passthrough. Declared with `context_length`, it's also sent as `max_tokens` when a chat request sets none and the prompt leaves room ([Context and output limits](#context-and-output-limits)); left at its default, it's never sent. A stream cut off after hidden reasoning is billed at least the `max_tokens` sent, or this limit if none was sent, unless the upstream's run time bounds it lower ([Authentication and quota](../developer/architecture.md#2-authentication-and-quota)), so give reasoning models their real limit |
| `supports_tools` | bool | false | Function calling |
| `supports_structured_output` | bool | false | JSON mode |
| `supported_params` | list[string] | `temperature`, `top_p`, `max_tokens` | Optional parameters forwarded upstream, such as `seed` or `logprobs`. `temperature`, `top_p`, `max_tokens` and `stop` are always forwarded |
| `reasoning_efforts` | list[string] | | Values `reasoning_effort` accepts; read only when `supported_params` includes `reasoning_effort`. No default. See [Reasoning effort in the model listings](#reasoning-effort-in-the-model-listings) |
| `on_demand` | bool | false | Loaded on demand on shared GPUs. Shown in `/v1/models`; RouteWise's latency prober skips it |
| `processor` | string | auto | `OpenAICompatAdapter` output processor: `default`, `glm`, `qwen_coder`, `think_block` or `reasoning_extract`. `think_block`, the default when the upstream model name contains `minimax`, removes `<think>` blocks from the answer; their text is still billed. `reasoning_extract` moves them to `reasoning_content` |
| `extra_body` | dict | | Merged into OpenAI-compatible request bodies; core fields and client parameters win. A reasoning control here (`reasoning_effort`, `reasoning`, `thinking`) counts as asking for reasoning when a cut-off stream is billed ([Authentication and quota](../developer/architecture.md#2-authentication-and-quota)) |
| `priority_scheduling` | bool | false | Normally per route; see [Prioritizing decode on an sglang route](add-local-model.md#prioritizing-decode-on-an-sglang-route) |
| `admission` | string | | Route-only. Set `"nimbus"` to require a lease before sending a request directly to SGLang. Set `base_url` to SGLang's `/v1` endpoint and supply `admission_lease_socket`. See [Nimbus admission](routing.md#nimbus-admission) |
| `admission_lease_socket` | string | | Absolute Unix socket path for the Nimbus process managing this engine. Required and only valid with `admission: "nimbus"` |
| `route_metadata` | dict | | Free-form metadata for routing strategies |
| `pricing` | dict | zeros | `prompt`, `completion`, `input_cache_reads` and `input_cache_writes` per 1M tokens. `request` and `image` are shown in the model listings but never charged |
| `pricing_currency` | string | `USD` | `USD` or `CNY`, for `pricing` and `pricing_schedule`; see [Accounting Currency](accounting.md) |
| `pricing_schedule` | dict | | Price windows by time of day; see [Calendar-aware prices](#calendar-aware-prices) |
| `pricing_source` | dict | | Follow a provider's published prices; see [Automatic DeepSeek prices](#automatic-deepseek-prices). `null` on a route keeps that route's own prices |

Token prices are numbers, 0 or more; Admin refuses to save a model with any
other price, because its requests would go uncharged. A cache price that is
absent, `null`, empty or `0` bills those tokens at the `prompt` price.

A request is charged its route's `pricing`: one price per kind of token,
regardless of what the request asks for. `input_cache_writes` is a five-minute
cache write, and no price depends on prompt length. So the native Anthropic
adapter refuses anything Anthropic bills higher, such as a one-hour cache or
fast mode ([What the Gateway Refuses](../user/claude-code-setup.md#what-the-gateway-refuses)),
and an OpenAI-compatible route refuses a one-hour cache marker in a chat
request. A provider that bills long prompts at a higher rate is still charged at
these prices, so enter its long-prompt rate, or long prompts cost you more than
the gateway charges for them.

A model also takes `route` (below), `router` and `router_params`
([Choosing a router per model](routing.md#choosing-a-router-per-model)), and
`required_role`, the lowest role that can see and call it. Without
`required_role`, the default is `free` only for a model with no price whose
routes are all `sglang`, `vllm` or `ollama` with a base URL written as
`localhost`, `127.0.0.1`, `0.0.0.0` or `host.docker.internal`. Everything else
defaults to `pro`: an `openai_compat` route on localhost can forward to a paid
API, and a `${VAR}` URL can't be classified. The older `admin_only: true`
means `required_role: admin`. An explicit `required_role` overrides it, except
that `required_role: free` with `admin_only: true` stays admin-only.

### Reasoning effort in the model listings

`/v1/models` lists the `reasoning_effort` values each model accepts: as
`reasoning: {"supported_efforts": [...]}` in the OpenAI shape, and in the
Anthropic shape (an `anthropic-version` header, or `/anthropic/v1/models`) as
`capabilities.effort` with `supported` plus `{"supported": true|false}` for
each of `low`, `medium`, `high`, `xhigh` and `max`.

By default, the listing contains only levels that every route delivers.
[Strict models](#strict-reasoning-selection) list the union of levels from
enabled interactive routes in first-seen order. A route delivers the following
levels in the default mode.

1. the keys of its `reasoning_effort_map`;
2. otherwise, on the OpenAI-compatible adapter (OpenRouter included) with
   `reasoning_effort` in `supported_params`, its `reasoning_efforts`;
3. otherwise the levels of a matching [deployment preset](#deployment-presets);
4. otherwise nothing, if `supported_params` leaves `reasoning_effort` out; the
   model is then listed with no values (`supported: false`).

There's no effort information at all (`reasoning: null`) when a route's
adapter doesn't forward the parameter (`anthropic`, `claude`, `gemini`), or a
route lists `reasoning_effort` without a valid `reasoning_efforts`. Auto models
list none.

### Mapping reasoning-effort levels on a route

When a server takes different level names from the public ones, map them on
the route. Keys are public levels: what clients send as `reasoning_effort`,
`reasoning.effort` (Responses) or `output_config.effort` (Messages), and what
`/v1/models` lists. Values are what the server receives as `reasoning_effort`.

```json
{
  "id": "example-reasoner",
  "name": "Example reasoner",
  "provider": "vllm",
  "route": [
    {
      "kind": "vllm",
      "base_url": "${EXAMPLE_REASONER_BASE_URL}",
      "reasoning_effort_map": {"low": "high", "high": "xhigh", "max": "max"}
    }
  ]
}
```

- Only the keys are accepted, in their order. Any other level, `none`
  included, gets `400` before anything is sent.
- The serving route translates once; a retry or fallback starts again from the
  client's level.
- The route always forwards `reasoning_effort`, regardless of
  `supported_params`, and ignores `reasoning_efforts`.
- By default, a request without a level leaves the choice to the upstream.
  Claude Code sends `output_config.effort: high` when its user chose nothing.

Maps are route-only and only on OpenAI-compatible kinds (a configuration error
on `anthropic`, `claude` or `gemini`). Keys and values are up to 32 letters,
digits, `_`, `.` or `-`. Admins can also set them in the console
([Routing tab](configuration.md#routing-tab)).

### Strict reasoning selection

Set `strict_reasoning` to `true` on a chat model in `MODEL_CATALOG` to restrict
each request to endpoints that support its level. Leave it off during a rolling
upgrade until all workers support this setting. Every enabled non-lab route
must use an OpenAI-compatible adapter with a map or matching preset.
An optional model field, `default_reasoning_effort`, supplies a public level
when neither the caller nor Auto supplies one. At least one configured non-lab
route must support it. Disabling its last serving route or setting that
route's weight to zero keeps the default configured but removes it from
the available levels. Requests that rely on that default receive 503 until
a route returns. Other supported levels remain available.

For example, a route with `"reasoning_effort_map": {"none":"none","high":"xhigh"}`
accepts Off and High. A second route with only `{"high":"high"}` may serve High
and cannot take an Off request, even after the first route fails. The public
catalog lists both `none` and `high`. A disabled or batch-only lab route
cannot add a choice to this list.

The OpenAI listing includes `reasoning.default_effort` for strict models.
A null value means there is no model default. Playground shows **Auto**
to omit the control and **Off** only when `none` is offered. Off sends
`reasoning_effort: "none"` in Chat, `reasoning.effort: "none"` in Responses,
and `thinking: {"type": "disabled"}` in Messages. Anthropic listings keep
their five effort flags and never include `none` as an effort level.

In Admin, check **Reasoning coverage** before saving a mapping. A single
route has no fallback for that level. A cloud-only level may incur provider
charges. Counts describe configured coverage, independent of current health,
request-specific restrictions and provider quotas.

Declare `none` only after verifying the engine actually disables thinking.
For endpoints with a different switch, set `reasoning_off_mode` on that route
or in its capability override. Removing `none` from an Admin mapping
deactivates the saved switch. Restoring that level reuses the switch.
Chat also recognizes `chat_template_kwargs.thinking=false` and
`chat_template_kwargs.enable_thinking=false` as Off. Conflicting
switches return 400 before dispatch.

| Mode | Upstream control | Nimbus admission |
|---|---|---|
| `effort_none` (default) | `reasoning_effort` with the mapped value of `none` | Yes |
| `template_thinking_false` | `chat_template_kwargs.thinking=false` | Yes |
| `template_enable_thinking_false` | `chat_template_kwargs.enable_thinking=false` | Yes |
| `thinking_disabled` | `thinking.type=disabled` | No |
| `reasoning_disabled` | `reasoning.enabled=false` | No |

A resolved choice replaces conflicting reasoning controls in `extra_body`.
Other template options stay intact. A level and its input modalities must
fit the same endpoint within the caller's routing and batch restrictions.
An unsupported combination returns 400. A temporary outage of the eligible
endpoints returns 503 before streaming starts. A request already sent
upstream retains the existing provider error and stream semantics.
Native budgets and adaptive thinking have no strict effort mapping and
are refused on strict models.

### Deployment presets

A trusted backend extension can register a verified map in its `register()`
hook with `register_reasoning_effort_preset` (from
`serving.config.reasoning_effort_presets`). A preset has a display label and
an `effort_map`, and applies only to the exact upstream provider, adapter kind,
upstream model ID and base URL it was tested on. The provider is the real
upstream, not the dashboard label; an OpenRouter pin is provider `openrouter`
with kind `openrouter[<pin>]`. Admin overrides, route maps and a route's own
effort declarations take precedence.

## Automatic DeepSeek prices

Set the official model as `pricing_source` to follow DeepSeek's published
prices on any route, self-hosted ones included. It needs PostgreSQL, can't be
combined with `pricing_schedule`, and supports `deepseek-flash` and
`deepseek-v4-pro`.

```json
{
  "pricing_source": {
    "provider": "deepseek",
    "model": "deepseek-flash"
  }
}
```

Every five minutes, without sending an API key, the gateway reads DeepSeek's
[English price page](https://api-docs.deepseek.com/quick_start/pricing/) (USD
accounting) or [Chinese price page](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)
(CNY accounting), and this year's and next year's Chinese public holidays from
the third-party [holiday-cn](https://github.com/NateScarlet/holiday-cn).
Peak windows are resolved in UTC and switch locally at their boundaries.
Workers reload stored prices every ten seconds, and a request keeps the prices
it started with.

A failed fetch or parse keeps the last validated prices and logs the failure;
it never produces zero prices or an empty holiday list. A first start needs
stored prices or a successful fetch. The parser accepts DeepSeek's weekday
schedule only while its UTC peak windows stay within one Chinese calendar day.

### Calendar-aware prices

`pricing_schedule` sets prices by UTC time. Before `effective_at`, `pricing`
applies. After it, each window's `pricing` applies inside its half-open
`[start, end)` range and `default` outside. `weekdays` (ISO, 1 = Monday) and
`excluded_dates` (`YYYY-MM-DD`) limit which UTC dates use windows; other dates
use `default` all day, and an overnight window checks the current UTC date. You
maintain the holidays and prices. A request keeps the prices selected at its
start, even if its stream crosses a boundary.

Higher prices on weekday mornings, except on a listed holiday:

```json
{
  "pricing": {
    "prompt": "0.15",
    "completion": "0.60",
    "input_cache_reads": "0.003"
  },
  "pricing_schedule": {
    "effective_at": "2026-10-17T00:00:00Z",
    "timezone": "UTC",
    "weekdays": [
      1,
      2,
      3,
      4,
      5
    ],
    "excluded_dates": [
      "2026-12-25"
    ],
    "default": {
      "prompt": "0.15",
      "completion": "0.60",
      "input_cache_reads": "0.003"
    },
    "windows": [
      {
        "start": "01:00",
        "end": "04:00",
        "pricing": {
          "prompt": "0.30",
          "completion": "1.20",
          "input_cache_reads": "0.006"
        }
      },
      {
        "start": "06:00",
        "end": "10:00",
        "pricing": {
          "prompt": "0.30",
          "completion": "1.20",
          "input_cache_reads": "0.006"
        }
      }
    ]
  }
}
```

## Route configuration

Routes split one model's traffic between endpoints by weight:

```json
{
  "route": [
    {
      "kind": "vllm",
      "weight": 0.7,
      "base_url": "http://localhost:8000",
      "provider_model_id": "/models/local-model"
    },
    {
      "kind": "your_provider",
      "weight": 0.3,
      "base_url": "https://api.provider.example",
      "api_key": "${API_KEY}"
    }
  ]
}
```

Admin can override a weight per endpoint, and on a gateway without a database
the routing policy can shift weights between local and remote routes
([Routing](routing.md)). Besides the overridable [model fields](#model-fields),
a route takes:

| Field | Type | Description |
|-------|------|-------------|
| `kind` | string | Adapter kind ([below](#supported-adapter-kinds)); defaults to the model's `provider` |
| `weight` | float | Share of traffic (default 1.0). `0` keeps the route configured but unused, even as a fallback |
| `api_keys` | list[string] | A key pool instead of `api_key` (not both). The pool counts as one endpoint, so put separate resources on separate routes |
| `embeddings_path` | string | Embeddings path under `base_url`; see [Custom embeddings paths](#custom-embeddings-paths) |
| `optional` | bool | Skip only this route, with a warning, when a `${VAR}` key, `base_url` or `embeddings_path` is unset or blank |
| `provider`, `provider_display_name` | string | Dashboard label and display name; they don't select an adapter. Without `provider` the label is the `kind`, so same-kind routes share one row. See [Naming a route in the dashboard](add-local-model.md#naming-a-route-in-the-dashboard) |
| `provider_type` | string | RouteWise cost category: `on_demand`, `quota` or `concurrency` |
| `deployment_type` | string | Admission class: `self_hosted` (an engine you run, also on a LAN) or `provider_api` (provider-key concurrency, even through a loopback proxy). Nimbus admission routes require explicit `self_hosted`. For other routes that omit the field, boot infers `self_hosted` for loopback and Docker-host addresses and `provider_api` otherwise. See [Outbound concurrency](routing.md#outbound-concurrency) |
| `include_usage_in_stream` | bool | Ask an OpenAI-compatible upstream for a final usage chunk, so cached, tool-call and reasoning tokens are measured instead of estimated from visible text. On by default for `deepseek`, `zai`, `kimi`, `minimax`, `vllm` and `sglang`; OpenRouter always asks. Required for `hides_reasoning`. Set `false` for an endpoint that rejects unknown fields. Route-only, real boolean |
| `hides_reasoning` | bool | The upstream reasons unasked and streams none of it, as some hosted reasoning models do. Every request then counts as asking for reasoning unless its body turns it off, so a stream cut off after an answer with no reasoning text is billed a reasoning floor ([Authentication and quota](../developer/architecture.md#2-authentication-and-quota)). The floor falls back to `max_output_length` when the request has no `max_tokens`, so set that accurately. The catalog refuses the flag unless the route asks for stream usage (on a kind a backend extension serves, only the route's own `include_usage_in_stream: true` counts), since a completed stream would otherwise be billed for visible text alone. A client's reasoning-off control disarms the floor where the route forwards it: `reasoning_effort` `none` (listed in `supported_params`, or sent by the route's map) or `thinking` with `type` `disabled` (listed in `supported_params`); forward neither to a model that reasons regardless. Default `false`. Route-only, real boolean, OpenAI-compatible kinds and `openrouter` only (`anthropic`, `claude` and `gemini` read reasoning from the stream). Admin keeps it when copying the route for a new route of the model, refuses to add or move a route that would then ask for no stream usage, and doesn't apply such a saved route at start: declare it in the catalog |
| `routewise_pool`, `quota_pool`, `concurrency_pool`, `quota_source`, `quota`, `concurrency` | | RouteWise pool and budget metadata |
| `reasoning_effort_map` | dict | Route-only; see [Mapping reasoning-effort levels on a route](#mapping-reasoning-effort-levels-on-a-route) |

### Custom embeddings paths

After trailing slashes are removed, a base URL ending in `/v1` gets
`/embeddings` and any other gets `/v1/embeddings`. For another prefix, set
`embeddings_path` on the route:

```json
{
  "models": [
    {
      "id": "text-embedding-example",
      "name": "Example embeddings",
      "provider": "openai_compat",
      "model_type": "embedding",
      "route": [
        {
          "kind": "openai_compat",
          "base_url": "https://gateway.example/api/v2",
          "api_key": "${EMBEDDING_API_KEY}",
          "embeddings_path": "/embeddings"
        }
      ]
    }
  ]
}
```

This route calls `https://gateway.example/api/v2/embeddings`; its fallbacks
are unaffected, and `null` or `""` keeps the default. The field is route-only.
Admin refuses a whitespace-only value, a non-string or a `..` segment. A
`${VAR}` value that resolves blank skips the model and logs why, unless the
route is `optional: true`, which skips only that route.

### Supported adapter kinds

Kinds marked OpenAI-compat use `OpenAICompatAdapter` with the provider's
profile.

| Kind | Category | Notes |
|------|----------|-------|
| `openai_compat` | OpenAI-compat | Generic OpenAI-compatible endpoint; use when no specific kind fits |
| `staging` | OpenAI-compat | Same as `openai_compat` with its own label, to track a second generic endpoint separately |
| `vllm` | OpenAI-compat | Local vLLM inference server |
| `sglang` | OpenAI-compat | Local SGLang inference server |
| `ollama` | OpenAI-compat | Local or remote Ollama server |
| `chutes` | OpenAI-compat | Chutes.ai hosted inference |
| `featherless` | OpenAI-compat | Featherless.ai hosted inference |
| `cliproxy` | OpenAI-compat | CLI proxy endpoint for OpenAI-compatible models |
| `deepseek` | OpenAI-compat | DeepSeek API (DeepSeek usage profile) |
| `kimi` | OpenAI-compat | Moonshot/Kimi pay-per-token API under `/v1` (Kimi usage profile) |
| `zai` | OpenAI-compat | Z.AI's API under `/api/paas/v4/`; the profile appends `/chat/completions` without another version segment |
| `minimax` | OpenAI-compat | MiniMax API (MiniMax usage profile) |
| `opencode_go` | OpenAI-compat | OpenCode Go, OpenCode's subscription, for your own use only. See [OpenCode Go routes](#opencode-go-routes) |
| `openrouter` | Custom | OpenRouter; `openrouter[<slug>]` pins one upstream. See [OpenRouter routes](#openrouter-routes) |
| `gemini` | Custom | Google Gemini API |
| `claude` | Custom | Anthropic Claude via Google Vertex |
| `anthropic` | Custom | Anthropic Messages API directly |

Any other kind needs a [backend extension](../developer/backend-extensions.md)
that registers it; otherwise Admin refuses the catalog because the kind "names
no adapter kind this gateway has".

## OpenRouter routes

Add the OpenRouter key in **Admin → Routing → Providers** (keys are below the
provider list), then create the model and route in **Admin → Routing**. Or
import `config/examples/models.openrouter.json`, a local model with an
OpenRouter fallback, into `MODEL_CATALOG`: add the keys it references as secret
settings first, and check its model ids and prices for your account, since the
gateway bills catalog prices.

```json
{
  "kind": "openrouter",
  "weight": 1.0,
  "base_url": "https://openrouter.ai/api/v1",
  "api_keys": [
    "${OPENROUTER_API_KEY}"
  ],
  "provider_model_id": "meta-llama/llama-3.3-70b-instruct"
}
```

`provider_model_id` is OpenRouter's model name, independent of your `id`.
OpenRouter picks the upstream unless you pin one with
`kind: openrouter[<slug>]`, such as `openrouter[deepinfra]`, which sends
`provider: {order: [<slug>], allow_fallbacks: false}`. Slugs match
`[A-Za-z0-9_.-]+`, optionally in `/`-separated segments (`deepinfra/turbo`);
OpenRouter lists them at <https://openrouter.ai/docs/features/provider-routing>.
Each pin gets its own `endpoint_id` and circuit breaker, but `api_logs.provider`
records `openrouter` for all. An unpinned route created in Admin can set
`openrouter_sort` to `price`, `throughput` or `latency` (sent as
`provider: {sort: <policy>}`); a pin takes precedence.

`OpenRouterAdapter` also sends:

- `X-Title` and `HTTP-Referer`, from `SITE_NAME` and `SITE_PUBLIC_BASE_URL` (or
  `SITE_CONFIGURATION`), to which OpenRouter credits leaderboard placement and
  free-tier limits. Without a public address there's no `HTTP-Referer`; without
  a name, `X-Title` is `HybridInference`.
- `usage: {include: true}`, plus `stream_options: {include_usage: true}` when
  streaming, so each request's OpenRouter cost is stored as
  `upstream_cost_usd`, next to `cost_usd`, what the caller pays at catalog
  prices.

Errors follow the normal fallback and
[circuit breaker](routing.md#endpoint-health-and-circuit-breaking) rules, except:

- 401 (a rejected key) and 407 (an egress proxy) count against the circuit and
  page. If every request gets 401, fix the key in
  **Admin → Routing → Providers**.
- 402 and 403 don't count against the circuit. Providers also use them to
  refuse a single request, so in an `api_keys:` pool the request tries the other
  keys, and a key is muted for that caller alone until a second caller has been
  refused too. When the account is out of credit, the route answers 429 until a
  mute ends.
- 403 doesn't page, because providers also use it to refuse single requests.

## OpenCode Go routes

[OpenCode Go](https://opencode.ai/docs/go/) is a subscription you call with an
API key. Its [terms](https://opencode.ai/legal/terms-of-service) allow only your
own internal use, not use for a third party or resale. Use it on a gateway you
run for yourself, never on one that serves other people. `required_role: admin`
keeps its models to administrators.

1. Add the key as `OPENCODE_GO_API_KEY` in **Admin → Settings** and run
   `make restart s=backend`. **OpenCode Go** then appears as a provider in
   **Admin → Routing**.
2. In **Create model**, choose it, keep the base URL and set the provider model
   id to one that `https://opencode.ai/inference/go/v1/models` lists.

In `MODEL_CATALOG`, the same route is:

```json
{
  "kind": "opencode_go",
  "base_url": "https://opencode.ai/inference/go/openai/v1",
  "api_key": "${OPENCODE_GO_API_KEY}",
  "provider_model_id": "<model id>"
}
```

The gateway also sends:

- `x-opencode-session`, which Go requires. It stays the same for a whole
  conversation: a digest of the caller and the session the client declared or,
  without one, of the conversation's opening. The client's own session id isn't
  sent.
- `User-Agent: hybridinference/1.0`, because Go asks clients to name
  themselves.

It sends both to any OpenAI-compatible route on `opencode.ai`, so Go also works
as a custom provider added in **Admin → Routing → Providers**. A custom provider
has no quota card.

Go limits usage per 5 hours, week and month. At a limit it refuses requests:
they fall back to the model's other routes, and the circuit alert treats it as a
spent plan. If **Use balance** is on in your OpenCode account, Go charges your
balance instead, and the gateway can't see that.

**Admin → Routing → Providers → Quotas** shows how much of each limit a key has
used and when it resets, read from OpenCode when you open or refresh the page.
These are percentages, so RouteWise can't use them as a quota source.

## Troubleshooting

**Model missing from `/v1/models`.** Check the startup log for
`Registered N routes from the database route catalog`, or for
`The model catalog (MODEL_CATALOG in Admin > Routing > Models) was not
registered: …` if the catalog is empty or refused. A route with an unset
`${VAR}` key or `base_url` drops its whole model, and the log gives both; mark
the route `optional: true` to drop only it. Otherwise check the required role,
and that a route created in Admin Routing is verified and applied.

**An alias serves the wrong model.** Two models claim it, and the last loaded
wins, with a warning in the log.

**`401` from the gateway.** Your gateway API key is missing or invalid.

**`401` from the upstream.** Usually a wrong upstream key, logged as
`upstream_auth_misconfig` (chat) or `Embedding request failed for model=...`.
Some gateways return 401 for an unknown path too, so check the URL and
`embeddings_path` first. Only a whole `${NAME}` value is expanded, and only in
`base_url`, `api_key`, `api_keys`, `provider_model_id` and `embeddings_path`.

To run a gateway yourself, from the first request to a local server, see the
[Quickstart](router-tutorial.md).
