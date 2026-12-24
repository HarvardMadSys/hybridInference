"""Text completions (``/v1/completions``) on an engine route (issue #2284).

The prompt goes to the engine's completions path unchanged, never inside a
chat message, and the answer comes back in the chat shape the execution reads:
the ``text`` as the message content, with its logprobs and usage as they were.
Only vLLM and SGLang routes without an admission process serve it.
"""

from __future__ import annotations

import json
import json as json_module
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.protocols.text_completions import TEXT_COMPLETION_PARAM, TextCompletion

_LOGPROBS = {
    "tokens": [" upon", " a"],
    "token_logprobs": [-0.1, -0.2],
    "top_logprobs": [{" upon": -0.1}, {" a": -0.2}],
    "text_offset": [9, 14],
}

_RESPONSE = {
    "id": "cmpl-engine",
    "object": "text_completion",
    "model": "meta-llama/Llama-3.1-70B",
    "choices": [
        {
            "index": 0,
            "text": " upon a",
            "logprobs": _LOGPROBS,
            "finish_reason": "length",
            "stop_reason": None,
        }
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
}

#: The chat body's one message, which only the gateway reads.
_MESSAGES = [{"role": "user", "content": "Once upon"}]


def _adapter(
    kind: str = "vllm", *supported: str, base_url: str = "http://engine.local/v1", **config: Any
) -> OpenAICompatAdapter:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="llama-3.1-70b-base",
            name="Llama 3.1 70B Base",
            provider=kind,
            base_url=base_url,
            provider_model_id="meta-llama/Llama-3.1-70B",
            supported_params=["temperature", "max_tokens", *supported],
            max_output_length=4096,
            **config,
        )
    )
    adapter.registered_kind = kind
    adapter.http = MagicMock()
    return adapter


def _text(prompt: Any = "Once upon", **fields: Any) -> TextCompletion:
    return TextCompletion(prompt=prompt, **fields)


async def _sent(adapter: OpenAICompatAdapter, text: TextCompletion, **params: Any):
    post = AsyncMock(return_value=_RESPONSE)
    adapter._post_with_pool = post
    answer = await adapter.chat_completion(_MESSAGES, **params, **{TEXT_COMPLETION_PARAM: text})
    url, payload = post.call_args.args[:2]
    return url, payload, answer


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kind", "serves"), [("vllm", True), ("sglang", True), ("openai_compat", False), ("zai", False)]
)
def test_only_an_engine_route_serves_text_completions(kind, serves):
    assert _adapter(kind).serves_text_completions is serves


@pytest.mark.unit
def test_an_engine_behind_an_admission_process_does_not_serve_them():
    adapter = _adapter(
        "sglang",
        admission="nimbus",
        admission_lease_socket="/run/nimbus.sock",
        deployment_type="self_hosted",
    )

    assert adapter.serves_text_completions is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_prompt_goes_to_the_completions_path_unchanged():
    url, payload, _answer = await _sent(_adapter(), _text("Once upon"), temperature=0.0)

    assert url == "http://engine.local/v1/completions"
    assert payload["prompt"] == "Once upon"
    assert "messages" not in payload
    assert payload["model"] == "meta-llama/Llama-3.1-70B"
    assert payload["temperature"] == 0.0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_token_id_prompt_goes_as_its_ids():
    _url, payload, _answer = await _sent(_adapter(), _text([128000, 12805, 5304]))

    assert payload["prompt"] == [128000, 12805, 5304]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("base_url", "chat_path", "expected"),
    [
        ("http://engine.local/v1", None, "http://engine.local/v1/completions"),
        ("http://engine.local", None, "http://engine.local/v1/completions"),
        (
            "http://engine.local",
            "/serve/v1/chat/completions",
            "http://engine.local/serve/v1/completions",
        ),
    ],
)
def test_the_completions_path_sits_beside_the_chat_path(base_url, chat_path, expected):
    adapter = _adapter(base_url=base_url, chat_path=chat_path)

    assert adapter._build_completions_url() == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_without_a_limit_the_engine_default_applies_as_on_openai():
    _url, payload, _answer = await _sent(_adapter(), _text())

    assert "max_tokens" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_limit_is_clamped_to_the_route_and_zero_goes_through():
    _url, clamped, _answer = await _sent(_adapter(), _text(max_tokens=100_000), max_tokens=100_000)
    _url, scoring, _answer = await _sent(_adapter(), _text(max_tokens=0, echo=True, logprobs=1))

    assert clamped["max_tokens"] == 4096
    assert scoring["max_tokens"] == 0
    assert scoring["echo"] is True
    assert scoring["logprobs"] == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_openais_parameters_always_go_and_the_engines_own_follow_supported_params():
    params = {
        "seed": 7,
        "presence_penalty": 0.5,
        "frequency_penalty": 0.25,
        "stop": ["\n"],
        "top_k": 20,
        "min_p": 0.1,
        "logprob_token_ids": [3, 4],
    }
    text = _text(suffix="end", logit_bias={"50256": -100.0})
    _url, undeclared, _answer = await _sent(_adapter(), text, **params)
    _url, declared, _answer = await _sent(
        _adapter("vllm", "top_k", "min_p", "logprob_token_ids"), text, **params
    )

    for payload in (undeclared, declared):
        assert payload["seed"] == 7
        assert payload["presence_penalty"] == 0.5
        assert payload["frequency_penalty"] == 0.25
        assert payload["stop"] == ["\n"]
        assert payload["suffix"] == "end"
        assert payload["logit_bias"] == {"50256": -100.0}
    for name in ("top_k", "min_p", "logprob_token_ids"):
        assert name not in undeclared
        assert declared[name] == params[name]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_chats_own_fields_stay_off_the_completions_request():
    adapter = _adapter(
        extra_body={
            "chat_template_kwargs": {"enable_thinking": False},
            "skip_special_tokens": False,
        }
    )

    _url, payload, _answer = await _sent(adapter, _text(), logprobs=True, top_logprobs=5)

    assert "chat_template_kwargs" not in payload
    assert payload["skip_special_tokens"] is False
    # Chat's logprobs switch is not the completions count.
    assert "logprobs" not in payload
    assert "top_logprobs" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_answer_comes_back_as_the_chat_shape_with_its_logprobs_and_usage():
    _url, _payload, answer = await _sent(_adapter(), _text())

    (choice,) = answer["choices"]
    assert choice["message"]["content"] == " upon a"
    assert choice["logprobs"] == _LOGPROBS
    assert choice["finish_reason"] == "length"
    assert answer["usage"]["prompt_tokens"] == 3
    assert answer["usage"]["completion_tokens"] == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_route_that_serves_none_refuses_rather_than_answer_as_chat():
    adapter = _adapter("zai")
    adapter._post_with_pool = AsyncMock(return_value=_RESPONSE)

    with pytest.raises(ValueError, match="does not serve /v1/completions"):
        await adapter.chat_completion(_MESSAGES, **{TEXT_COMPLETION_PARAM: _text()})
    adapter._post_with_pool.assert_not_called()


def _frame(text: str, **choice: Any) -> str:
    return "data: " + json.dumps(
        {
            "id": "cmpl-engine",
            "object": "text_completion",
            "model": "meta-llama/Llama-3.1-70B",
            "choices": [{"index": 0, "text": text, **choice}],
        }
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_stream_is_read_from_the_completions_path_as_chat_chunks():
    adapter = _adapter(include_usage_in_stream=True)
    sent: dict[str, Any] = {}
    usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}

    async def _stream_post(*, url, json, headers, timeout):
        sent.update(url=url, json=json)
        yield _frame(" upon", logprobs=_LOGPROBS, finish_reason=None)
        yield _frame(" a", logprobs=None, finish_reason="length")
        yield "data: " + json_module.dumps({"choices": [], "usage": usage})
        yield "data: [DONE]"

    adapter.http.stream_post = _stream_post
    frames = [
        frame
        async for frame in adapter.stream_chat_completion(
            _MESSAGES, stream=True, **{TEXT_COMPLETION_PARAM: _text()}
        )
    ]

    assert sent["url"] == "http://engine.local/v1/completions"
    assert sent["json"]["prompt"] == "Once upon"
    assert sent["json"]["stream"] is True
    assert sent["json"]["stream_options"] == {"include_usage": True}
    assert "messages" not in sent["json"]
    chunks = [frame for frame in frames if isinstance(frame, dict)]
    text = "".join(
        choice.get("delta", {}).get("content") or ""
        for chunk in chunks
        for choice in chunk.get("choices") or []
    )
    assert text == " upon a"
    assert any(
        choice.get("logprobs") == _LOGPROBS
        for chunk in chunks
        for choice in chunk.get("choices") or []
    )
    assert any(
        choice.get("finish_reason") == "length"
        for chunk in chunks
        for choice in chunk.get("choices") or []
    )
    assert any(chunk.get("usage", {}).get("completion_tokens") == 2 for chunk in chunks)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_streamed_text_is_never_rewritten_by_a_processor():
    """A ``<think>`` in a base model's text is text: no reasoning processor strips it."""
    adapter = _adapter(processor="think_block")

    async def _stream_post(*, url, json, headers, timeout):
        yield _frame("<think>a</think>b", finish_reason="stop")
        yield "data: [DONE]"

    adapter.http.stream_post = _stream_post
    frames = [
        frame
        async for frame in adapter.stream_chat_completion(
            _MESSAGES, stream=True, **{TEXT_COMPLETION_PARAM: _text()}
        )
    ]

    text = "".join(
        choice.get("delta", {}).get("content") or ""
        for frame in frames
        if isinstance(frame, dict)
        for choice in frame.get("choices") or []
    )
    assert text == "<think>a</think>b"
