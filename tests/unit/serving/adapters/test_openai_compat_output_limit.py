"""The output limit an OpenAI-compatible route sends upstream.

Without one, a vLLM or SGLang engine generates until its context window is
full. A request that names no limit is sent the route's ``max_output_length``
when the route declared its window and output limit and its prompt leaves room
for that much, and nothing, as before, otherwise: ModelConfig's own defaults are
no fact about the upstream, and the engine would refuse a prompt and limit
beyond its window. A limit the client sends, in ``max_tokens`` or its alias
``max_completion_tokens``, goes on as one ``max_tokens``, the smaller of the
two, clamped to the route's limit as before. Only the upstream HTTP is faked.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.http import AsyncHTTPClient
from tests.fixtures.model_catalog import register_models_text

LIMIT = 8_192
WINDOW = 131_072
QUESTION = [{"role": "user", "content": "Count to ten."}]
#: About 21,000 tokens: room for it in a 32k window, but not for it and 16k more.
LONG_PROMPT = [{"role": "user", "content": "The quick brown fox jumps over the lazy dog. " * 2_100}]
LIMIT_FIELDS = ("max_tokens", "max_completion_tokens")


def _adapter(
    *,
    context_length: int = WINDOW,
    max_output_length: int = LIMIT,
    token_limits_declared: bool = True,
    **extra: Any,
) -> OpenAICompatAdapter:
    """A route whose window and output limit were declared, as its catalog entry would."""
    return OpenAICompatAdapter(
        ModelConfig(
            id="engine-model",
            name="engine-model",
            provider="vllm",
            base_url="https://engine.example/v1",
            context_length=context_length,
            max_output_length=max_output_length,
            token_limits_declared=token_limits_declared,
            **extra,
        )
    )


def _reply() -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "engine-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "1 2 3"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    }


def _posted(
    monkeypatch, adapter: OpenAICompatAdapter, reply: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Record each body *adapter* posts upstream, and answer it."""
    sent: list[dict[str, Any]] = []

    async def post(_url: str, payload: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        sent.append(payload)
        return reply if reply is not None else _reply()

    monkeypatch.setattr(adapter, "_post_with_pool", post)
    return sent


def _chunk(delta: dict[str, Any], finish_reason: str | None = None) -> str:
    payload = {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "engine-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n"


def _streamed(monkeypatch, adapter: OpenAICompatAdapter) -> list[dict[str, Any]]:
    """Record each body *adapter* streams upstream, and answer it with a short stream."""
    sent: list[dict[str, Any]] = []
    adapter.http = AsyncHTTPClient()

    async def stream_post(*_args: Any, json: Any = None, **_kwargs: Any):
        sent.append(json)
        yield _chunk({"role": "assistant", "content": "1 2 3"})
        yield _chunk({}, finish_reason="stop")
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(adapter.http, "stream_post", stream_post)
    return sent


async def _send(
    adapter: OpenAICompatAdapter, messages: list[dict[str, Any]], *, stream: bool, **params: Any
) -> None:
    if stream:
        async for _frame in adapter.stream_chat_completion(messages, **params):
            pass
    else:
        await adapter.chat_completion(messages, **params)


def _limits(body: dict[str, Any]) -> dict[str, Any]:
    """The output-limit fields *body* carries."""
    return {field: body[field] for field in LIMIT_FIELDS if field in body}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
async def test_a_request_without_a_limit_is_sent_the_route_limit(monkeypatch, stream):
    adapter = _adapter()
    sent = _streamed(monkeypatch, adapter) if stream else _posted(monkeypatch, adapter)

    await _send(adapter, QUESTION, stream=stream)

    assert _limits(sent[0]) == {"max_tokens": LIMIT}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
async def test_a_prompt_near_the_window_is_sent_no_limit(monkeypatch, stream):
    """The prompt and the route's limit would overflow the window: nothing is sent, as before.

    The engine would refuse the request with the limit; without it, it stops
    where its window ends.
    """
    adapter = _adapter(context_length=32_768, max_output_length=16_384)
    sent = _streamed(monkeypatch, adapter) if stream else _posted(monkeypatch, adapter)

    await _send(adapter, LONG_PROMPT, stream=stream)

    assert _limits(sent[0]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("messages", "params", "sent_limit"),
    [
        (QUESTION, {"max_tokens": 100}, 100),
        (QUESTION, {"max_tokens": LIMIT * 4}, LIMIT),
        # The client's own limit goes on, as before, whatever room the prompt leaves.
        (LONG_PROMPT, {"max_tokens": 8_000}, 8_000),
        (QUESTION, {"max_completion_tokens": LIMIT * 4}, LIMIT),
        (QUESTION, {"max_completion_tokens": 300}, 300),
        (QUESTION, {"max_tokens": 300, "max_completion_tokens": 200}, 200),
        (QUESTION, {"max_tokens": 200, "max_completion_tokens": 300}, 200),
    ],
    ids=[
        "asked",
        "clamped",
        "long-prompt",
        "alias-clamped",
        "alias",
        "both-the-alias-smaller",
        "both-max-tokens-smaller",
    ],
)
async def test_a_client_limit_is_sent_as_one_max_tokens(monkeypatch, messages, params, sent_limit):
    # LONG_PROMPT and 8,000 tokens more do not fit this window: the client asked.
    adapter = _adapter(context_length=24_576)
    sent = _posted(monkeypatch, adapter)

    await adapter.chat_completion(messages, **params)

    assert _limits(sent[0]) == {"max_tokens": sent_limit}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra_body",
    [{"max_tokens": 512}, {"max_completion_tokens": 512}],
    ids=["max_tokens", "max_completion_tokens"],
)
async def test_a_limit_the_route_sends_in_extra_body_is_left_alone(monkeypatch, extra_body):
    adapter = _adapter(extra_body=dict(extra_body))
    sent = _posted(monkeypatch, adapter)

    await adapter.chat_completion(QUESTION)

    assert _limits(sent[0]) == extra_body


@pytest.mark.asyncio
async def test_a_route_without_an_output_limit_is_sent_none(monkeypatch):
    adapter = _adapter(max_output_length=0)
    sent = _posted(monkeypatch, adapter)

    await adapter.chat_completion(QUESTION)

    assert _limits(sent[0]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
@pytest.mark.parametrize(
    "limits",
    [{}, {"context_length": WINDOW, "max_output_length": LIMIT}],
    ids=["modelconfig-defaults", "values-nobody-declared"],
)
async def test_a_route_whose_limits_nobody_declared_is_sent_none(monkeypatch, limits, stream):
    """ModelConfig's 8,192-token window and 4,096-token output limit are no fact about an upstream.

    Nor are values a route was built with but nobody declared for it, such as
    another route's that a route restored from an old row copies. Such a route
    is sent no limit, as before.
    """
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="engine-model",
            name="engine-model",
            provider="vllm",
            base_url="https://engine.example/v1",
            **limits,
        )
    )
    sent = _streamed(monkeypatch, adapter) if stream else _posted(monkeypatch, adapter)

    await _send(adapter, QUESTION, stream=stream)

    assert adapter.config.token_limits_declared is False
    assert _limits(sent[0]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "declared"),
    [
        ({"context_length": WINDOW, "max_output_length": LIMIT}, True),
        ({"max_output_length": LIMIT}, False),
        ({"context_length": WINDOW}, False),
        ({}, False),
    ],
    ids=["both", "no-window", "no-output-limit", "neither"],
)
async def test_a_catalog_route_is_sent_its_limit_only_when_the_catalog_states_both(
    monkeypatch, limits, declared
):
    """The registry marks a route declared only when its catalog entry states both limits.

    Left out, a limit is ModelConfig's default; the window decides whether the
    output limit fits beside the prompt, so neither may stand in for the other.
    """
    entry = {
        "id": "engine-model",
        "provider": "vllm",
        "base_url": "https://engine.example/v1",
        **limits,
    }
    router = FixedRouter()
    register_models_text(router, json.dumps({"models": [entry]}))
    ((adapter, _weight),) = router.routes["engine-model"].adapters
    sent = _posted(monkeypatch, adapter)

    await adapter.chat_completion(QUESTION)

    assert adapter.config.token_limits_declared is declared
    assert _limits(sent[0]) == ({"max_tokens": LIMIT} if declared else {})


@pytest.mark.asyncio
async def test_an_embedding_request_carries_no_output_limit(monkeypatch):
    adapter = _adapter(model_type="embedding", max_output_length=0)
    reply = {
        "object": "list",
        "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
        "model": "engine-model",
        "usage": {"prompt_tokens": 1, "total_tokens": 1},
    }
    sent = _posted(monkeypatch, adapter, reply)

    await adapter.embeddings("hello")

    assert sent == [{"model": "engine-model", "input": "hello"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("params", "validated"),
    [
        ({}, {}),
        ({"max_tokens": 300}, {"max_tokens": 300}),
        ({"max_completion_tokens": 300}, {"max_tokens": 300}),
        ({"max_tokens": 300, "max_completion_tokens": 200}, {"max_tokens": 200}),
        ({"max_tokens": 200, "max_completion_tokens": 300}, {"max_tokens": 200}),
        ({"max_completion_tokens": LIMIT * 4}, {"max_tokens": LIMIT}),
        ({"max_tokens": None, "max_completion_tokens": 300}, {"max_tokens": 300}),
    ],
    ids=["none", "max-tokens", "alias", "alias-smaller", "max-tokens-smaller", "clamped", "null"],
)
async def test_validate_params_keeps_one_limit_the_smaller_within_the_route(params, validated):
    assert _adapter().validate_params(params) == validated
