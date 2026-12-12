# Adding a New Model

Add a model in **Admin → Routing → Create model**: choose its router, pricing,
context and output limits, input capabilities, required role and first
provider route, then verify the route and save. A required role other than
admin opens the model to other accounts, and so does an id that
`API_KEY_AUTHORIZATION_RESERVED_MODELS` reserves for an application, whose users
reach the model whatever its role. Saving such a model asks you to confirm
first, with a code, your password or a new single sign-on. Route edits apply
across all backend processes without a restart.

A provider with its own protocol needs an adapter first; see
[Writing a Provider Adapter](provider-adapters.md). Local inference servers use
the OpenAI-compatible adapter; **Connect GPU server**, in
**Admin → Routing → Providers**, adds one and the models you choose from it in
one step. See [Adding a New Local Model](add-local-model.md).

Before you open a new model or route to users, go through the
[Checklist for a new model](#checklist-for-a-new-model). The gateway's own
checks show only that a route answers, not that its answers are right.

## Where your model registry lives

The model registry is the `MODEL_CATALOG` JSON setting in PostgreSQL, edited in
**Admin → Routing → Models**. Edit it for aliases or other metadata that
**Create model** does not offer. No model file is read, and a fresh gateway has
no models.

What each route accepts, its context length, max output, image input and tool
calling, is edited on the route in **Admin → Routing → Routes** and applies
without a restart; the catalog holds only the defaults (see
[Routing tab](configuration.md#routing-tab)).

Store credentials, browser session cookies included, as secret settings and
reference them as `${NAME}`; the catalog refuses inline credentials, which it
recognizes by the key they sit under. A catalog change is marked
**Restart required** and applies after `make restart s=backend`. A minimal
entry is in [The model registry](configuration.md#the-model-registry), and every
field is in the [Configuration Reference](#configuration-reference).

## Checklist for a new model

Follow this list when you add a model, or a route to a model that users
already call. The gateway checks little of it for you. **Verify** in Admin sends
a one-token request and passes any reply that is not an error,
`make smoke MODEL=<id>` checks only that a reply arrives, and nothing compares a declared limit or
capability with what the upstream does. A model whose fields are wrong still
loads and still answers, so you check each item below yourself.

The list is written for chat models. For a model with `model_type: embedding`,
skip the reasoning, tool and output-quality items and the window and
output-limit tests. Check instead that a request returns a vector of the
expected length and that different inputs give different vectors. An embedding
model tries its routes in order and does not read `X-Route-Pin`, so test each
route as the only route of a separate admin-only model.

### Before you test

- **Work on a test deployment first** if you have one.
- **Keep the model admin-only.** Set `required_role: admin` until every item
  passes. **Create model** and **Connect GPU server** start a model as
  admin-only, but a catalog entry
  without `required_role` is open to `pro` accounts at once, or to `free`
  accounts when it has no price and only local engine routes.
- **Test under an id that no application reserves.** An id listed in
  `API_KEY_AUTHORIZATION_RESERVED_MODELS` reaches that application's users
  whatever its role, and no other caller, an admin included, can reach it to
  test.
- **Apply each change before you test it.** Edits in
  **Admin → Routing → Routes** apply live, among them a route's context, output
  limit, image input, tool support and reasoning-effort map. Any other
  `MODEL_CATALOG` change applies only after a backend restart, which can cut
  requests in flight, so group those edits and restart before each round of
  tests.
- **Test one route at a time.** Fallback hides a dead route. Send
  `X-Route-Pin` with the route's endpoint id to `/v1/chat/completions` or
  `/v1/responses`, using an admin key. The gateway ignores the header from
  other keys without saying so, and `/v1/messages` does not read it. A route at
  weight `0` or disabled cannot be pinned. In the playground, an admin can
  choose the route and see which one answered.
- **Keep a new route away from users until it passes.** A route added in
  **Admin → Routing → Routes**, or by **Connect GPU server** under a model ID
  that already exists, to a model users already call joins the weighted draw as
  soon as it is saved, and a route added in the catalog joins at the next
  restart. Test its upstream first on a separate admin-only model. A route that
  serves the same checkpoint on the same engine as a validated route needs only
  the window test
  under [Context and output limits](#context-and-output-limits) and the
  [Output quality](#output-quality) checks.

### If you run the server

- **Serve complete weights.** Check that every shard in the index is present,
  with sizes or hashes that match the source.
- **Pin the engine image** by digest and test on that exact image. A newer
  engine can fail to load a model that an older one served.
- **Start it with the flags the model card names,** the reasoning parser and
  the tool-call parser among them. Without the parsers, reasoning and tool calls
  come back as text in the answer.
- **Watch the first start** until the server reports ready, and read its
  warnings. Afterwards, make sure no failed instance still holds GPUs.
- **Restart after changing flags.** Engine flags are fixed when an instance
  starts. Confirm the running instance has the new flags before you test.
- **Match the names.** `provider_model_id` must equal the name the server
  serves, its `--served-model-name` on vLLM or SGLang or the model tag on
  Ollama. Compare it with the list the server's `/v1/models` returns.
- **Match the kind.** Set the route's `kind` to the engine you started,
  `vllm`, `sglang` or `ollama`, and keep `openai_compat` for a server that is
  none of these. On `vllm` and `sglang` the kind asks for stream usage, and on
  `vllm` it also turns on vLLM's structured outputs. A provider added in the
  dashboard, by **Connect GPU server** or **Add provider**, is always
  `openai_compat`, so its routes get neither. To have them, declare the route
  in the model catalog with the engine's kind.
- **Guard remote code.** A model that needs `--trust-remote-code` runs code from
  its checkpoint. Keep its weights where only administrators can write, at a
  pinned revision.

### Context and output limits

- **Declare both limits.** Set each route's context and output limit yourself
  in **Routes**, or set the catalog's `context_length` and `max_output_length`,
  the defaults a route starts from. Left out everywhere, they become 8,192 and
  4,096 without a warning, and a request that sets no output limit is sent
  none, so it can run until the window is full. **Create model** and a route's
  edit form refuse an output limit larger than the context, and the catalog
  JSON does not, so check it there yourself.
- **Use the model's full context.** Start from the window the model supports
  natively, `max_position_embeddings` in its config or the longer window its
  card documents with rope scaling. Declare less only when the server cannot
  hold it.
- **On a server you run, make the KV cache hold the full window.** Read the KV
  cache size in tokens from the server's startup log or its `/metrics`, where
  vLLM puts it in the `kv_cache_size_tokens` label of `vllm:cache_config_info`
  and SGLang reports `sglang:max_total_num_tokens`. It must hold at least one
  request of the full window. If it cannot, give the cache more room before you
  shorten the window, with a larger GPU memory share, an FP8 KV cache,
  offloading or more GPUs. After a switch to an FP8 KV cache, run the
  [Output quality](#output-quality) checks on it. Write down how many
  full-length requests the cache holds.
- **Declare the window the upstream accepts.** On a server you run, the
  route's context must equal the window the server was started with, `--max-model-len`
  on vLLM, `--context-length` on SGLang or `num_ctx` on Ollama, even when the
  card documents a longer one. On a hosted route, use the window the provider
  documents for its endpoint. The gateway never reads the upstream's window. A
  larger value advertises prompts the upstream refuses, and the router then
  skips fallback routes that could have served them. It also makes the gateway
  send the output limit with a request whose prompt leaves the real window no
  room for it, and the upstream then refuses that request with a `400`.
- **Test the window.** Send a prompt just under the declared window, with one
  fact hidden in the middle and a question about it at the end, and check the
  answer. Stream it and time the first token. By default the gateway answers
  `504` to a request that is not streamed and has not finished within 120
  seconds, set by `REQUEST_TIMEOUT_SECONDS`, and a streamed `/v1/messages`
  request waits 300 seconds for its first frame. Then send a prompt just over
  the window and expect a clean `400`. Ollama cuts long input to `num_ctx`
  instead of refusing it, so on Ollama only the hidden fact shows the problem.
- **Give the real output limit.** Set `max_output_length` to what the model can
  generate, with room for its reasoning as well as the answer. Clients of
  `/v1/messages`, Claude Code among them, always send `max_tokens`, so a small
  limit cuts their answers short. On an OpenAI-compatible route whose context
  and output limits are both declared, a chat request that sets neither
  `max_tokens` nor `max_completion_tokens` is sent `max_tokens` equal to the
  output limit, so a model caught in a loop stops there instead of filling its
  window. The gateway sends none, as it does on a route with undeclared limits,
  when the prompt, estimated with a margin, leaves the window too little room
  for the whole limit, and when the prompt holds audio, video or a file. A
  route whose `extra_body` sets either field sends that one instead. An
  upstream that refuses `max_tokens` and takes only `max_completion_tokens`
  needs `max_completion_tokens` in the route's `extra_body`. Send one request
  at the highest level the model takes, as you find under
  [Reasoning levels](#reasoning-levels), with a realistic `max_tokens`, and
  check that `finish_reason` is not `length`.

### Output quality

- **Read the answers.** Send about twenty questions with known answers, such as
  multiplications and short facts, at temperature 0, and read every reply.
  Different prompts must give different, sensible answers. A broken deployment
  repeats one token, misreads the prompt or gets trivial facts wrong, and it
  still answers with HTTP `200`.
- **Compare with a reference.** A model can be weak without being broken. When
  answers are wrong, ask the same questions of a reference, such as the same
  weights at another precision or on another engine, or a hosted copy. Accept a
  weak model only when it matches the reference, and record the comparison.
- **Treat a quantized checkpoint as unproven.** Find out which engine and
  version it was validated on, and prefer that engine. Read the server's
  startup log for quantization and KV-scale warnings. If accuracy is poor, try
  another quantization before tuning engine flags.
- **Check where each part of the reply lands.** The answer belongs in `content`
  and the reasoning in `reasoning_content`. No `<think>` tags, template tokens
  or tool-call markup may be left in `content`. Check this streamed and not
  streamed, and over a conversation of several turns. On a server you run, its
  reasoning and tool-call parsers fix this. On another route, set `processor`.
  `think_block` removes `<think>` blocks with the reasoning in them, so the reply
  then carries no `reasoning_content`.

### Reasoning levels

- **Let the levels through.** Put `reasoning_effort` in `supported_params` and
  list the levels in `reasoning_efforts`, or give the route a
  `reasoning_effort_map`. Without the parameter or a map, the gateway drops the
  client's level without an error. On a route without a map, `/v1/messages`
  also drops any level that `reasoning_efforts` does not list, so when the model
  has no list, such a route passes no level from a Messages client.
- **Probe every route at every level.** Pin each route in turn and send the
  standard levels `none`, `minimal`, `low`, `medium`, `high`, `xhigh` and
  `max`, a made-up level, and no level at all, through `/v1/chat/completions`,
  which passes every level on while the route has no map. For each, record
  whether it is accepted and how much reasoning comes back, as the median of a
  few samples of a question that needs some thought.
- **Publish what every route takes.** `/v1/models` lists a level only if every
  route of the model takes it. Set `reasoning_efforts` to the levels that worked
  on every route. On `/v1/chat/completions` and `/v1/responses` the gateway does
  not enforce that list, and other values still reach the upstream. To refuse
  them, or when a server's level names differ from the public ones, use a route
  `reasoning_effort_map`. The map should include `medium`, OpenAI's default
  level, and `high`, which Claude Code sends when its user chose nothing.
- **Write down what `none` and no level do.** Some servers turn reasoning off
  for `none`, and others keep the model's default reasoning. A request with no
  level gets the server's default, which can be either, unless the route's
  `extra_body` sets the level or switches thinking.
- **Switch reasoning with `reasoning_effort`.** Some engines ignore `thinking`.
  A route whose `extra_body` turns thinking off belongs to a model that lists no
  levels, because every route without a map delivers the model's
  `reasoning_efforts`.

See [Reasoning effort in the model listings](#reasoning-effort-in-the-model-listings)
and [Mapping reasoning-effort levels on a route](#mapping-reasoning-effort-levels-on-a-route).

### Tools, images and parameters

- **Tools.** Turn on tool support on each route in **Routes** while the model
  is still admin-only, and check that a tool call works on every route,
  streamed and not. The reply must carry `tool_calls` whose arguments parse as
  JSON, with `finish_reason` `tool_calls`, and a following turn with the tool's
  result must get a sensible answer. Turn it off again on every route if any
  route fails. With tool support off, OpenAI-compatible routes drop tools
  silently and the model answers without them.
- **Images.** Turn on image input on each route while the model is
  admin-only, and keep it only if the model describes a known test image
  correctly, sent once as a `data:` URL and once as an `https` link. If you
  list `image` in the catalog's `input_modalities` instead, check the spelling,
  because the catalog accepts any word.
- **Structured output.** Turn on `supports_structured_output` while the model
  is admin-only, and test `json_object` and `json_schema`. On a request that is
  not streamed, the gateway takes the JSON out of a fenced or wrapped reply and
  asks again up to two times when the reply does not match, so the client cannot
  see a failure. Read `structured_output` in the request's `api_logs` metadata,
  and keep the setting only if every request shows one attempt.
- **Other parameters.** `temperature`, `top_p`, `max_tokens` and `stop` are
  forwarded whatever `supported_params` says, with `max_tokens` cut to
  `max_output_length`. Chat Completions also takes `max_completion_tokens`,
  OpenAI's newer name for `max_tokens`, and forwards the smaller of the two as
  `max_tokens`. On an OpenAI-compatible route, `seed`, `top_k`, `min_p`,
  the penalties, `logprobs` with `top_logprobs`, `reasoning_effort` and
  `thinking` reach the upstream only when `supported_params` names them, and are
  dropped silently otherwise. A route with a `reasoning_effort_map` is the
  exception for `reasoning_effort`, which it forwards whatever `supported_params`
  says, and it refuses a level it does not map with a `400`. Name only what the upstream honors, and test it,
  for example that `logprobs` come back. A server setting that clients cannot
  send, such as a chat-template switch, goes in `extra_body`.
- **Routes that differ.** A route's edit form in **Routes** sets its own
  context, output limit, image input, tool support and reasoning-effort map,
  higher or lower than the catalog's defaults. In the catalog itself, those
  defaults and `supported_params` apply to all the model's routes, and a route
  can narrow only its own `input_modalities`. `supported_params` cannot differ
  between routes, so every route must honor the parameters it names.

### Every route

- **Check which route answered.** Read `served_endpoint_id` in `api_logs`, or
  the playground's routing badge. Give routes of the same kind distinct
  provider labels, so the dashboard shows them as separate rows.
- **Start a route from a working one.** Copy a working route of the same kind,
  change only what differs, and compare the two before you save.
- **Mark optional routes.** Set `optional: true` on a route whose key may be
  missing, so a missing key drops that route and not the whole model.
- **Remove dead routes.** Remove or disable a route that answers `410` because
  the upstream retired the model, or that never connects. A route that answers
  `401` or `403` more often has a wrong key, so check its key first.
- **Respect provider limits.** Some plans allow one request at a time. Test
  such a route one request at a time, and note the limit.

### Price, usage and access

- **Set real prices.** The gateway bills catalog prices, never the upstream's,
  so a zero price charges callers nothing. If the provider charges more for
  long prompts, use that rate.
- **Set `required_role` yourself.** A zero price alone does not set the tier. A
  model without `required_role` is open to `free` accounts when it has no price
  and every route is `vllm`, `sglang` or `ollama` with a base URL written out as
  `localhost`, `127.0.0.1`, `0.0.0.0` or `host.docker.internal`. A `${VAR}` URL
  counts as remote, and every other model is open to `pro` accounts.
- **Ask for stream usage.** Without the upstream's final usage, the gateway
  estimates a finished stream's counts from its visible text, so cached and
  reasoning tokens go unmeasured. `include_usage_in_stream` is on by default
  for `deepseek`, `zai`, `kimi`, `minimax`, `vllm` and `sglang`, and OpenRouter
  always asks. On another kind, stream one request straight to the upstream
  with `stream_options: {"include_usage": true}`, and if its last chunk carries
  usage, set `include_usage_in_stream: true` on the route in the model catalog.
  The route editor cannot set it.
  The `api_logs` row cannot show this, because it marks an estimate only for a
  request cut off before its end.
- **Set `quantization`** to the real format. Left out, the listing shows
  `bf16`.
- **Name the model, not the machine.** The id and display name describe the
  model only, never a host, cluster or machine.
- **Check names against the others.** Compare each id and alias with every
  existing id and alias. Two models that claim one alias only log a warning,
  and an alias equal to another model's id logs nothing. Either way the name
  serves whichever model loads last. Avoid `auto` and `auto-*`, because a name
  that matches an [auto model](routing.md#auto-models) tier turns auto mode off
  at the next start.

### Opening the model

- **Read the result.** After the restart, check the backend log for
  `Registered N routes` and for any warning that names the model, because a
  skipped model leaves that line in place. Then read the model's entry in
  `/v1/models` with an admin key: context, output limit, `reasoning`, tools and
  modalities. The listing shows the smallest context and output limit over the
  model's routes. It shows tools when any route has them and takes modalities
  from the first route, so check those two on each route.
- **Test as a user.** Right after you widen `required_role`, send one request
  per declared feature through the public API, with a key of that role. Narrow
  the role again if any of them fails.
- **Record what you tested.** Put the server's launch command and engine
  version, the test results and the date in the pull request or in your
  deployment's notes.

## Removing a model

Delete the model's last route in **Admin → Routing**. That removes the model
from `MODEL_CATALOG`: it stops serving at once, other processes drop it at
their next refresh, and the next start does not register it. Its required role
goes with it, so Admin asks you to confirm first, with a code, your password or
a new single sign-on; `ADMIN_TOKEN` cannot. Deleting a route while others
remain only hides that route until you **Restore** it.

## Verify it through the gateway

```bash
make doctor
make smoke MODEL=your-model-id
```

Set `GATEWAY_API_KEY` first when authentication is on. The smoke test uses the
real inference path and quota; check streaming separately if clients need it.

Both commands show only that the model answers. A reply that is wrong, empty or
cut short passes them, so go through the
[Checklist for a new model](#checklist-for-a-new-model) as well.

## Configuration Reference

### Model fields

A route in the catalog can set its own `base_url`, `api_key`,
`provider_model_id`, `input_modalities`, pricing fields, `processor` and
`priority_scheduling`, and its `extra_body` and `route_metadata` are merged over
the model's. `admission` is read only on a route, and on a route `provider` is
only a dashboard label. Every other field here is read only on the model, and a
value a route sets for it is ignored without an error. A route also takes
route-only fields, such as those in [Route configuration](#route-configuration).
To give one route its own window, output limit, image input or tool support,
set them on the route in **Admin → Routing → Routes**.

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `id` | string | required | The name clients send |
| `name` | string | `id` | Display name |
| `provider` | string | required | Adapter kind, and the default `route[].kind`. On a route, `provider` is only a dashboard label |
| `base_url` | string | required here or on every route | API base URL |
| `api_key` | string | | API key, as a `${NAME}` reference |
| `provider_model_id` | string | `id` | Model name sent upstream |
| `model_type` | string | `chat` | `chat` or `embedding` (alias `type`). Embedding models skip the weighted router and try their routes in order |
| `aliases` | list[string] | | Other names for the model |
| `quantization` | string | `bf16` | Quantization format |
| `input_modalities` | list[string] | `["text"]` | `text`, `image` |
| `output_modalities` | list[string] | `["text"]` | `text` |
| `context_length` | int | 8192 | Context window. Declare it with `max_output_length`: only a route that declares both sends its output limit with a request that sets none |
| `max_output_length` | int | 4096 | `max_tokens`, or on Chat Completions the smaller of it and `max_completion_tokens`, is clamped to it, except on the native Anthropic `/v1/messages` passthrough, which forwards it unchanged. Declared together with `context_length`, it is also sent as `max_tokens` on an OpenAI-compatible route with a chat request that sets no limit, when the prompt leaves room for it in the window ([Context and output limits](#context-and-output-limits)); at its default it is never sent. A stream cut off after reasoning it did not show is billed at least the `max_tokens` sent, or this limit for a request sent without one, unless the time the upstream ran bounds it lower ([Authentication and quota](architecture.md#2-authentication-and-quota)), so give a reasoning model its real limit |
| `supports_tools` | bool | false | Function calling |
| `supports_structured_output` | bool | false | JSON mode |
| `supported_params` | list[string] | `temperature`, `top_p`, `max_tokens` | Optional parameters forwarded upstream, such as `seed` or `logprobs`. `temperature`, `top_p`, `max_tokens` and `stop` are forwarded whatever this list says |
| `reasoning_efforts` | list[string] | | Values `reasoning_effort` accepts; read only when `supported_params` includes `reasoning_effort`. No default, because models differ. See [Reasoning effort in the model listings](#reasoning-effort-in-the-model-listings) |
| `on_demand` | bool | false | Loaded on demand on shared GPUs. Shown in `/v1/models`; RouteWise's latency prober skips it |
| `processor` | string | auto | Output processor for `OpenAICompatAdapter`: `default`, `glm`, `qwen_coder` or `think_block`. `think_block`, the default when the model name sent upstream contains `minimax`, removes `<think>` blocks from the answer; their text is still billed as output |
| `extra_body` | dict | | Fields merged into OpenAI-compatible request bodies; core fields and client parameters win. A reasoning control here (`reasoning_effort`, `reasoning`, `thinking`) counts as asking the upstream to reason when a cut-off stream is billed ([Authentication and quota](architecture.md#2-authentication-and-quota)) |
| `priority_scheduling` | bool | false | Normally set per route; see [Prioritizing decode on an sglang route](add-local-model.md#prioritizing-decode-on-an-sglang-route) |
| `admission` | string | | Which admission process answers at this endpoint in the engine's place. `"nimbus"`: a Nimbus router in admission-only mode beside the engine; its 409 with a `nimbus` object in the body is read as a decline, a request that reached no engine, and not as an upstream error. Route-level only |
| `route_metadata` | dict | | Free-form metadata for routing strategies |
| `pricing` | dict | zeros | `prompt`, `completion`, `input_cache_reads` and `input_cache_writes` per 1M tokens; `request` per request; `image` per image |
| `pricing_currency` | string | `USD` | `USD` or `CNY`, for `pricing` and `pricing_schedule`; see [Accounting Currency](accounting.md) |
| `pricing_schedule` | dict | | Price windows by time of day; see [Calendar-aware prices](#calendar-aware-prices) |
| `pricing_source` | dict | | Follow a provider's published prices; see [Automatic DeepSeek prices](#automatic-deepseek-prices). `null` on a route keeps that route's own prices |

A request is charged its route's `pricing`, one price for each kind of token
whatever the request asks for: `input_cache_writes` is the price of a
five-minute cache write, and no price depends on the prompt's length. On a
route served by the native Anthropic adapter, the gateway refuses what
Anthropic bills above these prices, such as a one-hour cache or fast mode (see
[What the Gateway Refuses](claude-code-setup.md#what-the-gateway-refuses)). A
request to a provider that bills long prompts at a higher rate is still charged
at these prices: give such a model the prices of its long-prompt rate, or a
long prompt costs the operator more than the gateway charges for it.

A model also takes `route` (below), `router` and `router_params` (see
[Choosing a router per model](routing.md#choosing-a-router-per-model)), and
`required_role`, the lowest user role that can see and call the model.

Without `required_role`, a model defaults to `free` only if it has no price and
every route is a `sglang`, `vllm` or `ollama` engine on `localhost`,
`127.0.0.1`, `0.0.0.0` or `host.docker.internal`. Every other model defaults to
`pro`, because a zero price does not prove the upstream is free: an
`openai_compat` route on localhost can forward to a paid API, and a `${VAR}` URL
cannot be classified. Set `required_role` to choose another tier.
`admin_only: true` is an older way to write `required_role: admin`; an explicit
`required_role` replaces it, except that `required_role: free` with
`admin_only: true` stays admin-only.

### Reasoning effort in the model listings

`/v1/models` lists the `reasoning_effort` values each model accepts, so a
client can offer only those. The OpenAI shape carries
`reasoning: {"supported_efforts": [...]}`. The Anthropic shape (an
`anthropic-version` header, or `/anthropic/v1/models`) carries
`capabilities.effort`: `supported`, plus one `{"supported": true|false}` for
each of `low`, `medium`, `high`, `xhigh` and `max`.

A value is listed only when every route of the model delivers it. A route
delivers:

1. the keys of its `reasoning_effort_map`;
2. otherwise, on the OpenAI-compatible adapter (OpenRouter included) with
   `reasoning_effort` in `supported_params`, its `reasoning_efforts`;
3. otherwise the levels of a matching [deployment preset](#deployment-presets);
4. otherwise nothing, if `supported_params` leaves `reasoning_effort` out; the
   model is then listed with no values (`supported: false`).

No effort information is listed (`reasoning: null`) when a route's adapter does
not forward the parameter (`anthropic`, `claude`, `gemini`) or names
`reasoning_effort` without a valid `reasoning_efforts` list. Auto models list
none.

### Mapping reasoning-effort levels on a route

When the level clients send differs from the value a server takes, declare the
translation with `reasoning_effort_map` on the route. Each key is a public level
(what clients send as `reasoning_effort`, `reasoning.effort` on Responses or
`output_config.effort` on Messages, and what `/v1/models` lists). Each value is
what this server receives as `reasoning_effort`.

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

On that route:

- Only the keys are accepted, in their order (`low`, `high`, `max` above). Any
  other level, including a switch such as `none`, is refused with `400` before
  anything is sent.
- The level is translated once, by the route that serves the request. A retry
  or fallback starts again from the client's level.
- The route forwards `reasoning_effort` whatever `supported_params` says, and
  ignores `reasoning_efforts`.
- A request without a level sends none, and the gateway adds no default. Claude
  Code, for one, sends `output_config.effort: high` when its user chose nothing.

The map is allowed only on a route, and only on an OpenAI-compatible kind; on
`anthropic`, `claude` or `gemini` it is a configuration error. Keys and values
are up to 32 letters, digits, `_`, `.` or `-`. Admins can set a route's map in
the console; see [Routing tab](configuration.md#routing-tab).

### Deployment presets

A trusted backend extension can register a verified mapping with
`register_reasoning_effort_preset` (from
`serving.config.reasoning_effort_presets`) in its `register()` hook. A preset
names the upstream provider, adapter kind, exact upstream model ID and base URL
it was tested against, plus a display label and an `effort_map`. It applies only
to that exact target. The provider is the route's real upstream, not its
dashboard label; for an OpenRouter pin, use provider `openrouter` and kind
`openrouter[<pin>]`. Admin overrides, route maps and a route's own effort
declarations take precedence over a preset.

## Automatic DeepSeek prices

To follow DeepSeek's published prices, set the official model as the pricing
source. It works for any route, self-hosted ones included. It needs PostgreSQL,
cannot be combined with `pricing_schedule`, and supports `deepseek-flash` and
`deepseek-v4-pro`.

```json
{
  "pricing_source": {
    "provider": "deepseek",
    "model": "deepseek-flash"
  }
}
```

Every five minutes the gateway reads DeepSeek's
[English price page](https://api-docs.deepseek.com/quick_start/pricing/) (USD
accounting) or [Chinese price page](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)
(CNY accounting), and Chinese public holidays for this year and next from
[holiday-cn](https://github.com/NateScarlet/holiday-cn), a third-party dataset.
No API key is sent to either. Peak windows are resolved in UTC and switch
locally at their boundaries. Workers reload the stored prices every ten
seconds, and each request keeps the prices it started with.

A failed fetch or parse keeps the last validated prices and is logged. A first
start needs stored prices or a successful fetch. An unrecognized page or
calendar never turns into zero prices or an empty holiday list. The parser
accepts DeepSeek's weekday schedule only while its UTC peak windows stay within
one Chinese calendar day.

### Calendar-aware prices

`pricing_schedule` sets prices by UTC time. Before `effective_at`, `pricing`
applies. After it, each window's `pricing` applies inside its half-open
`[start, end)` range and `default` applies outside. `weekdays` (ISO numbers,
1 = Monday) and `excluded_dates` (`YYYY-MM-DD`) limit the UTC dates that use
windows; other dates use `default` all day, and an overnight window checks the
current UTC date. You maintain these holidays and prices yourself. A request
keeps the prices selected at its start, even if its stream crosses a boundary.

For example, higher prices on weekday mornings, except on a listed holiday:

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

Routes give one model several endpoints and split its traffic by weight:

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

A route takes the model fields that [Model fields](#model-fields) allows on a
route, plus:

| Field | Type | Description |
|-------|------|-------------|
| `kind` | string | Adapter kind ([below](#supported-adapter-kinds)); defaults to the model's `provider` |
| `weight` | float | Share of traffic (default 1.0). `0` keeps the route configured but unused, even as a fallback |
| `api_keys` | list[string] | A key pool instead of `api_key` (not both). The pool counts as one endpoint, so put separate resources on separate routes |
| `embeddings_path` | string | Embeddings path under `base_url`; see [Custom embeddings paths](#custom-embeddings-paths) |
| `optional` | bool | Skip only this route, with a warning, when a `${VAR}` key, `base_url` or `embeddings_path` is unset or blank |
| `provider`, `provider_display_name` | string | Dashboard label and display name; they do not select an adapter. See [Naming a route in the dashboard](add-local-model.md#naming-a-route-in-the-dashboard) |
| `provider_type` | string | RouteWise cost category: `on_demand`, `quota` or `concurrency` |
| `deployment_type` | string | Admission class: `self_hosted` (an engine you run, also on a LAN) or `provider_api` (provider-key concurrency, even through a loopback proxy). When omitted in the model catalog, boot infers `self_hosted` for loopback and Docker-host addresses and `provider_api` otherwise. See [Outbound concurrency](routing.md#outbound-concurrency) |
| `include_usage_in_stream` | bool | Ask an OpenAI-compatible upstream for a final usage chunk, so cached, tool-call and reasoning tokens are measured, not estimated. On by default for `deepseek`, `zai`, `kimi`, `minimax`, `vllm` and `sglang`. Turn it on for a route to an upstream that hides its reasoning: without usage, a finished stream is billed for its visible text alone, and a route marked `hides_reasoning` is refused. Set `false` for an endpoint that rejects unknown fields. Route-only, and must be a real boolean. OpenRouter always asks for usage |
| `hides_reasoning` | bool | The upstream reasons without being asked and streams none of its reasoning, as some hosted reasoning models do by default. Every request to the route then counts as asking for reasoning unless its body turns reasoning off, so a stream cut off after an answer with no reasoning text before it is billed a floor for the reasoning ([Authentication and quota](architecture.md#2-authentication-and-quota)). The route must ask for stream usage (`include_usage_in_stream`; on a kind a backend extension serves, only the route's own `true` counts), or the catalog refuses it: a stream that runs to its end would be billed for its visible text alone. Give the route an accurate `max_output_length`: the floor falls back to it when a request is sent without `max_tokens`. A client's reasoning-off control disarms the floor wherever the route passes it on: a `reasoning_effort` of `none` (when `supported_params` names it, or the route's effort map sends `none` for a level) or a `thinking` object of `type` `disabled` (when `supported_params` names it). Pass neither on to a model that reasons regardless of them. Default `false`. Route-only, must be a real boolean, and only on an OpenAI-compatible kind or `openrouter`: `anthropic`, `claude` and `gemini` read their reasoning from the stream. Admin keeps it when it copies the route's settings for a new route of the model, refuses to add or move a route that would then ask for no stream usage, and does not apply such a saved route at start: declare it in the catalog |
| `routewise_pool`, `quota_pool`, `concurrency_pool`, `quota_source`, `quota`, `concurrency` | | RouteWise pool and budget metadata |
| `reasoning_effort_map` | dict | Route-only; see [Mapping reasoning-effort levels on a route](#mapping-reasoning-effort-levels-on-a-route) |

Without `provider:`, a route's dashboard label is its `kind`, so two routes of
the same kind share one row.

### Custom embeddings paths

A base URL ending in `/v1` gets `/embeddings`, and any other base gets
`/v1/embeddings` (trailing slashes are removed first). For a gateway with
another prefix, set `embeddings_path` on the route:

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

This route then calls `https://gateway.example/api/v2/embeddings`; its
fallbacks are unaffected. `null` or `""` keeps the default. The field is
route-only, and Admin refuses a whitespace-only value, a non-string or a `..`
segment. A `${VAR}` value must resolve to a non-blank path: if it does not, the
catalog registers no models, unless the route is `optional: true`, in which
case only that route is skipped.

### Supported adapter kinds

Every kind marked OpenAI-compat uses `OpenAICompatAdapter`, with the provider's
profile applied.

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
| `openrouter` | Custom | OpenRouter; `openrouter[<slug>]` pins one upstream. See [OpenRouter routes](#openrouter-routes) |
| `gemini` | Custom | Google Gemini API |
| `claude` | Custom | Anthropic Claude via Google Vertex |
| `anthropic` | Custom | Anthropic Messages API directly |

Any other kind needs a [backend extension](backend-extensions.md) that
registers it. Otherwise Admin refuses the catalog: the kind "names no adapter
kind this gateway has".

### Weights across routes

Traffic splits by the catalog weights, and Admin can override a weight per
endpoint without editing the catalog. On a gateway without a database, the
routing policy can also shift weights between local and remote routes. See
[Routing](routing.md).

## OpenRouter routes

Add the OpenRouter key in **Admin → Routing → Providers** (the keys are below
the provider list), then create the model and its OpenRouter route in **Admin → Routing**.
`config/examples/models.openrouter.json` is an example catalog to import into
`MODEL_CATALOG`, including a local model with an OpenRouter fallback. Add the
keys it references as secret settings first, and check its model ids and
prices for your account: the gateway bills from catalog prices.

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

`provider_model_id` is OpenRouter's name for the model, independent of the `id`
your clients use. With `kind: openrouter`, OpenRouter picks the upstream
provider. To pin one, use `kind: openrouter[<slug>]`, for example
`openrouter[deepinfra]`: requests then carry
`provider: {order: [<slug>], allow_fallbacks: false}`. A slug matches
`[A-Za-z0-9_.-]+`, optionally in `/`-separated segments (`deepinfra/turbo`);
OpenRouter lists them at <https://openrouter.ai/docs/features/provider-routing>.
Each pin gets its own `endpoint_id` and circuit breaker, while `api_logs.provider`
records `openrouter` for all of them.

An unpinned route created in Admin can set `openrouter_sort` to `price`,
`throughput` or `latency`, sent as `provider: {sort: <policy>}`. A pin takes
precedence.

`OpenRouterAdapter` also sends:

- `X-Title` and `HTTP-Referer`, from `SITE_NAME` and `SITE_PUBLIC_BASE_URL` (or
  `SITE_CONFIGURATION`). OpenRouter credits leaderboard placement and free-tier
  limits to that site. Without a public address no `HTTP-Referer` is sent, and
  without a name `X-Title` is `HybridInference`.
- `usage: {include: true}`, plus `stream_options: {include_usage: true}` when
  streaming, so OpenRouter reports each request's cost. It is stored as
  `upstream_cost_usd`, beside `cost_usd`, which is what the caller pays at
  catalog prices.

Errors follow the normal fallback and
[circuit breaker](routing.md#endpoint-health-and-circuit-breaking) rules. 401 (a
rejected OpenRouter key) and 407 (an egress proxy) count against the circuit and
page. 402 and 403 do not count by themselves, but on an `api_keys:` pool they
rotate and then mute the key, so an account out of credit soon has no usable key
and the circuit opens. 403 does not page, because providers also use it to
refuse single requests. If every OpenRouter request returns 401, the gateway's
key is wrong: check it in **Admin → Routing → Providers**.

## Troubleshooting

### Model not appearing in `/v1/models`

- At startup the backend logs `Registered N routes from the database route
  catalog`, or an error when the catalog is empty or was refused
  (`The model catalog (MODEL_CATALOG in Admin > Routing > Models) was not
  registered: …`).
- A route whose `${VAR}` key or `base_url` is unset drops its model, and the log
  names the model and the variable. Mark the route `optional: true` to drop only
  that route.
- Check the model's required role, and for an Admin Routing model, whether its
  route is verified and applied.
- An alias claimed by two models resolves to the one loaded last, with a
  warning in the log.

### Authentication failures

- A `401` from the gateway means your gateway API key is missing or invalid.
- A `401` from the upstream usually means a wrong upstream key. Chat logs it as
  `upstream_auth_misconfig`; embeddings log `Embedding request failed for
  model=...`. Some gateways also answer 401 for an unknown path, so check the URL
  and `embeddings_path` first.
- Only a whole value of the form `${NAME}` is expanded, and only in `base_url`,
  `api_key`, `api_keys`, `provider_model_id` and a route's `embeddings_path`.

For a runnable gateway from first request to local server, see the
[Quickstart](router-tutorial.md).
