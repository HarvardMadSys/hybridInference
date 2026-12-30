"""JSON nested past what ``json`` handles must not fail a request or a delivered reply.

``json.loads`` raises ``RecursionError``, which is no ``ValueError``, and
``json.dumps`` raises it for values ``loads`` just managed. A model that wrote
such tool arguments ended a stream as failed after its answer was delivered,
and the caller was charged nothing.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from serving.adapters.anthropic_translator import (
    OpenAIToAnthropicStreamTranslator,
    anthropic_request_to_openai,
    openai_response_to_anthropic,
)
from serving.adapters.base import ModelConfig
from serving.adapters.claude_format import convert_messages
from serving.adapters.gemini import GeminiAdapter
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.processors import GLMProcessor, QwenCoderProcessor
from serving.http import _dump_json
from serving.protocols.responses_translator import ResponsesStreamTranslator
from serving.utils.tool_json import MAX_TOOL_JSON_DEPTH, loads_tool_json


def _nested(depth: int) -> str:
    return "[" * depth + "]" * depth


def _decodable_limit() -> int:
    """The deepest nesting ``json.loads`` takes here."""
    low, high = 1, 200_000
    while low < high:
        middle = (low + high + 1) // 2
        try:
            json.loads(_nested(middle))
            low = middle
        except RecursionError:
            high = middle - 1
    return low


#: Past the decoder's limit, and just under it, where only encoding fails.
DEPTHS = [pytest.param(200_000, id="undecodable"), pytest.param(None, id="unencodable")]


def _text(depth: int | None) -> str:
    return _nested(depth if depth is not None else _decodable_limit() - 3)


def test_the_depth_limit_counts_levels_not_brackets():
    assert loads_tool_json(_nested(MAX_TOOL_JSON_DEPTH)) is not None
    with pytest.raises(ValueError):
        loads_tool_json(_nested(MAX_TOOL_JSON_DEPTH + 1))
    wide = "[" + ",".join(["[]"] * 5000) + "]"
    assert len(loads_tool_json(wide)) == 5000


@pytest.mark.parametrize("depth", DEPTHS)
def test_qwen_and_glm_keep_such_a_parameter_as_text(depth):
    value = _text(depth)
    qwen = QwenCoderProcessor()._parse_qwen_tool_xml(
        f"<tool_call><function=f><parameter=a>{value}</parameter></function></tool_call>"
    )
    glm = GLMProcessor()._parse_glm_tool_xml(
        f"<tool_call>f\n<arg_key>a</arg_key><arg_value>{value}</arg_value></tool_call>"
    )
    for calls in (qwen, glm):
        assert calls is not None
        assert json.loads(calls[0]["function"]["arguments"]) == {"a": value}


@pytest.mark.parametrize("depth", DEPTHS)
def test_a_translated_reply_with_such_arguments_can_be_sent(depth):
    arguments = f'{{"a": {_text(depth)}}}'
    reply = openai_response_to_anthropic(
        {
            "choices": [
                {
                    "message": {
                        "content": "answer",
                        "tool_calls": [
                            {"id": "c1", "function": {"name": "f", "arguments": arguments}}
                        ],
                    }
                }
            ]
        },
        model="m",
    )
    assert reply["content"][1]["input"] == {}
    json.dumps(reply)


def test_a_translated_stream_with_such_arguments_finishes():
    def frame(delta: dict, finish: str | None = None) -> dict:
        choice = {"index": 0, "delta": delta, "finish_reason": finish}
        return {"choices": [choice]}

    def call(index: int, arguments: str) -> dict:
        function = {"name": f"f{index}", "arguments": arguments}
        return {"tool_calls": [{"index": index, "id": f"c{index}", "function": function}]}

    translator = OpenAIToAnthropicStreamTranslator(model="m")
    out = b"".join(
        event
        for data in (
            frame({"content": "answer"}),
            frame(call(0, f'{{"a": {_nested(200_000)}}}')),
            frame(call(1, "{}")),
            frame({}, "tool_calls"),
        )
        for event in translator.feed(data)
    ) + b"".join(translator.finalize())

    assert b"answer" in out
    parsed_events = [
        json.loads(line[6:])
        for line in out.decode("utf-8").splitlines()
        if line.startswith("data: ")
    ]
    assert any(ev.get("content_block", {}).get("name") == "f1" for ev in parsed_events)
    assert b"message_stop" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("feed", ["messages", "responses"])
async def test_a_stream_frame_nested_too_deeply_is_skipped(feed):
    adapter = OpenAICompatAdapter(
        ModelConfig(id="m", name="m", provider="mock", base_url="https://mock.example", api_key="k")
    )

    async def frames(*_args, **_kwargs):
        yield f'data: {{"x": {_nested(200_000)}}}\n\n'
        yield 'data: {"choices": [{"index": 0, "delta": {"content": "answer"}}]}\n\n'
        yield 'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}\n\n'
        yield "data: [DONE]\n\n"

    adapter.http = MagicMock(stream_post=frames)
    chunks = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "x"}])]

    if feed == "messages":
        translator = OpenAIToAnthropicStreamTranslator(model="m")
        out = b"".join(event for chunk in chunks for event in translator.feed(chunk)).decode()
    else:
        translator = ResponsesStreamTranslator(
            response_id="r", model="m", created_at=0, request_body={}
        )
        out = "".join(event for chunk in chunks for event in translator.feed(chunk))
    assert "answer" in out


@pytest.mark.asyncio
async def test_an_upstream_frame_nested_too_deeply_does_not_end_the_stream():
    """Some engines stream ``arguments`` as a decoded object, as deep as the model wrote it."""
    adapter = OpenAICompatAdapter(
        ModelConfig(id="m", name="m", provider="mock", base_url="https://mock.example", api_key="k")
    )

    async def frames(*_args, **_kwargs):
        call = f'{{"index": 0, "function": {{"name": "f", "arguments": {_nested(200_000)}}}}}'
        yield 'data: {"choices": [{"index": 0, "delta": {"content": "answer"}}]}'
        yield f'data: {{"choices": [{{"index": 0, "delta": {{"tool_calls": [{call}]}}}}]}}'
        yield 'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}'
        yield "data: [DONE]"

    adapter.http = MagicMock(stream_post=frames)
    out = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "x"}])]
    assert any(
        isinstance(chunk, dict)
        and any(
            (choice.get("delta") or {}).get("content") == "answer"
            for choice in chunk.get("choices") or ()
        )
        for chunk in out
    )
    assert isinstance(out[-1], str) and out[-1].strip() == "data: [DONE]"


@pytest.mark.parametrize("depth", DEPTHS)
def test_a_tool_use_input_sent_as_such_a_string_becomes_an_empty_object(depth):
    """One poisoned historical call must not fail every later turn of a conversation."""
    messages, _params = anthropic_request_to_openai(
        {
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "f",
                            "input": f'{{"a": {_text(depth)}}}',
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
                },
            ]
        }
    )
    assert messages[0]["tool_calls"][0]["function"]["arguments"] == "{}"


@pytest.mark.parametrize("depth", DEPTHS)
def test_a_chat_history_with_such_arguments_can_be_sent(depth):
    arguments = f'{{"a": {_text(depth)}}}'
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": arguments}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": arguments},
    ]
    claude = convert_messages(messages)
    assert claude[0]["content"][0]["input"] == {}
    _dump_json({"messages": claude})

    gemini = GeminiAdapter._convert_messages_to_gemini(None, messages)
    assert gemini["contents"][0]["parts"][0]["functionCall"]["args"] == {}
    _dump_json(gemini)
