"""What the structured-output tests share: the limits on the gateway's schema checks, costly schemas and replies.

The gateway checks each non-streaming reply that asks for JSON against the
caller's schema, on the event loop, and the checks of one request share a few
milliseconds (``serving.protocols.structured_output``). ``tests/conftest.py``
lifts those limits for every test (:func:`lift_limits`): on a loaded runner
the loop's thread can wait longer than the wall-clock limit between two steps
of an ordinary check, which would then hold its reply only to being JSON. The
tests of the limits put them back (:func:`production_limits`) and hold the
processor time a request's checks take (:func:`time_checks`) to
:data:`MOST_CHECK_SECONDS`. A check that holds its reply only to being JSON
logs why (:func:`unchecked_reasons`).
"""

from __future__ import annotations

import json
import sys
import time
from typing import TYPE_CHECKING, Any

from serving.protocols import structured_output

if TYPE_CHECKING:
    import logging

#: The gateway's own limits, read before any test lifts them.
PRODUCTION_LIMITS = {
    name: getattr(structured_output, name)
    for name in ("_CHECK_PROCESSOR_SECONDS", "_CHECK_WALL_SECONDS")
}


def _traced() -> bool:
    """Whether a tracer such as coverage, as CI runs the tests on a push, slows every line."""
    monitoring = getattr(sys, "monitoring", None)
    return sys.gettrace() is not None or (
        monitoring is not None and monitoring.get_tool(monitoring.COVERAGE_ID) is not None
    )


#: The most processor time the tests let one request's checks take: three
#: times the gateway's limit, for the step that overruns it and building the
#: check, which reads every object of the schema -- four times that under a
#: tracer, which slows the reading but not the limit.
MOST_CHECK_SECONDS = 3 * PRODUCTION_LIMITS["_CHECK_PROCESSOR_SECONDS"] * (4 if _traced() else 1)


def lift_limits(monkeypatch: Any) -> None:
    """Give every check all the time it needs (``tests/conftest.py``)."""
    monkeypatch.setattr(structured_output, "_CHECK_PROCESSOR_SECONDS", 10.0)
    monkeypatch.setattr(structured_output, "_CHECK_WALL_SECONDS", 100.0)


def production_limits(monkeypatch: Any, *, wall: bool = True) -> None:
    """Put back the gateway's own limits on the time of a request's checks.

    Without *wall* the wall-clock limit stays lifted, for a test of a check's
    verdict: a loaded runner can keep the thread waiting for a processor.
    """
    for name, seconds in PRODUCTION_LIMITS.items():
        if wall or name != "_CHECK_WALL_SECONDS":
            monkeypatch.setattr(structured_output, name, seconds)


def time_checks(monkeypatch: Any) -> list[float]:
    """Record from now on the processor time of each reply check, building it included."""
    taken: list[float] = []
    mismatch = structured_output._schema_mismatch

    def timed(*args: Any, **kwargs: Any) -> Any:
        started = time.thread_time()
        try:
            return mismatch(*args, **kwargs)
        finally:
            taken.append(time.thread_time() - started)

    monkeypatch.setattr(structured_output, "_schema_mismatch", timed)
    return taken


def unchecked_reasons(records: list[logging.LogRecord]) -> list[str]:
    """Why the checks that logged *records* held their replies only to being JSON."""
    return [
        record.reason for record in records if record.getMessage() == "structured_output_unchecked"
    ]


def nested_too_deep(reply: str, depth: int) -> list[str]:
    """What the checks of *reply* log when it nests more than *depth* deep, the most its length allows.

    Nothing where ``json`` cannot decode it, as Python 3.11's cannot a reply
    nested past its recursion limit: there the reply is not JSON.
    """
    try:
        json.loads(reply)
    except RecursionError:
        return []
    return [f"reply nested more than {depth} deep for its length"]


#: A schema that describes the whole reply twice in one step: ``false`` under
#: ``if`` describes it in an error that is dropped, and ``false`` under
#: ``else`` in the one given.
DESCRIBED_TWICE = {"if": False, "else": False}

#: Replies whose arrays and objects nest thousands deep, each with the depth
#: its length allows. An error that described one, as ``{"type": "string"}``
#: gives, took time in proportion to its length times its depth: 15-120 ms.
#: Python 3.11's ``json``, which stops at its recursion limit, does not decode
#: them: there they are not JSON.
DEEP_REPLIES = {
    "18-kb-of-nested-arrays": ("[" * 9_000 + "]" * 9_000, 58),
    "32-kb-deep-objects": ("[" * 5_000 + ",".join(["{}"] * 7_333) + "]" * 5_000, 32),
    "128-kb-deep-objects": ("[" * 5_000 + ",".join(["{}"] * 39_333) + "]" * 5_000, 8),
}

#: Printable and past U+FFFF: a description that holds it takes four bytes a
#: character.
EMOJI = "\U0001f600"
#: Not printable: a description writes it as ``\U000e0001``.
TAG = "\U000e0001"


def _in_arrays(members: str, depth: int) -> str:
    return "[" * depth + members + "]" * depth


#: Replies 63 levels deep whose description is amplified, each with the depth
#: its length allows: what is 63 arrays deep is copied 63 times, and a
#: character of the reply's text can take ten characters of four bytes in each
#: copy, or four of four bytes in ASCII text with a ``\u`` escape. An error
#: that described one took 15-130 ms, and a step that describes it twice
#: (:data:`DESCRIBED_TWICE`) up to 290 ms.
AMPLIFIED_REPLIES = {
    "unprintable-characters": (
        _in_arrays(json.dumps(TAG * 128_000 + EMOJI, ensure_ascii=False), 63),
        2,
    ),
    "zero-width-spaces": (
        _in_arrays(json.dumps("\u200b" * 128_000 + EMOJI, ensure_ascii=False), 63),
        2,
    ),
    "ascii-floats-and-an-escape": (
        _in_arrays(json.dumps(EMOJI) + "," + ",".join(["1e15"] * 25_000), 63),
        2,
    ),
}


def org_chart(name: str, count: int = 4, *, miss: bool = False) -> str:
    """An organization's chart as JSON text, nested 9 deep, of *count* departments, teams and people.

    Some 6 KB with ``count=4`` and an ASCII *name*: what structured output
    asks for. With *miss*, the last person's latitude is a string, which
    :data:`ORG_CHART_SCHEMA` does not allow.
    """
    people = count**3
    chart = {
        "departments": [
            {
                "name": f"{name} {d}",
                "teams": [
                    {
                        "name": f"{name} {d}.{t}",
                        "people": [
                            {
                                "name": f"{name} {d}.{t}.{p}",
                                "address": {
                                    "city": name,
                                    "location": {
                                        "lat": "north"
                                        if miss and (d * count + t) * count + p == people - 1
                                        else 42.4,
                                        "lng": -71.1,
                                    },
                                },
                            }
                            for p in range(count)
                        ],
                    }
                    for t in range(count)
                ],
            }
            for d in range(count)
        ]
    }
    return json.dumps(chart, ensure_ascii=False)


def _named(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties)}


#: The schema :func:`org_chart` conforms to.
ORG_CHART_SCHEMA = _named(
    departments={
        "type": "array",
        "items": _named(
            name={"type": "string"},
            teams={
                "type": "array",
                "items": _named(
                    name={"type": "string"},
                    people={
                        "type": "array",
                        "items": _named(
                            name={"type": "string"},
                            address=_named(
                                city={"type": "string"},
                                location=_named(lat={"type": "number"}, lng={"type": "number"}),
                            ),
                        ),
                    },
                ),
            },
        ),
    }
)


def exponential_schema(depth: int = 30, **root: Any) -> dict[str, Any]:
    """The schema reported against the checks: about 2 KB, and 2**depth steps for ``{}``.

    Each level is an ``allOf`` of two references to the next. *root* adds
    keywords beside the reference to the first level, applied after it.
    """
    defs: dict[str, Any] = {
        f"d{i}": {"allOf": [{"$ref": f"#/$defs/d{i + 1}"}, {"$ref": f"#/$defs/d{i + 1}"}]}
        for i in range(depth)
    }
    defs[f"d{depth}"] = {"type": "object"}
    return {"$defs": defs, "$ref": "#/$defs/d0", **root}


def chain_under_items(depth: int = 12) -> dict[str, Any]:
    """Integers that each take 2**depth steps: a short schema, costly for a long array."""
    defs = exponential_schema(depth)["$defs"]
    defs[f"d{depth}"] = {"type": "integer"}
    return {"$defs": defs, "type": "array", "items": {"$ref": "#/$defs/d0"}}


def chain_of(keyword: str, levels: int = 60) -> dict[str, Any]:
    """*levels* references in a row, each in one ``anyOf`` or ``oneOf`` branch or a ``not``, to a string.

    A reply that is not a string misses the last level, and jsonschema builds
    the error of each ``anyOf`` or ``oneOf`` level above it, or of every other
    ``not``, after that level's sub-checks, describing the whole reply. Few
    enough levels that the way down takes a fraction of a request's time.
    """
    defs: dict[str, Any] = {}
    for i in range(levels):
        reference = {"$ref": f"#/$defs/d{i + 1}"}
        defs[f"d{i}"] = {keyword: reference if keyword == "not" else [reference]}
    defs[f"d{levels}"] = {"type": "string"}
    return {"$defs": defs, "$ref": "#/$defs/d0"}


def nested_any_of(levels: int = 31) -> dict[str, Any]:
    """A string's schema inside *levels* one-branch ``anyOf``: 31 fit in 64 levels of nesting."""
    schema: dict[str, Any] = {"type": "string"}
    for _ in range(levels):
        schema = {"anyOf": [schema]}
    return schema
