# Writing a Provider Adapter

Read this page when you want the gateway to talk to a provider it doesn't
support yet. It walks you from deciding whether you need any code at all,
through writing and registering an adapter, to checking that requests reach the
new provider.

If the provider is already supported and you only want to serve another of its
models, you don't need code; see
[Adding a New Model](../operator/adding-models.md).

## Step 1: decide whether you need an adapter at all

Most providers don't need an adapter class. If the provider exposes an
OpenAI-style `/chat/completions` endpoint, **don't write one.** Instead, add a
provider profile in `apps/backend/serving/adapters/profiles.py` that describes
its usage or path quirks. Then change `_build_adapter` in
`apps/backend/serving/servers/registry.py` (which `_make_adapter` calls) in two
places:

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

Two more lists in the same module need the kind:

- **`RESERVED_PROVIDER_LABELS`.** This set is the list of kinds the catalog
  accepts, and it stops routes from borrowing the kind as a label. A unit test
  fails if a kind you can dispatch to is missing from it.
- **`_STREAM_USAGE_DEFAULT_KINDS`**, if the provider answers
  `stream_options.include_usage` with a final usage chunk.

`deepseek`, `zai`, `kimi` and `minimax` are all built this way.

You need a dedicated adapter only when the provider uses a different wire
format, such as Gemini's `generateContent`, the Anthropic Messages API or
OpenRouter's provider-pinning fields. `gemini`, `claude`, `anthropic` and
`openrouter` each get their own branch:

```python
if kind == "your_provider":
    return YourProviderAdapter(model_cfg)
```

## Step 2: write the adapter (custom protocols only)

Skip this step if you added a profile in step 1.

Create `apps/backend/serving/adapters/your_provider.py`. The package root is
`apps/backend`, so imports start with `serving.` or `routing.`:

```python
import json
from collections.abc import AsyncGenerator
from typing import Any

from serving.stream import done_sentinel, make_final_usage_chunk
from serving.utils.tokens import estimate_prompt_tokens, estimate_text_tokens
from .base import BaseAdapter, UsageInfo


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

        data = await self.http.json_post_with_retry(
            f"{self.config.base_url}/chat/completions",
            json=payload,
            headers=headers,
        )

        usage = UsageInfo(
            prompt_tokens=data.get("usage", {}).get("prompt_tokens", 0),
            completion_tokens=data.get("usage", {}).get("completion_tokens", 0),
            total_tokens=data.get("usage", {}).get("total_tokens", 0),
        )

        # Fall back to estimation when the provider reports no usage.
        if usage.total_tokens == 0:
            content = data["choices"][0]["message"].get("content", "")
            prompt_tokens = estimate_prompt_tokens(messages)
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
                    prompt_tokens_override=prompt_tokens or None,
                    finish_reason="stop",
                )
                yield done_sentinel()
                break

            try:
                chunk_data = json.loads(line[6:])

                if "usage" in chunk_data:
                    prompt_tokens = chunk_data["usage"].get("prompt_tokens", prompt_tokens)

                if chunk_data["choices"][0]["delta"].get("content"):
                    content = chunk_data["choices"][0]["delta"]["content"]
                    total_content += content
                    yield self.format_stream_chunk(content, self.config.id)
            except json.JSONDecodeError:
                continue
```

Export the class from `apps/backend/serving/adapters/__init__.py`:

```python
from .your_provider import YourProviderAdapter

__all__ = [
    # ... existing exports
    "YourProviderAdapter",
]
```

Then import it at the top of `apps/backend/serving/servers/registry.py`:

```python
from serving.adapters import (
    # ... existing imports
    YourProviderAdapter,
)
```

## Step 3: add the model to your registry

Add an entry like this one to the `models` list of the catalog (**Admin →
Routing → Models**). The
[Configuration Reference](../operator/adding-models.md#configuration-reference)
explains every field:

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

The entry above refers to two variables. Add both in **Admin → Settings →
Providers** with **Add variable**, mark the key **Secret**, and restart the
backend.

A gateway without a database reads them from `.env` instead. A gateway with a
database also copies them from `.env` into the database at startup, unless it
already stores that name:

```bash
YOUR_PROVIDER_BASE_URL=https://api.yourprovider.example/v1
YOUR_PROVIDER_API_KEY=your-api-key-here
```

If a `${VAR}` in `api_key`, `api_keys` or `base_url` is empty, the gateway
skips the whole model and logs the model and the variable. To skip only that
route instead, mark it `optional: true`.

## Step 5: verify it

Restart the backend with your code, then send the model a request as
described in
[Verify it through the gateway](../operator/adding-models.md#verify-it-through-the-gateway).

## Deployment-local adapters

A deployment can add its own adapter without editing the built-in dispatch, by
registering an adapter factory. The factory lives in a module that exposes a
synchronous `register()` taking no arguments:

```python
from serving.adapters import ModelConfig, OpenAICompatAdapter
from serving.servers.registry import register_adapter_factory


def make_example_adapter(cfg):
    return OpenAICompatAdapter(ModelConfig(**cfg))


def register():
    register_adapter_factory("example_service", make_example_adapter)
```

Set `BACKEND_EXTENSIONS` to the module's import name, and use
`"kind": "example_service"` in the catalog.

The factory receives the route's configuration dictionary before any built-in
defaults are applied, so it has to supply its own profile and path defaults.
Registering a kind twice fails. Replacing a built-in kind needs
`register_adapter_factory(kind, factory, override=True)`, and the gateway logs
it. See [Backend Extensions](backend-extensions.md) for how extensions load.

## BaseAdapter API reference

Every adapter subclasses `BaseAdapter` (`apps/backend/serving/adapters/base.py`)
and implements these two methods:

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

The base class already serves the Anthropic Messages API: its `messages()` and
`stream_messages()` translate to and from those two methods. An
Anthropic-native adapter overrides them.

The base class also gives you these helpers:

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

And these attributes:

```python
self.config       # ModelConfig instance
self.http         # AsyncHTTPClient (apps/backend/serving/http.py), shared
```

## Capabilities

- **Images.** A model with `"input_modalities": ["text", "image"]` sends image
  content blocks, so handle them in `chat_completion`. A route can declare
  narrower modalities, so a text-only fallback never receives media.
- **Tools.** With `"supports_tools": true`, convert the provider's tool calls to
  the OpenAI shape and pass them to `format_response(tool_calls=...)`.
- **Structured output.** With `"supports_structured_output": true`, forward
  `response_format`. The gateway also checks replies itself; see
  [Structured output checks](#structured-output-checks).
- **Concurrency.** Don't add a limiter of your own. The gateway already caps
  open requests per provider key and lowers the cap on 429 (see
  [Outbound concurrency](../operator/routing.md#outbound-concurrency)). Wrap
  your upstream call in a slot from
  `apps/backend/serving/adapters/upstream_limiter.py`, as the built-in adapters
  do.

### Structured output checks

You don't need to validate structured output in your adapter. On top of
forwarding `response_format`, the gateway does this:

- When an endpoint can't take the format, the OpenAI-compatible adapter puts it
  in the prompt.
- `kind: vllm` routes get `structured_outputs` with `disable_any_whitespace`.
- A non-streaming reply that isn't valid JSON for the schema is retried up to
  twice with the schema in the prompt (not when `max_tokens` cut it off). If no
  attempt conforms, the last reply is returned as is, and
  `metadata.structured_output` in the request log records the attempts.

The check runs on the event loop, so it's bounded. It never runs the schema's
regexes or formats, and it skips some schemas and some replies entirely. A
reply that isn't checked against its schema is held only to being JSON.

**Schemas it doesn't apply.** The check doesn't apply a schema that has any of
these:

- more than 64 KiB of JSON text;
- more than 64 levels of nesting;
- more than 8,192 objects and arrays;
- more than 1,000 members in one of them;
- more than 2,048 among the arrays and objects that make up `enum` and `const`
  values;
- a `$ref` other than a JSON pointer into the schema of up to 32 segments and
  512 characters;
- a dynamic or recursive reference or anchor;
- an `$id` or `$schema` below its root;
- `true` or `false` among the branches of an `anyOf` or `oneOf`.

**Replies nested too deeply.** Nor does the check apply any schema to a reply
nested more deeply than its length allows. An error describes the part of the
reply it's about and copies what is nested once for each level. So the reply's
arrays and objects may nest only as deeply as keeps those copies within 4 MiB,
and never more than 64 levels. In those copies, a character takes up to:

| Reply | Bytes per character |
|---|---|
| ASCII only | 4 |
| Other characters, all within U+FFFF | 12 |
| A character past U+FFFF, such as an emoji | 40 |

A `\u` escape can stand for any character: with one, a character takes up to
16 bytes in an ASCII reply and 40 in any other. In practice:

- An ASCII reply may nest 64 levels deep up to 16 KiB, and 8 at 128 KiB.
- A reply in Chinese may nest 64 levels up to some 5,400 characters, and 16 at
  some 21,800.
- A reply with an emoji may nest 64 levels up to some 1,600 characters, and 16
  at some 6,500.
- A longer or deeper reply, such as one of 128 KiB nested 9 levels deep, is
  held only to being JSON.
- Any reply may nest 2 levels, as an array of objects does.

**The time budget.** The checks of one request, its retries' included, stop at
their next step once they have taken 5 ms of processor time or 10 ms of
wall-clock time in all, finding how deeply each reply nests included. The step
under way still finishes. It can take time in proportion to the schema, within
the limits above, or to the reply's length: a step can describe the whole reply
twice in errors. A description takes up to some 100 ns a character, and its
copies up to some 2 ms more, or some 40 ns a character in a reply too long for
4 MiB at 2 levels. Such a step took up to some 25 ms for a reply of 128 KB.
Building the check for a schema text not checked recently can take a few
milliseconds more, outside that budget.

The time limit leaves larger replies unchecked. How large depends on the
machine and on the reply's shape: of the order of a few hundred small objects
or a thousand integers, but only some ten items under a 20-way `anyOf` when
each matches one of its last branches.

**What an unchecked reply looks like.** A reply that isn't checked against its
schema, such as one nested too deep, is held only to being JSON, and
`metadata.structured_output` counts it as conforming. The log records
`structured_output_unchecked` with the reason. A schema refused when its check
is built is logged then, not with each reply. An upstream that enforces the
schema still does.

## Checklist

Go through this list before you open a pull request:

- Return the OpenAI response shape from `format_response()`, with integer
  `UsageInfo` fields and a `finish_reason` of `stop`, `length`,
  `content_filter` or `tool_calls`.
- Prefer provider-reported usage; fall back to `estimate_prompt_tokens()` and
  `estimate_text_tokens()`.
- Stream SSE lines (`data: {json}\n\n`) with `format_stream_chunk()`. Send the
  first content chunk as soon as you have it (time to first token is measured
  from it), then the final usage chunk (`make_final_usage_chunk()`), then
  `done_sentinel()`. Skip lines that are not valid JSON.
- Use `self.http.json_post_with_retry()`, and give provider errors useful
  messages.
- Keep request and response shapes aligned with
  `apps/backend/serving/schemas.py`, and keep provider-specific logic out of
  shared code.
- Test streaming and non-streaming paths, including large prompts.
- Put keys, cookies and endpoints in settings and reference them as `${NAME}`.
  The catalog refuses inline credentials, which it recognizes by the key they
  sit under.

Two good examples to read: `apps/backend/serving/adapters/gemini.py` (a
non-OpenAI format) and the `deepseek` profile in
`apps/backend/serving/adapters/profiles.py` (an OpenAI-compatible provider with
no adapter file). To see where adapters sit in a request, read
[Architecture](architecture.md#adapters).
