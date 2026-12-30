"""Converting a history or a tool takes time linear in its size.

The request limits (``serving/protocols/request_limits.py``) admit as many
messages as they do because the work on each is small. A run of messages of one
kind can become a single message for a provider, and each converter must extend
that message, not go over all of it again for every one that joins it. The same
holds for a tool's schema with one union inside another.

The tests count the thread's CPU time and run without the coverage tracer (the
``untraced`` fixture). The bound is generous: a conversion needs a small part of
it, and took several times as long when it started over for every message.
"""

from __future__ import annotations

import time

import pytest

from serving.adapters.anthropic_translator import normalize_inline_system
from serving.adapters.base import ModelConfig
from serving.adapters.claude_format import convert_messages
from serving.adapters.gemini import GeminiAdapter
from serving.adapters.profiles import _enforce_minimax_tool_adjacency

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("untraced")]

BOUND_S = 1.5

USER = {"role": "user", "content": "hi"}
CALL = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}
TURN = {"role": "assistant", "content": "x", "tool_calls": [CALL]}
RESULT = {"role": "tool", "tool_call_id": "c", "content": "1"}


@pytest.fixture
def gemini() -> GeminiAdapter:
    return GeminiAdapter(
        ModelConfig(id="g", name="g", provider="gemini", base_url="https://mock", api_key="k")
    )


def _within_bound(convert, value):
    started = time.thread_time()
    converted = convert(value)
    elapsed = time.thread_time() - started
    assert elapsed < BOUND_S, f"took {elapsed:.2f}s"
    return converted


def test_a_run_of_assistant_messages_becomes_one_claude_message():
    n = 10_000

    converted = _within_bound(convert_messages, [USER] + [TURN] * n)

    assert [message["role"] for message in converted] == ["user", "assistant"]
    # All text comes before the first tool call.
    kinds = [block["type"] for block in converted[1]["content"]]
    assert kinds == ["text"] * n + ["tool_use"] * n


def test_a_run_of_tool_results_stays_behind_its_minimax_call():
    messages = [USER, TURN] + [RESULT] * 20_000

    assert _within_bound(_enforce_minimax_tool_adjacency, messages) == messages


def test_a_run_of_tool_results_becomes_one_gemini_content(gemini):
    n = 20_000

    body = _within_bound(gemini._convert_messages_to_gemini, [USER, TURN] + [RESULT] * n)

    assert [len(content["parts"]) for content in body["contents"]] == [1, 2, n]


def test_a_run_of_inline_system_messages_joins_the_user_message_before_it():
    n = 50_000
    inline = {"role": "system", "content": "x"}

    body = _within_bound(normalize_inline_system, {"messages": [USER] + [inline] * n})

    (message,) = body["messages"]
    assert len(message["content"]) == 1 + n


@pytest.mark.parametrize(
    ("depth", "beside"),
    [
        (1_000, lambda level: {} if level else {f"x-{i}": i for i in range(40_000)}),
        (20_000, lambda level: {"$ref": f"#/$defs/{level}"}),
    ],
    ids=["keywords beside the outermost", "a ref beside each"],
)
def test_a_union_inside_another_is_resolved_once(gemini, depth, beside):
    schema: dict = {"type": "integer"}
    for level in reversed(range(depth)):
        schema = {"anyOf": [schema], **beside(level)}
    parameters = {"type": "object", "properties": {"p": schema}}
    tool = {"type": "function", "function": {"name": "f", "parameters": parameters}}

    ((declared,),) = (
        converted["functionDeclarations"]
        for converted in _within_bound(gemini._convert_tools, [tool])
    )

    assert declared["parameters"]["properties"] == {"p": {"type": "integer"}}
