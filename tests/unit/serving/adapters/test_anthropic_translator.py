"""Unit tests for serving.adapters.anthropic_translator.

Covers Anthropic Messages format -> OpenAI Chat Completions format translation.
"""

from __future__ import annotations

import json as _json

import pytest

from serving.adapters.anthropic_translator import (
    OpenAIToAnthropicStreamTranslator,
    _ToolArguments,
    anthropic_request_to_openai,
    extract_anthropic_usage_from_sse,
    normalize_inline_system,
)


def test_request_image_url_block():
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "url", "url": "https://example.com/x.png"},
                    },
                ],
            }
        ],
    }
    messages, _ = anthropic_request_to_openai(body)
    assert messages[0]["content"][0] == {
        "type": "image_url",
        "image_url": {"url": "https://example.com/x.png"},
    }


@pytest.mark.parametrize(
    "body",
    [
        {"messages": [{"role": "user", "content": [{"type": "text", "text": 123}]}]},
        {
            "system": [{"type": "text", "text": {"nested": True}}],
            "messages": [{"role": "user", "content": "Hi"}],
        },
    ],
    ids=["message-block", "system-block"],
)
def test_request_the_translation_cannot_read_is_a_400_the_breaker_exempts(body):
    """Raised before any upstream I/O, so it is never evidence against the endpoint."""
    from routing.endpoint_health import _http_status_of, is_client_error_status
    from serving.adapters.anthropic_translator import UntranslatableRequest

    with pytest.raises(UntranslatableRequest) as refused:
        anthropic_request_to_openai({"model": "glm-4.7", "max_tokens": 100, **body})

    assert refused.value.status == 400
    assert isinstance(refused.value.__cause__, TypeError)
    assert is_client_error_status(_http_status_of(refused.value))
    assert "unsupported shape" in str(refused.value)


def test_request_an_error_outside_the_content_walk_stays_the_gateways(monkeypatch):
    """Only reading the client's system prompt and messages is answered as its 400.

    The parameters are typed by the surface before translation, so an error there
    is a gateway bug, and must not tell a client its valid request is malformed.
    """
    from serving.adapters import anthropic_translator

    def broken(body):
        raise KeyError("a gateway bug")

    monkeypatch.setattr(anthropic_translator, "_translate_params", broken)
    with pytest.raises(KeyError):
        anthropic_request_to_openai(
            {"model": "glm-4.7", "max_tokens": 100, "messages": [{"role": "user", "content": "Hi"}]}
        )


@pytest.mark.parametrize(
    ("tool_choice", "expected"),
    [
        pytest.param({"type": "auto"}, "auto", id="auto"),
        pytest.param({"type": "any"}, "required", id="any-becomes-required"),
        pytest.param(
            {"type": "tool", "name": "get_weather"},
            {"type": "function", "function": {"name": "get_weather"}},
            id="named-tool",
        ),
        # Issue #876 P3: {"type":"none"} is a real instruction -- "the caller
        # attached tool definitions but this turn must not use them" -- and the
        # OpenAI dialect spells it "none". Dropping it silently degraded the
        # request to the model's default tool behavior.
        pytest.param({"type": "none"}, "none", id="none-is-translated-not-dropped"),
    ],
)
def test_request_tool_choice_translated(tool_choice, expected):
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "x"}],
        "tools": [{"name": "get_weather", "description": "", "input_schema": {}}],
        "tool_choice": tool_choice,
    }
    _, params = anthropic_request_to_openai(body)
    assert params["tool_choice"] == expected


def test_request_disable_parallel_tool_use_maps_to_parallel_tool_calls():
    # Issue #876 P3 (same bullet): Anthropic expresses "one tool call per
    # turn" as tool_choice.disable_parallel_tool_use; the OpenAI dialect's
    # spelling is the top-level parallel_tool_calls flag.
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "x"}],
        "tools": [{"name": "get_weather", "description": "", "input_schema": {}}],
        "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
    }
    _, params = anthropic_request_to_openai(body)
    assert params["tool_choice"] == "auto"
    assert params["parallel_tool_calls"] is False


def test_request_parallel_tool_use_flag_only_set_when_true():
    # Anthropic only ever sends the flag to disable; when it is absent or
    # false the OpenAI request must not carry a parallel_tool_calls key at
    # all — a provider default of True must not be second-guessed, and an
    # explicit False would be indistinguishable from the disabled spelling.
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "x"}],
        "tools": [{"name": "get_weather", "description": "", "input_schema": {}}],
        "tool_choice": {"type": "auto"},
    }
    _, params = anthropic_request_to_openai(body)
    assert "parallel_tool_calls" not in params


def test_request_stop_sequences_renamed():
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "stop_sequences": ["END", "STOP"],
        "messages": [{"role": "user", "content": "Hi"}],
    }
    _, params = anthropic_request_to_openai(body)
    assert params["stop"] == ["END", "STOP"]


def _translated_tool_arguments(tool_input):
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "read_dom",
                        "input": tool_input,
                    }
                ],
            }
        ],
    }
    messages, _ = anthropic_request_to_openai(body)
    return messages[0]["tool_calls"][0]["function"]["arguments"]


def test_request_tool_use_json_object_string_recovered():
    arguments = _translated_tool_arguments('{"tab_id": 7}')
    assert _json.loads(arguments) == {"tab_id": 7}


def test_request_tool_use_non_object_values_fall_back_to_empty_object():
    for tool_input in ('["tab"]', '"tab"', "null", ["tab"], None):
        arguments = _translated_tool_arguments(tool_input)
        assert _json.loads(arguments) == {}


# ---------------------------------------------------------------------------
# Response translation: OpenAI -> Anthropic
# ---------------------------------------------------------------------------

from serving.adapters.anthropic_translator import openai_response_to_anthropic


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        pytest.param(
            {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "total_tokens": 105,
                "prompt_tokens_details": {"cached_tokens": 80},
            },
            {"input_tokens": 20, "output_tokens": 5, "cache_read_input_tokens": 80},
            id="openai-nested-cached-tokens",
        ),
        # UsageInfo.to_dict emits cache fields at the top level; input_tokens
        # stays disjoint from both cache subsets.
        pytest.param(
            {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "total_tokens": 105,
                "cache_read_tokens": 60,
                "cached_tokens": 60,
                "cache_write_tokens": 10,
            },
            {
                "input_tokens": 30,
                "output_tokens": 5,
                "cache_read_input_tokens": 60,
                "cache_creation_input_tokens": 10,
            },
            id="top-level-cache-tokens",
        ),
        # Inconsistent upstream usage (cache > prompt) clamps input_tokens to 0.
        pytest.param(
            {"prompt_tokens": 50, "completion_tokens": 5, "cache_read_tokens": 80},
            {"input_tokens": 0, "output_tokens": 5, "cache_read_input_tokens": 80},
            id="cache-underflow-clamped-to-zero",
        ),
    ],
)
def test_response_cache_tokens_mapped(usage, expected):
    resp = {
        "id": "x",
        "model": "m",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "y"}, "finish_reason": "stop"}
        ],
        "usage": usage,
    }
    out = openai_response_to_anthropic(resp, model="m")
    assert out["usage"] == expected


def test_response_id_preserves_msg_prefix_if_present():
    resp = {
        "id": "msg_already",
        "model": "m",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "y"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    out = openai_response_to_anthropic(resp, model="m")
    assert out["id"] == "msg_already"


# ---------------------------------------------------------------------------
# Streaming translation: OpenAI SSE -> Anthropic SSE
# ---------------------------------------------------------------------------


def _events(byte_iter):
    """Parse our emitted SSE bytes into a list of (event_name, parsed_json)."""
    text = b"".join(byte_iter).decode("utf-8")
    out = []
    cur_event = None
    for line in text.split("\n"):
        if line.startswith("event: "):
            cur_event = line[len("event: ") :].strip()
        elif line.startswith("data: "):
            payload = line[len("data: ") :].strip()
            if payload and payload != "[DONE]":
                out.append((cur_event, _json.loads(payload)))
            cur_event = None
    return out


def _openai_chunk(delta_obj, finish_reason=None, usage=None):
    """Build one OpenAI SSE chunk byte-string."""
    obj = {
        "id": "chatcmpl-x",
        "object": "chat.completion.chunk",
        "model": "m",
        "choices": [{"index": 0, "delta": delta_obj, "finish_reason": finish_reason}],
    }
    if usage is not None:
        obj["usage"] = usage
    return ("data: " + _json.dumps(obj) + "\n\n").encode("utf-8")


# ---------------------------------------------------------------------------
# Anthropic-native SSE usage extraction
# ---------------------------------------------------------------------------


def test_stream_text_mid_tool_call_does_not_reopen_an_orphan_tool_block():
    """Issue #876 P1: text interleaved with one tool call's argument fragments.

    Some providers emit a content fragment between two argument-continuation
    deltas of the SAME tool call (index 0). The arguments are still incomplete,
    so the text cannot be forwarded without closing the open tool block and
    later reopening an orphan for the continuation. It is queued in arrival
    order and flushed after the tool block closes; the next argument fragment
    for the same OpenAI index continues the block that was already started.
    The old code cleared its open-tool map on text, so the continuation
    reopened an orphan tool_use block with an empty id and name — an
    unparseable call on the client.
    """
    t = OpenAIToAnthropicStreamTranslator(model="m")
    parts = [
        _openai_chunk({"role": "assistant"}),
        _openai_chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city"'},
                    }
                ]
            }
        ),
        # Interleaved text mid-tool-call.
        _openai_chunk({"content": "Checking the weather..."}),
        # Continuation of the SAME tool call (same index 0).
        _openai_chunk({"tool_calls": [{"index": 0, "function": {"arguments": ':"SF"}'}}]}),
        _openai_chunk({}, finish_reason="tool_calls"),
    ]
    out = b""
    for c in parts:
        out += b"".join(t.feed(c))
    out += b"".join(t.finalize())
    events = _events([out])

    tool_starts = [
        e
        for e in events
        if e[0] == "content_block_start" and e[1]["content_block"]["type"] == "tool_use"
    ]
    # Exactly ONE tool block for the one upstream call — not a reopened orphan.
    assert len(tool_starts) == 1
    assert tool_starts[0][1]["content_block"]["id"] == "call_1"
    assert tool_starts[0][1]["content_block"]["name"] == "get_weather"

    # The two argument fragments join into one valid JSON object on the
    # single tool block.
    json_pieces = [
        e[1]["delta"]["partial_json"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"]["type"] == "input_json_delta"
    ]
    assert "".join(json_pieces) == '{"city":"SF"}'
    assert all(
        e[1]["index"] == tool_starts[0][1]["index"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"]["type"] == "input_json_delta"
    )

    # The interleaved text still made it out as its own text block.
    text_deltas = [
        e[1]["delta"]["text"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"]["type"] == "text_delta"
    ]
    assert text_deltas == ["Checking the weather..."]

    # And the wire still respects one-open-block-at-a-time with ordered stops.
    open_at = set()
    for name, data in events:
        if name == "content_block_start":
            assert data["index"] not in open_at, f"block {data['index']} reopened"
            open_at.add(data["index"])
        elif name == "content_block_stop":
            open_at.discard(data["index"])
    assert not open_at, "a block never closed"


def test_stream_text_between_two_tool_calls_flushes_before_second_block():
    """Content buffered behind tool 0 is emitted before tool 1 opens."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    parts = [
        _openai_chunk({"role": "assistant"}),
        _openai_chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city"'},
                    }
                ]
            }
        ),
        _openai_chunk({"content": "between tools"}),
        _openai_chunk(
            {
                "tool_calls": [
                    {
                        "index": 1,
                        "id": "call_2",
                        "type": "function",
                        "function": {"name": "get_time", "arguments": "{}"},
                    }
                ]
            }
        ),
        _openai_chunk({}, finish_reason="tool_calls"),
    ]
    out = b""
    for chunk in parts:
        out += b"".join(t.feed(chunk))
    out += b"".join(t.finalize())
    events = _events([out])

    starts = [
        (event["index"], event["content_block"]["type"])
        for name, event in events
        if name == "content_block_start"
    ]
    assert starts == [(0, "tool_use"), (1, "text"), (2, "tool_use")]

    open_block: set[int] = set()
    for name, event in events:
        if name == "content_block_start":
            assert not open_block, f"overlapping block at {event['index']}"
            open_block.add(event["index"])
        elif name == "content_block_stop":
            open_block.remove(event["index"])


def test_stream_thinking_mid_tool_call_does_not_reopen_an_orphan_tool_block():
    """Issue #876 P1, thinking variant: reasoning interleaved mid-arguments.

    DeepSeek-R1-style providers emit reasoning_content fragments between
    argument-continuation deltas of the same tool call. Closing the tool
    block there used to orphan it exactly like the text variant: the next
    fragment reopened a tool_use with an empty id and name. The reasoning
    buffers behind the open tool block and flushes in arrival order with any
    interleaved text once the tool block closes.
    """
    t = OpenAIToAnthropicStreamTranslator(model="m")
    parts = [
        _openai_chunk({"role": "assistant"}),
        _openai_chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city"'},
                    }
                ]
            }
        ),
        _openai_chunk({"reasoning_content": "Need the city name."}),
        _openai_chunk({"content": "Checking..."}),
        _openai_chunk({"tool_calls": [{"index": 0, "function": {"arguments": ':"SF"}'}}]}),
        _openai_chunk({}, finish_reason="tool_calls"),
    ]
    out = b""
    for c in parts:
        out += b"".join(t.feed(c))
    out += b"".join(t.finalize())
    events = _events([out])

    tool_starts = [
        e
        for e in events
        if e[0] == "content_block_start" and e[1]["content_block"]["type"] == "tool_use"
    ]
    assert len(tool_starts) == 1
    assert tool_starts[0][1]["content_block"]["id"] == "call_1"
    json_pieces = [
        e[1]["delta"]["partial_json"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"]["type"] == "input_json_delta"
    ]
    assert "".join(json_pieces) == '{"city":"SF"}'

    thinking_deltas = [
        e[1]["delta"]["thinking"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"]["type"] == "thinking_delta"
    ]
    assert thinking_deltas == ["Need the city name."]
    text_deltas = [
        e[1]["delta"]["text"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"]["type"] == "text_delta"
    ]
    assert text_deltas == ["Checking..."]

    # Ordering between the flushed blocks: thinking chronologically preceded
    # the text, so its block must start before the text block's.
    block_order = [
        (e[1]["index"], e[1]["content_block"]["type"])
        for e in events
        if e[0] == "content_block_start"
    ]
    assert block_order == [(0, "tool_use"), (1, "thinking"), (2, "text")], block_order

    # One start per index; every block that starts closes; nothing reopens.
    open_at = set()
    for name, data in events:
        if name == "content_block_start":
            assert data["index"] not in open_at, f"block {data['index']} reopened"
            open_at.add(data["index"])
        elif name == "content_block_stop":
            open_at.discard(data["index"])
    assert not open_at, "a block never closed"


def _assert_anthropic_lifecycle(events) -> None:
    """Exactly one content block is open at a time and every start closes."""
    open_at: set[int] = set()
    for name, data in events:
        if name == "content_block_start":
            assert not open_at, f"block {data['index']} opened while {open_at} was open"
            open_at.add(data["index"])
        elif name == "content_block_stop":
            assert data["index"] in open_at, f"block {data['index']} stopped but was not open"
            open_at.discard(data["index"])
    assert not open_at, f"blocks never closed: {open_at}"


def _tool_start_and_args(events):
    starts = [
        (data["index"], data["content_block"]["id"], data["content_block"]["name"])
        for name, data in events
        if name == "content_block_start" and data["content_block"]["type"] == "tool_use"
    ]
    args: dict[int, str] = {}
    for name, data in events:
        if name != "content_block_delta":
            continue
        delta = data["delta"]
        if delta.get("type") == "input_json_delta":
            args[data["index"]] = args.get(data["index"], "") + delta["partial_json"]
    return starts, args


def _block_starts(events):
    """Ordered content-block identities: (type, tool id, tool name)."""
    starts = []
    for name, data in events:
        if name != "content_block_start":
            continue
        block = data["content_block"]
        starts.append((block["type"], block.get("id"), block.get("name")))
    return starts


def _tool_args_chunk(index: int, arguments: str):
    """One OpenAI tool-argument continuation for an already-started call."""
    return _openai_chunk({"tool_calls": [{"index": index, "function": {"arguments": arguments}}]})


def test_stream_argument_completion_immediately_releases_deferred_content():
    """A completed input releases waiting content without another frame or EOF."""
    translator = OpenAIToAnthropicStreamTranslator(model="m")
    list(
        translator.feed(
            _openai_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": '{"x":'},
                        }
                    ]
                }
            )
        )
    )
    list(translator.feed(_openai_chunk({"content": "waiting"})))
    released = list(
        translator.feed(
            _openai_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"arguments": "1}"},
                        }
                    ]
                }
            )
        )
    )
    assert any(event.get("delta", {}).get("text") == "waiting" for _, event in _events(released))
    assert not any(name == "message_stop" for name, _ in _events(released))


@pytest.mark.parametrize(
    "fragments",
    [
        [("content", "A"), ("reasoning_content", "B"), ("content", "C")],
        [("reasoning_content", "B"), ("content", "A"), ("reasoning_content", "C")],
    ],
    ids=["text-thinking-text", "thinking-text-thinking"],
)
def test_stream_incomplete_tool_interleaved_fragments_keep_arrival_order(fragments):
    """Genuinely incomplete args defer typed fragments, not arrival order."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": '{"a":'},
                            }
                        ]
                    }
                )
            )
        )
    ]
    for position, (field, value) in enumerate(fragments):
        chunk = b"".join(t.feed(_openai_chunk({field: value})))
        out.append(chunk)
        if position == 0:
            # Buffered content must still tell the router the upstream is
            # alive, without forwarding an invented content delta.
            assert b": keepalive" in chunk
            assert b"text_delta" not in chunk
            assert b"thinking_delta" not in chunk

    out.append(b"".join(t.feed(_tool_args_chunk(0, "1}"))))
    out.append(b"".join(t.finalize()))
    events = _events(out)

    expected_types = [
        "thinking" if field == "reasoning_content" else "text" for field, _ in fragments
    ]
    starts = [
        data["content_block"]["type"] for name, data in events if name == "content_block_start"
    ]
    assert starts == ["tool_use", *expected_types]

    emitted = []
    for name, data in events:
        if name != "content_block_delta":
            continue
        delta = data["delta"]
        if delta.get("type") == "text_delta":
            emitted.append(("text", delta["text"]))
        elif delta.get("type") == "thinking_delta":
            emitted.append(("thinking", delta["thinking"]))
    expected_values = [
        ("thinking" if field == "reasoning_content" else "text", value)
        for field, value in fragments
    ]
    assert emitted == expected_values

    tool_starts, args = _tool_start_and_args(events)
    assert len(tool_starts) == 1
    assert tool_starts[0][1:] == ("call_1", "lookup")
    assert list(args.values()) == ['{"a":1}']
    _assert_anthropic_lifecycle(events)


def test_stream_split_json_escapes_and_trailing_whitespace_do_not_reopen_tool():
    """Completeness survives escaped quotes and harmless trailing whitespace."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = []
    tool_chunks = [
        _openai_chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "write", "arguments": '{"city":"S'},
                    }
                ]
            }
        ),
        _openai_chunk(
            {"tool_calls": [{"index": 0, "function": {"arguments": 'F","note":"a\\"b"}'}}]}
        ),
        _tool_args_chunk(0, " "),
    ]
    for chunk in tool_chunks:
        out.append(b"".join(t.feed(chunk)))

    text_out = b"".join(t.feed(_openai_chunk({"content": "after tool"})))
    assert any(
        e[0] == "content_block_delta" and e[1]["delta"].get("text") == "after tool"
        for e in _events([text_out])
    )
    # Whitespace arriving after the block was sealed carries no value bytes.
    out.append(text_out)
    out.append(b"".join(t.feed(_tool_args_chunk(0, "\n"))))
    out.append(b"".join(t.finalize()))
    events = _events(out)

    tool_starts, args = _tool_start_and_args(events)
    assert len(tool_starts) == 1
    assert tool_starts[0][1:] == ("call_1", "write")
    assert next(iter(args.values())).strip() == '{"city":"SF","note":"a\\"b"}'
    text_values = [
        data["delta"]["text"]
        for name, data in events
        if name == "content_block_delta" and data["delta"].get("type") == "text_delta"
    ]
    assert text_values == ["after tool"]
    _assert_anthropic_lifecycle(events)


def test_stream_non_whitespace_after_complete_json_is_not_treated_as_complete():
    """Trailing invalid bytes keep the arguments incomplete and are preserved."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": '{"a":1}'},
                            }
                        ]
                    }
                )
            )
        )
    ]
    out.append(b"".join(t.feed(_tool_args_chunk(0, "x"))))
    deferred_text = b"".join(t.feed(_openai_chunk({"content": "must wait"})))
    assert b": keepalive" in deferred_text
    assert b"text_delta" not in deferred_text
    out.append(deferred_text)
    out.append(b"".join(t.finalize()))
    events = _events(out)

    tool_starts, args = _tool_start_and_args(events)
    assert len(tool_starts) == 1
    assert list(args.values()) == ['{"a":1}x']
    text_values = [
        data["delta"]["text"]
        for name, data in events
        if name == "content_block_delta" and data["delta"].get("type") == "text_delta"
    ]
    assert text_values == ["must wait"]
    _assert_anthropic_lifecycle(events)


def test_stream_non_whitespace_after_closed_tool_raises_not_second_call():
    """A complete JSON object cannot be extended after its block closed.

    Emitting the suffix in a second tool_use block with the same id would look
    like a duplicate invocation to the client, so this is a protocol error.
    """
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": '{"x":1}'},
                            }
                        ]
                    }
                )
            )
        )
    ]
    out.append(b"".join(t.feed(_openai_chunk({"content": "answer"}))))
    with pytest.raises(ValueError, match="non-whitespace arguments"):
        list(t.feed(_tool_args_chunk(0, '{"x":2}')))

    # The failed stream can still clean up already-received content, but it is
    # terminal and must not be revivable into a successful message.
    out.append(b"".join(t.abort()))
    assert list(t.finalize()) == []
    events = _events(out)
    starts, args = _tool_start_and_args(events)
    assert len(starts) == 1
    assert list(args.values()) == ['{"x":1}']
    text_values = [
        data["delta"]["text"]
        for name, data in events
        if name == "content_block_delta" and data["delta"].get("type") == "text_delta"
    ]
    assert text_values == ["answer"]
    _assert_anthropic_lifecycle(events)


def test_translator_abort_is_terminal_and_idempotent():
    """After abort, neither abort/finalize nor feed may revive the stream."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "lookup", "arguments": '{"x":'},
                            }
                        ]
                    }
                )
            )
        )
    ]
    out.append(b"".join(t.feed(_openai_chunk({"content": "received before error"}))))

    out.append(b"".join(t.abort()))
    assert b'"text": "received before error"' in b"".join(out)
    assert list(t.abort()) == []
    assert list(t.finalize()) == []
    assert list(t.feed(_openai_chunk({"content": "must not appear"}))) == []

    events = _events(out)
    assert not any(name in ("message_delta", "message_stop") for name, _ in events)
    assert not any(
        name == "content_block_delta" and data["delta"].get("text") == "must not appear"
        for name, data in events
    )
    _assert_anthropic_lifecycle(events)


def test_stream_back_to_back_parallel_tools_keep_all_args_without_overlap():
    """Back-to-back calls must stop one block before the next starts."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = []
    for delta in (
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_0",
                    "type": "function",
                    "function": {"name": "first", "arguments": '{"a":'},
                }
            ]
        },
        {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]},
        {
            "tool_calls": [
                {
                    "index": 1,
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "second", "arguments": '{"b":'},
                }
            ]
        },
        {"tool_calls": [{"index": 1, "function": {"arguments": "2}"}}]},
        {},
    ):
        out.append(b"".join(t.feed(_openai_chunk(delta))))
    out.append(b"".join(t.finalize()))
    events = _events(out)

    starts, args = _tool_start_and_args(events)
    assert [start[1:] for start in starts] == [("call_0", "first"), ("call_1", "second")]
    assert args[starts[0][0]] == '{"a":1}'
    assert args[starts[1][0]] == '{"b":2}'
    _assert_anthropic_lifecycle(events)


def _feed_two_call_prefix(t):
    """tc0 incomplete, tc1 complete pending, then tc0 completes.

    The completion of tc0 must release tc1 before anything later can overtake
    it. Frames are returned for the full event stream assertions.
    """
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "first", "arguments": '{"x":'},
                            }
                        ]
                    }
                )
            )
        ),
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 1,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "second", "arguments": '{"x":1}'},
                            }
                        ]
                    }
                )
            )
        ),
        b"".join(t.feed(_tool_args_chunk(0, "0}"))),
    ]
    return out


def test_stream_parallel_tool_markers_keep_first_seen_fifo_order():
    """Trace 1: call_1 must not be overtaken by a later call_2."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = _feed_two_call_prefix(t)
    out.append(
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 2,
                                "id": "call_2",
                                "type": "function",
                                "function": {"name": "third", "arguments": '{"x":2}'},
                            }
                        ]
                    }
                )
            )
        )
    )
    out.append(b"".join(t.finalize()))
    events = _events(out)

    assert _block_starts(events) == [
        ("tool_use", "call_0", "first"),
        ("tool_use", "call_1", "second"),
        ("tool_use", "call_2", "third"),
    ]
    starts, args = _tool_start_and_args(events)
    by_id = {call_id: args[index] for index, call_id, _ in starts}
    assert by_id == {
        "call_0": '{"x":0}',
        "call_1": '{"x":1}',
        "call_2": '{"x":2}',
    }
    _assert_anthropic_lifecycle(events)


def test_stream_text_after_pending_parallel_tool_stays_after_it():
    """Trace 2: text after both tools must not jump ahead of call_1."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = _feed_two_call_prefix(t)
    out.append(b"".join(t.feed(_openai_chunk({"content": "after both tools"}))))
    out.append(b"".join(t.finalize()))
    events = _events(out)

    assert _block_starts(events) == [
        ("tool_use", "call_0", "first"),
        ("tool_use", "call_1", "second"),
        ("text", None, None),
    ]
    text_values = [
        data["delta"]["text"]
        for name, data in events
        if name == "content_block_delta" and data["delta"].get("type") == "text_delta"
    ]
    assert text_values == ["after both tools"]
    _assert_anthropic_lifecycle(events)


def test_stream_abort_preserves_complete_pending_parallel_tool():
    """Trace 3: a pending complete call must not be dropped by abort()."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = _feed_two_call_prefix(t)
    out.append(b"".join(t.abort()))
    events = _events(out)

    assert _block_starts(events) == [
        ("tool_use", "call_0", "first"),
        ("tool_use", "call_1", "second"),
    ]
    starts, args = _tool_start_and_args(events)
    by_id = {call_id: args[index] for index, call_id, _ in starts}
    assert by_id == {"call_0": '{"x":0}', "call_1": '{"x":1}'}
    assert not any(name in ("message_delta", "message_stop") for name, _ in events)
    _assert_anthropic_lifecycle(events)


def test_stream_three_parallel_tools_drain_in_marker_order_not_completion_order():
    """All three calls keep first-seen order even when they complete out of order."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "first", "arguments": '{"a":'},
                            }
                        ]
                    }
                )
            )
        ),
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 1,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "second", "arguments": '{"b":'},
                            }
                        ]
                    }
                )
            )
        ),
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 2,
                                "id": "call_2",
                                "type": "function",
                                "function": {"name": "third", "arguments": '{"c":2}'},
                            }
                        ]
                    }
                )
            )
        ),
        b"".join(t.feed(_tool_args_chunk(1, "1}"))),
        b"".join(t.feed(_tool_args_chunk(0, "0}"))),
    ]
    out.append(b"".join(t.finalize()))
    events = _events(out)

    assert _block_starts(events) == [
        ("tool_use", "call_0", "first"),
        ("tool_use", "call_1", "second"),
        ("tool_use", "call_2", "third"),
    ]
    starts, args = _tool_start_and_args(events)
    by_id = {call_id: args[index] for index, call_id, _ in starts}
    assert by_id == {
        "call_0": '{"a":0}',
        "call_1": '{"b":1}',
        "call_2": '{"c":2}',
    }
    _assert_anthropic_lifecycle(events)


# -- incremental argument completeness --------------------------------------


def _reference_arguments_complete(arguments: str) -> bool:
    """The completeness definition the incremental tracker must reproduce."""
    if not arguments.strip():
        return False
    try:
        return isinstance(_json.loads(arguments), dict)
    except ValueError:
        return False


_ARGUMENT_CORPUS = [
    "",
    "   \n\t",
    "{}",
    " {} \n",
    '{"a":1}',
    '{"a":1} x',
    '{"a":1}}',
    '{"a":1}{}',
    '{"s":"}"}',
    '{"s":"{"}',
    '{"s":"a\\"}"}',
    '{"s":"a\\\\"}',
    '{"s":"\\\\\\""}',
    '{"u":"\\u007d\\u0022"}',
    '{"a":{"b":[1,{"c":"]"}],"d":[]}}',
    '{"a":[}',
    '{"a":]}',
    "{]",
    '{"a":}',
    "{'a':1}",
    '{"a":1,}',
    '{"a":NaN}',
    '{"a":"line\nbreak"}',
    '{"a":"x',
    '{"a":"x\\',
    "[1,2]",
    '"str"',
    "123",
    "null",
    chr(0xA0) + "{}",  # Unicode, not JSON, whitespace
    "{}" + chr(0xA0),
    chr(0xFEFF) + "{}",  # a BOM json.loads refuses
    '{"a":"é\U0001f600"}',
]


@pytest.mark.parametrize("arguments", _ARGUMENT_CORPUS)
def test_tool_arguments_completeness_matches_json_on_every_split(arguments):
    """Every prefix, under every two-way split, agrees with a full json.loads.

    Covers quoted braces, escapes (including one split between fragments),
    nesting, JSON-vs-Unicode whitespace, trailing data and non-objects.
    """
    for split in range(len(arguments) + 1):
        tracked = _ToolArguments()
        for fragment in (arguments[:split], arguments[split:]):
            if fragment:
                tracked.append(fragment)
        assert tracked.text() == arguments
        assert tracked.complete() is _reference_arguments_complete(arguments), (
            arguments,
            split,
        )

    # One character per fragment, checked after every one of them.
    tracked = _ToolArguments()
    for position, char in enumerate(arguments, start=1):
        tracked.append(char)
        assert tracked.complete() is _reference_arguments_complete(arguments[:position]), (
            arguments,
            position,
        )


def test_stream_empty_initial_arguments_are_not_closed_by_later_events():
    """A call that opened with no arguments yet must still receive them."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "first", "arguments": ""},
                            }
                        ]
                    }
                )
            )
        )
    ]
    text_out = b"".join(t.feed(_openai_chunk({"content": "after first"})))
    assert b": keepalive" in text_out
    assert b"text_delta" not in text_out
    out.append(text_out)
    out.append(
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 1,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "second", "arguments": ""},
                            }
                        ]
                    }
                )
            )
        )
    )
    # Whitespace alone is still not an arguments value.
    out.append(b"".join(t.feed(_tool_args_chunk(0, " "))))
    assert b"text_delta" not in out[-1]
    out.append(b"".join(t.feed(_tool_args_chunk(0, '{"a":1}'))))
    out.append(b"".join(t.feed(_tool_args_chunk(1, '{"b":2}'))))
    out.append(b"".join(t.finalize()))
    events = _events(out)

    assert _block_starts(events) == [
        ("tool_use", "call_0", "first"),
        ("text", None, None),
        ("tool_use", "call_1", "second"),
    ]
    starts, args = _tool_start_and_args(events)
    by_id = {call_id: args[index] for index, call_id, _ in starts}
    assert by_id == {"call_0": ' {"a":1}', "call_1": '{"b":2}'}
    _assert_anthropic_lifecycle(events)


@pytest.mark.parametrize(
    ("fragments", "expected"),
    [
        # A brace inside a string, then an escaped quote split at a boundary.
        (['{"s":"a}', "\\", '""}'], '{"s":"a}\\""}'),
        # An escaped backslash ends exactly at a boundary: the next quote is real.
        (['{"s":"a\\\\', '"', "}"], '{"s":"a\\\\"}'),
        # Nested objects/arrays with brackets inside strings.
        (['{"a":{"b":[1,', '{"c":"]}"}', "]}", "}"], '{"a":{"b":[1,{"c":"]}"}]}}'),
    ],
    ids=["quoted-brace-split-escape", "split-escaped-backslash", "nested"],
)
def test_stream_lexical_edges_hold_content_until_the_object_closes(fragments, expected):
    """Content waits until exactly the fragment that closes the object."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "write", "arguments": fragments[0]},
                            }
                        ]
                    }
                )
            )
        )
    ]
    out.append(b"".join(t.feed(_openai_chunk({"content": "after"}))))
    for position, fragment in enumerate(fragments[1:], start=2):
        chunk = b"".join(t.feed(_tool_args_chunk(0, fragment)))
        out.append(chunk)
        released = any(
            data["delta"].get("text") == "after"
            for name, data in _events([chunk])
            if name == "content_block_delta"
        )
        assert released is (position == len(fragments)), (position, fragment)
    out.append(b"".join(t.finalize()))
    events = _events(out)

    starts, args = _tool_start_and_args(events)
    assert [start[1:] for start in starts] == [("call_0", "write")]
    assert list(args.values()) == [expected]
    assert _json.loads(expected)
    _assert_anthropic_lifecycle(events)


@pytest.mark.parametrize(
    "fragments",
    [['{"a":', "}"], ["{'a'", ":1}"], ['{"a":[', "}"], ["[1,", "2]"]],
    ids=["missing-value", "single-quotes", "mismatched-bracket", "array"],
)
def test_stream_malformed_arguments_keep_content_queued_until_finalize(fragments):
    """A closing brace on malformed JSON is not completeness; bytes are kept."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(
            t.feed(
                _openai_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "write", "arguments": fragments[0]},
                            }
                        ]
                    }
                )
            )
        )
    ]
    out.append(b"".join(t.feed(_openai_chunk({"content": "after"}))))
    for fragment in fragments[1:]:
        chunk = b"".join(t.feed(_tool_args_chunk(0, fragment)))
        assert b"text_delta" not in chunk
        out.append(chunk)
    out.append(b"".join(t.finalize()))
    events = _events(out)

    starts, args = _tool_start_and_args(events)
    assert len(starts) == 1
    assert list(args.values()) == ["".join(fragments)]
    assert _block_starts(events)[-1] == ("text", None, None)
    _assert_anthropic_lifecycle(events)


# -- tool-call index validation ----------------------------------------------


def _tool_chunk_with_index(index, *, call_id="call_bad", arguments='{"a":1}'):
    tc = {"id": call_id, "type": "function", "function": {"name": "bad", "arguments": arguments}}
    tc["index"] = index
    return _openai_chunk({"tool_calls": [tc]})


@pytest.mark.parametrize(
    "index",
    [None, "0", "1", 0.0, 1.5, True, False, [0], {"i": 0}],
    ids=["null", "str0", "str1", "float0", "float", "true", "false", "list", "dict"],
)
def test_stream_non_integer_tool_index_is_rejected_before_any_state(index):
    """An explicit non-integer index is a protocol error, not call 0."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    started = b"".join(t.feed(_openai_chunk({"content": "before"})))
    with pytest.raises(ValueError, match="tool call index must be an integer"):
        list(t.feed(_tool_chunk_with_index(index)))
    assert t._tool_calls == {}
    assert all(kind != "tool" for kind, _ in t._pending_events)

    events = _events([started, b"".join(t.abort())])
    assert not any(
        name == "content_block_start" and data["content_block"]["type"] == "tool_use"
        for name, data in events
    )
    assert not any(name in ("message_delta", "message_stop") for name, _ in events)
    assert list(t.finalize()) == []
    _assert_anthropic_lifecycle(events)


def test_stream_invalid_index_behind_open_tool_aborts_with_a_closed_lifecycle():
    """Rejection mid-stream drains received content and closes every block."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = [
        b"".join(t.feed(_tool_chunk_with_index(0, call_id="call_0", arguments='{"a":'))),
        b"".join(t.feed(_openai_chunk({"content": "queued"}))),
    ]
    with pytest.raises(ValueError, match="tool call index must be an integer"):
        list(t.feed(_tool_chunk_with_index(None)))
    out.append(b"".join(t.abort()))
    events = _events(out)

    assert _block_starts(events) == [("tool_use", "call_0", "bad"), ("text", None, None)]
    _, args = _tool_start_and_args(events)
    assert list(args.values()) == ['{"a":']
    assert not any(name in ("message_delta", "message_stop") for name, _ in events)
    _assert_anthropic_lifecycle(events)


@pytest.mark.parametrize(
    ("chunk", "expected"),
    [
        pytest.param(
            b"event: message_start\n"
            b'data: {"type":"message_start","message":{"id":"x","usage":{"input_tokens":42,'
            b'"cache_creation_input_tokens":3,"cache_read_input_tokens":7}}}\n\n'
            b"event: message_delta\n"
            b'data: {"type":"message_delta","usage":{"output_tokens":99}}\n\n',
            {
                "input_tokens": 42,
                "output_tokens": 99,
                "cache_creation_input_tokens": 3,
                "cache_read_input_tokens": 7,
            },
            id="cache-tokens-on-message-start",
        ),
        # Cache fields can also arrive on the final message_delta.
        pytest.param(
            b"event: message_start\n"
            b'data: {"type":"message_start","message":{"id":"x","usage":{"input_tokens":10}}}\n\n'
            b"event: message_delta\n"
            b'data: {"type":"message_delta","usage":{"output_tokens":99,'
            b'"cache_read_input_tokens":40,"cache_creation_input_tokens":5}}\n\n',
            {
                "input_tokens": 10,
                "output_tokens": 99,
                "cache_creation_input_tokens": 5,
                "cache_read_input_tokens": 40,
            },
            id="cache-tokens-on-message-delta",
        ),
        pytest.param(
            b"garbage\n\n",
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
            id="garbage-silently-ignored",
        ),
    ],
)
def test_extract_usage_from_anthropic_sse(chunk, expected):
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }
    extract_anthropic_usage_from_sse(chunk, usage)
    assert usage == expected


# ---------------------------------------------------------------------------
# Anthropic-surface correctness fixes (confirmed-finding regression tests)
# ---------------------------------------------------------------------------


def _tool_result_body(*blocks: dict) -> dict:
    return {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": list(blocks)}]}


_PNG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x"}}
_PNG_PART = {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}}


def test_request_tool_reference_results_name_the_tools_found():
    """A tool search's result is a list of tool_reference blocks. Each becomes a
    line naming the tool, beside the result's text, and so on every later turn
    that carries it: dropped, the result read as empty and the model had to guess
    which tool the search had found."""
    found = {
        "type": "tool_result",
        "tool_use_id": "toolu_search",
        "content": [
            {"type": "tool_reference", "tool_name": "Read"},
            {"type": "tool_reference", "tool_name": "Write"},
        ],
    }
    mixed = {
        "type": "tool_result",
        "tool_use_id": "toolu_mixed",
        "content": [
            {"type": "text", "text": "Two tools match."},
            {"type": "tool_reference", "tool_name": "Grep"},
        ],
    }
    body = {
        "model": "m",
        "max_tokens": 10,
        "messages": [
            {"role": "user", "content": "Find a tool that reads files."},
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_search", "name": "ToolSearch", "input": {}},
                    {"type": "tool_use", "id": "toolu_mixed", "name": "ToolSearch", "input": {}},
                ],
            },
            {"role": "user", "content": [found, mixed]},
            {"role": "assistant", "content": "I will read it."},
            {"role": "user", "content": "Go on."},
        ],
    }

    messages, _ = anthropic_request_to_openai(body)

    tool_messages = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
    assert tool_messages == {
        "toolu_search": "Tool found: Read\nTool found: Write",
        "toolu_mixed": "Two tools match.\nTool found: Grep",
    }


def test_request_tool_reference_without_a_name_adds_nothing():
    body = _tool_result_body(
        {
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": [{"type": "tool_reference"}, {"type": "text", "text": "ok"}],
        }
    )

    messages, _ = anthropic_request_to_openai(body)

    assert messages[0]["content"] == "ok"


def test_request_tool_images_follow_every_tool_message_and_join_the_turn_text():
    """Tool messages stay contiguous; the turn keeps one user message, images first."""
    body = _tool_result_body(
        {
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": [{"type": "text", "text": "shot"}, _PNG, _PNG],
        },
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "plain"},
        {"type": "text", "text": "<system-reminder>be brief</system-reminder>"},
    )

    messages, _ = anthropic_request_to_openai(body)

    assert [m["role"] for m in messages] == ["tool", "tool", "user"]
    assert messages[0]["content"] == (
        "shot\n[The tool returned 2 images; attached in the next user message.]"
    )
    assert messages[1]["content"] == "plain"
    assert messages[2]["content"] == [
        {"type": "text", "text": "Image output of tool call toolu_1:"},
        _PNG_PART,
        _PNG_PART,
        {"type": "text", "text": "<system-reminder>be brief</system-reminder>"},
    ]


def test_request_tool_images_wait_for_results_split_over_adjacent_user_messages():
    """The Anthropic surface allows one turn's results in adjacent user messages.

    The tool messages answering one assistant turn must stay contiguous, so a
    result's images go after the whole run, not between its tool messages.
    """
    body = {
        "model": "m",
        "max_tokens": 10,
        "messages": [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}},
                    {"type": "tool_use", "id": "toolu_2", "name": "Read", "input": {}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": [_PNG]}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_2", "content": "ok"}],
            },
            {"role": "assistant", "content": "seen"},
        ],
    }

    messages, _ = anthropic_request_to_openai(body)

    assert [m["role"] for m in messages] == ["assistant", "tool", "tool", "user", "assistant"]
    assert messages[3]["content"] == [
        {"type": "text", "text": "Image output of tool call toolu_1:"},
        _PNG_PART,
    ]
    assert all("_tool_images" not in m for m in messages)


@pytest.mark.parametrize("source", ["abc", ["x"], 3, None])
def test_request_malformed_image_source_is_not_a_server_error(source):
    """``source`` arrives unvalidated; a bad one is an image that cannot be carried."""
    image = {"type": "image", "source": source}
    body = _tool_result_body(
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": [image]},
        image,
        {"type": "text", "text": "look"},
    )

    messages, _ = anthropic_request_to_openai(body)

    assert messages == [
        {"role": "tool", "tool_call_id": "toolu_1", "content": "[image]"},
        {"role": "user", "content": "look"},
    ]


def test_request_tool_result_image_without_url_form_becomes_placeholder():
    """An image the chat surface cannot carry still leaves the result non-empty."""
    unknown = {"type": "image", "source": {"type": "file", "file_id": "f_1"}}
    body = _tool_result_body(
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": [unknown]}
    )

    messages, _ = anthropic_request_to_openai(body)

    assert messages == [{"role": "tool", "tool_call_id": "toolu_1", "content": "[image]"}]


def test_request_tool_result_is_error_prefixed():
    """C11: is_error tool results carry an explicit error marker."""
    body = {
        "model": "m",
        "max_tokens": 10,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "is_error": True,
                        "content": "bash: command not found",
                    }
                ],
            }
        ],
    }
    messages, _ = anthropic_request_to_openai(body)
    assert messages[0]["content"] == "[tool error]\nbash: command not found"


def test_stream_reasoning_deltas_become_thinking_blocks():
    """C1: reasoning deltas are emitted as thinking blocks (not dropped)."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = b""
    for c in (
        _openai_chunk({"role": "assistant"}),
        _openai_chunk({"reasoning_content": "let me think "}),
        _openai_chunk({"reasoning_content": "about it"}),
        _openai_chunk({"content": "Answer"}),
        _openai_chunk({}, finish_reason="stop", usage={"prompt_tokens": 4, "completion_tokens": 1}),
    ):
        out += b"".join(t.feed(c))
    out += b"".join(t.finalize())
    events = _events([out])
    # A thinking block opens, receives thinking_delta, and closes before text.
    starts = [e for e in events if e[0] == "content_block_start"]
    assert starts[0][1]["content_block"]["type"] == "thinking"
    thinking_deltas = [
        e[1]["delta"]["thinking"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"]["type"] == "thinking_delta"
    ]
    assert "".join(thinking_deltas) == "let me think about it"
    # Thinking block is index 0, the text block that follows is index 1.
    text_start = next(s for s in starts if s[1]["content_block"]["type"] == "text")
    assert text_start[1]["index"] == 1


def test_request_all_empty_text_blocks_keep_empty_string_content():
    """Regression: an all-empty text buffer must yield content='' not None."""
    body = {
        "model": "m",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": [{"type": "text", "text": ""}]}],
    }
    messages, _ = anthropic_request_to_openai(body)
    assert messages[0]["content"] == ""
    assert "tool_calls" not in messages[0]


def test_stream_interleaved_thinking_after_text_closes_text_block():
    """Late/interleaved reasoning must close the open text block first (one block at a time)."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = b""
    for c in (
        _openai_chunk({"role": "assistant"}),
        _openai_chunk({"content": "partial answer"}),
        _openai_chunk({"reasoning_content": "wait, reconsider"}),
        _openai_chunk({"content": "final answer"}),
        _openai_chunk({}, finish_reason="stop"),
    ):
        out += b"".join(t.feed(c))
    out += b"".join(t.finalize())
    events = _events([out])
    # Walk block starts/stops: never two blocks open at once.
    open_blocks = 0
    max_open = 0
    for name, _payload in events:
        if name == "content_block_start":
            open_blocks += 1
            max_open = max(max_open, open_blocks)
        elif name == "content_block_stop":
            open_blocks -= 1
    assert max_open == 1
    assert open_blocks == 0


# ---------------------------------------------------------------------------
# Backlog fixes: P4 (dict tool args), P5 (tool_use stop_reason)
# ---------------------------------------------------------------------------


def test_response_tool_calls_with_stop_finish_forces_tool_use():
    """P5: provider returns tool_calls with finish_reason 'stop' -> stop_reason tool_use."""
    from serving.adapters.anthropic_translator import openai_response_to_anthropic

    resp = {
        "id": "chatcmpl-1",
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "f", "arguments": "{}"},
                        }
                    ],
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }
    out = openai_response_to_anthropic(resp, model="m")
    assert out["stop_reason"] == "tool_use"
    assert out["content"][0]["type"] == "tool_use"


def test_response_tool_call_truncated_at_length_stays_max_tokens():
    """P5: a tool call truncated at max_tokens (finish 'length') keeps stop_reason max_tokens."""
    from serving.adapters.anthropic_translator import openai_response_to_anthropic

    resp = {
        "id": "chatcmpl-1",
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "f", "arguments": '{"a":'},
                        }
                    ],
                },
                "finish_reason": "length",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }
    out = openai_response_to_anthropic(resp, model="m")
    assert out["stop_reason"] == "max_tokens"


def test_response_tool_call_dict_arguments_used_directly():
    """P4: non-string (already-decoded) tool arguments are used, not dropped to {}."""
    from serving.adapters.anthropic_translator import openai_response_to_anthropic

    resp = {
        "id": "chatcmpl-1",
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "f", "arguments": {"city": "SF"}},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }
    out = openai_response_to_anthropic(resp, model="m")
    assert out["content"][0]["input"] == {"city": "SF"}


def test_stream_tool_call_dict_arguments_serialized_to_string():
    """P4 (streaming): a dict arguments delta becomes a JSON string partial_json, not an object."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = b""
    for c in (
        _openai_chunk({"role": "assistant"}),
        _openai_chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "f", "arguments": {"city": "SF"}},
                    }
                ]
            }
        ),
        _openai_chunk({}, finish_reason="tool_calls"),
    ):
        out += b"".join(t.feed(c))
    out += b"".join(t.finalize())
    events = _events([out])
    pj = [
        e[1]["delta"]["partial_json"]
        for e in events
        if e[0] == "content_block_delta" and e[1]["delta"].get("type") == "input_json_delta"
    ]
    assert pj == ['{"city": "SF"}']
    assert all(isinstance(x, str) for x in pj)


def _reminder(text: str) -> str:
    return f"<system-reminder>\n{text}\n</system-reminder>"


def test_a_notice_between_a_tool_call_and_its_result_lands_behind_the_result():
    """`tool_result` blocks must open the message that answers a `tool_use`.

    Anthropic rejects a user message whose text precedes its tool results, and
    the translation must emit the `tool` message straight after the assistant's
    `tool_calls`; the reminder goes after the results, ahead of the text.
    """
    body = {
        "messages": [
            {"role": "user", "content": "run it"},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}],
            },
            {"role": "system", "content": "Be terse."},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                    {"type": "text", "text": "and now?"},
                ],
            },
        ]
    }

    native = normalize_inline_system(body)
    messages, _ = anthropic_request_to_openai(body)

    assert native["messages"][-1]["content"] == [
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
        {"type": "text", "text": _reminder("Be terse.")},
        {"type": "text", "text": "and now?"},
    ]
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "user"]
    assert messages[-1]["content"] == _reminder("Be terse.") + "\n\nand now?"


def test_a_notice_with_no_user_turn_beside_it_becomes_one():
    body = {
        "messages": [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "two"},
            {"role": "system", "content": "Be terse."},
        ]
    }

    messages, _ = anthropic_request_to_openai(body)

    assert messages[-1] == {"role": "user", "content": _reminder("Be terse.")}


def test_a_non_dict_entry_is_no_turn_for_a_system_message_to_follow():
    """The translator skips a non-dict entry, so placement must not count it either."""
    body = {
        "system": "You are Claude Code.",
        "messages": [
            "junk",
            {"role": "system", "content": "Be terse."},
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "two"},
            {"role": "system", "content": "Mind the budget."},
            7,
            {"role": "user", "content": "three"},
        ],
    }

    messages, _ = anthropic_request_to_openai(body)

    assert messages == [
        {"role": "system", "content": "You are Claude Code.\n\nBe terse."},
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": _reminder("Mind the budget.") + "\n\nthree"},
    ]


# ---------------------------------------------------------------------------
# Malformed content blocks degrade, they do not 500


def test_request_string_content_block_is_treated_as_text():
    """`content: ["hi"]` is not the documented shape, but clients send it.

    Every block went through `block.get("type")`, so a plain string raised
    AttributeError and 500'd a request whose intent is unambiguous.
    """
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": ["Hello", "world"]}],
    }
    messages, _ = anthropic_request_to_openai(body)
    assert messages == [{"role": "user", "content": "Hello\n\nworld"}]


def test_request_untranslatable_blocks_are_dropped_not_fatal():
    """A junk block degrades one block; the surrounding turn still translates."""
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "messages": [
            {"role": "user", "content": [None, 42, {"type": "text", "text": "kept"}, ["nested"]]}
        ],
    }
    messages, _ = anthropic_request_to_openai(body)
    assert messages == [{"role": "user", "content": "kept"}]


def test_request_non_dict_message_is_skipped():
    """`msg.get("role")` on a non-dict message was the same crash one frame up."""
    body = {
        "model": "glm-4.7",
        "max_tokens": 100,
        "messages": ["junk", {"role": "user", "content": "real"}],
    }
    messages, _ = anthropic_request_to_openai(body)
    assert messages == [{"role": "user", "content": "real"}]


def test_stream_translator_survives_an_unreadable_usage_chunk():
    """An upstream's unreadable token count is billed as 0, not a broken stream."""
    t = OpenAIToAnthropicStreamTranslator(model="m")
    out = b"".join(t.feed(_openai_chunk({"role": "assistant"})))
    out += b"".join(t.feed(_openai_chunk({"content": "hi"})))
    out += b"".join(
        t.feed(
            _openai_chunk(
                {},
                finish_reason="stop",
                usage={"prompt_tokens": "lots", "completion_tokens": "7"},
            )
        )
    )
    out += b"".join(t.feed(b"data: [DONE]\n\n"))
    out += b"".join(t.finalize())

    assert t.usage["input_tokens"] == 0
    assert t.usage["output_tokens"] == 7
    assert b"message_stop" in out


# ---------------------------------------------------------------------------
# Issue #876 P6: a stop-sequence hit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "finish_reason", "expected"),
    [
        ({"content": "y"}, "stop", ("stop_sequence", "END")),
        # A cut-off reply, or one with a tool to run, stays what it is.
        ({"content": "y"}, "length", ("max_tokens", None)),
        (
            {"tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
            "stop",
            ("tool_use", None),
        ),
    ],
    ids=["text", "length", "tool-call"],
)
def test_response_stop_sequence_hit(message, finish_reason, expected):
    from serving.adapters.anthropic_translator import openai_response_to_anthropic

    resp = {
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "_matched_stop": "END",
    }

    out = openai_response_to_anthropic(resp, model="m", stop_sequences=["END"])

    assert (out["stop_reason"], out["stop_sequence"]) == expected
    assert "_matched_stop" not in out


@pytest.mark.parametrize(
    ("finish_reason", "stop_sequences", "expected"),
    [
        ("stop", ["END"], ("stop_sequence", "END")),
        ("stop", ["OTHER"], ("end_turn", None)),
        ("stop", None, ("end_turn", None)),
        ("length", ["END"], ("max_tokens", None)),
        ("tool_calls", ["END"], ("tool_use", None)),
    ],
)
def test_stream_stop_sequence_hit(finish_reason, stop_sequences, expected):
    t = OpenAIToAnthropicStreamTranslator(model="m", stop_sequences=stop_sequences)
    final = {
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        "_matched_stop": "END",
    }
    raw = list(t.feed(_openai_chunk({"content": "y"})))
    raw += t.feed(f"data: {_json.dumps(final)}\n\n".encode())
    raw += t.finalize()

    [delta] = [data["delta"] for name, data in _events(raw) if name == "message_delta"]

    assert (delta["stop_reason"], delta["stop_sequence"]) == expected
