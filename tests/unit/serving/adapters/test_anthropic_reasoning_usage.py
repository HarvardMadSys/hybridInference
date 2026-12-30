"""The reasoning count an OpenAI-compatible upstream reports survives /v1/messages.

Anthropic usage has no reasoning field and no total, so the translators keep
the upstream's own counts in an internal record that the adapter hands to the
router through ``usage_sink``; the Anthropic events and response stay
unchanged in shape. Nothing here derives a count from thinking text.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from serving.adapters.anthropic_translator import (
    INPUT_SEED_SINK_KEY,
    OPENAI_USAGE_SINK_KEY,
    OpenAIToAnthropicStreamTranslator,
    anthropic_output_tokens,
    openai_usage_record,
)
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.utils.tokens import estimate_text_tokens

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

ANTHROPIC_USAGE_KEYS = {
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
}
THINKING = "step one, step two, step three " * 10


# --- the usage record ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("usage", "reasoning"),
    [
        ({"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}, None),
        ({"prompt_tokens": 5, "completion_tokens": 7, "reasoning_tokens": 0}, 0),
        ({"completion_tokens_details": {"reasoning_tokens": 0}}, 0),
        ({"reasoning_tokens": -3}, None),
        ({"reasoning_tokens": "many"}, None),
    ],
    ids=["unreported", "zero", "nested-zero", "negative", "text"],
)
def test_the_record_keeps_only_a_reported_reasoning_count(usage, reasoning):
    assert openai_usage_record(usage)["reasoning_tokens"] == reasoning


@pytest.mark.parametrize(
    ("usage", "output"),
    [
        # DeepSeek / OpenAI: total = prompt + completion proves inclusion.
        (
            {
                "prompt_tokens": 10,
                "completion_tokens": 30,
                "total_tokens": 40,
                "reasoning_tokens": 20,
            },
            30,
        ),
        # Gemini: total = prompt + completion + reasoning proves exclusion.
        (
            {
                "prompt_tokens": 10,
                "completion_tokens": 30,
                "total_tokens": 60,
                "reasoning_tokens": 20,
            },
            50,
        ),
        # No total: the billing rule's conservative default, shared with chat.
        ({"prompt_tokens": 10, "completion_tokens": 30, "reasoning_tokens": 20}, 50),
        ({"prompt_tokens": 10, "completion_tokens": 30, "reasoning_tokens": 0}, 30),
        ({"prompt_tokens": 10, "completion_tokens": 30}, 30),
    ],
    ids=["included", "excluded", "no-total", "zero", "unreported"],
)
def test_anthropic_output_counts_reasoning_exactly_once(usage, output):
    assert anthropic_output_tokens(openai_usage_record(usage)) == output


# --- the translators --------------------------------------------------------------------


def _response(usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "chatcmpl-x",
        "choices": [
            {
                "message": {"role": "assistant", "reasoning_content": THINKING, "content": "hi"},
                "finish_reason": "stop",
            }
        ],
        "usage": usage,
    }


def _chunk(delta: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"choices": [{"index": 0, "delta": delta or {}}] if delta else []}
    payload.update(extra)
    return payload


def test_the_stream_translator_merges_usage_split_across_chunks():
    translator = OpenAIToAnthropicStreamTranslator(model="m")
    wire = b"".join(
        [
            *translator.feed(_chunk({"reasoning_content": THINKING})),
            *translator.feed(_chunk(usage={"prompt_tokens": 10, "total_tokens": 60})),
            *translator.feed(
                _chunk(
                    usage={
                        "completion_tokens": 30,
                        "completion_tokens_details": {"reasoning_tokens": 20},
                    }
                )
            ),
            *translator.finalize(),
        ]
    )

    assert translator.openai_usage == {
        "prompt_tokens": 10,
        "completion_tokens": 30,
        "total_tokens": 60,
        "reasoning_tokens": 20,
    }
    delta = next(
        json.loads(line[len(b"data: ") :])
        for line in wire.split(b"\n")
        if b'"message_delta"' in line
    )
    assert set(delta["usage"]) <= ANTHROPIC_USAGE_KEYS
    assert delta["usage"]["output_tokens"] == 50
    assert b"reasoning_tokens" not in wire
    assert b"total_tokens" not in wire


# --- the adapter's sink -----------------------------------------------------------------


class _Adapter(BaseAdapter):
    """An OpenAI-native adapter whose upstream is a scripted list of stream chunks."""

    def __init__(
        self, chunks: list[dict[str, Any] | Exception], response: dict[str, Any] | None = None
    ):
        super().__init__(ModelConfig(id="m", name="m", provider="p", base_url="http://x"))
        self._chunks = chunks
        self._response = response or {}

    async def chat_completion(self, messages, **params) -> dict[str, Any]:
        return self._response

    async def stream_chat_completion(
        self, messages, **params
    ) -> AsyncGenerator[dict[str, Any], None]:
        for item in self._chunks:
            if isinstance(item, Exception):
                raise item
            yield item


BODY = {"model": "m", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
USAGE = {"prompt_tokens": 10, "completion_tokens": 30, "total_tokens": 40, "reasoning_tokens": 20}


def _stream_chunks(usage: dict[str, Any] | None = USAGE) -> list[dict[str, Any] | Exception]:
    chunks: list[dict[str, Any] | Exception] = [
        _chunk({"reasoning_content": THINKING}),
        _chunk({"content": "answer"}),
    ]
    if usage is not None:
        chunks.append(_chunk(usage=usage))
    return chunks


@pytest.mark.asyncio
async def test_a_stream_closed_before_usage_arrives_leaves_the_sink_unflushed():
    sink: dict[str, Any] = {"input_tokens": 0, "output_tokens": 0}
    stream = _Adapter(_stream_chunks()).stream_messages(BODY, request_id="r", usage_sink=sink)
    async for frame in stream:
        if b"thinking_delta" in frame:
            break
    await stream.aclose()

    # The router recovers this case by estimation; nothing was reported. The
    # estimate message_start was seeded with is declared as one, not as a count.
    seed = sink.pop(INPUT_SEED_SINK_KEY)
    assert isinstance(seed, int)
    assert seed > 0
    assert sink == {"input_tokens": 0, "output_tokens": 0}


@pytest.mark.asyncio
async def test_the_seed_counts_tool_definitions_as_written():
    """Escaped to ASCII, a Chinese description would count several times its tokens."""
    description = "查询一个城市的天气预报。" * 20

    async def seed(text: str) -> int:
        tool = {"name": "weather", "description": text, "input_schema": {"type": "object"}}
        sink: dict[str, Any] = {}
        body = {**BODY, "tools": [tool]}
        async for _ in _Adapter(_stream_chunks()).stream_messages(
            body, request_id="r", usage_sink=sink
        ):
            pass
        return sink[INPUT_SEED_SINK_KEY]

    added = await seed(f"Forecast. {description}") - await seed("Forecast. ")
    assert added == pytest.approx(estimate_text_tokens(description), abs=2)


@pytest.mark.asyncio
async def test_a_failed_stream_does_not_flush_usage_it_saw():
    sink: dict[str, Any] = {"input_tokens": 0, "output_tokens": 0}
    chunks = [*_stream_chunks(), RuntimeError("upstream reset")]
    with pytest.raises(RuntimeError):
        async for _ in _Adapter(chunks).stream_messages(BODY, request_id="r", usage_sink=sink):
            pass

    assert OPENAI_USAGE_SINK_KEY not in sink


@pytest.mark.asyncio
async def test_each_call_fills_only_its_own_sink():
    first: dict[str, Any] = {}
    second: dict[str, Any] = {}
    await _Adapter([], response=_response(USAGE)).messages(BODY, request_id="a", usage_sink=first)
    await _Adapter([], response=_response({"prompt_tokens": 1, "completion_tokens": 2})).messages(
        BODY, request_id="b", usage_sink=second
    )

    assert first[OPENAI_USAGE_SINK_KEY]["reasoning_tokens"] == 20
    assert second[OPENAI_USAGE_SINK_KEY]["reasoning_tokens"] is None


# --- a reported zero is not "unreported" -------------------------------------------------
