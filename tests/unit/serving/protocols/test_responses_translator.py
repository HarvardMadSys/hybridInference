"""Unit tests for serving.protocols.responses_translator.

Covers OpenAI Responses API <-> Chat Completions translation: request input/
params, non-streaming response shaping, and the streaming event state machine.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from serving.protocols import responses_translator
from serving.protocols.responses_translator import (
    ResponsesStreamTranslator,
    SharedText,
    assistant_message_from_chat,
    merge_leading_system_messages,
    request_echo,
    responses_input_to_messages,
    responses_request_to_chat_params,
    turn_messages,
    written,
    written_messages,
)

# --- request: input -> messages -------------------------------------------


@pytest.mark.parametrize("file_id", [None, ""])
def test_an_empty_file_id_is_not_a_file_reference(file_id):
    parts = [
        {"type": "input_image", "image_url": "https://example.org/a.png", "file_id": file_id},
        {"type": "input_file", "file_data": "data:text/plain;base64,YQ==", "file_id": file_id},
    ]
    assert responses_translator.file_reference_problem([{"role": "user", "content": parts}]) is None


@pytest.mark.parametrize(
    "item",
    [
        {"type": "function_call_output", "call_id": "c", "output": {"type": "input_file"}},
        {"type": "function_call_output", "call_id": "c", "output": '[{"type": "input_file"}]'},
        {"type": "function_call", "call_id": "c", "arguments": '{"type": "input_file"}'},
        {"role": "user", "content": [{"type": "input_text", "text": '{"type": "input_file"}'}]},
        {"role": "user", "content": [{"type": "input_image", "image_url": "u", "file_id": "f"}]},
        {"role": "user", "content": ["input_file"]},
    ],
)
def test_only_a_file_part_that_translation_drops_is_a_file_input(item):
    assert responses_translator.file_input_problem([item]) is None


def test_input_image_url_object_with_detail():
    msgs = responses_input_to_messages(
        [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_image", "image_url": {"url": "u"}, "detail": "high"}],
            }
        ]
    )
    assert msgs[0]["content"][0] == {
        "type": "image_url",
        "image_url": {"url": "u", "detail": "high"},
    }


def test_input_function_call_roundtrip():
    msgs = responses_input_to_messages(
        [
            {"type": "message", "role": "user", "content": "weather?"},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "get_weather",
                "arguments": '{"city":"sf"}',
            },
            {"type": "function_call_output", "call_id": "call_1", "output": "sunny"},
        ]
    )
    assert msgs == [
        {"role": "user", "content": "weather?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city":"sf"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
    ]


def test_input_function_call_output_non_string_serialized():
    msgs = responses_input_to_messages(
        [{"type": "function_call_output", "call_id": "c", "output": {"k": 1}}]
    )
    assert msgs == [{"role": "tool", "tool_call_id": "c", "content": '{"k": 1}'}]


def test_input_function_call_output_part_list_is_translated_like_message_content():
    """The spec's array form: text and images, as Codex sends a screenshot tool's result.

    Serialized as JSON, the parts reached the model as scaffolding, with the image's
    base64 as prompt text and out of the modality check's sight.
    """
    image = "data:image/png;base64,iVBORw0KGgo"
    msgs = responses_input_to_messages(
        [
            {
                "type": "function_call_output",
                "call_id": "c",
                "output": [
                    {"type": "input_text", "text": "Captured 1 image"},
                    {"type": "input_image", "image_url": image},
                ],
            },
            {
                "type": "function_call_output",
                "call_id": "d",
                "output": [{"type": "input_text", "text": "done"}],
            },
        ]
    )
    assert msgs == [
        {
            "role": "tool",
            "tool_call_id": "c",
            "content": [
                {"type": "text", "text": "Captured 1 image"},
                {"type": "image_url", "image_url": {"url": image}},
            ],
        },
        {"role": "tool", "tool_call_id": "d", "content": "done"},
    ]


# --- request: params -------------------------------------------------------


def test_params_full_mapping():
    params, dropped = responses_request_to_chat_params(
        {
            "max_output_tokens": 100,
            "temperature": 0.5,
            "top_p": 0.9,
            "reasoning": {"effort": "high"},
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "Foo",
                    "schema": {"type": "object"},
                    "strict": True,
                }
            },
            "tools": [
                {
                    "type": "function",
                    "name": "f",
                    "description": "d",
                    "parameters": {"type": "object"},
                },
                {"type": "web_search"},
            ],
            "tool_choice": {"type": "function", "name": "f"},
        }
    )
    assert params["max_tokens"] == 100
    assert params["temperature"] == 0.5
    assert params["top_p"] == 0.9
    assert params["reasoning_effort"] == "high"
    assert params["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "Foo", "schema": {"type": "object"}, "strict": True},
    }
    assert params["tools"] == [
        {
            "type": "function",
            "function": {"name": "f", "description": "d", "parameters": {"type": "object"}},
        }
    ]
    assert params["tool_choice"] == {"type": "function", "function": {"name": "f"}}
    assert dropped == ["web_search"]


def test_params_tool_choice_string_passthrough():
    params, _ = responses_request_to_chat_params({"tool_choice": "required"})
    assert params["tool_choice"] == "required"


def test_params_parallel_tool_calls_are_forwarded():
    """It was only echoed, so a caller told ``false`` could still get several calls at once."""
    params, _ = responses_request_to_chat_params({"parallel_tool_calls": False})

    assert params == {"parallel_tool_calls": False}
    assert responses_request_to_chat_params({"parallel_tool_calls": None}) == ({}, [])


# --- non-streaming response translation ------------------------------------


# --- streaming -------------------------------------------------------------


def _collect(chunks):
    t = ResponsesStreamTranslator(
        response_id="resp_s", created_at=1, model="glm-4.7", request_body={}
    )
    out = []
    for c in chunks:
        out.extend(t.feed(c))
    out.extend(t.finalize())
    return t, "".join(out)


def test_stream_keepalive_comment_forwarded():
    # Upstream keepalive comments are forwarded so idle streams stay alive.
    t = ResponsesStreamTranslator(response_id="r", created_at=1, model="m", request_body={})
    assert list(t.feed(": keepalive\n\n")) == [": keepalive\n\n"]


def test_tool_choice_function_not_a_dict_does_not_raise():
    # A malformed nested tool_choice (function is a string) must not AttributeError.
    params, _ = responses_request_to_chat_params(
        {"tool_choice": {"type": "function", "function": "f"}}
    )
    assert "tool_choice" in params


def test_stream_length_finish_emits_incomplete_terminal():
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": "partial"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]},
    ]
    t, joined = _collect(chunks)
    assert "event: response.incomplete" in joined
    assert "event: response.completed" not in joined
    assert t.final_response["status"] == "incomplete"
    assert t.final_response["incomplete_details"] == {"reason": "max_output_tokens"}


# --- cache evidence: UNKNOWN / MISS / HIT are distinct ---------------------


# --- the turn a store keeps ------------------------------------------------


_CALL = {"index": 0, "id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("answer", "finish_reason", "content"),
    [
        ({"reasoning_content": "Let me think"}, "length", ""),
        ({"content": "Hello"}, "stop", "Hello"),
        ({"reasoning_content": "I need f", "tool_calls": [_CALL]}, "tool_calls", None),
    ],
    ids=["reasoning-only", "text", "tool-call"],
)
def test_a_stored_turn_has_content_or_tool_calls(answer, finish_reason, content, stream):
    """A turn cut off while reasoning was stored with null content, which the adapter drops.

    Upstreams refuse an assistant message with neither, so every later request
    of the chain failed.
    """
    if stream:
        t = ResponsesStreamTranslator(response_id="r", created_at=1, model="m", request_body={})
        for delta, finish in ((answer, None), ({}, finish_reason)):
            list(t._process_obj({"choices": [{"delta": delta, "finish_reason": finish}]}))
        list(t.finalize())
        message = t.assistant_message
    else:
        message = assistant_message_from_chat(
            {"choices": [{"message": {"content": None, **answer}, "finish_reason": finish_reason}]}
        )

    assert message["content"] == content
    assert message.get("reasoning_content") == answer.get("reasoning_content")
    assert bool(message.get("tool_calls")) is ("tool_calls" in answer)


# --- what a stream holds of its request ------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"model": "m", "input": "hi", "pad": [0] * 1_000},
        {
            "model": "m",
            "input": [{"role": "user", "content": "hi"}],
            "instructions": "Be brief.",
            "max_output_tokens": 64,
            "temperature": 0.2,
            "top_p": 0.9,
            "tools": [{"type": "function", "name": "f", "parameters": {}}],
            "tool_choice": "required",
            "parallel_tool_calls": False,
            "text": {"format": {"type": "json_object"}},
            "reasoning": {"effort": "low"},
            "metadata": {"k": "v"},
            "truncation": "auto",
            "store": False,
        },
        # Present but empty: each falls back to its default from the echo, too.
        {"tools": None, "text": None, "reasoning": None, "metadata": None, "tool_choice": None},
    ],
    ids=["unknown-fields", "every-echoed-field", "empty-values"],
)
def test_a_stream_echoes_the_same_from_its_request_echo_as_from_the_request(body):
    """A stream holds its request for as long as it runs, and echoes only these fields."""
    events = [
        {"id": "c", "choices": [{"delta": {"content": "Hi"}}]},
        {"id": "c", "choices": [{"delta": {}, "finish_reason": "stop"}]},
        "data: [DONE]\n\n",
    ]

    def completed(request_body: dict) -> dict:
        translator = ResponsesStreamTranslator(
            response_id="resp_1", created_at=1, model="m", request_body=request_body
        )
        for event in events:
            list(translator.feed(event))
        list(translator.finalize())
        response = translator.final_response
        for item in response["output"]:
            item.pop("id")  # a fresh one for each translator
        return response

    echo = request_echo(body)

    assert completed(echo) == completed(body)
    assert "pad" not in echo
    assert "input" not in echo


# --- what a turn holds of its system text ----------------------------------


def _shared_texts(value: Any) -> list[SharedText]:
    """Every :class:`SharedText` in *value*, however deep."""
    if isinstance(value, SharedText):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _shared_texts(item)]
    if isinstance(value, list):
        return [text for item in value for text in _shared_texts(item)]
    return []


_IMAGE = {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}
_HI = {"role": "user", "content": "hi"}


@pytest.mark.parametrize(
    ("instructions", "conversation"),
    [
        # The shape agent clients send: instructions, and a developer item.
        ("Be brief.", [{"role": "system", "content": "Use tools."}, _HI]),
        # Two system items, and no instructions.
        (None, [{"role": "system", "content": "A"}, {"role": "system", "content": "B"}, _HI]),
        # One left mid-transcript, with a key of its own.
        (
            "I",
            [
                _HI,
                {"role": "assistant", "content": "ok"},
                {"role": "system", "content": "late", "name": "policy"},
            ],
        ),
        # Parts in each shape the join reads text from, a lone part, and what it skips.
        (
            "I",
            [
                {
                    "role": "system",
                    "content": [
                        {"type": "text", "text": "A"},
                        {"type": "text", "text": ""},
                        _IMAGE,
                        "B",
                        {"type": "text", "text": None},
                        {"text": "C", "cache_control": {"type": "ephemeral"}},
                    ],
                },
                {"role": "system", "content": {"type": "text", "text": "D"}},
                _HI,
            ],
        ),
        # Content the join reads as text, or skips, before the text it shares.
        (
            "I",
            [
                {"role": "system", "content": 5},
                {"role": "system", "content": None},
                {"role": "system", "content": ""},
                {"role": "system", "content": []},
                {"role": "system", "content": "P"},
                _HI,
            ],
        ),
        # A join of one text: the instructions themselves.
        ("I", [{"role": "system", "content": ""}, _HI]),
    ],
    ids=["instructions-developer", "two-system", "stray", "parts", "skipped", "one-text"],
)
def test_a_turn_holds_each_joined_text_once_and_writes_it_as_sent(
    instructions: Any, conversation: list[dict[str, Any]]
) -> None:
    """What the answer echoes and a stored turn keeps share the chat request's joined text."""
    sent = copy.deepcopy(conversation)
    chat = [{"role": "system", "content": instructions}] if instructions else []

    turn = turn_messages(instructions, conversation)

    assert turn.chat == merge_leading_system_messages([*chat, *conversation])
    shared = _shared_texts(turn.conversation) + _shared_texts(turn.instructions)
    assert shared
    assert all(text.source is turn.chat[0]["content"] for text in shared)
    if instructions:
        assert isinstance(turn.instructions, SharedText)
        assert written(turn.instructions) == instructions
    else:
        assert turn.instructions is None
    assert written_messages(turn.conversation) == sent
    assert conversation == sent


def test_a_text_the_join_did_not_put_where_expected_is_held_as_sent(monkeypatch) -> None:
    """Should the join and the places drift apart, a turn holds a copy, never another text."""

    def joined_otherwise(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged = merge_leading_system_messages(messages)
        texts = [m["content"] for m in messages if m.get("role") == "system"]
        return [{**merged[0], "content": " | ".join(texts)}, *merged[1:]]

    monkeypatch.setattr(responses_translator, "merge_leading_system_messages", joined_otherwise)
    conversation = [{"role": "system", "content": "Use tools."}, _HI]

    turn = turn_messages("Be brief.", conversation)

    assert turn.chat[0]["content"] == "Be brief. | Use tools."
    # The instructions start the join, where they were looked for.
    assert written(turn.instructions) == "Be brief."
    assert turn.conversation[0]["content"] == "Use tools."
    assert not isinstance(turn.conversation[0]["content"], SharedText)
    assert written_messages(turn.conversation) == conversation
