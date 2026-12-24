# Claude Code Setup

Claude Code can run on a HybridInference gateway's models with your gateway
API key. You need the gateway's address and a key; see
[Calling the API](api.md).

## Setup

Add this to `~/.claude/settings.json`
(`%USERPROFILE%\.claude\settings.json` on Windows):

```json
{
  "model": "<gateway-model-id>",
  "env": {
    "ANTHROPIC_BASE_URL": "https://your-gateway.example/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "<your-api-key>",
    "ANTHROPIC_API_KEY": ""
  }
}
```

Keep the blank `ANTHROPIC_API_KEY`. Without it, Claude Code also sends the
gateway any Anthropic key that your shell exports. If this file already holds
an Anthropic key, save a copy somewhere else first. If it sets `apiKeyHelper`,
remove it: Claude Code would send the gateway that key too.

Claude Code then calls `/anthropic/v1/messages` and
`/anthropic/v1/messages/count_tokens` (also served at `/v1/messages`).
`model` is optional and sets the starting model; `/model` changes it.

```bash
cd your-project
claude
```

`/status` shows the active model and gateway. Tool use, file editing and
search need a model that supports tool calls. The settings affect only this
machine.

For the variables and timeouts your Claude Code version supports, see
Anthropic's [LLM gateway](https://code.claude.com/docs/en/llm-gateway-connect),
[model configuration](https://code.claude.com/docs/en/model-config) and
[installation](https://code.claude.com/docs/en/installation) docs.

## Model Families and Aliases

The gateway translates the Anthropic model names it knows before lookup:

| Claude Code sends | The gateway looks up |
|---|---|
| `claude-sonnet-4-6`, `claude-sonnet-4-5`, `claude-3-5-sonnet-latest`, `claude-3-5-sonnet-20241022`, `claude-3-5-sonnet-20240620` | `claude-sonnet-4.6` |
| `claude-opus-4-7`, `claude-3-opus-latest` | `claude-opus-4.7` |
| `claude-opus-4-6`, `claude-3-opus-20240229` | `claude-opus-4.6` |

Deployments register the right-hand id, as a model id or alias; registering
`claude-sonnet-4-6` itself gives a 404. Other ids are looked up as sent, after
stripping a long-context marker such as `[1m]`, so never register the
bracketed form. `GET /v1/models` shows which of these your gateway serves.

To choose the model behind each family, add these to the same `env` block.
Claude Code resolves them and sends the resulting id. Haiku handles small
background calls, so give it a fast model.

```json
{
  "ANTHROPIC_DEFAULT_OPUS_MODEL": "<gateway-model-id>",
  "ANTHROPIC_DEFAULT_SONNET_MODEL": "<gateway-model-id>",
  "ANTHROPIC_DEFAULT_HAIKU_MODEL": "<fast-gateway-model-id>"
}
```

## What the Gateway Refuses

The gateway bills input, output, cache-read and cache-write tokens at the
model's configured prices. Anthropic's API bills some options beyond or above
those, and the gateway can't charge for them correctly, so it refuses them.

This applies to routes of kind `anthropic`, which forward Claude Code's
request as sent, body and `anthropic-beta` header included, to Anthropic or
to the Anthropic-compatible API at the route's `base_url`. Whatever the
provider, the gateway rejects these with `400 invalid_request_error` before
sending anything, naming what it refused:

- Anthropic's server tools (web search, web fetch, code execution, MCP
  connectors and other tools Anthropic runs and bills per use). Claude Code's
  own tools are unaffected.
- Fast mode (`/fast`): a `speed` other than `standard`, or a `fast-mode-`
  beta.
- The 1M-context beta (`context-1m-`), sent for models chosen with the `[1m]`
  suffix; drop the suffix. Claude Code 2.1.341 also sends it on auto mode's
  classifier requests when `ANTHROPIC_DEFAULT_SONNET_MODEL` is
  `claude-sonnet-4.6`; see [Auto Mode](#auto-mode).
- A one-hour prompt cache: any `cache_control` `ttl` other than `5m`. A cache
  marker must be an object of `type` `ephemeral` whose only other keys are
  `ttl` and `scope` (set to `global`).
- Server-side compaction (a `compact_*` context edit, the `compaction` field or
  a `compact-` beta) and server-side fallbacks (`fallbacks` or a
  `server-side-fallback-` beta), which make extra model calls.
- An `inference_geo` other than `global` (US-only inference).
- A `service_tier` other than `auto` or `standard_only`.
- A `safeguards` entry whose `type` isn't `dangerous_tool_use` or that has
  keys other than `type` and `classifier_context`. Auto mode's tool-call review
  passes; see [Auto Mode](#auto-mode).
- Any top-level field, context edit, tool type or beta the gateway hasn't
  reviewed.
- Requests it can't check: non-array `tools`, a tool or cache marker that
  isn't an object, `safeguards` that isn't an array of objects, or
  `context_management` and its `edits` in a shape Anthropic's API doesn't
  take.

The gateway checks names, not every setting inside a forwarded field:
`thinking` and `output_config` settings pass as sent. It doesn't refuse long
prompts, but a route has one price per token kind, so a model whose provider
charges more for long prompts needs those prices; see
[Model fields](../operator/adding-models.md#model-fields).

A beta passes only as a whole name: a reviewed feature plus its date, or a
later date. Unreviewed features are refused even if their names start like a
reviewed one.

### What has been tested

The gateway forwards every request below, recorded from Claude Code and
stored with its command in `tests/fixtures/claude_code_requests/`:

| Claude Code | Run as | Recorded |
|---|---|---|
| 2.1.42 | `claude -p` | The `anthropic-beta` header for 12 models, and the request that returns a tool's result with `claude-opus-4-6` |
| 2.1.341 | `claude -p`, in the default permission mode | The `anthropic-beta` header for 14 models, and the request that returns a tool's result with `claude-opus-5-5` and with `claude-opus-4-7` |
| 2.1.341 | `claude -p --permission-mode auto` | The `anthropic-beta` header for 13 models |
| 2.1.341 | `claude -p --permission-mode auto`, with a tool call | Every request, with `claude-opus-5-5`, with `claude-opus-4.7` and with `claude-sonnet-4.6` |
| 2.1.341 | `claude`, interactively, in auto mode | Every request of two conversations, with `/clear` between them, with `claude-opus-5-5` and with `claude-opus-4.7` |

They include the current Claude models, the `opus`, `sonnet` and `haiku`
aliases, gateway ids such as `claude-opus-4.7`, betas such as
`claude-code-20250219`, `adaptive-thinking-2026-01-28`,
`thinking-token-count-2026-05-13`, `context-management-2025-06-27`,
`effort-2025-11-24`, `afk-mode-2026-01-31` and
`dangerous-tool-use-2026-09-03`, five-minute cache markers, and context edits
that clear only old tool results and thinking.

### When Claude Code sends a new beta

A newer Claude Code may send a beta the gateway hasn't reviewed. The error
then starts as Anthropic's does for an unknown beta:
``Unexpected value(s) `<beta>` for the `anthropic-beta` header``.

- **Claude Code 2.1.341** retries conversation requests without the beta and
  carries on without the feature.
- **Its auto mode classifier requests** don't recover. If they also send the
  beta (one set in `ANTHROPIC_BETAS`, or one sent on every request), auto mode
  can't check actions until it's removed or reviewed. With `-p` the action
  doesn't run and Claude Code exits with `[auto_mode_unchecked]`; in a
  terminal the action is denied.
- **Claude Code 2.1.42** stops with the error.

Report a beta Claude Code sends by default to your gateway's operator for
review. If one of your settings turns it on, turn that off.

## Auto Mode

Claude Code 2.1.341 starts `claude` in a terminal in auto mode, its default
permission mode; `claude -p` needs `--permission-mode auto`. Auto mode checks
each action before running it. In other modes, skip this section.

### How auto mode checks actions

Claude Code asks Anthropic's API to review actions inside its own requests,
using the `safeguards` field and the `dangerous-tool-use-2026-09-03` beta.
Claude Code's documentation says the review is free where Anthropic has rolled
it out, with verdicts in the response's `safeguard_results`. On `anthropic`
routes the gateway forwards both and returns the verdicts and tool-use IDs as
received. It also forwards the `afk-mode-2026-01-31` beta that marks auto
mode's conversation requests, since Anthropic charges for neither beta.

### When no verdicts come back

Providers that don't run the review return no verdicts: Anthropic-compatible
APIs that aren't Anthropic's, Anthropic's API for keys the review hasn't
reached, and every non-`anthropic` route, which the gateway translates to
OpenAI's format. Claude Code then does one of two things:

- By default it checks each action with its own classifier requests: ordinary
  Messages requests that the gateway forwards and bills. Claude Code shows a
  notice that they're billed, because the session goes through a gateway. In a
  terminal the notice holds the first checked action until you press Enter,
  once per run; with `-p` it goes to stderr. Claude Code stops asking for the
  review until it exits, even after `/clear`.
- If a variable such as `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`,
  `DISABLE_TELEMETRY`, `DO_NOT_TRACK` or `CLAUDE_CODE_DISABLE_FEATURE_FLAGS`
  turns off feature-flag fetching, there are no classifier requests to fall
  back on. It keeps asking for the review, and in a terminal asks you to
  approve each action with `Auto mode can't check actions in this session`.
  With `-p` the action doesn't run and Claude Code exits with status 1.

To use classifier requests from the start, and to keep auto mode working
without verdicts when feature-flag fetching is off, add one of these to the
`env` block:

- `"CLAUDE_CODE_AUTO_MODE_SERVER": "0"`.
- `"CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1"`, which also sends fewer
  betas.

### Which model the classifier uses

Classifier requests ask for `claude-sonnet-5`, or for `claude-sonnet-4.6` in
a session on that model; `ANTHROPIC_DEFAULT_SONNET_MODEL` changes this. The
gateway must serve that model to your key. If the first classifier request
fails, Claude Code sends that check and all later ones to the session's own
model. That happens when the gateway doesn't serve the model (404), or when
`ANTHROPIC_DEFAULT_SONNET_MODEL` is `claude-sonnet-4.6`, whose classifier
requests carry the refused 1M-context beta.

`CLAUDE_CODE_AUTO_MODE_MODEL` sets the classifier model directly, with no
fallback. If the gateway doesn't serve it to your key, every classifier
request gets a 404, and with `-p` the action doesn't run and Claude Code exits
with status 1.

Claude Code's notice says classifier requests end by January 15, 2027. After
that, a session without verdicts asks you to approve each checked action, or
with `-p` doesn't run it. Before then, move to a route whose provider runs the
review, or to another permission mode.

These cases were recorded with Claude Code 2.1.341 on `claude-opus-5-5`
unless stated; the requests are in
`tests/fixtures/claude_code_requests/sessions/`.

## Troubleshooting

| Error | Cause | Fix |
|-------|-------|-----|
| `Auto mode can't check actions in this session` | Auto mode got no verdicts for its review of tool calls, and with feature-flag fetching turned off Claude Code has no classifier requests to fall back to | Set `CLAUDE_CODE_AUTO_MODE_SERVER` to `0` or `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS` to `1`; see [Auto Mode](#auto-mode) |
| 400 ``Unexpected value(s) `...` for the `anthropic-beta` header`` | Claude Code sent a beta the gateway refuses or has not reviewed | Claude Code 2.1.341 goes on without it in the conversation's requests. Otherwise turn off the setting that sends it, or report the beta to your gateway's operator |
| `Auto mode could not check some actions Claude tried` (`[auto_mode_unchecked]`) | Auto mode's classifier requests were refused, for example over a beta in `ANTHROPIC_BETAS` the gateway has not reviewed | Remove the beta from `ANTHROPIC_BETAS`, or report it to your gateway's operator; see [What the Gateway Refuses](#what-the-gateway-refuses) |
| 400 `... is not available through this gateway` | The request asks for work the gateway cannot bill, on a route of kind `anthropic` | Turn off the option the message names; see [What the Gateway Refuses](#what-the-gateway-refuses) |
| 400 `` `...` must be an object `` or `` `...` must be an array `` | A part of the request the gateway checks has the wrong JSON type | Send it in the shape Anthropic's API takes |
| 401 Authentication error | Bad API key | Check `ANTHROPIC_AUTH_TOKEN` in `~/.claude/settings.json` |
| 404 Model not found | The gateway has no route for the final model ID, or your key's role cannot see it | Query `GET /v1/models` (it lists what your key can reach), then update `model` or the matching `ANTHROPIC_DEFAULT_*_MODEL` |
| 429 Rate limited | Too many requests | Wait and retry |
| 503 No provider available | The model resolved, but none of its routes can serve right now | Retry, or choose another model |
| 504/timeout | A gateway or upstream deadline passed | Check gateway health before raising timeouts |

## Uninstall

Remove `model`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`,
`ANTHROPIC_API_KEY` and any `ANTHROPIC_DEFAULT_*_MODEL` keys from
`~/.claude/settings.json` to go back to Anthropic. A blank `ANTHROPIC_API_KEY`
left behind would switch off an Anthropic key that your shell exports.
