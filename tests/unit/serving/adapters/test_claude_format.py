"""OpenAI-to-Claude request conversion, and Claude-to-OpenAI tool calls back.

Claude refuses a conversation unless user and assistant turns alternate and
every ``tool_use`` is answered by a ``tool_result`` in the very next user turn.
``convert_messages`` has to produce that from OpenAI's shape, where tool
results are separate ``tool`` messages that may be interleaved with other
turns. Most of that reordering, the system/tool/tool_choice conversions and
the response-side tool calls had no test.
"""

from __future__ import annotations

import json
from itertools import pairwise
from typing import Any

import pytest

from serving.adapters import claude_format as fmt
from serving.adapters.base import ModelConfig
from serving.protocols.structured_output import requested_format, with_instruction


def _tool_call(call_id: str, name: str, args: str = "{}") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}


def _tool(call_id: str, content: Any) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _claude_rules_hold(converted: list[dict[str, Any]]) -> None:
    """The two constraints Claude enforces on a conversation."""
    roles = [message["role"] for message in converted]
    assert all(a != b for a, b in pairwise(roles)), roles
    for i, message in enumerate(converted):
        used = [b["id"] for b in message["content"] if b.get("type") == "tool_use"]
        if not used:
            continue
        answered = (
            [
                b["tool_use_id"]
                for b in converted[i + 1]["content"]
                if b.get("type") == "tool_result"
            ]
            if i + 1 < len(converted)
            else []
        )
        assert set(used) <= set(answered), (used, answered)


# --- conversations ---------------------------------------------------------------


def test_parallel_tool_calls_are_answered_together_in_the_next_turn():
    converted = fmt.convert_messages(
        [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "weather in Paris and Rome?"},
            {
                "role": "assistant",
                "content": "Checking both.",
                "tool_calls": [
                    _tool_call("c1", "weather", '{"city": "Paris"}'),
                    _tool_call("c2", "weather", '{"city": "Rome"}'),
                ],
            },
            _tool("c1", "18C"),
            _tool("c2", "24C"),
            {"role": "user", "content": "thanks"},
        ]
    )

    _claude_rules_hold(converted)
    assert [m["role"] for m in converted] == ["user", "assistant", "user"]
    assistant = converted[1]["content"]
    assert assistant[0] == {"type": "text", "text": "Checking both."}
    assert [(b["id"], b["input"]) for b in assistant[1:]] == [
        ("c1", {"city": "Paris"}),
        ("c2", {"city": "Rome"}),
    ]
    results = [b for b in converted[2]["content"] if b["type"] == "tool_result"]
    assert [(r["tool_use_id"], r["content"][0]["text"]) for r in results] == [
        ("c1", "18C"),
        ("c2", "24C"),
    ]
    assert converted[2]["content"][-1] == {"type": "text", "text": "thanks"}


def test_a_result_that_trails_the_next_assistant_turn_joins_its_siblings():
    """Two calls, one answered, the assistant speaks, then the other answer arrives."""
    converted = fmt.convert_messages(
        [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [_tool_call("c1", "a"), _tool_call("c2", "b")],
            },
            _tool("c1", "one"),
            {"role": "assistant", "content": "waiting on b"},
            _tool("c2", "two"),
        ]
    )

    _claude_rules_hold(converted)
    assert [m["role"] for m in converted] == ["user", "assistant", "user", "assistant"]
    assert [b["tool_use_id"] for b in converted[2]["content"]] == ["c1", "c2"]


@pytest.mark.parametrize(
    ("arguments", "content", "expected_input", "expected_text"),
    [
        ("{not json", "ok", {}, "ok"),
        ('{"q": 1}', None, {"q": 1}, '""'),
        ('{"q": 1}', {"rows": 2}, {"q": 1}, '{"rows": 2}'),
        # Anthropic takes only an object as a tool's input.
        ("null", "ok", {}, "ok"),
        ("[1]", "ok", {}, "ok"),
        ({"q": 1}, "ok", {"q": 1}, "ok"),
    ],
    ids=[
        "bad-arguments",
        "empty-result",
        "object-result",
        "null-arguments",
        "array-arguments",
        "decoded-arguments",
    ],
)
def test_odd_tool_payloads_still_convert(arguments, content, expected_input, expected_text):
    converted = fmt.convert_messages(
        [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "t", arguments)]},
            _tool("c1", content),
        ]
    )

    _claude_rules_hold(converted)
    assert converted[1]["content"][0]["input"] == expected_input
    assert converted[2]["content"][0]["content"][0]["text"] == expected_text


def test_a_tool_result_is_never_sent_twice():
    converted = fmt.convert_messages(
        [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "t")]},
            _tool("c1", "first"),
            _tool("c1", "duplicate"),
        ]
    )

    results = [b for m in converted for b in m["content"] if b.get("type") == "tool_result"]
    assert [r["content"][0]["text"] for r in results] == ["first"]


# --- system, tools and tool_choice -------------------------------------------------


def test_every_system_message_is_collected_in_order():
    system = fmt.extract_system(
        [
            {"role": "system", "content": "one"},
            {"role": "user", "content": "ignored"},
            {
                "role": "system",
                "content": [{"type": "text", "text": "two"}, {"type": "image_url", "x": 1}],
            },
            {"role": "system", "content": {"rules": ["be kind"]}},
            {"role": "system", "content": ""},
        ]
    )

    assert system == 'one\n\ntwo\n\n{"type": "image_url", "x": 1}\n\n{"rules": ["be kind"]}'
    assert fmt.extract_system([{"role": "user", "content": "hi"}]) is None


def test_function_tools_become_claude_tools_and_others_are_dropped():
    tools = fmt.convert_tools(
        [
            {
                "type": "function",
                "function": {"name": "f", "description": "d", "parameters": {"type": "object"}},
            },
            {"type": "function", "function": {"name": "bare"}},
            {"type": "function", "function": {"name": "null", "parameters": None}},
            {"type": "function", "function": {"name": "untyped", "parameters": {"required": []}}},
            {"type": "function", "function": {"description": "nameless"}},
            {"type": "retrieval"},
        ]
    )

    assert tools == [
        {"name": "f", "description": "d", "input_schema": {"type": "object"}},
        # Anthropic refuses a tool whose schema is not an object's.
        {"name": "bare", "description": "", "input_schema": {"type": "object", "properties": {}}},
        {"name": "null", "description": "", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "untyped",
            "description": "",
            "input_schema": {"type": "object", "required": []},
        },
    ]


@pytest.mark.parametrize(
    ("choice", "tool_choice", "tools_kept"),
    [
        ("auto", None, True),
        ("required", {"type": "any"}, True),
        ("any", {"type": "any"}, True),
        ("none", {"type": "none"}, True),
        ({"type": "function", "function": {"name": "f"}}, {"type": "tool", "name": "f"}, True),
        ({"type": "function", "function": {}}, None, True),
    ],
    ids=["auto", "required", "any", "none", "named", "unnamed"],
)
def test_tool_choice(choice, tool_choice, tools_kept):
    payload: dict[str, Any] = {"tools": [{"name": "f"}]}

    fmt.convert_tool_choice(choice, payload)

    assert payload.get("tool_choice") == tool_choice
    assert ("tools" in payload) is tools_kept


# --- the response side ---------------------------------------------------------------


def test_tool_use_blocks_come_back_as_indexed_openai_tool_calls():
    text, calls = fmt.parse_response_content(
        [
            {"type": "text", "text": "Calling "},
            {"type": "tool_use", "id": "t1", "name": "a", "input": {"x": 1}},
            {"type": "text", "text": "two."},
            {"type": "tool_use", "id": "t2", "name": "b"},
        ]
    )

    assert text == "Calling two."
    assert [(c["index"], c["id"], c["function"]["name"]) for c in calls] == [
        (0, "t1", "a"),
        (1, "t2", "b"),
    ]
    assert [json.loads(c["function"]["arguments"]) for c in calls] == [{"x": 1}, {}]
    assert fmt.parse_response_content([{"type": "text", "text": "plain"}]) == ("plain", None)


@pytest.mark.parametrize(
    ("finish_reason", "arguments"),
    [
        ("tool_calls", ["{}", "{}"]),
        (None, ["{}", "{}"]),
        # The answer was cut off inside its last call; the first one is whole.
        ("length", ["{}", ""]),
        ("content_filter", ["{}", ""]),
    ],
)
def test_streamed_calls_without_arguments(finish_reason, arguments):
    acc = fmt.ToolCallAccumulator()
    for tool_id in ("t1", "t2"):
        acc.start_tool(tool_id, "get_time")
        acc.accumulate_json("")
        acc.finish_tool()

    calls = acc.get_completed(finish_reason)

    assert [c["function"]["arguments"] for c in calls] == arguments


def test_a_cut_off_call_keeps_the_fragments_it_got():
    acc = fmt.ToolCallAccumulator()
    acc.start_tool("t1", "write_file")
    acc.accumulate_json('{"path": "a')
    acc.finish_tool()

    [call] = acc.get_completed("length")

    assert call["function"]["arguments"] == '{"path": "a'


def test_chat_stream_state_shares_completion_id_and_preserves_length_on_truncated_tool():
    from types import SimpleNamespace

    import aiohttp

    adapter = SimpleNamespace(
        config=SimpleNamespace(id="claude-sonnet"),
        format_tool_chunk=lambda tools, model, *, completion_id=None: {
            "id": completion_id,
            "tool_calls": tools,
            "model": model,
        },
    )
    state = fmt.ClaudeChatStreamState(output_cap=2048)

    with pytest.raises(aiohttp.ClientError, match="incomplete"):
        state.ensure_finished("incomplete")

    state.handle_event(
        {
            "type": "message_start",
            "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 5}},
        },
        slot=None,
        headers={},
    )
    state.handle_event(
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
        slot=None,
        headers={},
    )
    state.handle_event(
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "t1", "name": "lookup"},
        },
        slot=None,
        headers={},
    )
    state.handle_event(
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"q": "hi'},
        },
        slot=None,
        headers={},
    )
    state.handle_event(
        {"type": "content_block_stop", "index": 1},
        slot=None,
        headers={},
    )
    state.handle_event(
        {
            "type": "message_delta",
            "delta": {"stop_reason": "max_tokens"},
            "usage": {"output_tokens": 12},
        },
        slot=None,
        headers={},
    )
    state.ensure_finished("incomplete")

    routing = {"provider": "vertex", "base_url": "https://v.example", "endpoint_id": "v:1"}
    tool_chunk, final_chunk, sentinel = state.final_chunks(
        adapter, completion_id="chatcmpl-shared-id", messages=[], tools=None, routing=routing
    )
    assert tool_chunk["id"] == "chatcmpl-shared-id"
    assert tool_chunk["tool_calls"][0]["function"]["arguments"] == '{"q": "hi'
    assert final_chunk["id"] == "chatcmpl-shared-id"
    assert final_chunk["choices"][0]["finish_reason"] == "length"
    assert final_chunk["usage"] == {
        "prompt_tokens": 15,
        "completion_tokens": 12,
        "total_tokens": 27,
        "cache_read_tokens": 5,
    }
    assert final_chunk["_routing"] == routing
    assert sentinel == "data: [DONE]\n\n"


# --- data URLs ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    ["", " \n", [], [{"type": "text", "text": ""}]],
    ids=["empty", "blank", "none", "part"],
)
def test_an_empty_tool_result_has_no_text_block(content):
    """Anthropic rejects an empty text block, but takes a result without content."""
    converted = fmt.convert_messages(
        [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [_tool_call("c1", "t")]},
            _tool("c1", content),
        ]
    )

    _claude_rules_hold(converted)
    assert converted[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "c1", "is_error": False}
    ]


@pytest.mark.parametrize(
    ("messages", "params", "before"),
    [
        ([{"role": "user", "content": "hi"}], {}, ""),
        ([{"role": "system", "content": "be brief"}], {}, "be brief\n\n"),
        ([], {"system": [{"type": "text", "text": "be brief"}]}, None),
    ],
    ids=["no-system", "system-message", "system-blocks"],
)
def test_a_json_schema_is_described_in_the_system_prompt(messages, params, before):
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    params = {
        **params,
        "response_format": {"type": "json_schema", "json_schema": {"name": "c", "schema": schema}},
    }
    config = ModelConfig(id="c", name="c", provider="claude", base_url="https://mock")

    system = fmt.chat_fields(config, messages, params, {})["system"]

    if before is None:
        assert system[0] == {"type": "text", "text": "be brief"}
        system = system[1]["text"]
    else:
        assert system.startswith(before + "Respond with")
    assert json.dumps(schema, separators=(",", ":")) in system


def test_a_retry_that_describes_the_format_is_not_told_it_again():
    params = {"response_format": {"type": "json_object"}}
    messages = with_instruction([{"role": "user", "content": "hi"}], requested_format(params))
    config = ModelConfig(id="c", name="c", provider="claude", base_url="https://mock")

    assert "system" not in fmt.chat_fields(config, messages, params, {})
