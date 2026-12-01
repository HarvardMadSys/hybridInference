"""Unit tests for serving.protocols.responses_translator.

Covers OpenAI Responses API <-> Chat Completions translation: request input/
params, non-streaming response shaping, and the streaming event state machine.
"""

from __future__ import annotations

import json
import re

import pytest

from serving.protocols.responses_translator import (
    ResponsesStreamTranslator,
    assistant_message_from_chat,
    chat_response_to_responses,
    merge_leading_system_messages,
    responses_input_to_messages,
    responses_request_to_chat_params,
)

# --- request: input -> messages -------------------------------------------


def test_input_string_no_instructions():
    assert responses_input_to_messages("hi") == [{"role": "user", "content": "hi"}]


def test_input_multimodal_parts():
    msgs = responses_input_to_messages(
        [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "what is this"},
                    {"type": "input_image", "image_url": "http://x/y.png"},
                ],
            }
        ]
    )
    assert msgs == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this"},
                {"type": "image_url", "image_url": {"url": "http://x/y.png"}},
            ],
        }
    ]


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


def test_input_developer_role_mapped_to_system():
    msgs = responses_input_to_messages(
        [{"type": "message", "role": "developer", "content": "be terse"}]
    )
    assert msgs == [{"role": "system", "content": "be terse"}]


def test_merge_leading_system_noop_when_already_single_and_first():
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    assert merge_leading_system_messages(msgs) == msgs


def test_merge_leading_system_noop_when_no_system():
    msgs = [{"role": "user", "content": "hi"}]
    assert merge_leading_system_messages(msgs) == msgs


def test_merge_leading_system_combines_instructions_and_developer():
    # e.g. top-level `instructions` plus a "developer" item folded to
    # system within `input` — both meant as leading context, sent as two
    # separate system messages. Backends like sglang reject >1 system
    # message, so they must collapse into one.
    msgs = [
        {"role": "system", "content": "top-level instructions"},
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hi"},
    ]
    assert merge_leading_system_messages(msgs) == [
        {"role": "system", "content": "top-level instructions\n\nbe terse"},
        {"role": "user", "content": "hi"},
    ]


def test_merge_leading_system_preserves_extra_keys():
    # Hoisting/merging must not drop fields beyond role/content (e.g. `name`).
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "system", "content": "be terse", "name": "policy"},
    ]
    assert merge_leading_system_messages(msgs) == [
        {"role": "system", "content": "be terse", "name": "policy"},
        {"role": "user", "content": "hi"},
    ]

    msgs2 = [
        {"role": "system", "content": "top-level", "name": "policy"},
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hi"},
    ]
    assert merge_leading_system_messages(msgs2) == [
        {"role": "system", "content": "top-level\n\nbe terse", "name": "policy"},
        {"role": "user", "content": "hi"},
    ]


def test_merge_leading_system_hoists_mid_transcript_stray():
    # Clients that resend the full transcript each turn (no
    # previous_response_id) can have a stray system/developer message mid
    # history (e.g. re-sent after a failed turn). It must be hoisted to
    # the front, not just left in place.
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "again"},
    ]
    assert merge_leading_system_messages(msgs) == [
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "again"},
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


def test_params_json_object_format():
    params, _ = responses_request_to_chat_params({"text": {"format": {"type": "json_object"}}})
    assert params["response_format"] == {"type": "json_object"}


def test_params_text_format_yields_no_response_format():
    params, _ = responses_request_to_chat_params({"text": {"format": {"type": "text"}}})
    assert "response_format" not in params


def test_params_tool_choice_string_passthrough():
    params, _ = responses_request_to_chat_params({"tool_choice": "required"})
    assert params["tool_choice"] == "required"


# --- non-streaming response translation ------------------------------------


def test_chat_response_text():
    chat = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "glm-4.7",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hello world"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
    }
    r = chat_response_to_responses(
        chat,
        response_id="resp_1",
        created_at=123,
        model="glm-4.7",
        request_body={"instructions": "x"},
    )
    assert r["object"] == "response"
    assert r["status"] == "completed"
    assert r["id"] == "resp_1"
    assert r["instructions"] == "x"
    assert r["output"][0]["type"] == "message"
    assert r["output"][0]["content"][0] == {
        "type": "output_text",
        "text": "Hello world",
        "annotations": [],
    }
    # cached_tokens is 0 because the provider reported nothing — NOT a
    # measured miss. cache_read_reported is the state discriminator.
    assert r["usage"] == {
        "input_tokens": 9,
        "input_tokens_details": {"cached_tokens": 0},
        "cache_read_reported": False,
        "output_tokens": 3,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 12,
    }


def test_assistant_message_preserves_reasoning_content():
    chat = {
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "answer",
                    "reasoning_content": "let me think",
                },
                "finish_reason": "stop",
            }
        ]
    }
    assert assistant_message_from_chat(chat)["reasoning_content"] == "let me think"


def test_stream_accumulates_reasoning_into_assistant_message():
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"reasoning_content":"think "}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"reasoning_content":"more"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    ]
    t, joined = _collect(chunks)
    # reasoning is carried into the persisted assistant message...
    assert t.assistant_message["reasoning_content"] == "think more"
    assert t.assistant_message["content"] == "hi"
    # ...but is not emitted as Responses output text.
    assert "think" not in joined


def test_stream_accumulates_thinking_into_assistant_message():
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"thinking":"think "}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"reasoning":"more"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    ]
    t, joined = _collect(chunks)
    assert t.assistant_message["reasoning_content"] == "think more"
    assert t.assistant_message["content"] == "hi"
    assert "think" not in joined


_BILLING = {
    "cost_usd": 0.0012,
    "quota": {
        "scope": "account",
        "window": "day",
        "quota_usd": 10.0,
        "spent_usd": 1.5,
        "remaining_usd": 8.5,
        "reset_at": "2026-12-01T00:00:00+00:00",
    },
}


def test_chat_response_carries_the_charge_and_quota_into_the_responses_usage():
    chat = {
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "x"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28, **_BILLING},
    }

    r = chat_response_to_responses(chat, response_id="r", created_at=1, model="m", request_body={})

    assert r["usage"]["cost_usd"] == _BILLING["cost_usd"]
    assert r["usage"]["quota"] == _BILLING["quota"]
    assert (r["usage"]["input_tokens"], r["usage"]["output_tokens"]) == (20, 8)


def test_stream_translator_carries_the_charge_and_quota_into_the_final_usage():
    usage = {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25, **_BILLING}
    chunks = [
        "data: "
        + json.dumps(
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage}
        )
        + "\n\n"
    ]

    translator, _joined = _collect(chunks)

    assert translator.final_response["usage"]["cost_usd"] == _BILLING["cost_usd"]
    assert translator.final_response["usage"]["quota"] == _BILLING["quota"]


def test_a_chat_usage_without_billing_fields_maps_without_them():
    chat = {
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "x"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }

    r = chat_response_to_responses(chat, response_id="r", created_at=1, model="m", request_body={})

    assert not {"cost_usd", "cost", "currency", "quota"} & set(r["usage"])


def test_chat_response_nested_usage_details_preserved():
    chat = {
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "x"}, "finish_reason": "stop"}
        ],
        "usage": {
            "prompt_tokens": 20,
            "completion_tokens": 8,
            "total_tokens": 28,
            "prompt_tokens_details": {"cached_tokens": 12},
            "completion_tokens_details": {"reasoning_tokens": 5},
        },
    }
    r = chat_response_to_responses(chat, response_id="r", created_at=1, model="m", request_body={})
    assert r["usage"]["input_tokens_details"]["cached_tokens"] == 12
    assert r["usage"]["output_tokens_details"]["reasoning_tokens"] == 5


@pytest.mark.parametrize(
    ("provider_usage", "cached_tokens"),
    [
        pytest.param({"prompt_cache_hit_tokens": 7}, 7, id="deepseek"),
        pytest.param({"cache_read_input_tokens": 8}, 8, id="anthropic"),
        pytest.param({"prompt_tokens_details": {"cached_tokens": 9}}, 9, id="nested-openai"),
    ],
)
def test_chat_response_emits_provider_cache_usage(provider_usage, cached_tokens):
    chat = {
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "x"}, "finish_reason": "stop"}
        ],
        "usage": {
            "prompt_tokens": 20,
            "completion_tokens": 5,
            "total_tokens": 25,
            **provider_usage,
        },
    }

    response = chat_response_to_responses(
        chat, response_id="r", created_at=1, model="m", request_body={}
    )

    assert response["usage"]["input_tokens_details"]["cached_tokens"] == cached_tokens


@pytest.mark.parametrize(
    ("provider_usage", "cached_tokens"),
    [
        pytest.param({"prompt_cache_hit_tokens": 7}, 7, id="deepseek"),
        pytest.param({"cache_read_input_tokens": 8}, 8, id="anthropic"),
        pytest.param({"prompt_tokens_details": {"cached_tokens": 9}}, 9, id="nested-openai"),
    ],
)
def test_stream_translator_emits_provider_cache_usage(provider_usage, cached_tokens):
    usage = {
        "prompt_tokens": 20,
        "completion_tokens": 5,
        "total_tokens": 25,
        **provider_usage,
    }
    chunks = [
        "data: "
        + json.dumps(
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": usage,
            }
        )
        + "\n\n"
    ]

    translator, _joined = _collect(chunks)

    assert translator.final_response["usage"]["input_tokens_details"]["cached_tokens"] == (
        cached_tokens
    )


def test_chat_response_length_is_incomplete():
    chat = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "x"},
                "finish_reason": "length",
            }
        ]
    }
    r = chat_response_to_responses(chat, response_id="r", created_at=1, model="m", request_body={})
    assert r["status"] == "incomplete"
    assert r["incomplete_details"] == {"reason": "max_output_tokens"}


def test_chat_response_tool_calls():
    chat = {
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_9",
                            "type": "function",
                            "function": {"name": "g", "arguments": "{}"},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    r = chat_response_to_responses(chat, response_id="r", created_at=1, model="m", request_body={})
    assert r["output"][0]["type"] == "function_call"
    assert r["output"][0]["call_id"] == "call_9"
    assert r["output"][0]["name"] == "g"
    assert assistant_message_from_chat(chat)["tool_calls"][0]["id"] == "call_9"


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


def test_stream_text_event_sequence():
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"content":"lo"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
        '"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n',
        "data: [DONE]\n\n",
    ]
    t, joined = _collect(chunks)
    for ev in (
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.output_item.done",
        "response.completed",
    ):
        assert f"event: {ev}" in joined, ev
    assert '"delta": "Hel"' in joined
    assert t.final_response["output"][0]["content"][0]["text"] == "Hello"
    assert t.final_response["usage"]["output_tokens"] == 2
    assert t.assistant_message == {"role": "assistant", "content": "Hello"}


def test_stream_sequence_numbers_monotonic_from_zero():
    _, joined = _collect(['data: {"choices":[{"index":0,"delta":{"content":"x"}}]}\n\n'])
    seqs = [int(x) for x in re.findall(r'"sequence_number": (\d+)', joined)]
    assert seqs == sorted(seqs)
    assert seqs[0] == 0


def test_stream_keepalive_comment_forwarded():
    # Upstream keepalive comments are forwarded so idle streams stay alive.
    t = ResponsesStreamTranslator(response_id="r", created_at=1, model="m", request_body={})
    assert list(t.feed(": keepalive\n\n")) == [": keepalive\n\n"]


def test_stream_tool_call():
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"role":"assistant"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_7",'
        '"type":"function","function":{"name":"get_weather","arguments":""}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
        '"function":{"arguments":"{\\"c\\":1}"}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
    ]
    t, joined = _collect(chunks)
    assert '"type": "function_call"' in joined
    assert '"name": "get_weather"' in joined
    assert "event: response.function_call_arguments.delta" in joined
    assert "event: response.function_call_arguments.done" in joined
    fc = t.final_response["output"][0]
    assert fc["type"] == "function_call"
    assert fc["arguments"] == '{"c":1}'
    assert t.assistant_message["tool_calls"][0]["function"]["name"] == "get_weather"


def test_stream_split_tool_name_accumulates():
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c",'
        '"function":{"name":"get_"}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,'
        '"function":{"name":"weather"}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
    ]
    t, _ = _collect(chunks)
    assert t.final_response["output"][0]["name"] == "get_weather"


def _output_item_added_events(joined: str) -> list[dict]:
    return [
        json.loads(line[len("data: ") :])
        for line in joined.splitlines()
        if line.startswith("data: ") and '"response.output_item.added"' in line
    ]


def test_stream_tool_only_first_item_at_output_index_0():
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1",'
        '"type":"function","function":{"name":"f","arguments":"{}"}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
    ]
    t, joined = _collect(chunks)
    added = _output_item_added_events(joined)
    assert added and added[0]["output_index"] == 0
    assert added[0]["item"]["type"] == "function_call"
    assert t.final_response["output"][0]["type"] == "function_call"


def test_stream_text_then_tool_indices_are_sequential():
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c",'
        '"type":"function","function":{"name":"f","arguments":"{}"}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n',
    ]
    t, joined = _collect(chunks)
    added = _output_item_added_events(joined)
    assert added[0]["output_index"] == 0
    assert added[0]["item"]["type"] == "message"
    assert added[1]["output_index"] == 1
    assert added[1]["item"]["type"] == "function_call"
    assert [o["type"] for o in t.final_response["output"]] == ["message", "function_call"]


def test_tool_choice_function_not_a_dict_does_not_raise():
    # A malformed nested tool_choice (function is a string) must not AttributeError.
    params, _ = responses_request_to_chat_params(
        {"tool_choice": {"type": "function", "function": "f"}}
    )
    assert "tool_choice" in params


def test_stream_length_finish_emits_incomplete_terminal():
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}\n\n',
    ]
    t, joined = _collect(chunks)
    assert "event: response.incomplete" in joined
    assert "event: response.completed" not in joined
    assert t.final_response["status"] == "incomplete"
    assert t.final_response["incomplete_details"] == {"reason": "max_output_tokens"}


def test_stream_tool_before_text_orders_final_output_by_index():
    # Tool-call delta arrives before any text: function_call takes output_index
    # 0, the later message takes 1 — the final output must match that order.
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c",'
        '"type":"function","function":{"name":"f","arguments":"{}"}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    ]
    t, _ = _collect(chunks)
    assert [o["type"] for o in t.final_response["output"]] == ["function_call", "message"]


def test_stream_text_tool_text_keeps_both_messages():
    # text -> tool call -> more text: two distinct message items plus the tool,
    # each attributed to its own output_index and id.
    chunks = [
        'data: {"choices":[{"index":0,"delta":{"content":"first"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c",'
        '"type":"function","function":{"name":"f","arguments":"{}"}}]}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{"content":"second"}}]}\n\n',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    ]
    t, _ = _collect(chunks)
    out = t.final_response["output"]
    assert [o["type"] for o in out] == ["message", "function_call", "message"]
    assert out[0]["content"][0]["text"] == "first"
    assert out[2]["content"][0]["text"] == "second"
    # Distinct message item ids.
    assert out[0]["id"] != out[2]["id"]
    # Persisted assistant content is the full concatenated text.
    assert t.assistant_message["content"] == "firstsecond"


def test_stream_error_emits_failed():
    t, joined = _collect(['data: {"error":{"message":"boom","code":500}}\n\n'])
    assert "event: response.failed" in joined
    assert "event: error" in joined
    assert '"message": "boom"' in joined
    assert t.failed is True


def test_stream_empty_finalizes_completed():
    t, joined = _collect([])
    assert t.final_response is not None
    assert t.final_response["status"] == "completed"
    assert t.final_response["output"] == []
    assert "event: response.completed" in joined


def test_stream_events_are_well_formed_sse():
    _, joined = _collect(['data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n'])
    # Every event block is "event: <type>\ndata: {json}\n\n".
    blocks = [b for b in joined.split("\n\n") if b.strip()]
    for b in blocks:
        lines = b.split("\n")
        assert lines[0].startswith("event: ")
        assert lines[1].startswith("data: ")
        json.loads(lines[1][len("data: ") :])


# --- cache evidence: UNKNOWN / MISS / HIT are distinct ---------------------


class TestCacheEvidenceStates:
    """The Responses surface must preserve the three cache-evidence states.

    `extract_cache_tokens` yields None when the provider reported nothing and
    an explicit 0 when it reported a miss. The public Responses schema
    requires a numeric `input_tokens_details.cached_tokens`, so the
    translator emits 0 for both — but MUST also emit `cache_read_reported`
    so downstream consumers (the FI gateway, RouteWise locality learning,
    billing) can tell a measured miss from an unreported measurement. A
    fabricated miss poisons locality learning and can mis-bill an endpoint
    that never reports cache usage at all.
    """

    @staticmethod
    def _chat(usage: dict) -> dict:
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": usage}

    def test_unobserved_reports_nothing(self):
        """No cache fields anywhere => UNKNOWN, never a fabricated miss."""
        out = chat_response_to_responses(
            self._chat({"prompt_tokens": 100, "completion_tokens": 5}),
            response_id="r1",
            created_at=1,
            model="m",
            request_body={},
        )
        assert out["usage"]["input_tokens_details"]["cached_tokens"] == 0
        assert out["usage"]["cache_read_reported"] is False

    def test_null_cache_count_is_unreported_not_a_miss(self):
        """A None-valued cache key means nothing was reported, not a 0."""
        out = chat_response_to_responses(
            self._chat(
                {
                    "prompt_tokens": 100,
                    "completion_tokens": 5,
                    "cache_read_tokens": None,
                }
            ),
            response_id="r1n",
            created_at=1,
            model="m",
            request_body={},
        )
        assert out["usage"]["input_tokens_details"]["cached_tokens"] == 0
        assert out["usage"]["cache_read_reported"] is False

    def test_measured_miss_is_reported_zero(self):
        """An explicit 0 stays 0, flagged as measured."""
        out = chat_response_to_responses(
            self._chat(
                {
                    "prompt_tokens": 100,
                    "completion_tokens": 5,
                    "cache_read_tokens": 0,
                    "cached_tokens": 0,
                    "prompt_tokens_details": {"cached_tokens": 0},
                }
            ),
            response_id="r2",
            created_at=2,
            model="m",
            request_body={},
        )
        assert out["usage"]["input_tokens_details"]["cached_tokens"] == 0
        assert out["usage"]["cache_read_reported"] is True

    @pytest.mark.parametrize(
        "shape",
        [
            {"prompt_tokens_details": {"cached_tokens": 79}},
            {"cache_read_tokens": 79},
            {"prompt_cache_hit_tokens": 79},  # DeepSeek
            {"cache_read_input_tokens": 79},  # Anthropic
        ],
    )
    def test_measured_hits_are_positive_and_reported(self, shape):
        usage = {"prompt_tokens": 100, "completion_tokens": 5, **shape}
        out = chat_response_to_responses(
            self._chat(usage),
            response_id="r3",
            created_at=3,
            model="m",
            request_body={},
        )
        assert out["usage"]["input_tokens_details"]["cached_tokens"] == 79
        assert out["usage"]["cache_read_reported"] is True

    @staticmethod
    def _completed_response(translator):
        """Drive a translator and return the ``response.completed`` payload.

        ``feed`` and ``finalize`` are both generators of SSE frames; they must
        be consumed for the state machine to advance.
        """
        import json as _json

        events = list(translator.finalize())
        for frame in events:
            if not isinstance(frame, str) or "response.completed" not in frame:
                continue
            for line in frame.splitlines():
                if line.startswith("data: "):
                    payload = _json.loads(line[len("data: ") :])
                    if payload.get("type") == "response.completed":
                        return payload["response"]
        return None

    def test_streaming_preserves_the_same_three_states(self):
        """The stream translator funnels through _map_usage too."""
        t = ResponsesStreamTranslator(
            response_id="s1",
            created_at=1,
            model="m",
            request_body={},
        )
        list(t.feed('data: {"id":"c1","choices":[{"delta":{"content":"Hi"}}]}\n\n'))
        # UNKNOWN: final chat chunk carries no cache fields
        list(
            t.feed(
                'data: {"id":"c1","choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":1}}\n\n'
            )
        )
        list(t.feed("data: [DONE]\n\n"))
        final = self._completed_response(t)
        assert final is not None and final.get("usage")
        assert final["usage"]["cache_read_reported"] is False

        t2 = ResponsesStreamTranslator(
            response_id="s2",
            created_at=1,
            model="m",
            request_body={},
        )
        list(t2.feed('data: {"id":"c2","choices":[{"delta":{"content":"Hi"}}]}\n\n'))
        # MISS: final chat chunk explicitly reports cache_read_tokens: 0
        list(
            t2.feed(
                'data: {"id":"c2","choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":1,"cache_read_tokens":0}}\n\n'
            )
        )
        list(t2.feed("data: [DONE]\n\n"))
        final2 = self._completed_response(t2)
        assert final2 is not None and final2.get("usage")
        assert final2["usage"]["cache_read_reported"] is True
        assert final2["usage"]["input_tokens_details"]["cached_tokens"] == 0

    def test_public_shape_stays_openai_compatible(self):
        """The SDK-facing field is still a number in every state."""
        for usage in (
            {"prompt_tokens": 1, "completion_tokens": 1},
            {"prompt_tokens": 1, "completion_tokens": 1, "cache_read_tokens": 0},
            {"prompt_tokens": 1, "completion_tokens": 1, "cache_read_tokens": 7},
        ):
            out = chat_response_to_responses(
                self._chat(usage),
                response_id="x",
                created_at=1,
                model="m",
                request_body={},
            )
            v = out["usage"]["input_tokens_details"]["cached_tokens"]
            assert isinstance(v, int) and v >= 0
