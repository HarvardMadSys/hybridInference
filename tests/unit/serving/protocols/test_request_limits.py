"""Element-count limits on inference request bodies, checked before validation."""

from __future__ import annotations

import base64
import json
import os
import random
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from serving.protocols import request_limits
from serving.protocols.request_limits import (
    MAX_LOGPROB_TOKEN_IDS,
    MAX_MESSAGES,
    MAX_PARTS_PER_MESSAGE,
    MAX_PARTS_PER_REQUEST,
    MAX_RESPONSE_FORMAT_CHARS,
    MAX_STOP_SEQUENCES,
    MAX_TOOLS,
    chat_limit_problem,
    json_chars_over,
    messages_limit_problem,
    responses_limit_problem,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

_TEXT = {"type": "text", "text": "x"}
_CALL = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}
_TOOL = {"type": "function", "function": {"name": "f", "parameters": {}}}


def _chat(**fields):
    return {"model": "m", "messages": [{"role": "user", "content": "hi"}], **fields}


# --- chat ------------------------------------------------------------------------------------


def test_an_ordinary_chat_request_is_within_every_limit():
    body = _chat(
        messages=[
            {"role": "system", "content": "s"},
            {"role": "user", "content": [_TEXT, {"type": "image_url", "image_url": {"url": "u"}}]},
            {"role": "assistant", "content": None, "tool_calls": [_CALL, _CALL]},
            {"role": "tool", "tool_call_id": "c", "content": "ok"},
        ],
        tools=[_TOOL] * 40,
        stop=["\n\n", "END"],
    )

    assert chat_limit_problem(body) is None


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            _chat(messages=[{"role": "user", "content": "hi"}] * (MAX_MESSAGES + 1)),
            f"Too many messages: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}",
        ),
        (
            _chat(
                messages=[
                    {"role": "user", "content": "hi"},
                    {"role": "user", "content": [_TEXT] * (MAX_PARTS_PER_MESSAGE + 1)},
                ]
            ),
            "Too many content parts and tool calls in messages[1]: "
            f"more than {MAX_PARTS_PER_MESSAGE}",
        ),
        (
            _chat(
                messages=[
                    {
                        "role": "assistant",
                        "content": [_TEXT] * (MAX_PARTS_PER_MESSAGE // 2),
                        "tool_calls": [_CALL] * (MAX_PARTS_PER_MESSAGE // 2 + 1),
                    }
                ]
            ),
            "Too many content parts and tool calls in messages[0]: "
            f"more than {MAX_PARTS_PER_MESSAGE}",
        ),
        (
            _chat(
                messages=[{"role": "user", "content": [_TEXT] * MAX_PARTS_PER_MESSAGE}]
                * (MAX_PARTS_PER_REQUEST // MAX_PARTS_PER_MESSAGE + 1)
            ),
            f"Too many content parts and tool calls: more than {MAX_PARTS_PER_REQUEST} in all",
        ),
        (
            _chat(tools=[_TOOL] * (MAX_TOOLS + 1)),
            f"Too many tools: {MAX_TOOLS + 1}, at most {MAX_TOOLS}",
        ),
        (
            _chat(stop=["x"] * (MAX_STOP_SEQUENCES + 1)),
            f"Too many stop sequences: {MAX_STOP_SEQUENCES + 1}, at most {MAX_STOP_SEQUENCES}",
        ),
        (
            _chat(logprobs=True, logprob_token_ids=[0] * (MAX_LOGPROB_TOKEN_IDS + 1)),
            f"Too many logprob token ids: {MAX_LOGPROB_TOKEN_IDS + 1}, "
            f"at most {MAX_LOGPROB_TOKEN_IDS}",
        ),
    ],
    ids=[
        "messages",
        "parts-in-a-message",
        "parts-and-calls",
        "parts-in-all",
        "tools",
        "stop",
        "logprob-token-ids",
    ],
)
def test_a_chat_request_over_a_limit_is_named(body, expected):
    assert chat_limit_problem(body) == expected


def test_a_chat_request_at_every_limit_passes():
    per_message = MAX_PARTS_PER_REQUEST // MAX_MESSAGES
    body = _chat(
        messages=[{"role": "user", "content": [_TEXT] * per_message}] * MAX_MESSAGES,
        tools=[_TOOL] * MAX_TOOLS,
        stop=["x"] * MAX_STOP_SEQUENCES,
        logprobs=True,
        logprob_token_ids=[0] * MAX_LOGPROB_TOKEN_IDS,
    )

    assert chat_limit_problem(body) is None


@pytest.mark.parametrize(
    "body",
    [[], "text", None, {"messages": "hi"}, {"messages": [1, "x", None]}, {"stop": "END"}],
)
def test_a_field_of_another_type_is_left_to_validation(body):
    assert chat_limit_problem(body) is None


def test_the_check_reads_lengths_before_it_walks_anything():
    # About what 32 MiB of {"role":"user"} decodes to.
    body = _chat(messages=[{"role": "user"}] * 2_000_000)

    started = time.perf_counter()
    problem = chat_limit_problem(body)

    assert time.perf_counter() - started < 0.1
    assert problem == f"Too many messages: 2000000, at most {MAX_MESSAGES}"


# --- Anthropic Messages ----------------------------------------------------------------------


def _anthropic(**fields):
    return {
        "model": "m",
        "max_tokens": 5,
        "messages": [{"role": "user", "content": "hi"}],
        **fields,
    }


def test_tool_result_blocks_count_toward_their_message():
    tool_result = {
        "type": "tool_result",
        "tool_use_id": "t",
        "content": [_TEXT] * MAX_PARTS_PER_MESSAGE,
    }
    body = _anthropic(messages=[{"role": "user", "content": [tool_result]}])

    assert messages_limit_problem(body) == (
        f"Too many content blocks in messages[0]: more than {MAX_PARTS_PER_MESSAGE}"
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            _anthropic(messages=[{"role": "user", "content": "hi"}] * (MAX_MESSAGES + 1)),
            f"Too many messages: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}",
        ),
        (
            _anthropic(system=[_TEXT] * (MAX_PARTS_PER_MESSAGE + 1)),
            f"Too many system blocks: {MAX_PARTS_PER_MESSAGE + 1}, at most {MAX_PARTS_PER_MESSAGE}",
        ),
        (
            _anthropic(tools=[{"name": "f", "input_schema": {}}] * (MAX_TOOLS + 1)),
            f"Too many tools: {MAX_TOOLS + 1}, at most {MAX_TOOLS}",
        ),
        (
            _anthropic(stop_sequences=["x"] * (MAX_STOP_SEQUENCES + 1)),
            f"Too many stop sequences: {MAX_STOP_SEQUENCES + 1}, at most {MAX_STOP_SEQUENCES}",
        ),
    ],
    ids=["messages", "system", "tools", "stop"],
)
def test_a_messages_request_over_a_limit_is_named(body, expected):
    assert messages_limit_problem(body) == expected


def test_an_ordinary_messages_request_is_within_every_limit():
    body = _anthropic(
        system=[_TEXT],
        messages=[
            {"role": "user", "content": [_TEXT]},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t", "name": "f", "input": {}}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t", "content": [_TEXT]}],
            },
        ],
        tools=[{"name": "f", "input_schema": {}}],
        stop_sequences=["END"],
    )

    assert messages_limit_problem(body) is None


# --- Responses -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"model": "m", "input": [{"role": "user", "content": "hi"}] * (MAX_MESSAGES + 1)},
            f"Too many input items: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}",
        ),
        (
            {
                "model": "m",
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": "c",
                        "output": [{"type": "input_text", "text": "x"}]
                        * (MAX_PARTS_PER_MESSAGE + 1),
                    }
                ],
            },
            f"Too many content parts in input[0]: more than {MAX_PARTS_PER_MESSAGE}",
        ),
        (
            {"model": "m", "input": "hi", "tools": [{"type": "function"}] * (MAX_TOOLS + 1)},
            f"Too many tools: {MAX_TOOLS + 1}, at most {MAX_TOOLS}",
        ),
    ],
    ids=["input-items", "output-parts", "tools"],
)
def test_a_responses_request_over_a_limit_is_named(body, expected):
    assert responses_limit_problem(body) == expected


def test_a_plain_text_responses_input_is_within_the_limits():
    assert responses_limit_problem({"model": "m", "input": "x" * 100_000}) is None


# --- the raw body ----------------------------------------------------------------------------
#
# Counted before the body is decoded, which builds every value it holds.

_IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
_TOOL_USE = {"type": "tool_use", "id": "toolu_1", "name": "f", "input": {"a": 1}}
_TOOL_RESULT = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}
_HI = {"role": "user", "content": "hi"}


def _values_problem(raw: bytes) -> str | None:
    return request_limits.body_values_problem(raw)


def _compact(body) -> bytes:
    return json.dumps(body, separators=(",", ":")).encode()


def _chat_at_every_limit(parts: str) -> dict:
    extras = {"tools": [_TOOL] * MAX_TOOLS, "stop": ["x"] * MAX_STOP_SEQUENCES}
    if parts == "tool calls":
        callers = MAX_PARTS_PER_REQUEST // MAX_PARTS_PER_MESSAGE
        call_turn = {
            "role": "assistant",
            "content": None,
            "tool_calls": [_CALL] * MAX_PARTS_PER_MESSAGE,
        }
        return _chat(messages=[call_turn] * callers + [_HI] * (MAX_MESSAGES - callers), **extras)
    part = {"text": _TEXT, "images": _IMAGE}[parts]
    per_message = MAX_PARTS_PER_REQUEST // MAX_MESSAGES
    return _chat(
        messages=[{"role": "user", "content": [part] * per_message}] * MAX_MESSAGES, **extras
    )


@pytest.mark.parametrize("parts", ["text", "images", "tool calls"])
def test_a_chat_request_at_every_element_limit_at_once_holds_too_many_values(parts):
    """Each element limit is generous alone; all of them at once take more than any request."""
    body = _chat_at_every_limit(parts)

    assert chat_limit_problem(body) is None
    assert _values_problem(_compact(body)) is not None


def test_a_messages_request_at_every_element_limit_at_once_holds_too_many_values():
    """Tool use and tool result blocks, the densest the Messages surface sends."""
    turns = [
        {"role": "assistant", "content": [_TOOL_USE] * 2},
        {"role": "user", "content": [_TOOL_RESULT] * 2},
    ]
    tool = {"name": "f", "description": "d", "input_schema": {"type": "object"}}
    body = {
        "model": "m",
        "max_tokens": 8,
        "messages": turns * (MAX_MESSAGES // 2),
        "tools": [tool] * MAX_TOOLS,
        "stop_sequences": ["x"] * MAX_STOP_SEQUENCES,
    }

    assert messages_limit_problem(body) is None
    assert _values_problem(_compact(body)) is not None


def test_a_request_at_the_message_limit_holds_few_enough_values():
    """As many one-line messages as a request may hold."""
    body = _chat(messages=[_HI] * MAX_MESSAGES)

    assert chat_limit_problem(body) is None
    assert _values_problem(json.dumps(body).encode()) is None


_BODY_LIMIT = 32 * 1024 * 1024
_REPOSITORY = Path(__file__).resolve().parents[4]


def _mib_of(text: str, mib: int) -> str:
    size = mib * 1024 * 1024
    return (text * (size // len(text) + 1))[:size]


def _prose() -> str:
    return "".join(path.read_text() for path in sorted(_REPOSITORY.glob("docs/*/*.md")))


def _source_code() -> str:
    return "".join(
        path.read_text() for path in sorted(_REPOSITORY.glob("apps/backend/serving/**/*.py"))
    )


def _prices_csv() -> str:
    rng = random.Random(7)
    return "".join(
        f"2024-{1 + i % 12:02d}-{1 + i % 28:02d},T{i % 500:03d},{rng.uniform(10, 900):.2f},"
        f"{rng.uniform(10, 900):.2f},{rng.uniform(10, 900):.2f},{rng.randint(1_000, 9_999_999)}\n"
        for i in range(10_000)
    )


def _lockfile() -> str:
    """A pretty-printed lockfile: JSON data of long values."""
    packages = {
        f"node_modules/package-{i}": {
            "version": f"{i % 9}.{i % 13}.{i % 7}",
            "resolved": f"https://registry.example.org/package-{i}/-/package-{i}-{i % 9}.0.0.tgz",
            "integrity": f"sha512-{'x' * 86}==",
            "dev": i % 2 == 0,
            "license": "MIT",
        }
        for i in range(2_000)
    }
    return json.dumps({"name": "app", "lockfileVersion": 3, "packages": packages}, indent=2)


def _counted_with_text(raw: bytes) -> int:
    """What a body counted when the text of its strings counted too."""
    return (
        raw.count(b'"')
        + 2 * raw.count(b",")
        + 4 * (raw.count(b"[") + raw.count(b"{") + raw.count(b":"))
    )


@pytest.mark.parametrize(
    "text",
    [_prose, _source_code, _prices_csv, _lockfile],
    ids=["prose", "source-code", "csv-of-prices", "lockfile"],
)
def test_the_text_of_a_prompt_counts_nothing_whatever_it_holds(text):
    """Sixteen MiB of it, millions of tokens, and large media: only their strings' quotes count."""
    image = base64.b64encode(os.urandom(7 * 1024 * 1024)).decode()  # 9.3 MiB
    content = [
        {"type": "text", "text": _mib_of(text(), 16)},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image}"}},
    ]
    body = json.dumps(_chat(messages=[{"role": "user", "content": content}])).encode()

    assert len(body) < _BODY_LIMIT
    assert _values_problem(body) is None


def test_json_sent_as_text_counts_as_one_string():
    """The densest JSON text, one-letter keys and one-digit values, passes as a prompt.

    It reached the bound from about a megabyte when text counted; the same data
    sent as JSON values, not as text, is refused.
    """
    data = [{"x": i % 10, "y": i % 7} for i in range(1_000_000)]
    as_text = json.dumps(_chat(messages=[{"role": "user", "content": json.dumps(data)}])).encode()
    as_values = json.dumps(_chat(metadata=data)).encode()

    assert len(as_text) < _BODY_LIMIT
    assert _counted_with_text(as_text) > 10 * request_limits.MAX_BODY_VALUES
    assert _values_problem(as_text) is None
    assert _values_problem(as_values) is not None


#: Text whose escapes a count on bytes could misread: a string that ends in a
#: backslash, quotes, a backslash before a quote, and characters past ASCII.
_ESCAPED = ["C:\\Users\\", 'say "hi"', 'a \\" b', '\\\\"\\', "é😀\u2028"]


@pytest.mark.parametrize(
    ("text", "ensure_ascii"),
    # Only the last text is written differently as UTF-8.
    [*((text, True) for text in _ESCAPED), (_ESCAPED[-1], False)],
)
def test_punctuation_in_text_does_not_count_whatever_its_escapes(text, ensure_ascii):
    """Each string counts its own two quotes, however its text escapes them."""
    filler = (text + ',:[{"}]') * 200_000
    body = json.dumps(["a", filler, "b"], ensure_ascii=ensure_ascii).encode()

    assert _counted_with_text(body) > request_limits.MAX_BODY_VALUES
    assert request_limits.counted_values(body) is None


@pytest.mark.parametrize("text", _ESCAPED)
def test_the_values_after_a_string_of_escapes_still_count(text):
    """A string ends at its closing quote, after an escaped backslash too: what follows counts."""
    head = json.dumps(["a", text * 1_000]).encode()[:-1]  # without its closing bracket
    body = head + b",[" + b"0," * (request_limits.MAX_BODY_VALUES // 2) + b"0]]"

    assert request_limits.counted_values(body) is not None


def _weight(value) -> int:
    """What a decoded value counts as in JSON: two quotes a string, commas, colons, brackets."""
    if isinstance(value, str):
        return 2
    if isinstance(value, list):
        return 4 + sum(map(_weight, value)) + 2 * max(len(value) - 1, 0)
    if isinstance(value, dict):
        members = sum(2 + 4 + _weight(item) for item in value.values())
        return 4 + members + 2 * max(len(value) - 1, 0)
    return 0


#: The characters a string's text is made of: every one JSON escapes, the
#: letters that follow a backslash in an escape, and characters past ASCII.
_CHARACTERS = '"\\,:[]{}/bfnrtu \n\x00é😀\u2028'


def _random_text(rng: random.Random, longest: int) -> str:
    return "".join(rng.choice(_CHARACTERS) for _ in range(rng.randrange(longest)))


def _random_value(rng: random.Random, depth: int = 0):
    kind = rng.randrange(5 if depth < 4 else 3)
    if kind < 2:
        return _random_text(rng, 12)
    if kind == 2:
        return rng.choice([0, -12, 3.5, True, False, None])
    if kind == 3:
        return [_random_value(rng, depth + 1) for _ in range(rng.randrange(5))]
    return {_random_text(rng, 6): _random_value(rng, depth + 1) for _ in range(rng.randrange(5))}


@pytest.mark.parametrize("chunk", [1 << 20, 7], ids=["whole", "split-across-strings"])
@pytest.mark.parametrize("ensure_ascii", [True, False], ids=["ascii", "utf-8"])
def test_the_count_without_text_is_exact_for_any_json(ensure_ascii, chunk, monkeypatch):
    """Strings of every escape, keys and values, nested anywhere: each counts its quotes only.

    A body is split into its strings a megabyte at a time; split a few bytes at
    a time, chunks end inside strings and outside them.
    """
    monkeypatch.setattr(request_limits, "_SPLIT_CHUNK", chunk)
    rng = random.Random(7)
    for _ in range(3_000):
        value = _random_value(rng)
        raw = json.dumps(value, ensure_ascii=ensure_ascii).encode()

        assert request_limits._count_outside_strings(raw) == _weight(value), raw


@pytest.mark.parametrize("chunk", range(1, 10))
def test_a_chunk_never_ends_inside_an_escape(chunk, monkeypatch):
    """However a body is cut, a run of backslashes is read whole, with the byte after it."""
    monkeypatch.setattr(request_limits, "_SPLIT_CHUNK", chunk)
    for before in range(6):
        for after in range(6):
            text = "\\" * before + '"' + "\\" * after
            value = [text, {text: [text, 1]}, "a"]
            raw = json.dumps(value).encode()

            assert request_limits._count_outside_strings(raw) == _weight(value), raw


def test_a_body_in_utf16_counts_its_text_too():
    """``json`` reads UTF-16 as well, in whose bytes the strings cannot be found."""
    text = '{"a": 1},' * 200_000
    body = json.dumps(_chat(messages=[{"role": "user", "content": text}]))

    assert _values_problem(body.encode()) is None
    assert _values_problem(body.encode("utf-16")) is not None


def test_counting_stops_once_past_the_bound():
    """A body of three million quotes is not split at each one: its count is a lower bound."""
    strings = request_limits.MAX_BODY_VALUES
    body = b"[" + b",".join([b'""'] * strings) + b"]"
    counted = request_limits.counted_values(body)

    assert len(body) > 4 * request_limits._SPLIT_CHUNK
    assert counted is not None
    assert request_limits.MAX_BODY_VALUES < counted < 4 + 2 * strings + 2 * (strings - 1)


def test_a_body_read_into_a_bytearray_counts_as_its_bytes():
    """A batch's create body is read into a ``bytearray``; its text does not count either."""
    within = json.dumps(["a", '{"x": [1, 2]},' * 200_000, "b"]).encode()
    past = within[:-1] + b"," + b"0," * (request_limits.MAX_BODY_VALUES // 2) + b"0]"

    assert _counted_with_text(within) > request_limits.MAX_BODY_VALUES
    assert request_limits.counted_values(bytearray(within)) is None
    assert request_limits.counted_values(past) is not None
    assert request_limits.counted_values(bytearray(past)) == request_limits.counted_values(past)


def test_a_body_of_one_value_more_than_the_bound_is_refused():
    bound = request_limits.MAX_BODY_VALUES
    # The bracket counts four and each comma two, so these zeros reach the bound exactly.
    commas = (bound - 4) // 2
    at_bound = b"[" + b"0," * commas + b"0]"
    past_it = b"[" + b"0," * (commas + 1) + b"0]"

    assert _values_problem(at_bound) is None
    assert _values_problem(past_it) == (
        "Request body holds too many JSON values: at least 1,500,002, more than the 1,500,000"
        f" a request body may hold; {request_limits.VALUES_RULE}. {request_limits.VALUES_ADVICE}."
    )


def test_the_refusal_says_how_values_count_and_what_to_do_instead():
    """A request reaches the bound with elements, not text: say how they count, and what to send."""
    problem = _values_problem(b"[" + b"0," * request_limits.MAX_BODY_VALUES + b"0]")

    assert problem is not None
    assert "each string counts 2, whatever its text" in problem
    assert "outside strings each comma counts 2 and each colon, [ or { 4" in problem
    assert "structured data as text in a string" in problem


def test_an_object_member_counts_as_eight_values():
    """Distinct keys are what costs a decoder most, so a member counts more than a list item."""
    members = request_limits.MAX_BODY_VALUES // 8 + 1
    keys = b",".join(b'"%x":0' % i for i in range(members))
    strings = b",".join(b'"%x"' % i for i in range(members))

    assert _values_problem(b"{" + keys + b"}") is not None
    assert _values_problem(b"[" + strings + b"]") is None


@pytest.mark.parametrize("body", [b"[]", b"{}"], ids=["list", "object"])
def test_an_empty_container_counts_as_six_values(body):
    """Its opening bracket builds a list or a dict; its closing one builds nothing."""
    # Six for each, with the comma before it, and four for the list that holds
    # them, less the comma the first goes without: 6n + 2.
    containers = (request_limits.MAX_BODY_VALUES - 2) // 6
    within = b"[" + b",".join([body] * containers) + b"]"
    past_it = b"[" + b",".join([body] * (containers + 1)) + b"]"

    assert _values_problem(within) is None
    assert _values_problem(past_it) is not None


def test_the_nested_lists_that_passed_the_bound_before_are_refused():
    """Chains of 2,000 nested empty lists, 16 MB: under the body limit alone, 8 million lists.

    Each list was counted once, and its closing bracket not at all, so the
    body passed a count of eight million values; it took 2 s and 770 MiB to
    decode.
    """
    chain = b"[" * 2_000 + b"]" * 2_000
    body = b'{"model":"m","messages":[],"pad":[' + b",".join([chain] * 3_998) + b"]}"

    assert len(body) < 32 * 1024 * 1024
    assert _values_problem(body) is not None


@pytest.mark.parametrize("depth", [1, 50, 2_000])
def test_nested_lists_reach_the_bound_at_a_quarter_of_it(depth):
    """A list counts four, whatever holds it: the bound admits a quarter of it in lists."""
    chain = b"[" * depth + b"]" * depth
    per_chain = 4 * depth + 2  # its brackets, and the comma before it
    chains = (request_limits.MAX_BODY_VALUES - 4) // per_chain

    def body(count: int) -> bytes:
        return b"[" + b",".join([chain] * count) + b"]"

    assert _values_problem(body(chains)) is None
    assert _values_problem(body(chains + 1)) is not None
    assert chains * depth <= request_limits.MAX_BODY_VALUES // 4


@pytest.mark.parametrize("byte", [b":", b"[", b"{"])
def test_a_body_too_small_to_reach_the_bound_is_never_refused(byte):
    containers = request_limits.MAX_BODY_VALUES // 4  # each counts four: exactly the bound

    assert _values_problem(byte * containers) is None
    assert _values_problem(byte * (containers + 1)) is not None


# --- the size of a request's options -----------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "",
        "text",
        0,
        12.5,
        True,
        None,
        [],
        {},
        ["a", 1, None, [], {}],
        {"type": "enabled", "budget_tokens": 1024},
        {"type": "function", "function": {"name": "get_weather"}},
        {"a": {"b": {"c": ["d", {"e": False}]}}},
    ],
)
def test_an_option_is_counted_as_about_its_compact_json(value):
    compact = len(json.dumps(value, separators=(",", ":")))
    counted = next(limit for limit in range(10_000) if not json_chars_over(value, limit))

    # A separator after each value, and four characters for any number.
    assert compact <= counted <= 2 * compact + 3


def test_a_value_just_over_its_limit_is_over():
    value = {"type": "enabled", "note": "a" * 100}
    fits = next(limit for limit in range(10_000) if not json_chars_over(value, limit))

    assert json_chars_over(value, fits - 1)
    assert json_chars_over({**value, "note": "a" * 101}, fits)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(lambda: [0] * 3_000_000, id="a long list"),
        pytest.param(lambda: ["a"] * 3_000_000, id="many strings"),
        pytest.param(lambda: [[[[0] * 3_000_000]]], id="a long list nested"),
    ],
)
def test_a_large_option_is_refused_at_a_cost_its_limit_bounds(value):
    large = value()

    started = time.process_time()
    over = json_chars_over(large, MAX_RESPONSE_FORMAT_CHARS)
    elapsed = time.process_time() - started

    assert over
    assert elapsed < 0.05


class _CountedKeys(dict):
    """An object that counts the keys a walk takes from it."""

    def __init__(self, items: Iterable[tuple[str, int]]) -> None:
        super().__init__(items)
        self.taken = 0

    def __iter__(self) -> Iterator[str]:
        for key in super().__iter__():
            self.taken += 1
            yield key


def test_a_large_object_is_refused_after_the_keys_its_limit_allows():
    """The walk weighs an object's keys one at a time and stops once past the limit.

    Each key takes four characters at least, its quotes, its colon and one of
    its own, so the walk takes at most a quarter of the limit in keys, however
    many the object holds: here about 129,000 of 500,000. Counted, not timed:
    those keys took some 13 ms of processor time here and 79 ms under CI's
    coverage tracer.
    """
    large = _CountedKeys((str(index), 0) for index in range(500_000))

    assert json_chars_over(large, MAX_RESPONSE_FORMAT_CHARS)
    assert 0 < large.taken <= MAX_RESPONSE_FORMAT_CHARS // 4 + 1


def test_an_option_nested_deeper_than_the_decoder_goes_is_counted_without_recursion():
    deep: list = []
    node = deep
    for _ in range(200_000):
        node.append([])
        node = node[0]

    assert not json_chars_over(deep, MAX_RESPONSE_FORMAT_CHARS)
    assert json_chars_over(deep, 100_000)
