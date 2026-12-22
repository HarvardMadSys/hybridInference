"""Thinking from an earlier turn, sent back in a ``/v1/messages`` conversation.

A reasoning model's chain of thought leaves this surface as a ``thinking``
block, and an Anthropic client returns the assistant turn unchanged on the next
request. Translated for an OpenAI-compatible upstream, that block is the
assistant message's reasoning: vLLM and SGLang read it as ``reasoning`` or
``reasoning_content``, and DeepSeek documents ``reasoning_content``. The chat
surface already forwards a ``reasoning_content`` that a client sends (#2137).
"""

from __future__ import annotations

from typing import Any

import pytest

from serving.adapters.anthropic_translator import anthropic_request_to_openai
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter

TOOLS = [
    {
        "name": "read_file",
        "description": "",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }
]
THOUGHT = "I should read a.txt first."
TOOL_USE = {"type": "tool_use", "id": "call_1", "name": "read_file", "input": {"path": "a.txt"}}
TOOL_RESULT = {"type": "tool_result", "tool_use_id": "call_1", "content": "hello"}


def _translate(*assistant_blocks: dict[str, Any], then: Any) -> list[dict[str, Any]]:
    body = {
        "model": "deepseek-flash",
        "max_tokens": 64,
        "tools": TOOLS,
        "messages": [
            {"role": "user", "content": "What is in a.txt?"},
            {"role": "assistant", "content": list(assistant_blocks)},
            {"role": "user", "content": then},
        ],
    }
    messages, _ = anthropic_request_to_openai(body)
    return messages


def _reasoning(message: dict[str, Any]) -> Any:
    """The message's reasoning, under either name an upstream reads."""
    return message.get("reasoning_content", message.get("reasoning"))


def test_request_thinking_before_a_tool_call_reaches_the_upstream():
    """The tool loop: the follow-up request carries the turn that called the tool."""
    messages = _translate(
        {"type": "thinking", "thinking": THOUGHT, "signature": ""}, TOOL_USE, then=[TOOL_RESULT]
    )

    assistant = messages[1]
    assert assistant["role"] == "assistant"
    assert assistant["tool_calls"][0]["id"] == "call_1"
    assert _reasoning(assistant) == THOUGHT


def test_request_thinking_before_text_reaches_the_upstream():
    messages = _translate(
        {"type": "thinking", "thinking": THOUGHT, "signature": ""},
        {"type": "text", "text": "It says hello."},
        then="Thanks.",
    )

    assistant = messages[1]
    assert assistant["content"] == "It says hello."  # thinking is not answer text
    assert _reasoning(assistant) == THOUGHT


def test_request_thinking_only_turn_is_still_an_assistant_turn():
    """A reply cut off while thinking: this surface answers it as one thinking block."""
    messages = _translate({"type": "thinking", "thinking": THOUGHT, "signature": ""}, then="Go on.")

    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"] == ""
    assert _reasoning(messages[1]) == THOUGHT


def test_request_turn_without_thinking_carries_no_reasoning():
    messages = _translate(TOOL_USE, then=[TOOL_RESULT])

    assert "reasoning_content" not in messages[1]
    assert "reasoning" not in messages[1]


def test_request_redacted_thinking_sends_no_reasoning():
    """Redacted thinking has no text, so the turn carries no reasoning for it."""
    messages = _translate(
        {"type": "redacted_thinking", "data": "opaque"}, TOOL_USE, then=[TOOL_RESULT]
    )

    assert messages[1]["tool_calls"][0]["id"] == "call_1"
    assert "reasoning_content" not in messages[1]
    assert "reasoning" not in messages[1]


def test_request_thinking_blocks_of_one_turn_are_joined():
    """Interleaved thinking: every block of the turn reaches the upstream, in order."""
    messages = _translate(
        {"type": "thinking", "thinking": THOUGHT, "signature": ""},
        {"type": "text", "text": "Reading it now."},
        {"type": "thinking", "thinking": "Then report what it says.", "signature": ""},
        TOOL_USE,
        then=[TOOL_RESULT],
    )

    assert _reasoning(messages[1]) == f"{THOUGHT}\n\nThen report what it says."


@pytest.mark.parametrize(
    ("upstream_model", "roles"),
    [
        ("Qwen/Qwen3-0.6B", ["user", "assistant", "user"]),
        ("CohereLabs/c4ai-command-a-03-2025", ["user", "user"]),
    ],
)
def test_request_thinking_only_turn_is_sent_unless_the_model_is_coheres(
    upstream_model: str, roles: list[str]
):
    """Cohere was reported to answer 400 to an assistant turn with empty content."""
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="public-model",
            name="Public Model",
            provider="openai_compat",
            base_url="http://mock.local/v1",
            provider_model_id=upstream_model,
        )
    )
    messages = _translate({"type": "thinking", "thinking": THOUGHT, "signature": ""}, then="Go on.")

    assert [m["role"] for m in adapter._prepare_messages(messages)] == roles
