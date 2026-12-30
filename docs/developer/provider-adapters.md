# Writing a Provider Adapter

An adapter lets the gateway talk to a new provider. Another model from a
supported provider needs no code; see
[Adding a New Model](../operator/adding-models.md).

## Step 1: decide whether you need an adapter at all

For an OpenAI-style `/chat/completions` endpoint, **don't write an adapter.**
Add a provider profile for its usage or path quirks in
`apps/backend/serving/adapters/profiles.py`, then edit `_build_adapter` in
`apps/backend/serving/servers/registry.py` (called by `_make_adapter`) twice:

```python
# ...among the per-kind arms of _build_adapter:
elif kind == "your_provider":
    cfg = {**cfg, "provider_profile": "your_provider"}

# ...further down in the same function:
if kind in (
    "vllm",
    "sglang",
    "chutes",
    "featherless",
    "ollama",
    "cliproxy",
    "openai_compat",
    "staging",
    "deepseek",
    "zai",
    "kimi",
    "minimax",
    "your_provider",  # <-- add it here
):
    return OpenAICompatAdapter(model_cfg)
```

Also add the kind to `RESERVED_PROVIDER_LABELS`, the kinds the catalog accepts
and routes may not use as labels (a test catches a missing one), and to `_STREAM_USAGE_DEFAULT_KINDS` if the provider answers
`stream_options.include_usage` with a final usage chunk. `deepseek`, `zai`,
`kimi` and `minimax` are built this way.

A different wire format (Gemini's `generateContent`, the Anthropic Messages
API, OpenRouter's provider-pinning fields) needs an adapter and its own
branch, like `gemini`, `claude`, `anthropic` and `openrouter`. So does an
OpenAI-style provider that needs headers of its own on each request, like
`opencode_go`, which overrides `_request_headers`:

```python
if kind == "your_provider":
    return YourProviderAdapter(model_cfg)
```

## Step 2: write the adapter (custom protocols only)

Otherwise, create `apps/backend/serving/adapters/your_provider.py`. Imports
start with `serving.` or `routing.`, since the package root is `apps/backend`:

```python
import json
from collections.abc import AsyncGenerator
from typing import Any

import aiohttp

from serving.stream import done_sentinel, make_final_usage_chunk
from serving.utils.tokens import estimate_text_tokens
from .base import BaseAdapter, UsageInfo, estimate_request_prompt_tokens
from .openai_compat import completion_timeout_s


class YourProviderAdapter(BaseAdapter):
    """Adapter for YourProvider API.

    This adapter translates OpenAI-compatible requests to YourProvider's
    API format and normalizes responses back to OpenAI format.
    """

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> dict[str, Any]:
        """Execute a non-streaming chat completion request.

        Args:
            messages: List of chat messages in OpenAI format.
            **params: Additional parameters (temperature, max_tokens, etc.).

        Returns:
            OpenAI-compatible response dictionary.
        """
        # Validate and clamp parameters against this model's declared support.
        validated_params = self.validate_params(params)

        # Build the provider-specific request payload.
        payload = {
            "model": self.config.provider_model_id or self.config.id,
            "messages": messages,
            **validated_params,
        }

        if params.get("tools"):
            payload["tools"] = params["tools"]

        if params.get("response_format", {}).get("type") == "json_object":
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }

        # One attempt: sending a completion again can pay for it twice.
        data = await self.http.json_post(
            f"{self.config.base_url}/chat/completions",
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=completion_timeout_s()),
        )

        # Some providers send `"usage": null`.
        reported = data.get("usage") or {}
        usage = UsageInfo(
            prompt_tokens=reported.get("prompt_tokens", 0),
            completion_tokens=reported.get("completion_tokens", 0),
            total_tokens=reported.get("total_tokens", 0),
        )

        # Fall back to estimation when the provider reports no usage.
        if usage.total_tokens == 0:
            content = data["choices"][0]["message"].get("content", "")
            prompt_tokens = estimate_request_prompt_tokens(messages, payload.get("tools"))
            completion_tokens = estimate_text_tokens(content)
            usage = UsageInfo(
                prompt_tokens=int(prompt_tokens),
                completion_tokens=int(completion_tokens),
                total_tokens=int(prompt_tokens + completion_tokens),
            )

        tool_calls = None
        if "tool_calls" in data["choices"][0]["message"]:
            tool_calls = data["choices"][0]["message"]["tool_calls"]

        return self.format_response(
            content=data["choices"][0]["message"].get("content", ""),
            model=self.config.id,
            usage=usage,
            tool_calls=tool_calls,
            finish_reason=data["choices"][0].get("finish_reason", "stop"),
        )

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        """Execute a streaming chat completion request.

        Args:
            messages: List of chat messages in OpenAI format.
            **params: Additional parameters.

        Yields:
            Server-sent event formatted strings.
        """
        validated_params = self.validate_params(params)

        payload = {
            "model": self.config.provider_model_id or self.config.id,
            "messages": messages,
            "stream": True,
            **validated_params,
        }

        if params.get("tools"):
            payload["tools"] = params["tools"]

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }

        total_content = ""
        prompt_tokens = 0

        async for line in self.http.stream_post(
            f"{self.config.base_url}/chat/completions",
            json=payload,
            headers=headers,
        ):
            if not line.startswith("data: "):
                continue

            if line == "data: [DONE]":
                # Emit the final usage chunk with the shared helper.
                yield make_final_usage_chunk(
                    model=self.config.id,
                    messages=messages,
                    total_content=total_content,
                    prompt_tokens_override=(
                        prompt_tokens
                        or estimate_request_prompt_tokens(messages, payload.get("tools"))
                    ),
                    finish_reason="stop",
                )
                yield done_sentinel()
                break

            try:
                chunk_data = json.loads(line[6:])

                usage = chunk_data.get("usage") or {}
                prompt_tokens = usage.get("prompt_tokens", prompt_tokens)

                # A usage frame has no choices.
                if not chunk_data.get("choices"):
                    continue

                if chunk_data["choices"][0]["delta"].get("content"):
                    content = chunk_data["choices"][0]["delta"]["content"]
                    total_content += content
                    yield self.format_stream_chunk(content, self.config.id)
            except json.JSONDecodeError:
                continue
```

Export it from `apps/backend/serving/adapters/__init__.py`:

```python
from .your_provider import YourProviderAdapter

__all__ = [
    # ... existing exports
    "YourProviderAdapter",
]
```

Then import it in `apps/backend/serving/servers/registry.py`:

```python
from serving.adapters import (
    # ... existing imports
    YourProviderAdapter,
)
```

## Step 3: add the model to your registry

Add an entry like this to the catalog's `models` list (**Admin → Routing →
Models**); the
[Configuration Reference](../operator/adding-models.md#configuration-reference)
explains each field:

```json
{
  "id": "your-model-id",
  "name": "Your Model Name",
  "provider": "your_provider",
  "provider_model_id": "actual-model-id",
  "base_url": "${YOUR_PROVIDER_BASE_URL}",
  "api_key": "${YOUR_PROVIDER_API_KEY}",
  "context_length": 8192,
  "max_output_length": 4096,
  "supports_tools": true,
  "supports_structured_output": true,
  "supported_params": ["temperature", "top_p", "max_tokens", "stop"],
  "route": [
    {
      "kind": "your_provider",
      "weight": 1.0
    }
  ]
}
```

## Step 4: set the variables

Add both in **Admin → Settings → Providers** (**Add variable**), mark the key
**Secret** and restart. Without a database the gateway reads them
from `.env`; with one, it copies them from `.env` at startup unless the name is
already stored:

```bash
YOUR_PROVIDER_BASE_URL=https://api.yourprovider.example/v1
YOUR_PROVIDER_API_KEY=your-api-key-here
```

An empty `${VAR}` in `api_key`, `api_keys` or `base_url` makes the gateway skip
the whole model and log both names; mark the route `optional: true` to skip
only that route.

Then restart the backend and send the model a request as in
[Verify it through the gateway](../operator/adding-models.md#verify-it-through-the-gateway).

## Deployment-local adapters

A deployment can add an adapter without touching the built-in dispatch by
registering a factory from a module's synchronous, no-argument `register()`:

```python
from serving.adapters import ModelConfig, OpenAICompatAdapter
from serving.servers.registry import register_adapter_factory


def make_example_adapter(cfg):
    return OpenAICompatAdapter(ModelConfig(**cfg))


def register():
    register_adapter_factory("example_service", make_example_adapter)
```

Set `BACKEND_EXTENSIONS` to the module and use `"kind": "example_service"` in
the catalog. The factory gets the route configuration before built-in
defaults, so it supplies its own profile and path defaults. Registering a kind twice fails; replacing a built-in kind needs
`override=True` and is logged. See [Backend Extensions](backend-extensions.md).

## BaseAdapter API reference

Every adapter subclasses `BaseAdapter` (`apps/backend/serving/adapters/base.py`)
and implements:

```python
async def chat_completion(
    self, messages: list[dict[str, Any]], **params
) -> dict[str, Any]:
    """Execute non-streaming chat completion."""

async def stream_chat_completion(
    self, messages: list[dict[str, Any]], **params
) -> AsyncGenerator[str, None]:
    """Execute streaming chat completion."""
```

The base class serves the Anthropic Messages API by translating `messages()` and
`stream_messages()` to these; an Anthropic-native adapter overrides them. It
also provides these helpers and attributes:

```python
def validate_params(self, params: dict[str, Any]) -> dict[str, Any]:
    """Validate and clamp parameters to supported ranges."""

def format_response(
    self,
    content: str | None,
    model: str,
    usage: UsageInfo | None = None,
    tool_calls: list[dict] | None = None,
    reasoning_content: str | None = None,
    finish_reason: str = "stop",
) -> dict[str, Any]:
    """Format response in OpenAI-compatible format."""

def format_stream_chunk(
    self,
    content: str,
    model: str,
    finish_reason: str | None = None,
    role: str | None = None,
) -> str:
    """Format an SSE chunk for streaming responses."""

def format_tool_chunk(self, tool_calls: list[dict[str, Any]], model: str) -> str:
    """Format tool calls into an OpenAI-compatible streaming chunk."""
```

```python
self.config       # ModelConfig instance
self.http         # AsyncHTTPClient (apps/backend/serving/http.py), shared
```

## Capabilities

- Images: with `"input_modalities": ["text", "image"]`, handle image content
  blocks in `chat_completion`. Narrower route modalities keep media from
  text-only fallbacks.
- Tools: with `"supports_tools": true`, convert tool calls to the OpenAI shape
  and pass them to `format_response(tool_calls=...)`.
- Structured output: with `"supports_structured_output": true`, forward
  `response_format` ([checks below](#structured-output-checks)).
- Concurrency: don't add a limiter; the gateway caps open requests per key
  and lowers the cap on 429
  ([Outbound concurrency](../operator/routing.md#outbound-concurrency)). Wrap
  the upstream call in a slot from
  `apps/backend/serving/adapters/upstream_limiter.py`.

### Structured output checks

Adapters needn't validate structured output. The OpenAI-compatible adapter puts
the format in the prompt when an endpoint can't take it, as the Claude,
Anthropic and Gemini adapters do with a schema; `kind: vllm` routes get
`structured_outputs` with `disable_any_whitespace`; and a non-streaming reply
that isn't valid JSON for the schema is retried up to twice with the schema in
the prompt (unless `max_tokens` cut it off). If none conforms, the last reply
is returned and `metadata.structured_output` in the request log records the
attempts.

The check runs on the event loop, so it's bounded and never runs the schema's
regexes or formats. A reply it skips is held only to being JSON, counted as
conforming and logged as `structured_output_unchecked` with the reason (a
schema refused at build time is logged then, not per reply). Upstream schema
enforcement still applies. It skips:

- schemas with over 64 KiB of JSON text, 64 levels of nesting, 8,192 objects
  and arrays, 1,000 members in one of them, or 2,048 arrays and objects in
  `enum` and `const` values; a `$ref` other than a JSON pointer into the schema
  of at most 32 segments and 512 characters; a dynamic or recursive reference
  or anchor; an `$id` or `$schema` below the root; or `true` or `false` among
  `anyOf` or `oneOf` branches;
- replies nested deeper than their length allows;
- replies that don't fit the time budget.

**Nesting.** Errors copy the nested part once per level, so a reply may nest
only as deep as keeps the copies within 4 MiB, and never past 64 levels. A
character costs up to 4 bytes in an ASCII-only reply, 12 when all are within
U+FFFF and 40 with any beyond, such as an emoji; with a `\u` escape, up to 16
in an ASCII reply. In practice:

| Reply | 64 levels up to | Shallower |
|---|---|---|
| ASCII | 16 KiB | 8 levels at 128 KiB |
| Chinese | some 5,400 characters | 16 levels at some 21,800 |
| With an emoji | some 1,600 characters | 16 levels at some 6,500 |

Any reply may nest 2 levels (an array of objects); 128 KiB nested 9 deep is
held only to being JSON.

**Time budget.** One request's checks, retries and nesting measurement
included, stop at their next step after 5 ms of processor time or 10 ms of
wall-clock time. The running step finishes; its time grows with the schema
(within the limits above) or the reply, which it can describe twice in errors
at up to some 100 ns a character plus up to some 2 ms of copies (some 40 ns a
character in a reply too long for 4 MiB at 2 levels). One took some 25 ms on a
128 KB reply. Building a check for a schema not checked recently can add a few
milliseconds outside the budget. Depending on machine and shape, replies of a
few hundred small objects or a thousand integers go unchecked, or only some ten
items under a 20-way `anyOf` when each matches one of its last branches.

## Checklist

- `format_response()` returns the OpenAI shape: integer `UsageInfo` fields and
  a `finish_reason` of `stop`, `length`, `content_filter` or `tool_calls`.
- If the upstream names the stop string it matched, as vLLM and SGLang do, put
  it in the reply and in a stream's final chunk under `MATCHED_STOP_KEY`
  (`serving/protocols/openai_chat_serializer.py`). `/v1/messages` then reports
  `stop_reason: "stop_sequence"`; the chat surface strips the key.
- Usage is provider-reported when possible, else
  `estimate_request_prompt_tokens()`, which also counts tool calls, reasoning
  and tool definitions, and `estimate_text_tokens()`.
- Streams emit SSE lines (`data: {json}\n\n`) via `format_stream_chunk()`,
  the first content chunk immediately (it sets time to first token), then
  `make_final_usage_chunk()` and `done_sentinel()`, skipping invalid JSON
  lines.
- Requests use `self.http.json_post()` and give useful provider errors. A
  completion is sent once, since a repeat can be billed twice; the router
  falls back to another route.
- Shapes follow `apps/backend/serving/schemas.py`; provider logic stays out of
  shared code.
- Both paths are tested, including large prompts.
- Keys, cookies and endpoints are settings referenced as `${NAME}`; the catalog
  refuses inline credentials, detected by the key they sit under.

Read `apps/backend/serving/adapters/gemini.py` (a non-OpenAI format) and the
`deepseek` profile in `apps/backend/serving/adapters/profiles.py` (no adapter
file) as examples, and [Architecture](architecture.md#adapters) for where
adapters sit.
