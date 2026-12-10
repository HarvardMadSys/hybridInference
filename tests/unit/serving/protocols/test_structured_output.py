"""The gateway's own structured-output checks: what counts as a conforming reply,
how a miss is asked again, and that a reply is never turned into an error."""

from __future__ import annotations

import gc
import json
import logging
import random
import time
import urllib.request
from collections import Counter
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from serving.protocols import structured_output
from serving.protocols.structured_output import (
    MAX_CHECKED_SCHEMA_CHARS,
    MAX_STRUCTURED_RETRIES,
    CheckBudget,
    RequestedFormat,
    check_reply,
    conform_reply,
    requested_format,
    with_instruction,
)
from tests.fixtures.structured_output import (
    AMPLIFIED_REPLIES,
    DEEP_REPLIES,
    DESCRIBED_TWICE,
    MOST_CHECK_SECONDS,
    ORG_CHART_SCHEMA,
    chain_of,
    chain_under_items,
    exponential_schema,
    nested_any_of,
    nested_too_deep,
    org_chart,
    production_limits,
    time_checks,
    unchecked_reasons,
)

SCHEMA = {
    "type": "object",
    "required": ["answer"],
    "properties": {"answer": {"enum": ["A", "B", "C", "D"], "type": "string"}},
    "additionalProperties": False,
}
STRICT = RequestedFormat(kind="json_schema", schema=SCHEMA)
USER = [{"role": "user", "content": "Pick one."}]


def _reply(content: Any, finish_reason: str = "stop", **message: Any) -> dict[str, Any]:
    return {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content, **message},
                "finish_reason": finish_reason,
            }
        ]
    }


# --- requested_format -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, None),
        ({"response_format": {"type": "text"}}, None),
        ({"response_format": {"type": "json_object"}}, RequestedFormat("json_object")),
        (
            {"response_format": {"type": "json_schema", "json_schema": {"schema": SCHEMA}}},
            STRICT,
        ),
        ({"response_format": {"type": "json_schema", "schema": SCHEMA}}, STRICT),
        ({"response_format": {"type": "json_schema"}}, RequestedFormat("json_schema")),
    ],
)
def test_requested_format(params, expected):
    assert requested_format(params) == expected


# --- check_reply ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    ['{"answer": "B"}', '{\n  "answer": "B"\n}\n', '  {"answer":"B"}  '],
)
def test_a_conforming_reply_is_returned_as_it_is(content):
    assert check_reply(content, STRICT).ok
    assert check_reply(content, STRICT).content == content


@pytest.mark.parametrize(
    "content",
    [
        '```json\n{"answer": "B"}\n```',
        'Sure! Here it is: {"answer": "B"} Hope that helps.',
        '```\n{"answer": "B"}',
        # A few stray brackets before it are still passed over.
        'See {this} and [that] (or {so}): {"answer": "B"}',
    ],
)
def test_json_inside_a_fence_or_prose_is_unwrapped(content):
    check = check_reply(content, STRICT)

    assert check.ok
    assert json.loads(check.content) == {"answer": "B"}


@pytest.mark.parametrize(
    ("content", "unwrapped"),
    [
        ('```json\n{"名前": "山田"}\n```', '{"名前": "山田"}'),
        ('```json\n"\\ud800"\n```', '"\\ud800"'),
        ('Here: {"\\udfff": ["é", "\\ud83d"]}', '{"\\udfff": ["\\u00e9", "\\ud83d"]}'),
    ],
    ids=["non-ascii", "lone-surrogate", "lone-surrogates-in-prose"],
)
def test_json_unwrapped_from_a_reply_is_text_a_response_can_carry(content, unwrapped):
    # Written out with every character as it is, a lone surrogate the reply
    # had escaped made text no response could encode: a 500 once the upstream
    # had answered.
    check = check_reply(content, RequestedFormat("json_schema"))

    assert check.ok
    assert check.content == unwrapped
    check.content.encode("utf-8")


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("B. Eremophilane O-acetyltransferase", "not JSON"),
        ("", "empty"),
        (None, "empty"),
        ('{"answer": "E"}', "schema"),
        ('{"answer": "B", "why": "x"}', "schema"),
        ("{\n  \n  \n  \n", "not JSON"),
    ],
)
def test_a_reply_that_misses_the_schema(content, reason):
    check = check_reply(content, STRICT)

    assert not check.ok
    assert reason in check.reason


@pytest.mark.parametrize(
    "content",
    ["[" * 8_000, "x" + "{" * 100_000, '["' + '\\"[' * 100_000],
    ids=["unclosed-brackets", "unclosed-braces", "unterminated-string"],
)
def test_finding_the_json_in_a_reply_is_not_quadratic(content):
    # Trying every bracket read the rest of the reply each time: 1.5 s for 8,000.
    elapsed, check = _timed_check(content, STRICT)

    assert elapsed < 0.5
    assert check.reason == "reply is not JSON"


@pytest.mark.parametrize(
    "content",
    ["[" * 50_000, "[" * 50_000 + "]" * 50_000, "note: " + "[" * 50_000 + "]" * 50_000],
    ids=["unclosed", "closed", "after-prose"],
)
def test_json_nested_too_deep_to_decode_is_not_json_rather_than_an_error(content):
    assert check_reply(content, STRICT).reason == "reply is not JSON"


@pytest.mark.asyncio
async def test_a_reply_too_deep_to_decode_is_returned_unchanged_not_raised():
    deep = "[" * 50_000 + "]" * 50_000
    retry = Retry(*[_reply(deep) for _ in range(MAX_STRUCTURED_RETRIES)])

    response, summary = await conform_reply(_reply(deep), STRICT, retry, USER)

    assert response["choices"][0]["message"]["content"] == deep
    assert summary["conforms"] is False


def test_json_object_wants_an_object():
    wanted = RequestedFormat("json_object")

    assert check_reply('{"a": 1}', wanted).ok
    assert not check_reply("[1, 2]", wanted).ok


def test_an_invalid_schema_holds_the_reply_only_to_being_json():
    wanted = RequestedFormat("json_schema", schema={"type": 12})

    assert check_reply('{"a": 1}', wanted).ok


# --- check_reply: the caller's schema runs on the event loop, so it is bounded ---------------


def _schema(schema: dict[str, Any]) -> RequestedFormat:
    return RequestedFormat("json_schema", schema=schema)


def _timed_check(content: str, wanted: RequestedFormat) -> tuple[float, Any]:
    started = time.perf_counter()
    check = check_reply(content, wanted)
    return time.perf_counter() - started, check


@pytest.mark.parametrize(
    ("schema", "content"),
    [
        # Python's re backtracks: this pattern against these 41 characters takes hours.
        (
            {"type": "object", "properties": {"answer": {"type": "string", "pattern": "^(a+)+$"}}},
            json.dumps({"answer": "a" * 40 + "!"}),
        ),
        (
            {"type": "string", "pattern": r"^(\w+\s?)*$"},
            json.dumps(" ".join(["word"] * 40) + "."),
        ),
        (
            {"type": "object", "patternProperties": {"^(a+)+$": {"type": "integer"}}},
            json.dumps({"a" * 40 + "!": 1}),
        ),
        (
            {"type": "object", "propertyNames": {"pattern": "^(a+)+$"}},
            json.dumps({"a" * 40 + "!": 1}),
        ),
        (
            {
                "type": "object",
                "patternProperties": {"^(a+)+$": {}},
                "additionalProperties": False,
            },
            json.dumps({"a" * 40 + "!": 1}),
        ),
    ],
    ids=["pattern", "pattern-sentence", "patternProperties", "propertyNames", "additional"],
)
def test_a_regex_from_the_request_is_not_run(schema, content):
    elapsed, check = _timed_check(content, _schema(schema))

    assert elapsed < 1.0
    assert check.ok


def test_the_rest_of_the_schema_still_applies_beside_a_pattern():
    wanted = _schema(
        {
            "type": "object",
            "required": ["answer"],
            "properties": {"answer": {"type": "string", "pattern": "^(a+)+$"}},
        }
    )

    assert check_reply('{"answer": "anything"}', wanted).ok
    assert "schema" in check_reply('{"answer": 5}', wanted).reason
    assert "schema" in check_reply('{"other": "x"}', wanted).reason


def test_format_is_not_checked_regex_included():
    wanted = _schema(
        {"type": "object", "properties": {"re": {"type": "string", "format": "regex"}}}
    )

    assert check_reply('{"re": "(unclosed"}', wanted).ok


def test_a_remote_reference_is_not_fetched(monkeypatch):
    fetched: list[Any] = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: fetched.append(a))
    wanted = _schema({"$ref": "http://169.254.169.254/latest/meta-data/"})

    check = check_reply('{"a": 1}', wanted)

    assert fetched == []
    assert check.ok


@pytest.mark.parametrize(
    "spent", [CheckBudget(processor=0.0), CheckBudget(wall=0.0)], ids=["processor", "wall"]
)
def test_a_spent_budget_holds_the_reply_only_to_being_json(spent):
    assert check_reply('{"answer": "E"}', STRICT, spent).ok
    assert not check_reply("prose", STRICT, spent).ok


def test_a_check_takes_its_time_out_of_the_budget_it_is_given():
    budget = CheckBudget()
    processor, wall = budget.processor, budget.wall

    assert not check_reply('{"answer": "E"}', STRICT, budget).ok
    assert budget.processor < processor
    assert budget.wall < wall


def test_a_step_past_both_limits_is_out_of_processor_time_not_waiting(caplog):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)

    assert check_reply('{"answer": "E"}', STRICT, CheckBudget(processor=1e-9, wall=1e-9)).ok

    assert [
        record.reason
        for record in caplog.records
        if record.getMessage() == "structured_output_unchecked"
    ] == ["the check ran out of processor time"]


@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "#"},
        {"$ref": "#/$defs/missing"},
        {"$ref": "other.json"},
        {"$id": {"not": "a uri"}, "type": "object"},
    ],
    ids=["self-reference", "missing-target", "unknown-document", "bad-id"],
)
def test_a_schema_that_cannot_be_applied_holds_the_reply_only_to_being_json(schema):
    assert check_reply('{"a": 1}', _schema(schema)).ok
    assert not check_reply("prose", _schema(schema)).ok


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "required": "answer"},
        {"enum": "ABCD"},
        {"type": []},
        {"type": "object", "properties": {"answer": "string"}},
        {"type": "array", "minItems": True},
        {"anyOf": []},
    ],
)
def test_a_malformed_keyword_holds_the_reply_only_to_being_json(schema):
    assert check_reply('{"answer": "B"}', _schema(schema)).ok


def test_unique_items_is_linear_and_still_finds_a_duplicate():
    wanted = _schema({"type": "array", "uniqueItems": True})
    distinct = json.dumps([{"a": i, "b": [i, str(i)]} for i in range(20_000)])

    elapsed, check = _timed_check(distinct, wanted)

    assert elapsed < 2.0
    assert check.ok
    assert not check_reply('[{"a": 1, "b": 2}, {"b": 2, "a": 1}]', wanted).ok
    assert check_reply("[true, 1, 0, false]", wanted).ok


def test_the_schemas_own_dialect_is_dropped_and_a_nested_one_is_not_used():
    draft7 = "http://json-schema.org/draft-07/schema#"

    root = _schema({**SCHEMA, "$schema": draft7})
    assert not check_reply('{"answer": "E"}', root).ok
    assert check_reply('{"answer": "B"}', root).ok

    nested = _schema(
        {
            "$defs": {"s": {"$schema": draft7, "type": "string", "pattern": "^(a+)+$"}},
            "$ref": "#/$defs/s",
        }
    )
    elapsed, check = _timed_check(json.dumps("a" * 40 + "!"), nested)
    assert elapsed < 1.0
    assert check.ok


def test_a_schema_too_long_to_check_holds_the_reply_only_to_being_json():
    names = {f"p{i}": {"type": "integer"} for i in range(MAX_CHECKED_SCHEMA_CHARS // 10)}
    wanted = _schema({"type": "object", "properties": names, "required": ["p0"]})

    assert check_reply('{"other": 1}', wanted).ok


def test_a_long_mismatch_is_described_briefly():
    wanted = _schema({"enum": [f"value-{i}" for i in range(1_000)]})

    check = check_reply('"nope"', wanted)

    assert not check.ok
    assert len(check.reason) < 400


# --- check_reply: the limits on the schemas replies are held to ------------------------------


def _nested(levels: int) -> dict[str, Any]:
    """Arrays of arrays, *levels* schema objects deep, of integers."""
    schema: dict[str, Any] = {"type": "integer"}
    for _ in range(levels - 1):
        schema = {"type": "array", "items": schema}
    return schema


def _nested_miss(levels: int) -> str:
    return "[" * (levels - 1) + '"x"' + "]" * (levels - 1)


def _with_containers(count: int) -> dict[str, Any]:
    """An integer's schema of *count* objects and arrays in all, most of them empty arrays."""
    rows: list[list[Any]] = []
    left = count - 2  # the schema itself and its list of rows
    while left:
        rows.append([[] for _ in range(min(left - 1, 999))])
        left -= 1 + len(rows[-1])
    return {"type": "integer", "$comment": rows}


def _pointer(segments: int) -> dict[str, Any]:
    """An integer's schema behind a ``$ref`` of *segments* (even) JSON-pointer segments."""
    target: dict[str, Any] = {"type": "integer"}
    for _ in range(segments // 2):
        target = {"$defs": {"a": target}}
    return {**target, "$ref": "#" + "/$defs/a" * (segments // 2)}


def _long_reference(chars: int) -> dict[str, Any]:
    """An integer's schema behind a ``$ref`` of *chars* characters."""
    name = "a" * (chars - len("#/$defs/"))
    return {"$defs": {name: {"type": "integer"}}, "$ref": f"#/$defs/{name}"}


def _literals(count: int) -> dict[str, Any]:
    """An integer's schema with *count* values in its enums."""
    enums = [list(range(start, min(start + 1_000, count))) for start in range(0, count, 1_000)]
    return {"type": "integer", "anyOf": [{"enum": values} for values in enums]}


def _const_members(count: int) -> dict[str, Any]:
    """A string's schema whose ``const`` object and its three arrays have *count* members in all."""
    return {
        "type": "string",
        "const": {"a": [0] * 1_000, "b": [0] * 1_000, "c": [0] * (count - 2_003)},
    }


def _deep_pointer() -> dict[str, Any]:
    # 63 KB: a $ref down 5,800 levels of "if", to nowhere. referencing walks a
    # pointer in time quadratic in its length: 0.2 s at each use.
    inner: dict[str, Any] = {}
    for _ in range(5_800):
        inner = {"if": inner}
    return {"$defs": {"a": inner}, "$ref": "#/$defs/a" + "/if" * 5_800 + "/nope"}


def _anchor_references(properties: int = 1_000) -> dict[str, Any]:
    # Each use of a reference to an anchor searches the whole schema for it.
    return {
        "$defs": {"o": {"$anchor": "o", "type": "integer"}},
        "properties": {f"p{i}": {"$ref": "#o"} for i in range(properties)},
        "required": ["missing"],
    }


#: Schemas past the limits of ``_schema_past_limits``, with a reply each that misses them.
PAST_THE_LIMITS = {
    "nested-65-deep": (_nested(65), _nested_miss(65)),
    "8193-objects-and-arrays": (_with_containers(8_193), '"x"'),
    "1001-members": ({"type": "object", "required": [f"p{i}" for i in range(1_001)]}, "{}"),
    "2049-enum-values": (_literals(2_049), "-1"),
    "2049-const-members": (_const_members(2_049), "5"),
    "64-kib-enum": ({"enum": [0] * 21_000}, "5"),
    "34-pointer-segments": (_pointer(34), '"x"'),
    "513-character-pointer": (_long_reference(513), '"x"'),
    "deep-pointer": (_deep_pointer(), "{}"),
    "anchor-reference": (_anchor_references(), "{}"),
    "remote-reference": ({"$ref": "https://schemas.example/other.json"}, "{}"),
    "dynamic-reference": (
        {"$dynamicRef": "#node", "$defs": {"n": {"$dynamicAnchor": "node", "type": "string"}}},
        "5",
    ),
    "dynamic-anchor": ({"$dynamicAnchor": "node", "type": "string"}, "5"),
    "recursive-reference": ({"$recursiveRef": "#", "type": "string"}, "5"),
    "recursive-anchor": ({"$recursiveAnchor": True, "type": "string"}, "5"),
    "nested-id": ({"$defs": {"s": {"$id": "s.json"}}, "type": "string"}, "5"),
    "nested-dialect": ({"$defs": {"s": {"$schema": "x"}}, "type": "string"}, "5"),
    "false-among-anyOf": ({"anyOf": [False, {"type": "string"}]}, "5"),
    "true-among-oneOf": ({"oneOf": [{"type": "string"}, True], "type": "string"}, "5"),
}


@pytest.mark.parametrize(("schema", "miss"), PAST_THE_LIMITS.values(), ids=PAST_THE_LIMITS)
def test_a_schema_past_the_limits_holds_the_reply_only_to_being_json(caplog, schema, miss):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    structured_output._validator.cache_clear()
    wanted = _schema(schema)

    assert check_reply(miss, wanted).ok
    assert not check_reply("prose", wanted).ok
    # Refused as its check was built, not held to JSON after applying it failed.
    reasons = [
        record.reason
        for record in caplog.records
        if record.getMessage() == "structured_output_unchecked"
    ]
    assert len(reasons) == 1
    assert reasons[0].startswith("schema ")


def _decodes(levels: int) -> bool:
    try:
        json.loads("[" * levels + "]" * levels)
    except RecursionError:
        return False
    return True


def _fewest_levels_json_cannot_decode() -> int:
    """How many arrays nested in one another ``json`` cannot decode, called from a test."""
    decoded, refused = 1, 1_024
    while _decodes(refused):
        decoded, refused = refused, 2 * refused
    while refused - decoded > 1:
        middle = (decoded + refused) // 2
        if _decodes(middle):
            decoded = middle
        else:
            refused = middle
    return refused


def _nested_arrays(levels: int) -> list[Any]:
    """*levels* arrays nested in one another, built without recursion."""
    nested: list[Any] = []
    for _ in range(levels - 1):
        nested = [nested]
    return nested


def test_a_schema_nested_near_the_recursion_limit_holds_the_reply_only_to_being_json():
    # The check encodes the schema, then decodes that text a few calls deeper:
    # nested just short of the interpreter's limit, the schema encoded and its
    # decoding raised out of the check, failing the request after the upstream
    # answered. Every depth near the limit, wherever this interpreter puts it,
    # each decoded afresh rather than found among the checks built before.
    structured_output._validator.cache_clear()
    limit = _fewest_levels_json_cannot_decode()
    levels = max(1, limit - 64)
    comment = _nested_arrays(levels)

    while levels < limit + 8:
        assert check_reply('"x"', _schema({"type": "integer", "$comment": comment})).ok, levels
        comment, levels = [comment], levels + 1


#: Schemas at the limits, still applied: each reply misses its schema.
AT_THE_LIMITS = {
    "nested-64-deep": (_nested(64), _nested_miss(64)),
    "8192-objects-and-arrays": (_with_containers(8_192), '"x"'),
    "1000-members": ({"type": "object", "required": [f"p{i}" for i in range(1_000)]}, "{}"),
    "2048-enum-values": (_literals(2_048), "-1"),
    "2048-const-members": (_const_members(2_048), "5"),
    # A scalar const is compared once, so it is not counted.
    "3000-scalar-consts": ({"allOf": [{"allOf": [{"const": 0}] * 1_000}] * 3}, "1"),
    "32-pointer-segments": (_pointer(32), '"x"'),
    "512-character-pointer": (_long_reference(512), '"x"'),
    "percent-encoded-pointer": ({**_pointer(2), "$ref": "#/%24defs/a"}, '"x"'),
}


@pytest.mark.parametrize(("schema", "miss"), AT_THE_LIMITS.values(), ids=AT_THE_LIMITS)
def test_a_schema_at_the_limits_is_still_applied(schema, miss):
    assert "schema" in check_reply(miss, _schema(schema)).reason


# --- check_reply: the limit on how deeply a reply held to its schema nests -------------------


def _arrays(depth: int) -> str:
    return "[" * depth + "]" * depth


def _objects(depth: int) -> str:
    return '{"a": ' * (depth - 1) + "{}" + "}" * (depth - 1)


def _mixed(depth: int) -> str:
    """Objects and arrays in turn, *depth* in all."""
    text = "[]"
    for level in range(depth - 1):
        text = f"[{text}]" if level % 2 else f'{{"a": {text}}}'
    return text


def _wide(depth: int) -> str:
    """3,000 arrays inside 63 nested ones, the last nested deeper to make *depth* in all.

    The members of those 3,000 arrays are read in three batches, the one
    nested deeper in the last.
    """
    last = "[" * (depth - 63) + "0" + "]" * (depth - 63)
    return "[" * 63 + ",".join(["[0]"] * 2_999 + [last]) + "]" * 63


def _brackets_in_a_string(depth: int) -> str:
    """*depth* arrays around a string of brackets, which add to the text's but not to the depth."""
    return "[" * depth + json.dumps("[{" * 100) + "]" * depth


#: Replies of each shape *depth* deep, at the limit or one past it.
NESTED = {
    "arrays": _arrays,
    "objects": _objects,
    "mixed": _mixed,
    "wide": _wide,
    "brackets-in-a-string": _brackets_in_a_string,
}


@pytest.mark.parametrize("nested", NESTED.values(), ids=NESTED)
def test_a_reply_64_deep_is_held_to_its_schema_and_one_deeper_only_to_being_json(caplog, nested):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    wanted = _schema({"type": "string"})

    assert "schema" in check_reply(nested(64), wanted).reason
    assert unchecked_reasons(caplog.records) == []
    assert check_reply(nested(65), wanted).ok
    assert unchecked_reasons(caplog.records) == ["reply nested more than 64 deep for its length"]


def _deep_string(depth: int, length: int, filler: str, end: str = "") -> str:
    """JSON text of *length* characters: a string of *filler* characters and *end*, *depth* arrays deep."""
    inside = length - 2 * depth - 2 - len(end)
    return "[" * depth + '"' + filler * inside + end + '"' + "]" * depth


#: Kinds of reply text, each as the filler and end of :func:`_deep_string`,
#: with the bytes a character of it can take in a description: four characters
#: of one byte in ASCII text, of four once a ``\u`` escape can make any
#: character, six of two within U+FFFF, and ten of four once the text holds a
#: character past it.
TEXTS = {
    "ascii": ("a", "", 4),
    "ascii-with-an-escape": ("a", "\\u00e9", 16),
    "within-u+ffff": ("\u4e2d", "", 12),
    "one-character-past-u+ffff": ("a", "\U0001f600", 40),
}


@pytest.mark.parametrize(("filler", "end", "width"), TEXTS.values(), ids=TEXTS)
def test_a_longer_reply_is_held_to_its_schema_only_nested_less_deeply(caplog, filler, end, width):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    wanted = _schema({"type": "string"})
    # The longest text whose characters, copied at each of 16 levels, come to
    # 4 MiB at most.
    longest = 4 * 1024 * 1024 // (16 * width)

    assert "schema" in check_reply(_deep_string(16, longest, filler, end), wanted).reason
    assert unchecked_reasons(caplog.records) == []
    assert check_reply(_deep_string(16, longest + 1, filler, end), wanted).ok
    assert check_reply(_deep_string(17, longest, filler, end), wanted).ok
    assert unchecked_reasons(caplog.records) == [
        "reply nested more than 15 deep for its length",
        "reply nested more than 16 deep for its length",
    ]


def test_without_its_text_a_reply_is_held_to_its_schema_as_deeply_as_its_own_json_allows(caplog):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    wanted = _schema({"type": "string"})

    def mismatch(text: str) -> str | None:
        return structured_output._schema_mismatch(json.loads(text), wanted, CheckBudget())

    assert mismatch(_deep_string(16, 65_536, "a"))
    assert mismatch(_deep_string(16, 65_537, "a")) is None
    # Written out with every character past ASCII escaped, six characters
    # each: held to its schema with its text, only to being JSON without.
    within = _deep_string(16, 21_845, "\u4e2d")
    assert "schema" in check_reply(within, wanted).reason
    assert mismatch(within) is None
    assert unchecked_reasons(caplog.records) == [
        "reply nested more than 15 deep for its length",
        "reply nested more than 2 deep for its length",
    ]


def test_an_array_of_objects_is_held_to_its_schema_however_long(caplog):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    wanted = _schema({"type": "string"})
    objects = ",".join(['{"a": 1}'] * 100_000)

    assert "schema" in check_reply(f"[{objects}]", wanted).reason
    assert unchecked_reasons(caplog.records) == []
    assert check_reply(f"[[{objects}]]", wanted).ok
    assert unchecked_reasons(caplog.records) == ["reply nested more than 2 deep for its length"]


ADDRESS = {
    "type": "object",
    "properties": {"street": {"type": "string"}, "city": {"type": "string"}},
    "required": ["street", "city"],
}

#: Ordinary schemas, each with a reply that conforms and one that misses.
ORDINARY = {
    "nested": (
        {
            "$defs": {
                "Address": ADDRESS,
                "Person": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "age": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
                        "address": {"$ref": "#/$defs/Address"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["name", "age", "address", "tags"],
                },
            },
            "type": "object",
            "properties": {"people": {"type": "array", "items": {"$ref": "#/$defs/Person"}}},
            "required": ["people"],
        },
        {
            "people": [
                {"name": "a", "age": 1, "address": {"street": "s", "city": "c"}, "tags": ["x"]},
                {"name": "b", "age": None, "address": {"street": "s", "city": "c"}, "tags": []},
            ]
        },
        {
            "people": [
                {"name": "a", "age": 1, "address": {"street": "s", "city": "c"}, "tags": ["x"]},
                {"name": "b", "age": None, "address": {"street": "s"}, "tags": []},
            ]
        },
    ),
    "non-ascii": (
        {
            "$defs": {"住所": {"type": "string", "minLength": 2}, "état": {"enum": ["oui", "non"]}},
            "type": "object",
            "properties": {
                "名前": {"type": "string"},
                "住所": {"$ref": "#/$defs/住所"},
                "état": {"$ref": "#/$defs/%C3%A9tat"},
            },
            "required": ["名前", "住所", "état"],
            "additionalProperties": False,
        },
        {"名前": "山田", "住所": "東京都", "état": "oui"},
        {"名前": "山田", "住所": "東京都", "état": "peut-être"},
    ),
    "keywords-as-property-names": (
        {
            "type": "object",
            "properties": {
                "enum": {"type": "string"},
                "anyOf": {"type": "array", "items": {"type": "integer"}},
                "items": {"type": "integer"},
            },
            "required": ["enum", "anyOf"],
        },
        {"enum": "x", "anyOf": [1, 2], "items": 3},
        {"enum": "x", "anyOf": [1, "two"]},
    ),
}


@pytest.mark.parametrize(("schema", "conforming", "missing"), ORDINARY.values(), ids=list(ORDINARY))
def test_an_ordinary_schema_is_applied_in_full(monkeypatch, schema, conforming, missing):
    # Within the gateway's own limit on processor time; waits for a processor
    # on a loaded runner are no doing of the check.
    production_limits(monkeypatch, wall=False)
    wanted = _schema(schema)

    assert check_reply(json.dumps(conforming, ensure_ascii=False), wanted).ok
    assert "schema" in check_reply(json.dumps(missing, ensure_ascii=False), wanted).reason


@pytest.mark.parametrize(
    ("schema", "reply", "conforms"),
    [
        ({"items": True, "minItems": 2}, "[1, 2]", True),
        ({"items": True, "minItems": 2}, "[1]", False),
        ({"prefixItems": [{"type": "integer"}], "items": False}, "[1, 2]", False),
        ({"propertyNames": True, "required": ["a"]}, '{"a": 1}', True),
        ({"propertyNames": False}, '{"a": 1}', False),
        (
            {"additionalProperties": True, "properties": {"a": {"type": "string"}}},
            '{"a": 1}',
            False,
        ),
        ({"additionalProperties": True}, '{"b": 1}', True),
        ({"additionalProperties": False, "properties": {"a": {}}}, '{"b": 1}', False),
        ({"contains": True, "maxContains": 1}, "[1, 2]", False),
        ({"contains": False, "minContains": 0}, "[1, 2]", True),
        ({"contains": {}, "minContains": 3}, "[1, 2]", False),
    ],
)
def test_true_and_false_still_decide_as_subschemas(schema, reply, conforms):
    assert check_reply(reply, _schema(schema)).ok is conforms


# --- check_reply: a check with time left decides as jsonschema does --------------------------

_KEYS = ("a", "b", "c")
# No float equal to an integer: the gateway's uniqueItems tells 1 from 1.0.
_SCALARS = (None, True, False, -1, 0, 1, 2, 0.5, 2.5, "", "a", "b", "ab")
_TYPES = ("null", "boolean", "integer", "number", "string", "array", "object")


def _random_value(rng: random.Random, depth: int = 3) -> Any:
    roll = rng.random()
    if depth and roll < 0.25:
        return [_random_value(rng, depth - 1) for _ in range(rng.randrange(4))]
    if depth and roll < 0.5:
        return {key: _random_value(rng, depth - 1) for key in rng.sample(_KEYS, rng.randrange(4))}
    return rng.choice(_SCALARS)


def _random_schema(rng: random.Random, depth: int, references: list[str]) -> Any:
    """A schema of up to three of the keywords the gateway applies, *depth* levels deep at most."""
    if depth <= 0 or rng.random() < 0.2:
        return rng.choice([True, False, {}, {"type": rng.choice(_TYPES)}])
    schema: dict[str, Any] = {}
    for _ in range(rng.randint(1, 3)):
        schema.update(rng.choice(_RANDOM_KEYWORDS)(rng, depth - 1, references))
    return schema


def _random_branch(rng: random.Random, depth: int, references: list[str]) -> dict[str, Any]:
    # The gateway does not apply true or false among the branches of anyOf or oneOf.
    schema = _random_schema(rng, depth, references)
    return schema if isinstance(schema, dict) else {"type": rng.choice(_TYPES)}


#: Each makes one or more keywords for a schema ``depth`` levels deep at most.
_RANDOM_KEYWORDS = [
    lambda r, d, refs: {"type": r.choice(_TYPES) if r.random() < 0.7 else r.sample(_TYPES, 2)},
    lambda r, d, refs: {"enum": [_random_value(r, 1) for _ in range(r.randint(1, 3))]},
    lambda r, d, refs: {"const": _random_value(r, 1)},
    lambda r, d, refs: {
        r.choice(["minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"]): r.choice(
            [-1, 0, 1, 0.5]
        )
    },
    lambda r, d, refs: {"multipleOf": r.choice([1, 2, 0.5])},
    lambda r, d, refs: {
        r.choice(
            ["minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"]
        ): r.randrange(4)
    },
    lambda r, d, refs: {"uniqueItems": r.random() < 0.8},
    lambda r, d, refs: {"required": r.sample(_KEYS, r.randint(1, 2))},
    lambda r, d, refs: {"dependentRequired": {r.choice(_KEYS): r.sample(_KEYS, 1)}},
    lambda r, d, refs: {
        "properties": {key: _random_schema(r, d, refs) for key in r.sample(_KEYS, r.randint(1, 2))}
    },
    lambda r, d, refs: {"additionalProperties": _random_schema(r, d, refs)},
    lambda r, d, refs: {"propertyNames": _random_schema(r, d, refs)},
    lambda r, d, refs: {"items": _random_schema(r, d, refs)},
    lambda r, d, refs: {
        "prefixItems": [_random_schema(r, d, refs) for _ in range(r.randint(1, 2))]
    },
    lambda r, d, refs: {
        "contains": _random_schema(r, d, refs),
        **({"minContains": r.randrange(3)} if r.random() < 0.3 else {}),
        **({"maxContains": r.randrange(3)} if r.random() < 0.3 else {}),
    },
    lambda r, d, refs: {"allOf": [_random_schema(r, d, refs) for _ in range(r.randint(1, 3))]},
    lambda r, d, refs: {
        r.choice(["anyOf", "oneOf"]): [_random_branch(r, d, refs) for _ in range(r.randint(1, 3))]
    },
    lambda r, d, refs: {"not": _random_schema(r, d, refs)},
    lambda r, d, refs: {
        keyword: _random_schema(r, d, refs)
        for keyword in ("if", "then", "else")
        if r.random() < 0.7
    },
    lambda r, d, refs: {"dependentSchemas": {r.choice(_KEYS): _random_schema(r, d, refs)}},
    lambda r, d, refs: {"$ref": f"#/$defs/{r.choice(refs)}"} if refs else {},
]


def _random_document(rng: random.Random) -> dict[str, Any]:
    """A schema with up to three definitions, each referring only to those after it."""
    names = [f"d{i}" for i in range(rng.randrange(4))]
    defs = {names[i]: _random_schema(rng, 3, names[i + 1 :]) for i in reversed(range(len(names)))}
    schema = _random_schema(rng, 3, names)
    if not isinstance(schema, dict):
        schema = {"allOf": [schema]}
    if defs:
        schema["$defs"] = defs
    return schema


def test_a_check_with_time_left_decides_every_reply_as_jsonschema_does(monkeypatch):
    # Random schemas of the keywords the gateway applies, each with a random
    # reply: the time checks, the first error per keyword and the keywords the
    # gateway applies its own way leave jsonschema's verdict as it is.
    unchecked: list[str] = []
    monkeypatch.setattr(structured_output, "_unchecked", unchecked.append)
    rng = random.Random(20261210)
    decided: Counter[bool] = Counter()
    for _ in range(4_000):
        schema, value = _random_document(rng), _random_value(rng)

        mismatch = structured_output._schema_mismatch(value, _schema(schema), CheckBudget())

        assert unchecked == [], schema
        conforms = Draft202012Validator(schema).is_valid(value)
        assert (mismatch is None) is conforms, (schema, value, mismatch)
        decided[conforms] += 1
    assert min(decided[True], decided[False]) > 1_000


# --- with_instruction -----------------------------------------------------------------------


def test_the_instruction_goes_into_the_last_user_turn_without_touching_the_original():
    messages = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [{"type": "text", "text": "second"}]},
    ]
    original = json.loads(json.dumps(messages))

    updated = with_instruction(messages, STRICT)

    assert messages == original
    assert updated[:3] == original[:3]
    assert updated[3]["content"][0] == {"type": "text", "text": "second"}
    assert '"enum":["A","B","C","D"]' in updated[3]["content"][1]["text"]


def test_with_no_user_turn_the_instruction_is_one():
    updated = with_instruction([{"role": "system", "content": "s"}], STRICT)

    assert updated[-1]["role"] == "user"


# --- conform_reply --------------------------------------------------------------------------


class Retry:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[list[dict[str, Any]]] = []

    async def __call__(self, messages: list[dict[str, Any]]) -> Any:
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.mark.asyncio
async def test_a_conforming_first_reply_is_not_retried():
    retry = Retry()

    response, summary = await conform_reply(_reply('{"answer": "A"}'), STRICT, retry, USER)

    assert retry.calls == []
    assert summary == {"attempts": 1, "conforms": True}
    assert response["choices"][0]["message"]["content"] == '{"answer": "A"}'


@pytest.mark.asyncio
async def test_a_miss_is_asked_again_with_the_schema_in_the_prompt():
    retry = Retry(_reply('```json\n{"answer": "C"}\n```'))

    response, summary = await conform_reply(_reply("C. Anthrax"), STRICT, retry, USER)

    assert summary == {"attempts": 2, "conforms": True}
    assert response["choices"][0]["message"]["content"] == '{"answer": "C"}'
    assert "JSON Schema" in retry.calls[0][-1]["content"]


@pytest.mark.asyncio
async def test_after_the_retries_the_last_reply_is_returned_not_an_error():
    retry = Retry(*[_reply(f"prose {i}") for i in range(MAX_STRUCTURED_RETRIES)])

    response, summary = await conform_reply(_reply("prose"), STRICT, retry, USER)

    assert len(retry.calls) == MAX_STRUCTURED_RETRIES
    assert summary["attempts"] == MAX_STRUCTURED_RETRIES + 1
    assert summary["conforms"] is False
    assert response["choices"][0]["message"]["content"] == f"prose {MAX_STRUCTURED_RETRIES - 1}"


@pytest.mark.asyncio
async def test_a_retry_that_fails_keeps_the_reply_in_hand():
    first = _reply("prose")
    retry = Retry(RuntimeError("upstream down"))

    response, summary = await conform_reply(first, STRICT, retry, USER)

    assert response is first
    assert summary == {"attempts": 1, "conforms": False, "reason": "reply is not JSON"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first",
    [
        _reply(None, finish_reason="length", reasoning_content="thinking..."),
        _reply('{"answer": "', finish_reason="length"),
        _reply(None, tool_calls=[{"id": "t", "type": "function"}]),
    ],
    ids=["budget-spent-reasoning", "cut-off-mid-json", "tool-call"],
)
async def test_a_reply_another_attempt_cannot_fix_is_not_retried(first):
    retry = Retry()

    _, summary = await conform_reply(first, STRICT, retry, USER)

    assert retry.calls == []
    assert summary["conforms"] is False


@pytest.mark.asyncio
async def test_a_miss_64_deep_is_asked_again_and_a_reply_nested_deeper_counts_as_conforming(
    caplog,
):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    retry = Retry(_reply('{"answer": "B"}'))

    response, summary = await conform_reply(_reply(_objects(64)), STRICT, retry, USER)

    assert summary == {"attempts": 2, "conforms": True}
    assert response["choices"][0]["message"]["content"] == '{"answer": "B"}'

    retry = Retry()

    response, summary = await conform_reply(_reply(_objects(65)), STRICT, retry, USER)

    # Held only to being JSON: not asked again, and counted as conforming.
    assert retry.calls == []
    assert summary == {"attempts": 1, "conforms": True}
    assert response["choices"][0]["message"]["content"] == _objects(65)
    assert unchecked_reasons(caplog.records) == ["reply nested more than 64 deep for its length"]


#: Organization charts nested 9 deep, of some 6,500 and 21,500 characters, in
#: ASCII and in Chinese.
ORG_CHARTS = {
    f"{size}-{script}": (name, count)
    for script, name in [("ascii", "Acme"), ("chinese", "\u7814\u53d1\u90e8")]
    for size, count in [("6-kb", 4), ("21-kb", 6)]
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "count"), ORG_CHARTS.values(), ids=ORG_CHARTS)
async def test_an_ordinary_reply_nested_9_deep_is_held_to_its_schema(caplog, name, count):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    retry = Retry(_reply(org_chart(name, count)))
    miss = org_chart(name, count, miss=True)

    response, summary = await conform_reply(_reply(miss), _schema(ORG_CHART_SCHEMA), retry, USER)

    assert len(retry.calls) == 1
    assert summary == {"attempts": 2, "conforms": True}
    assert response["choices"][0]["message"]["content"] == org_chart(name, count)
    assert unchecked_reasons(caplog.records) == []


# --- conform_reply: one request's checks share a few milliseconds ---------------------------


@pytest.mark.asyncio
async def test_every_attempt_of_a_request_is_checked_out_of_one_budget(monkeypatch):
    budgets: list[Any] = []
    check = structured_output.check_reply

    def recording(content: Any, wanted: RequestedFormat, budget: Any = None) -> Any:
        budgets.append(budget)
        return check(content, wanted, budget)

    monkeypatch.setattr(structured_output, "check_reply", recording)
    retry = Retry(*[_reply("prose") for _ in range(MAX_STRUCTURED_RETRIES)])

    await conform_reply(_reply("prose"), STRICT, retry, USER)

    assert len(budgets) == 1 + MAX_STRUCTURED_RETRIES
    assert isinstance(budgets[0], CheckBudget)
    assert all(budget is budgets[0] for budget in budgets)


@pytest.fixture
def check_times(monkeypatch) -> list[float]:
    """The processor time of each reply check, within the gateway's own processor-time limit.

    The wall-clock limit stays lifted: on a loaded runner it can stop a check
    before the step whose verdict or logged reason a test holds it to.
    """
    production_limits(monkeypatch, wall=False)
    return time_checks(monkeypatch)


async def _request(check_times: list[float], schema: dict[str, Any], *replies: str) -> None:
    """Answer one request's attempts with *replies* in turn, timing only its checks."""
    retry = Retry(*[_reply(content) for content in replies[1:]])
    check_times.clear()
    gc.collect()
    await conform_reply(_reply(replies[0]), _schema(schema), retry, USER)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_text", [False, True], ids=["same-schema", "new-title-each-time"])
async def test_the_reported_schema_takes_a_request_a_few_milliseconds(check_times, new_text):
    # 2**30 steps for "{}", and "5" misses at once, so it is asked again. Each
    # of the three checks was allowed 50 ms.
    for round_ in range(4):
        schema = exponential_schema(title=f"round {round_ if new_text else 0}")
        await _request(check_times, schema, "5", "5", "{}")

        assert sum(check_times) < MOST_CHECK_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies", [("{}", "{}", "{}"), ("5", "{}", "{}")], ids=["each-reply", "after-a-quick-miss"]
)
async def test_replies_that_each_take_long_to_miss_share_a_few_milliseconds(check_times, replies):
    # 2**10 steps for "{}", which then misses "type" and is asked again.
    await _request(check_times, exponential_schema(10, type="array"), *replies)

    assert sum(check_times) < MOST_CHECK_SECONDS


@pytest.mark.asyncio
async def test_a_long_reply_to_a_schema_costly_for_each_item_takes_a_few_milliseconds(
    check_times,
):
    # 2**12 steps for each of 239 integers: a short schema within its limits.
    reply = json.dumps(list(range(239)))
    await _request(check_times, chain_under_items(12), reply, reply, reply)

    assert sum(check_times) < MOST_CHECK_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema",
    [chain_of("anyOf"), chain_of("oneOf"), chain_of("not"), nested_any_of()],
    ids=["anyOf-chain", "oneOf-chain", "not-chain", "nested-anyOf"],
)
async def test_a_long_reply_described_at_each_level_on_the_way_back_takes_a_few_milliseconds(
    check_times, schema
):
    # The reply misses the last level, and each anyOf or oneOf above it, or
    # every other not, describes the whole reply in its error once its
    # sub-checks are done, where the time was not checked: 40-115 ms for
    # these 20,000 integers.
    reply = json.dumps(list(range(20_000)))
    await _request(check_times, schema, reply, reply, reply)

    assert sum(check_times) < MOST_CHECK_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema",
    [
        {"contains": False, "minContains": 0},
        {"contains": {}, "minContains": 300_001},
        {"items": True},
    ],
    ids=["contains-false", "contains-anything", "items-true"],
)
async def test_a_long_array_takes_a_few_milliseconds_where_no_keyword_is_applied_to_items(
    check_times, schema
):
    # jsonschema runs through the items without applying a keyword to them,
    # where the time is checked: up to 0.7 s for these 300,000.
    reply = json.dumps([0] * 300_000)
    await _request(check_times, schema, reply, reply, reply)

    assert sum(check_times) < MOST_CHECK_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "depth"), DEEP_REPLIES.values(), ids=DEEP_REPLIES)
async def test_a_deeply_nested_reply_described_in_an_error_takes_a_few_milliseconds(
    caplog, check_times, reply, depth
):
    # The schema describes the reply twice in one step, where the time was not
    # checked, in time in proportion to the reply's length times its depth.
    caplog.set_level(logging.INFO, logger=structured_output.__name__)

    await _request(check_times, DESCRIBED_TWICE, reply, reply, reply)

    assert unchecked_reasons(caplog.records) == nested_too_deep(reply, depth)
    assert sum(check_times) < MOST_CHECK_SECONDS


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "depth"), AMPLIFIED_REPLIES.values(), ids=AMPLIFIED_REPLIES)
async def test_a_long_reply_nested_63_deep_described_twice_takes_a_few_milliseconds(
    caplog, check_times, reply, depth
):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)

    await _request(check_times, DESCRIBED_TWICE, reply, reply, reply)

    assert unchecked_reasons(caplog.records) == [
        f"reply nested more than {depth} deep for its length"
    ]
    assert sum(check_times) < MOST_CHECK_SECONDS


def _fill(entry: Any, count: int = 1_000) -> Any:
    """*count* copies of *entry*, each told apart by its number, as a schema text of under 60 KiB."""
    text = json.dumps(entry)
    assert count * (len(text) + 8) < 60 * 1024
    return [json.loads(text.replace("#", f"{i:04d}")) for i in range(count)]


#: Schema texts of up to 64 KiB, past the limits on the schemas replies are
#: held to or within them, each with a reply that misses it if applied.
NEW_SCHEMA_TEXTS = {
    "deep-pointer": (_deep_pointer(), "{}"),
    "64-kib-enum": ({"enum": [0] * 21_000}, "5"),
    "anchor-references": (_anchor_references(), json.dumps({f"p{i}": 1 for i in range(50)})),
    "8193-objects-and-arrays": (_with_containers(8_193), '"x"'),
    "8192-objects-and-arrays": (_with_containers(8_192), '"x"'),
    "1000-properties": (
        {
            "type": "object",
            "properties": dict(_fill(["p#", {"type": "string", "description": "a field"}])),
        },
        '{"p0001": 1}',
    ),
    "1000-strings-enum": ({"enum": _fill("value # " + "v" * 40)}, '"nope"'),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("schema", "miss"), NEW_SCHEMA_TEXTS.values(), ids=NEW_SCHEMA_TEXTS)
async def test_a_new_schema_text_of_up_to_64_kib_takes_a_request_a_few_milliseconds(
    check_times, schema, miss
):
    for round_ in range(3):
        await _request(check_times, {**schema, "title": f"round {round_}"}, miss, miss, miss)

        assert sum(check_times) < MOST_CHECK_SECONDS
