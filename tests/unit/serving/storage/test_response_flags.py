"""What ``output_metadata`` flags in a response logged as a success (issue #131)."""

from __future__ import annotations

import json
import random
from typing import Any

import pytest

from serving.storage.response_flags import output_metadata
from tests.fixtures.api_log_capture import _log, _store_with_capture


def _chat(content: Any = None, *, finish: str = "stop", **message: Any) -> dict[str, Any]:
    message = {"role": "assistant", "content": content, **message}
    return {"choices": [{"index": 0, "message": message, "finish_reason": finish}]}


def _anthropic(*blocks: dict[str, Any], stop: str = "end_turn") -> dict[str, Any]:
    return {"type": "message", "role": "assistant", "content": list(blocks), "stop_reason": stop}


def _call(arguments: str = "{}") -> dict[str, Any]:
    return {"id": "c1", "type": "function", "function": {"name": "f", "arguments": arguments}}


def _flags(response: Any, *, status_code: int = 200, tool_choice: Any = None) -> dict[str, Any]:
    return output_metadata(response, status_code=status_code, tool_choice=tool_choice)


_PARAGRAPH = "Wait, let me read the file again and check the third argument first.\n" * 3
_WORDS = random.Random(131).choices(["route", "the", "a", "model", "stream", "of", "\n"], k=5000)
_PROSE = " ".join(_WORDS)


# -- repetition --------------------------------------------------------------


@pytest.mark.parametrize(
    "unit",
    ["!", "the ", "\n", _PARAGRAPH, _PROSE[:2000], "b" + "a" * 999],
    ids=["character", "word", "newline", "paragraph", "page", "loop-within-the-unit"],
)
def test_output_that_ends_in_a_loop_is_flagged(unit: str) -> None:
    looping = "Here is the plan. " + unit * (20_000 // len(unit))
    expected = {"output_flags": ["repetitive_output"]}
    # Cut mid-unit, as the token limit or a client that gives up cuts it.
    cut = looping[: -(len(unit) // 3) or None]

    assert _flags(_chat(looping, finish="length")) == expected
    assert _flags(_chat(cut, finish="length")) == expected
    assert _flags(_chat("Done.", reasoning_content=cut)) == expected
    assert _flags(_chat(tool_calls=[_call('{"text": "' + cut)], finish="length")) == expected
    assert _flags(_anthropic({"type": "text", "text": cut}, stop="max_tokens")) == expected
    assert _flags(_anthropic({"type": "thinking", "thinking": cut})) == expected


@pytest.mark.parametrize("status_code", [499, 504])
def test_a_loop_the_client_gave_up_on_is_flagged(status_code: int) -> None:
    """Most runaway streams end with the client disconnecting, not with a 200."""
    response = _chat("the " * 1000, finish=None)

    assert _flags(response, status_code=status_code) == {"output_flags": ["repetitive_output"]}


@pytest.mark.parametrize(
    "text",
    [
        _PROSE,
        "ha" * 100,
        "Title\n" + "-" * 120,
        "| a | b |\n" * 60,
        "\n".join(f"row {n}: ok" for n in range(5000)),
        "the " * 5000 + "and that is all.",
        _PROSE[:2000] * 7,
    ],
    ids=["prose", "refrain", "rule", "table", "numbered", "recovered", "seven-times"],
)
def test_ordinary_output_is_not_a_loop(text: str) -> None:
    assert _flags(_chat(text)) == {}


# -- garbled -----------------------------------------------------------------


def test_garbled_output_is_flagged() -> None:
    garbled = "".join(random.Random(1).choices("ab\ufffd\x01\x90", k=300))

    assert _flags(_chat(garbled)) == {"output_flags": ["garbled_output"]}
    assert _flags(_anthropic({"type": "text", "text": garbled})) == {
        "output_flags": ["garbled_output"]
    }


@pytest.mark.parametrize(
    "text",
    [
        "一个路由请求的网关。🚀\r\n\tنص عربي",
        "\x1b[31mred\x1b[0m " * 5 + "done",
        "One bad byte: \ufffd",
        "\ufffd" * 25 + _PROSE,
    ],
    ids=["unicode", "terminal-colors", "one-character", "a-small-share"],
)
def test_readable_output_is_not_garbled(text: str) -> None:
    assert _flags(_chat(text)) == {}


# -- nothing at all ----------------------------------------------------------


@pytest.mark.parametrize("response", [_chat(None), _chat(""), _chat(" \n"), _anthropic()], ids=repr)
def test_a_success_without_output_is_an_empty_completion(response: dict[str, Any]) -> None:
    assert _flags(response) == {"empty_completion": True}
    # A stream cut off before its first token failed in a way its status names.
    assert _flags(response, status_code=499) == {}


def test_redacted_thinking_is_output() -> None:
    redacted = {"type": "redacted_thinking", "data": "EmwKAhgBEgy3va3pzix/LafPsn4a"}

    assert _flags(_anthropic(redacted, stop="max_tokens")) == {}


@pytest.mark.parametrize(
    "response",
    [
        _chat("5"),
        _chat(None, reasoning_content="Hm."),
        _chat(None, refusal="I can't help with that."),
        _chat(None, tool_calls=[_call("")], finish="tool_calls"),
        _anthropic({"type": "tool_use", "name": "f", "input": {}}, stop="tool_use"),
    ],
    ids=["short", "reasoning", "refusal", "call", "anthropic-call"],
)
def test_short_output_is_output(response: dict[str, Any]) -> None:
    assert _flags(response) == {}


# -- missing tool call -------------------------------------------------------

_NAMED = {"type": "function", "function": {"name": "f"}}


@pytest.mark.parametrize(
    "tool_choice",
    [
        "required",
        "any",
        _NAMED,
        {"type": "any"},
        {"type": "tool", "name": "f"},
        {"type": "allowed_tools", "allowed_tools": {"mode": "required", "tools": []}},
        {"type": "allowed_tools", "mode": "required", "tools": []},
    ],
)
def test_a_demanded_tool_call_that_did_not_come_is_flagged(tool_choice: Any) -> None:
    expected = {"output_flags": ["missing_tool_call"]}
    text = "I need to use the ask_followup_question tool."

    assert _flags(_chat(text), tool_choice=tool_choice) == expected
    assert _flags(_anthropic({"type": "text", "text": text}), tool_choice=tool_choice) == expected
    # Cut short, it may have been about to call.
    assert _flags(_chat(text, finish="length"), tool_choice=tool_choice) == {}
    assert _flags(_chat(text), tool_choice=tool_choice, status_code=499) == {}
    assert _flags(_chat(text, tool_calls=[_call()]), tool_choice=tool_choice) == {}


@pytest.mark.parametrize(
    "tool_choice",
    [
        None,
        "auto",
        "none",
        {"type": "auto"},
        {"type": ["any"]},
        {"type": "allowed_tools", "allowed_tools": {"mode": "auto", "tools": []}},
    ],
)
def test_a_tool_left_unused_by_choice_is_not_flagged(tool_choice: Any) -> None:
    assert _flags(_chat("No tool needed."), tool_choice=tool_choice) == {}


@pytest.mark.parametrize(
    "response",
    [
        None,
        "text",
        {},
        {"object": "list", "data": [{"embedding": [0.1]}]},
        {"choices": []},
        {"choices": [None]},
        {"choices": [{"message": {"content": [{"type": "image_url"}]}}]},
        {"message": {"content": "ok"}},
    ],
    ids=repr,
)
def test_another_shape_is_not_judged(response: Any) -> None:
    assert _flags(response, tool_choice="required") == {}


# -- the api_logs row --------------------------------------------------------


async def _logged_metadata(store_full_prompts: bool, **request: Any) -> dict[str, Any]:
    store, conn = _store_with_capture()
    store.store_full_prompts = store_full_prompts
    await _log(store, **request)
    return json.loads(conn.execute.await_args.args[25] or "{}")


@pytest.mark.asyncio
@pytest.mark.parametrize("store_full_prompts", [True, False])
async def test_the_row_carries_the_flags_whatever_content_is_stored(
    store_full_prompts: bool,
) -> None:
    metadata = {"user_id": "u1"}
    logged = await _logged_metadata(
        store_full_prompts, response=_chat("the " * 1000, finish="length"), metadata=metadata
    )

    assert logged == {"user_id": "u1", "output_flags": ["repetitive_output"]}
    assert metadata == {"user_id": "u1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_fields",
    [
        {"params": {"tool_choice": "required"}, "response": _chat("Sure.")},
        {
            "params": {"surface": "anthropic_messages"},
            "request_payload": {"tool_choice": {"type": "any"}},
            "response": _anthropic({"type": "text", "text": "Sure."}),
        },
    ],
    ids=["chat", "messages"],
)
async def test_the_row_reads_tool_choice_where_each_surface_keeps_it(
    request_fields: dict[str, Any],
) -> None:
    logged = await _logged_metadata(False, **request_fields)

    assert logged["output_flags"] == ["missing_tool_call"]


@pytest.mark.asyncio
async def test_a_reply_is_judged_with_the_reasoning_its_client_did_not_get() -> None:
    logged = await _logged_metadata(
        False,
        response=_chat("", finish="length"),
        unfiltered_response=_chat("", finish="length", reasoning_content="Let me see. " * 200),
    )

    assert logged == {"output_flags": ["repetitive_output"]}
