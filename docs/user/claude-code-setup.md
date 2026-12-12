# Claude Code Setup

You can point Claude Code at a HybridInference gateway, so that it uses your
gateway's models and your gateway API key instead of Anthropic's. This page
shows you how to set it up, which models Claude Code will ask for, which
requests the gateway refuses and why, and how to fix the errors you're most
likely to see.

You'll need your gateway's address and an API key; [Calling the
API](api.md) explains where to get both.

## Setup

Add these settings to `~/.claude/settings.json`
(`%USERPROFILE%\.claude\settings.json` on Windows):

```json
{
  "model": "<gateway-model-id>",
  "env": {
    "ANTHROPIC_BASE_URL": "https://your-gateway.example/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "<your-api-key>"
  }
}
```

`/anthropic` is the gateway's Anthropic-compatible surface: Claude Code sends
`/anthropic/v1/messages` and `/anthropic/v1/messages/count_tokens`. The same
endpoints also answer at `/v1/messages`. The `model` setting is optional. It
picks the model Claude Code starts with, and `/model` changes it later.

Which variables your Claude Code version reads, its timeouts, and whether
`settings.json` alone is enough depend on Claude Code, not on the gateway.
Anthropic's [LLM gateway](https://code.claude.com/docs/en/llm-gateway-connect),
[model configuration](https://code.claude.com/docs/en/model-config) and
[installation](https://code.claude.com/docs/en/installation) documentation
covers them.

## Model Families and Aliases

Claude Code asks for models by Anthropic's names. Before the gateway looks a
model up, it translates the names it knows:

| Claude Code sends | The gateway looks up |
|---|---|
| `claude-sonnet-4-6`, `claude-sonnet-4-5`, `claude-3-5-sonnet-latest`, `claude-3-5-sonnet-20241022`, `claude-3-5-sonnet-20240620` | `claude-sonnet-4.6` |
| `claude-opus-4-7`, `claude-3-opus-latest` | `claude-opus-4.7` |
| `claude-opus-4-6`, `claude-3-opus-20240229` | `claude-opus-4.6` |

So a deployment registers the right-hand id (as a model id or an alias), not
the name Claude Code sends; registering `claude-sonnet-4-6` itself gives a 404.
Any other id is looked up as sent. A long-context marker such as
`claude-sonnet-4-6[1m]` is removed first, so never register the bracketed form.
Not every deployment serves these models: `GET /v1/models` shows which ones
yours does.

To choose the model behind each of Claude Code's families, add these to the
same `env` block. Claude Code resolves them itself and sends the resulting id:

```json
{
  "ANTHROPIC_DEFAULT_OPUS_MODEL": "<gateway-model-id>",
  "ANTHROPIC_DEFAULT_SONNET_MODEL": "<gateway-model-id>",
  "ANTHROPIC_DEFAULT_HAIKU_MODEL": "<fast-gateway-model-id>"
}
```

The Haiku model handles Claude Code's smaller background calls, so a fast
model suits it.

## Usage and Verification

Start Claude Code in your project as usual:

```bash
cd your-project
claude
```

Check that it's talking to your gateway: `/status` shows the active model
and gateway, and `/model` switches models. Tool use, file editing and search
work when the gateway model supports tool calls.

These settings change Claude Code's inference on this machine only.

## What the Gateway Refuses

The gateway charges a request for its input, output, cache-read and
cache-write tokens, each at the model's configured price. Anthropic's API can
bill some options beyond those tokens or above those prices, and the gateway
would have no way to charge you for them correctly. So it refuses them.

This applies to a route of kind `anthropic`, the gateway's native Anthropic
adapter. Such a route forwards the request as Claude Code sent it, body and
`anthropic-beta` header included, to Anthropic's API or to the
Anthropic-compatible API at the route's `base_url`. Whichever provider the
route calls, the gateway refuses the options below with
`400 invalid_request_error` before anything is sent, and the message names
what was refused:

- Anthropic's server tools: web search, web fetch, code execution, MCP
  connectors and the other tools Anthropic runs and bills per use. Tools that
  Claude Code runs itself are unaffected.
- Fast mode, which Claude Code's `/fast` turns on: a `speed` other than
  `standard`, or a `fast-mode-` beta.
- The 1M-context beta (`context-1m-`), which Claude Code sends for a model
  chosen with the `[1m]` suffix. Choose the model without the suffix. Claude
  Code 2.1.341 also sends it on auto mode's classifier requests when
  `ANTHROPIC_DEFAULT_SONNET_MODEL` names `claude-sonnet-4.6`; see
  [Auto Mode](#auto-mode).
- A one-hour prompt cache: a `cache_control` `ttl` other than `5m`, anywhere in
  the request. A cache marker must be an object of `type` `ephemeral`. Besides
  `ttl`, it may hold only `scope`, and only as `global`.
- Server-side compaction (a `compact_*` context edit, the `compaction` field or
  a `compact-` beta) and server-side fallbacks (`fallbacks` or a
  `server-side-fallback-` beta), which run further model calls.
- US-only inference: an `inference_geo` other than `global`.
- A `service_tier` other than `auto` or `standard_only`.
- Any review but auto mode's review of tool calls: a `safeguards` entry whose
  `type` is not `dangerous_tool_use`, or that holds a key other than `type`
  and `classifier_context`. See [Auto Mode](#auto-mode).
- Any other top-level request field, context edit, tool type or beta the
  gateway has not reviewed.
- A request it cannot check: `tools` that is not an array, a tool or a cache
  marker that is not an object, `safeguards` that is not an array of objects,
  or `context_management` and its `edits` in another shape than Anthropic's API
  takes.

The gateway checks what a request names: its fields, betas, tool types,
context edits, reviews and cache markers. It doesn't check each setting inside
a field it forwards: the settings of `thinking` and `output_config`, for
example, pass as sent. It doesn't refuse a long prompt either. A route has
one price for each kind of token, so a model whose provider bills long prompts
at a higher rate needs the prices of that rate; see
[Model fields](../operator/adding-models.md#model-fields).

The message shows a field, key or beta you sent in backticks when its name is
plain: letters, digits, `_` and `-`. A value you sent, and any other name, is
shown quoted and escaped, and cut short when it's long.

A beta passes only as a whole name: a reviewed feature followed by its date. A
later date of a reviewed feature passes. A feature nobody has reviewed is
refused, even one whose name starts like a reviewed one's.

### What has been tested

The gateway is tested against requests that Claude Code was recorded sending
to a stand-in for it. The requests, and the command that produced each, are in
`tests/fixtures/claude_code_requests/`. The gateway forwards each request in
this table:

| Claude Code | Run as | Recorded |
|---|---|---|
| 2.1.42 | `claude -p` | The `anthropic-beta` header for 12 models, and the request that returns a tool's result with `claude-opus-4-6` |
| 2.1.341 | `claude -p`, in the default permission mode | The `anthropic-beta` header for 14 models, and the request that returns a tool's result with `claude-opus-5-5` and with `claude-opus-4-7` |
| 2.1.341 | `claude -p --permission-mode auto` | The `anthropic-beta` header for 13 models |
| 2.1.341 | `claude -p --permission-mode auto`, with a tool call | Every request, with `claude-opus-5-5`, with `claude-opus-4.7` and with `claude-sonnet-4.6` |
| 2.1.341 | `claude`, interactively, in auto mode | Every request of two conversations, with `/clear` between them, with `claude-opus-5-5` and with `claude-opus-4.7` |

The models include the current Claude models, the `opus`, `sonnet` and
`haiku` aliases, and gateway model IDs such as `claude-opus-4.7`. Their
requests carry betas such as `claude-code-20250219`,
`adaptive-thinking-2026-01-28`, `thinking-token-count-2026-05-13`,
`context-management-2025-06-27`, `effort-2025-11-24`, `afk-mode-2026-01-31`
and `dangerous-tool-use-2026-09-03`, cache markers with the default
five-minute lifetime, and the context edits that only clear old tool results
and thinking.

### When Claude Code sends a new beta

Another version of Claude Code may send a beta the gateway hasn't reviewed
yet. The message then opens the way Anthropic's API refuses a beta it doesn't
offer: ``Unexpected value(s) `<beta>` for the `anthropic-beta` header``.

- **Claude Code 2.1.341** reads that sentence in the conversation's requests.
  It sends the request again without the beta, leaves the beta out of later
  requests and goes on without the feature.
- **Its classifier requests for auto mode** don't recover that way. If they
  carry the refused beta too, as they do a beta set in `ANTHROPIC_BETAS` or one
  Claude Code sends on every request, auto mode can't check actions until the
  beta is removed or reviewed. With `-p` the action doesn't run and Claude Code
  exits with `[auto_mode_unchecked]`; in a terminal the action is denied.
- **Claude Code 2.1.42** stops with the error.

If Claude Code sends the beta by default, report it to whoever runs your
gateway, so that it can be reviewed. If one of your settings turns it on, turn
the setting off.

## Auto Mode

Claude Code 2.1.341 starts in auto mode, its default permission mode, when you
run `claude` in a terminal. `claude -p` runs in auto mode with
`--permission-mode auto`. In auto mode, Claude Code checks each action before
it runs it. In any other permission mode it asks for no check, and you can
skip this section.

### How auto mode checks actions

Claude Code asks Anthropic's API to review its actions as part of its own
requests: the `safeguards` field, with the `dangerous-tool-use-2026-09-03`
beta. Claude Code's documentation says the API runs this review at no charge,
where Anthropic has rolled it out, and returns its verdicts in the response's
`safeguard_results` field. On a route of kind `anthropic`, the gateway forwards
the field and the beta, and returns the verdicts and tool-use IDs as the
provider sent them. Claude Code's requests for the conversation also carry the
`afk-mode-2026-01-31` beta, which marks them as auto mode's. The gateway
forwards it too: Anthropic's price list has no charge for either beta.

### When no verdicts come back

You get no verdicts from a provider that doesn't run the review, such as an
Anthropic-compatible API that isn't Anthropic's, or Anthropic's API for a key
the review hasn't reached yet. You get none on a route of another kind either:
the gateway translates the request into OpenAI's format, which has no such
review. Without verdicts, Claude Code does one of two things:

- By default, it checks each action with classifier requests of its own.
  These are ordinary Messages requests, which the gateway forwards and charges
  like any other. Claude Code shows a notice that they are billed, because the
  session goes through a gateway. In a terminal, the notice holds the first
  action Claude Code checks until you press Enter, once per run. With `-p`, it
  goes to stderr. Claude Code then asks for no review until it exits, after
  `/clear` too.
- With feature-flag fetching turned off by a variable, such as
  `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_TELEMETRY`,
  `DO_NOT_TRACK` or `CLAUDE_CODE_DISABLE_FEATURE_FLAGS`, it has no classifier
  requests to fall back to. It asks for the review on each request for the
  conversation. In a terminal, it asks you to approve each action it would
  check, saying `Auto mode can't check actions in this session`. With `-p`,
  the action does not run, and Claude Code exits with status 1.

To check actions with classifier requests from the start, add one of these
settings to the same `env` block. Claude Code then stays in auto mode and
doesn't ask for the review. With feature-flag fetching turned off, auto mode
needs one of them wherever no verdicts come back:

- `"CLAUDE_CODE_AUTO_MODE_SERVER": "0"`.
- `"CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1"`. Claude Code then also sends
  fewer betas.

### Which model the classifier uses

The classifier requests ask for `claude-sonnet-5`, or in a session on
`claude-sonnet-4.6` for that model. `ANTHROPIC_DEFAULT_SONNET_MODEL` can
change the model. The gateway must serve that model to your key and forward
its requests. If it doesn't, one classifier request fails, and Claude Code
sends that check and every later one to the session's own model:

- A model the gateway does not serve gets a 404.
- With `ANTHROPIC_DEFAULT_SONNET_MODEL` set to `claude-sonnet-4.6`, the
  classifier request carries the 1M-context beta, which the gateway refuses.

`CLAUDE_CODE_AUTO_MODE_MODEL` can name the classifier's model instead. Name a
model the gateway serves to your key, because Claude Code asks no other model
in its place. For a model the gateway doesn't serve, each classifier request
gets a 404. With `-p`, the action then doesn't run, and Claude Code exits with
status 1.

The notice also says that these classifier requests end by January 15, 2027.
After that date, a session that gets no verdicts asks you to approve each
action it would check, or with `-p` doesn't run it. By then, use a route whose
provider runs the review, or another permission mode.

Each case in this section was recorded with Claude Code 2.1.341 through a
stand-in that returned no verdicts, with `claude -p --permission-mode auto`
and some of them in a terminal too. The session's model was
`claude-opus-5-5` unless the case names another. The requests are in
`tests/fixtures/claude_code_requests/sessions/`.

## Troubleshooting

| Error | Cause | Fix |
|-------|-------|-----|
| `Auto mode can't check actions in this session` | Auto mode got no verdicts for its review of tool calls, and with feature-flag fetching turned off Claude Code has no classifier requests to fall back to | Set `CLAUDE_CODE_AUTO_MODE_SERVER` to `0` or `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS` to `1`; see [Auto Mode](#auto-mode) |
| 400 ``Unexpected value(s) `...` for the `anthropic-beta` header`` | Claude Code sent a beta the gateway refuses or has not reviewed | Claude Code 2.1.341 goes on without it in the conversation's requests. Otherwise turn off the setting that sends it, or report the beta to whoever runs your gateway |
| `Auto mode could not check some actions Claude tried` (`[auto_mode_unchecked]`) | Auto mode's classifier requests were refused, for example over a beta in `ANTHROPIC_BETAS` the gateway has not reviewed | Remove the beta from `ANTHROPIC_BETAS`, or report it to whoever runs your gateway; see [What the Gateway Refuses](#what-the-gateway-refuses) |
| 400 `... is not available through this gateway` | The request asks for work the gateway cannot bill, on a route of kind `anthropic` | Turn off the option the message names; see [What the Gateway Refuses](#what-the-gateway-refuses) |
| 400 `` `...` must be an object `` or `` `...` must be an array `` | A part of the request the gateway checks has another JSON type | Send it in the shape Anthropic's API takes |
| 401 Authentication error | Bad API key | Check `ANTHROPIC_AUTH_TOKEN` in `~/.claude/settings.json` |
| 404 Model not found | The gateway has no route for the final model ID, or your key's role cannot see it | Query `GET /v1/models` (it lists what your key can reach), then update `model` or the matching `ANTHROPIC_DEFAULT_*_MODEL` |
| 429 Rate limited | Too many requests | Wait and retry |
| 503 No provider available | The model resolved, but none of its routes can serve right now | Retry, or choose another model |
| 504/timeout | A gateway or upstream deadline passed | Check gateway health before raising timeouts |

## Uninstall

To go back to Anthropic, remove `model`, `ANTHROPIC_BASE_URL`,
`ANTHROPIC_AUTH_TOKEN` and any `ANTHROPIC_DEFAULT_*_MODEL` keys from
`~/.claude/settings.json`, and keep your other settings. Claude Code then talks
to Anthropic directly again.
