"""Tests for output-token logprobs on OpenAI-compatible routes.

vLLM and sglang return ``logprobs`` when asked; most hosted APIs reject the
field or ignore it. So the request fields travel only to models whose
``supported_params`` declare them, and whatever the upstream returns has to
reach the client on every path: non-streaming, streamed, and streamed upstream
but buffered into one JSON body (``force_chat_completions_streaming``).

``logprob_token_ids`` a route would drop are refused instead: only a route
whose adapter forwards them and whose ``supported_params`` declare them takes
them, and a request is served only when every route that may serve it does.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig, logprob_token_ids_refusal, takes_logprob_token_ids
from serving.adapters.claude import ClaudeAdapter
from serving.adapters.gemini import GeminiAdapter
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.openrouter import OpenRouterAdapter
from serving.protocols.request_limits import MAX_LOGPROB_TOKEN_IDS
from serving.schemas import ChatCompletionRequest
from serving.servers.routers.completions import _streaming_response_with_keepalive

_TOKEN = {
    "token": "Yes",
    "logprob": -0.01,
    "bytes": [89, 101, 115],
    "top_logprobs": [
        {"token": "Yes", "logprob": -0.01, "bytes": [89, 101, 115]},
        {"token": "No", "logprob": -4.6, "bytes": [78, 111]},
    ],
}
_LOGPROBS = {"content": [_TOKEN]}

_RESPONSE = {
    "choices": [
        {
            "message": {"role": "assistant", "content": "Yes"},
            "finish_reason": "length",
            "logprobs": _LOGPROBS,
        }
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
}


def _adapter(*supported: str) -> OpenAICompatAdapter:
    config = ModelConfig(
        id="allam-7b",
        name="ALLaM 7B",
        provider="vllm",
        base_url="http://mock.local/v1",
        provider_model_id="humain-ai/ALLaM-7B-Instruct-preview",
        supported_params=["temperature", "max_tokens", *supported],
    )
    adapter = OpenAICompatAdapter(config)
    adapter.http = MagicMock()
    return adapter


def _chunk(content: str, **choice: Any) -> str:
    return "data: " + json.dumps(
        {"id": "c1", "choices": [{"index": 0, "delta": {"content": content}, **choice}]}
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_logprobs_never_reach_a_model_that_does_not_declare_them():
    adapter = _adapter()
    post = AsyncMock(return_value=_RESPONSE)
    adapter._post_with_pool = post

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}], logprobs=True, top_logprobs=5
    )

    sent = post.call_args.args[1]
    assert "logprobs" not in sent
    assert "top_logprobs" not in sent
    assert "logprob_token_ids" not in sent


@pytest.mark.unit
@pytest.mark.asyncio
async def test_logprob_token_ids_reach_a_model_that_declares_them():
    adapter = _adapter("logprobs", "logprob_token_ids")
    post = AsyncMock(return_value=_RESPONSE)
    adapter._post_with_pool = post

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}], logprobs=True, logprob_token_ids=[32, 33]
    )

    sent = post.call_args.args[1]
    assert sent["logprobs"] is True
    assert sent["logprob_token_ids"] == [32, 33]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_model_that_declares_logprobs_alone_gets_no_token_ids():
    adapter = _adapter("logprobs", "top_logprobs")
    post = AsyncMock(return_value=_RESPONSE)
    adapter._post_with_pool = post

    await adapter.chat_completion(
        [{"role": "user", "content": "hi"}], logprobs=True, logprob_token_ids=[32, 33]
    )

    sent = post.call_args.args[1]
    assert sent["logprobs"] is True
    assert "logprob_token_ids" not in sent


def _config(*supported: str) -> ModelConfig:
    return ModelConfig(
        id="allam-7b",
        name="ALLaM 7B",
        provider="vllm",
        base_url="http://mock.local/v1",
        api_key="key",
        supported_params=["temperature", "max_tokens", *supported],
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("adapter_class", "takes"),
    [
        (OpenAICompatAdapter, True),
        (OpenRouterAdapter, True),
        # Their requests are built field by field, and this is no field of theirs.
        (ClaudeAdapter, False),
        (AnthropicAdapter, False),
        (GeminiAdapter, False),
    ],
)
def test_a_route_takes_logprob_token_ids_only_where_its_adapter_forwards_them(adapter_class, takes):
    assert takes_logprob_token_ids(adapter_class(_config("logprobs", "logprob_token_ids"))) is takes
    assert takes_logprob_token_ids(adapter_class(_config("logprobs", "top_logprobs"))) is False


@pytest.mark.unit
def test_logprob_token_ids_are_refused_unless_every_route_takes_them():
    takes = _adapter("logprobs", "logprob_token_ids")
    drops = _adapter("logprobs")

    assert logprob_token_ids_refusal("allam-7b", [takes, takes]) is None
    for routes in ([drops], [takes, drops], [drops, takes]):
        assert (
            logprob_token_ids_refusal("allam-7b", routes)
            == "Model 'allam-7b' does not support logprob_token_ids"
        )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_streamed_answer_keeps_the_upstream_logprobs():
    adapter = _adapter("logprobs", "top_logprobs")

    async def _stream_post(*, url, json, headers, timeout):
        yield _chunk("Yes", logprobs=_LOGPROBS, finish_reason="length")
        yield "data: [DONE]"

    adapter.http.stream_post = _stream_post
    frames = [
        frame
        async for frame in adapter.stream_chat_completion(
            [{"role": "user", "content": "hi"}], stream=True, logprobs=True
        )
    ]

    choices = [
        choice
        for frame in frames
        if frame.startswith("data: {")
        for choice in json.loads(frame[6:]).get("choices") or []
    ]
    assert any(choice.get("logprobs") == _LOGPROBS for choice in choices)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_stream_keeps_the_logprobs_of_tokens_without_text():
    """Part of a character, or the stop token: a token with logprobs and no text."""
    tokens = [{**_TOKEN, "token": name} for name in ("b1", "b2", "eos")]
    adapter = _adapter("logprobs")

    async def _stream_post(*, url, json, headers, timeout):
        yield _chunk("", logprobs={"content": [tokens[0]]})
        yield _chunk("é", logprobs={"content": [tokens[1]]})
        yield _chunk("", logprobs={"content": [tokens[2]]}, finish_reason="stop")
        yield "data: [DONE]"

    adapter.http.stream_post = _stream_post
    frames = [
        json.loads(frame[6:])["choices"][0]
        async for frame in adapter.stream_chat_completion(
            [{"role": "user", "content": "hi"}], stream=True, logprobs=True
        )
        if frame.startswith("data: {")
    ]

    relayed = [t["token"] for c in frames if c.get("logprobs") for t in c["logprobs"]["content"]]
    assert relayed == ["b1", "b2", "eos"]
    assert [c["finish_reason"] for c in frames if c["finish_reason"]] == ["stop"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_buffered_stream_joins_the_logprobs_of_every_chunk():
    second = {**_TOKEN, "token": "!"}

    async def _chunks():
        yield _chunk("Yes", logprobs={"content": [_TOKEN]})
        yield _chunk("!", logprobs={"content": [second]}, finish_reason="stop")
        yield "data: [DONE]"

    body = b"".join(
        [
            part
            async for part in _streaming_response_with_keepalive(
                _chunks(), request_id="req_1", model="allam-7b", request_headers={}
            )
        ]
    )

    choice = json.loads(body)["choices"][0]
    assert choice["message"]["content"] == "Yes!"
    assert choice["logprobs"] == {"content": [_TOKEN, second]}


@pytest.mark.unit
def test_logprob_token_ids_are_bounded_non_negative_integers():
    message = [{"role": "user", "content": "hi"}]
    ids = list(range(MAX_LOGPROB_TOKEN_IDS))
    request = ChatCompletionRequest(
        model="m", messages=message, logprobs=True, logprob_token_ids=ids
    )
    assert request.logprob_token_ids == ids
    for bad in ([*ids, 0], [-1], [True], [1.5], ["7"]):
        with pytest.raises(ValidationError):
            ChatCompletionRequest(model="m", messages=message, logprobs=True, logprob_token_ids=bad)


@pytest.mark.unit
@pytest.mark.parametrize("logprobs", [None, False])
def test_logprob_token_ids_need_logprobs(logprobs):
    message = [{"role": "user", "content": "hi"}]
    with pytest.raises(ValidationError, match="logprob_token_ids needs logprobs set to true"):
        ChatCompletionRequest(
            model="m", messages=message, logprobs=logprobs, logprob_token_ids=[32]
        )
    # An empty list asks for nothing, as vLLM reads it.
    assert (
        ChatCompletionRequest(
            model="m", messages=message, logprobs=logprobs, logprob_token_ids=[]
        ).logprob_token_ids
        == []
    )


@pytest.mark.unit
def test_top_logprobs_is_capped_at_twenty():
    message = [{"role": "user", "content": "hi"}]
    assert ChatCompletionRequest(model="m", messages=message, top_logprobs=20).top_logprobs == 20
    with pytest.raises(ValidationError):
        ChatCompletionRequest(model="m", messages=message, top_logprobs=21)
