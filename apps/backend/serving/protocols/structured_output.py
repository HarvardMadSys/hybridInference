"""Structured-output (``response_format``) checks the gateway applies itself.

A caller that sends ``response_format`` asks for a JSON reply, but whether it
gets one depends on the endpoint that serves the request: vLLM and SGLang
constrain decoding to the schema, some remote APIs honor only ``json_object``
or nothing at all, and a model whose route cannot take ``response_format``
never sees it. The gateway cannot make every endpoint enforce a schema, so it
tolerates the ones that do not:

* an adapter that cannot forward the schema describes it in the prompt instead
  (``instruction_text``), so the model is at least asked for the right shape;
* a reply is checked against the request (``check_reply``): JSON wrapped in a
  code fence or surrounded by prose is unwrapped, and only a reply that still
  does not parse, or does not match the schema, counts as a miss. The schema
  is the caller's and the check runs on the event loop, so it is bounded: the
  caller's regexes are not run, a schema past the limits of
  ``_schema_past_limits`` is not applied, nor any schema to a reply nested
  deeper than its length allows (``_reply_depth_limit``), and the checks of
  one request share a few milliseconds (``_CHECK_PROCESSOR_SECONDS``). A reply
  that cannot be checked within them is held only to being JSON;
* a miss is asked again, with the schema in the prompt
  (``with_instruction``), a bounded number of times before the last reply is
  returned as it is.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import json
import math
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import chain, compress, islice, repeat
from operator import is_
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.validators import create as create_validator_class
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

logger = get_logger(__name__)

#: Further attempts for a reply that misses its ``response_format``. Each is a
#: full upstream call, so the count stays small.
MAX_STRUCTURED_RETRIES = 2

_JSON_TYPES = ("json_schema", "json_object")

#: The longest schema, as JSON text, the gateway holds a reply to. A longer one
#: holds it only to being JSON, as an invalid schema does: every reply is
#: checked against the schema on the event loop, and the schema is the
#: caller's. Generous: a structured-output schema is usually a few KiB.
MAX_CHECKED_SCHEMA_CHARS = 64 * 1024

#: Event-loop time all the schema checks of one request may take together,
#: the first reply's and every retry's, however long the replies: processor
#: time, the checks' own work, and wall-clock time, which also counts the
#: loop's waits for the GIL or a processor. A schema can make jsonschema's
#: work grow exponentially (an ``allOf`` of two ``$ref`` to the next level,
#: thirty levels deep, is 2**30 steps), so a check that runs out stops at its
#: next step -- a schema object, keyword, error a keyword gives, ``contains``
#: or ``uniqueItems`` item, or batch of members read to find how deeply the
#: reply nests -- and holds its reply only to being JSON, as it does the
#: request's later replies. The step under way when the time runs out
#: finishes, so the checks can take one step longer than their limits. One
#: step may take time in proportion to the schema, which
#: :func:`_schema_past_limits` bounds, or to the reply's length: an error
#: describes the part of the reply it is about, and a step can describe the
#: whole reply twice, as when ``false`` under ``if``, ``not`` or ``contains``
#: describes it in an error that is dropped. A description takes up to some
#: 100 ns a character -- for numbers, which it turns back into text; most
#: text takes a fraction of that -- and the copies nesting adds, some 0.5 ns a
#: byte at up to 40 bytes a character for each level the character is nested
#: in, which :func:`_reply_depth_limit` keeps to some 2 ms, or to two levels
#: for a reply too long for that: up to some 40 ns a character. Such a step
#: took up to some 25 ms for a reply of 128 KB. The limits are of the order of
#: what the rest of an ordinary request takes of the loop, some 6 ms.
#: The cost of the bound: a reply whose check needs more is held only to being
#: JSON, whether it conforms or not. How large such a reply is depends on the
#: machine and on its shape: of the order of a few hundred small objects or a
#: thousand integers, but some ten items under a 20-way ``anyOf`` when each
#: matches one of its last branches. An upstream that enforces the schema
#: itself, where the route forwards it, still does.
_CHECK_PROCESSOR_SECONDS = 0.005
_CHECK_WALL_SECONDS = 0.010

#: The longest description of a schema mismatch a check keeps, for the log.
_MAX_REASON_CHARS = 300

#: How many ``{`` or ``[`` in a reply that is not JSON as a whole are tried as
#: the start of its JSON value, and how many characters the failed tries may
#: read in all. A try reads on until it fails, and its error counts the lines
#: before it, so trying every bracket was quadratic: 8,000 unclosed ``[`` took
#: 1.5 s per check, a reply of 100,000 ``{`` 2.2 s.
_MAX_JSON_STARTS = 64
_MAX_JSON_SCAN_CHARS = 1024 * 1024

_JSON_START = re.compile(r"[{\[]")


@dataclass(frozen=True)
class RequestedFormat:
    """What a request's ``response_format`` asks for.

    ``schema`` is the JSON Schema of a ``json_schema`` request, ``None`` for
    ``json_object`` (any JSON object) or a ``json_schema`` sent without one.
    """

    kind: str
    schema: dict[str, Any] | None = None

    @functools.cached_property
    def _checked_schema_text(self) -> str | None:
        """The schema as canonical JSON text, if replies are held to it.

        None without a schema, or for one longer than
        :data:`MAX_CHECKED_SCHEMA_CHARS`. Computed once per request, which is
        checked up to ``1 + MAX_STRUCTURED_RETRIES`` times.
        """
        if not self.schema:
            return None
        try:
            text = json.dumps(self.schema, sort_keys=True)
        except (TypeError, ValueError, RecursionError):
            return None
        if len(text) > MAX_CHECKED_SCHEMA_CHARS:
            _unchecked(f"schema of {len(text)} characters")
            return None
        return text

    @functools.cached_property
    def _checked_validator(self) -> Any | None:
        """The validator replies are held to (:func:`_validator`), or None.

        Looked up once per request, so a retry does not build it again when
        other requests' schemas have pushed it out of the cache.
        """
        text = self._checked_schema_text
        return None if text is None else _validator(text)


@dataclass
class CheckBudget:
    """The time one request's schema checks have left (:data:`_CHECK_PROCESSOR_SECONDS`).

    :func:`conform_reply` makes one per request and checks every attempt's
    reply out of it.
    """

    processor: float = field(default_factory=lambda: _CHECK_PROCESSOR_SECONDS)
    wall: float = field(default_factory=lambda: _CHECK_WALL_SECONDS)


@dataclass(frozen=True)
class ReplyCheck:
    """The outcome of checking one reply against its requested format.

    ``content`` is the reply to return when ``ok``: the JSON text itself, with
    any code fence or surrounding prose removed, or None to keep the reply as
    it is. ``reason`` says why a reply failed, for the log.
    """

    ok: bool
    content: str | None = None
    reason: str | None = None


def requested_format(params: dict[str, Any]) -> RequestedFormat | None:
    """Return the JSON format a request's params ask for, or None for text."""
    response_format = params.get("response_format")
    if not isinstance(response_format, dict):
        return None
    kind = response_format.get("type")
    if kind not in _JSON_TYPES:
        return None
    schema = None
    if kind == "json_schema":
        spec = response_format.get("json_schema")
        if isinstance(spec, dict) and isinstance(spec.get("schema"), dict):
            schema = spec["schema"]
        elif isinstance(response_format.get("schema"), dict):
            schema = response_format["schema"]
    return RequestedFormat(kind=kind, schema=schema)


def _extract_json(text: str) -> Any:
    """Return the first JSON value in *text*, tolerating fences and prose.

    Raises ``ValueError`` when no JSON value can be found: none is there, it
    is nested too deep to decode, or it is not found within
    :data:`_MAX_JSON_STARTS` tries and :data:`_MAX_JSON_SCAN_CHARS`.
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        # ```json\n{...}\n``` -- drop the fence lines.
        lines = stripped.splitlines()
        if len(lines) >= 2:
            body = lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:]
            stripped = "\n".join(body).strip()
    try:
        return json.loads(stripped)
    except (ValueError, RecursionError):
        pass
    decoder = json.JSONDecoder()
    scanned = 0
    start = _JSON_START.search(stripped)
    for _ in range(_MAX_JSON_STARTS):
        if start is None or scanned > _MAX_JSON_SCAN_CHARS:
            break
        index = start.start()
        try:
            value, _ = decoder.raw_decode(stripped, index)
        except ValueError as exc:
            # A decode error says where it stopped reading.
            scanned += getattr(exc, "pos", len(stripped)) - index + 1
            start = _JSON_START.search(stripped, index + 1)
            continue
        except RecursionError:
            break
        return value
    raise ValueError("no JSON value in the reply")


def check_reply(
    content: Any, wanted: RequestedFormat, budget: CheckBudget | None = None
) -> ReplyCheck:
    """Check one reply's text against the format the request asked for.

    The schema check takes its time out of *budget*, the request's, or out of
    a whole request's time of its own without one.
    """
    if not isinstance(content, str) or not content.strip():
        return ReplyCheck(ok=False, reason="empty reply")
    try:
        value = _extract_json(content)
    except ValueError:
        return ReplyCheck(ok=False, reason="reply is not JSON")
    if wanted.kind == "json_object" and not isinstance(value, dict):
        return ReplyCheck(ok=False, reason="reply is not a JSON object")
    mismatch = _schema_mismatch(value, wanted, budget or CheckBudget(), content)
    if mismatch is not None:
        return ReplyCheck(ok=False, reason=f"reply does not match the schema: {mismatch}")
    if _is_plain_json(content):
        return ReplyCheck(ok=True, content=content)
    # Fenced or wrapped in prose: return just the JSON the caller asked for.
    try:
        unwrapped = _json_text(value)
    except (ValueError, RecursionError):
        return ReplyCheck(ok=True)
    return ReplyCheck(ok=True, content=unwrapped)


def _json_text(value: Any) -> str:
    """Return *value* as JSON text that a response can carry, non-ASCII as it is.

    A string in the reply's JSON can hold a lone surrogate, escaped. Written
    out as it is, it would make text that does not encode as UTF-8, and the
    response would fail to render once the upstream had answered, so such a
    value is written with every character past ASCII escaped instead.
    """
    text = json.dumps(value, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value)
    return text


def _schema_mismatch(
    value: Any, wanted: RequestedFormat, budget: CheckBudget, text: str | None = None
) -> str | None:
    """Describe how *value*, the reply's JSON, misses the requested schema, or return None.

    None as well when the reply cannot be held to the schema: there is none,
    it is too long, invalid or past the limits of :func:`_schema_past_limits`,
    building the check fails, the reply nests deeper than its length allows
    (:func:`_reply_past_depth_limit`), or applying the schema fails or runs
    out of the request's time. None of that makes the reply a miss, so it is
    then held only to being JSON. *text*, the reply's text, sets how deeply it
    may nest; without it, the value's own JSON text does.
    """
    try:
        validator = wanted._checked_validator
    except Exception as exc:
        # Raised from here, it would fail the request after the upstream had
        # answered, and that reply would go unbilled.
        _unchecked(type(exc).__name__)
        return None
    if validator is None:
        return None
    if budget.processor <= 0 or budget.wall <= 0:
        _unchecked("the request's time for schema checks has run out")
        return None
    processor, wall = time.thread_time(), time.monotonic()
    token = _check_deadline.set(
        (
            wall + min(budget.processor, budget.wall),
            processor + budget.processor,
            wall + budget.wall,
        )
    )
    try:
        if reason := _reply_past_depth_limit(value, text):
            raise _Unchecked(reason)
        error = next(iter(validator.iter_errors(value)), None)
    except Exception as exc:
        # The schema is the caller's: whatever applying it does -- run out of
        # time, recurse too deep, point at nothing -- is not the reply's fault.
        # Nor is a reply nested too deep to describe in an error in time.
        _unchecked(str(exc) if isinstance(exc, _Unchecked) else type(exc).__name__)
        return None
    finally:
        _check_deadline.reset(token)
        budget.processor -= time.thread_time() - processor
        budget.wall -= time.monotonic() - wall
    if error is None:
        return None
    message = error.message
    if len(message) > _MAX_REASON_CHARS:
        message = message[: _MAX_REASON_CHARS - 1] + "…"
    return message


def _unchecked(reason: str) -> None:
    """Log why replies are held only to being JSON, not to their schema.

    For each check that stops short of a verdict, but for a schema refused when
    its check is built (:func:`_validator`) only then, not for each reply.
    """
    logger.info(
        "structured_output_unchecked",
        extra={"event": "structured_output_unchecked", "reason": reason},
    )


class _Unchecked(Exception):
    """Applying the schema to a reply stopped before it reached a verdict."""


#: When the reply check in progress has to stop: ``(early, processor, wall)``.
#: ``processor`` is read against ``time.thread_time``, the others against
#: ``time.monotonic``. Before ``early`` neither can have been reached, as a
#: thread takes no more processor time than passes.
_check_deadline: ContextVar[tuple[float, float, float]] = ContextVar(
    "structured_output_check_deadline", default=(math.inf, math.inf, math.inf)
)


def _require_time_left() -> None:
    """Raise ``_Unchecked`` once the reply check in progress has run out of time.

    Until ``early`` neither limit can have been reached, so the processor
    clock, slower to read, is read only after it. It is then read before the
    wall clock and compared first: a step that overran both limits counts
    against the check's own work, not as a wait.
    """
    early, processor, wall = _check_deadline.get()
    if time.monotonic() <= early:
        return
    if time.thread_time() > processor:
        raise _Unchecked("the check ran out of processor time")
    if time.monotonic() > wall:
        raise _Unchecked("the check ran out of time")


def _keywords_while_time_is_left(schema: Any) -> Any:
    """Return a schema object's keywords for jsonschema to apply, while time is left.

    jsonschema asks for them each time it applies a schema object to a part of
    the reply -- every step of a check, an empty subschema included -- so a
    check that runs out of time stops at its next step.

    Raises:
        _Unchecked: The check's time is up.
    """
    _require_time_left()
    return schema.items()


def _not_applied(validator: Any, value: Any, instance: Any, schema: Any) -> Any:
    """A keyword the gateway's check does not apply; see :data:`_KEYWORDS`."""
    return ()


def _additional_properties(validator: Any, value: Any, instance: Any, schema: Any) -> Any:
    """``additionalProperties``, unless ``patternProperties`` decides what is additional.

    jsonschema matches the property names against those regexes to find the
    additional ones, and the gateway does not run them.
    """
    if "patternProperties" in schema:
        return ()
    return _STOCK_KEYWORDS["additionalProperties"](validator, value, instance, schema)


def _unique_items(validator: Any, unique: Any, instance: Any, schema: Any) -> Any:
    """``uniqueItems`` in linear time.

    jsonschema compares every pair of items it cannot sort, objects among
    them: 4,000 objects took 12.6 s. Items are compared by their canonical
    JSON instead, which tells ``1`` from ``1.0`` where jsonschema does not --
    a duplicate missed, never one invented.
    """
    if not unique or not validator.is_type(instance, "array"):
        return
    seen: set[str] = set()
    for item in instance:
        _require_time_left()
        key = json.dumps(item, sort_keys=True, allow_nan=False)
        if key in seen:
            yield ValidationError("the array has non-unique elements")
            return
        seen.add(key)


class _TimedItems(list):
    """A reply's array whose items each check the time as they are read (:func:`_contains`)."""

    def __iter__(self) -> Iterator[Any]:
        for item in super().__iter__():
            _require_time_left()
            yield item


def _contains(validator: Any, contains: Any, instance: Any, schema: Any) -> Any:
    """``contains``, checking the time at each item of the reply.

    jsonschema applies its schema to each item with the keywords it looked up
    once, and ``true``, ``false`` or a schema without keywords has none.
    """
    if isinstance(instance, list):
        instance = _TimedItems(instance)
    return _STOCK_KEYWORDS["contains"](validator, contains, instance, schema)


def _is_schema(value: Any) -> bool:
    return isinstance(value, dict | bool)


def _is_schema_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(map(_is_schema, value))


def _is_schema_map(value: Any) -> bool:
    return isinstance(value, dict) and all(map(_is_schema, value.values()))


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_count(value: Any) -> bool:
    if isinstance(value, float):
        return value.is_integer() and value >= 0
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


#: The shape of each keyword's value in the draft 2020-12 meta-schema. A
#: keyword whose value has another shape makes the schema invalid, which is not
#: the reply's fault: the reply is then held only to being JSON. Checked as
#: each keyword is applied, which costs nothing up front -- jsonschema's
#: ``check_schema`` takes a quarter of a millisecond per subschema (0.25 s for
#: 1,000 properties) -- and a malformed part the reply never reaches does not
#: count. Most other malformed values fail as they are applied, which ends the
#: same way.
_KEYWORD_SHAPES: dict[str, Callable[[Any], bool]] = {
    "$ref": lambda value: isinstance(value, str),
    "$dynamicRef": lambda value: isinstance(value, str),
    "additionalProperties": _is_schema,
    "contains": _is_schema,
    "if": _is_schema,
    "items": _is_schema,
    "not": _is_schema,
    "propertyNames": _is_schema,
    "allOf": _is_schema_list,
    "anyOf": _is_schema_list,
    "oneOf": _is_schema_list,
    "prefixItems": _is_schema_list,
    "properties": _is_schema_map,
    "dependentSchemas": _is_schema_map,
    "dependentRequired": lambda value: (
        isinstance(value, dict) and all(map(_is_string_list, value.values()))
    ),
    "required": _is_string_list,
    "enum": lambda value: isinstance(value, list),
    "type": lambda value: isinstance(value, str) or (bool(value) and _is_string_list(value)),
    "maximum": _is_number,
    "minimum": _is_number,
    "exclusiveMaximum": _is_number,
    "exclusiveMinimum": _is_number,
    "multipleOf": lambda value: _is_number(value) and value > 0,
    "maxItems": _is_count,
    "minItems": _is_count,
    "maxLength": _is_count,
    "minLength": _is_count,
    "maxProperties": _is_count,
    "minProperties": _is_count,
    "uniqueItems": lambda value: isinstance(value, bool),
}


#: Keywords that ``true`` makes pass whatever the reply holds. jsonschema
#: would still apply it to each item or property of the reply, in a loop no
#: time check interrupts.
_PASSED_WHEN_TRUE = frozenset({"items", "propertyNames", "additionalProperties"})


def _applied(name: str, keyword: Callable[..., Any]) -> Callable[..., Any]:
    """Return *keyword* as the gateway applies it: while time is left, to its first error.

    The time is checked at each keyword as well as at each schema object --
    ``contains`` applies the keywords it looked up once to every item of the
    reply -- and at the error a keyword gives (:func:`_error_in_time`). One
    error is all a check needs, where jsonschema would gather a keyword's
    every error inside an ``anyOf`` branch, each describing the reply.
    """
    fits = _KEYWORD_SHAPES.get(name)
    passed_when_true = name in _PASSED_WHEN_TRUE

    def apply(validator: Any, value: Any, instance: Any, schema: Any) -> Any:
        _require_time_left()
        if fits is not None and not fits(value):
            raise _Unchecked(f"the schema's {name!r} is invalid")
        if passed_when_true and value is True:
            return ()
        # map and islice add no frame to the stack, where a generator here
        # would cut by a third how deep a schema's references can nest before
        # the interpreter's recursion limit stops its check.
        errors = keyword(validator, value, instance, schema) or ()
        return islice(map(_error_in_time, errors), 1)

    return apply


def _error_in_time(error: ValidationError) -> ValidationError:
    """Hand on the error a keyword gave, if the check still has time left.

    Building an error can take as long as describing the part of the reply it
    is about, and jsonschema builds those of ``anyOf``, ``oneOf`` and ``not``
    after their sub-checks: a reply that misses the end of a chain of them is
    described at each level on the way back up. With the time checked at each
    error, a check that runs out on the way back stops at its next level, as
    it does on the way down.

    Raises:
        _Unchecked: The check's time is up.
    """
    _require_time_left()
    return error


_STOCK_KEYWORDS = Draft202012Validator.VALIDATORS

#: The keywords the gateway applies: draft 2020-12's, except
#:
#: * ``pattern`` and ``patternProperties``, which would run the caller's
#:   regexes with Python's backtracking ``re`` -- ``^(a+)+$`` against 40
#:   characters takes hours -- and ``additionalProperties`` beside
#:   ``patternProperties``, which depends on them;
#: * ``unevaluatedItems`` and ``unevaluatedProperties``, which jsonschema works
#:   out with list lookups, quadratic in the reply (1.3 s for 20,000 items), and
#:   for properties with those regexes too. They are rare in structured output.
#:
#: ``format`` is an annotation: no format checker is given, so no format,
#: ``regex`` included, is checked.
_KEYWORDS: dict[str, Callable[..., Any]] = {
    name: _applied(name, keyword)
    for name, keyword in {
        **_STOCK_KEYWORDS,
        "pattern": _not_applied,
        "patternProperties": _not_applied,
        "additionalProperties": _additional_properties,
        "contains": _contains,
        "unevaluatedItems": _not_applied,
        "unevaluatedProperties": _not_applied,
        "uniqueItems": _unique_items,
    }.items()
}

_GatewayValidator = create_validator_class(
    meta_schema=Draft202012Validator.META_SCHEMA,
    validators=_KEYWORDS,
    type_checker=Draft202012Validator.TYPE_CHECKER,
    id_of=Draft202012Validator.ID_OF,
    applicable_validators=_keywords_while_time_is_left,
)


#: Limits on the schemas replies are held to, far past what a structured-output
#: schema needs. A schema past one holds its replies only to being JSON. They
#: bound what the time limits cannot interrupt -- one keyword's own loop over
#: its value, one reference looked up -- and the work of building a check, which
#: a caller that sends a new schema text with every request makes the gateway
#: do every time: a few milliseconds for 64 KiB, on top of the request's time
#: for its checks (:func:`_schema_past_limits`).
_MAX_SCHEMA_DEPTH = 64
_MAX_SCHEMA_NODES = 8_192
_MAX_SCHEMA_MEMBERS = 1_000
_MAX_LITERAL_VALUES = 2_048
_MAX_POINTER_SEGMENTS = 32
_MAX_REFERENCE_CHARS = 512

#: Keywords whose schema is not applied: ``$schema`` switches jsonschema to
#: that dialect's own keywords, regexes among them; an ``$id`` below the root,
#: or a dynamic or recursive reference or anchor, makes referencing search the
#: whole schema for what a reference names, at each use. The root's ``$schema``
#: and ``$id`` are dropped instead (:func:`_validator`).
_UNAPPLIED_KEYWORDS = frozenset(
    {"$schema", "$id", "$dynamicRef", "$dynamicAnchor", "$recursiveRef", "$recursiveAnchor"}
)
_LIMITED_KEYWORDS = _UNAPPLIED_KEYWORDS | {"$ref", "anyOf", "oneOf"}
_CONTAINERS = (dict, list)


def _schema_past_limits(schema: Any) -> str | None:
    """Return which limit on the schemas replies are held to *schema* is past, or None.

    One pass over it, without recursion, that reads each object and array once
    and stops at the first limit passed:

    * how deeply they nest, how many there are -- objects, so ``$ref`` too --
      and how many members each has, which bounds a keyword's own loop over
      its value (``type``, ``required``, ``properties``, an ``allOf`` of
      ``true``);
    * how many members the arrays and objects that make up ``enum`` and
      ``const`` values have in all, each compared with a part of the reply: a
      scalar ``const``, compared once, is not counted;
    * a ``$ref`` is ``#`` or a JSON pointer from the root of at most
      :data:`_MAX_POINTER_SEGMENTS` segments and
      :data:`_MAX_REFERENCE_CHARS` characters: referencing's walk down a
      pointer is quadratic in its length, it percent-decodes the pointer at
      each use, and a reference to an anchor searches the whole schema at each
      use;
    * none of :data:`_UNAPPLIED_KEYWORDS`;
    * no ``true`` or ``false`` among the branches of an ``anyOf`` or ``oneOf``:
      jsonschema applies a boolean schema without asking for its keywords, so
      without a time check, and describes the reply at each one that fails.

    Every object counts and every key is read as a keyword, inside ``enum``
    values and as a property's name too, so a schema can be refused for what
    is only data in it: its replies are then held to less than they could be,
    never to more.
    """
    nodes = literals = 0
    stack: list[tuple[Any, int, bool]] = []
    if isinstance(schema, _CONTAINERS):
        stack.append((schema, 1, False))
    while stack:
        node, depth, literal = stack.pop()
        nodes += 1
        if nodes > _MAX_SCHEMA_NODES:
            return f"schema of more than {_MAX_SCHEMA_NODES} objects and arrays"
        if depth > _MAX_SCHEMA_DEPTH:
            return f"schema nested more than {_MAX_SCHEMA_DEPTH} deep"
        if len(node) > _MAX_SCHEMA_MEMBERS:
            return f"schema with an object or array of more than {_MAX_SCHEMA_MEMBERS} members"
        if literal:
            literals += len(node)
            if literals > _MAX_LITERAL_VALUES:
                return (
                    f"schema with more than {_MAX_LITERAL_VALUES} array and object members"
                    " in enum and const"
                )
        depth += 1
        if isinstance(node, list):
            stack += [(item, depth, literal) for item in node if isinstance(item, _CONTAINERS)]
            continue
        for key, value in node.items():
            if key in _LIMITED_KEYWORDS and (reason := _keyword_past_limits(key, value)):
                return reason
            if isinstance(value, _CONTAINERS):
                stack.append((value, depth, literal or key in ("enum", "const")))
    return None


def _keyword_past_limits(key: str, value: Any) -> str | None:
    """Return which limit of :func:`_schema_past_limits` one keyword is past, or None."""
    if key == "$ref":
        # Counted as referencing reads it: percent-decoded, then split. The
        # length first, as decoding a long one takes a while.
        if value == "#" or (
            isinstance(value, str)
            and len(value) <= _MAX_REFERENCE_CHARS
            and value.startswith("#/")
            and unquote(value).count("/") <= _MAX_POINTER_SEGMENTS
        ):
            return None
        return "schema with a $ref that is not a short JSON pointer into it"
    if key in ("anyOf", "oneOf"):
        # A list too long is refused when it is reached, before it is read.
        if (
            isinstance(value, list)
            and len(value) <= _MAX_SCHEMA_MEMBERS
            and any(isinstance(branch, bool) for branch in value)
        ):
            return f"schema with true or false among the branches of {key}"
        return None
    return f"schema with {key}"


#: How deeply a reply's arrays and objects may nest for it to be held to its
#: schema, at most: as for a schema, far past what structured output needs. A
#: long reply may nest less deeply (:func:`_reply_depth_limit`). An error
#: describes the part of the reply it is about with ``repr``, inside the
#: keyword, where no time check can stop it, and CPython's ``repr`` of an
#: array or object copies the ``repr`` of everything in it: what is nested d
#: levels deep is copied d times. Nor is a ``repr`` as short as the JSON text
#: it describes: a character past U+FFFF that is not printable is written
#: ``\U000e0001``, ten characters, and one that is printable makes the whole
#: description four bytes a character. A string of 128,000 such characters,
#: 63 arrays deep, took 70-80 ms to describe once. A reply nested deeper than
#: its length allows is held only to being JSON, as a reply to a schema past
#: the limits is.
_MAX_REPLY_DEPTH = 64

#: How deeply a reply of any length may nest and still be held to its schema,
#: so that a long array of objects is: describing it copies its text twice at
#: most, in time in proportion to its length.
_MIN_REPLY_DEPTH = 2

#: How many bytes the copies that nesting adds to a description of a reply may
#: come to (:func:`_reply_depth_limit`): some 2 ms, at some 0.5 ns a byte.
_MAX_DESCRIPTION_BYTES = 4 * 1024 * 1024

#: How many members of a reply :func:`_reply_past_depth_limit` reads between
#: two time checks: some tenths of a millisecond.
_DEPTH_WALK_BATCH = 1_024
_CONTAINER_TYPES = frozenset(_CONTAINERS)


def _reply_depth_limit(text: str) -> int:
    """How deeply a reply whose text is *text* may nest for it to be held to its schema.

    As deeply as keeps the copies that nesting adds to a description of it
    within :data:`_MAX_DESCRIPTION_BYTES`, each character of the text copied
    once for each level it is nested in at up to :func:`_description_width`
    bytes; but no deeper than :data:`_MAX_REPLY_DEPTH`, and at least
    :data:`_MIN_REPLY_DEPTH` deep. ASCII text may nest 64 levels deep up to
    16 KiB and 8 deep at 128 KiB; text that holds a character past U+FFFF,
    64 deep up to some 1,600 characters and 16 deep at some 6,500.
    """
    room = _MAX_DESCRIPTION_BYTES // max(len(text), 1)
    if room // 4 <= _MIN_REPLY_DEPTH:
        # Four bytes a character, the least width, allow no more: a text this
        # long is not read for its width.
        return _MIN_REPLY_DEPTH
    return max(_MIN_REPLY_DEPTH, min(_MAX_REPLY_DEPTH, room // _description_width(text)))


def _description_width(text: str) -> int:
    r"""How many bytes a character of *text* can take, at most, in a description of the JSON it holds.

    Four characters for one of ASCII text -- ``1e15,`` is described as
    ``1000000000000000.0,`` and a space -- six for one of other text within
    U+FFFF (``\u200b``) and ten past it (``\U000e0001``), at one, two and
    four bytes a character. A ``\u`` escape can make any character, so text
    that holds one counts as past U+FFFF, or as four characters of four bytes
    when it is ASCII.
    """
    escaped = "\\u" in text
    if text.isascii():
        return 16 if escaped else 4
    if escaped or len(text.encode("utf-16-le", "surrogatepass")) > 2 * len(text):
        return 40
    return 12


def _reply_past_depth_limit(value: Any, text: str | None = None) -> str | None:
    """Return why *value*, a reply as ``json`` decodes it, nests too deep to be held to its schema, or None.

    How deeply it may nest depends on *text*, the reply's text
    (:func:`_reply_depth_limit`), or without one on the value's own JSON text.
    A text that holds no more ``[`` and ``{`` in all than that depth holds no
    more arrays and objects, and is not walked. The walk reads one level at a
    time, in C, and drops an empty array or object, which nests no deeper:
    each batch of members it reads between two time checks then comes from at
    most as many arrays and objects. A loop in Python over each array and
    object took 19 ms for 42,000 empty objects, 128 KB, without a time check.

    Its time is the request's: some 100 ns for each array, object and member
    it reads, a few percent of what applying even a simple schema to them
    takes, but most of a check whose schema decides at the reply's first
    item. Two stretches of it have no time check: reading the text before the
    walk, some 1 to 4 ns a character, and letting go of the arrays and objects of
    a level it has read, some 8 ns each. Both take time in proportion to the
    reply's length, of the order of parsing it: under a millisecond for a
    reply of 256 KB, and up to some 8 ms for one of 4 MB, a million arrays
    that took over 80 ms to parse. A caller that passes no *text* adds a
    third, writing the value's JSON text, which can take a few times as long
    as parsing it.

    Raises:
        _Unchecked: The check's time is up.
    """
    if text is None:
        text = json.dumps(value)
    limit = _reply_depth_limit(text)
    if text.count("[") + text.count("{") <= limit:
        return None
    # The arrays and the objects at the depth reached that have members.
    lists = [value] if type(value) is list and value else []
    dicts = [value] if type(value) is dict and value else []
    depth = 1
    while lists or dicts:
        depth += 1
        members = chain(chain.from_iterable(lists), chain.from_iterable(map(dict.values, dicts)))
        lists, dicts = [], []
        while batch := list(islice(members, _DEPTH_WALK_BATCH)):
            _require_time_left()
            types = list(map(type, batch))
            if _CONTAINER_TYPES.isdisjoint(types):
                continue
            if depth > limit:
                return f"reply nested more than {limit} deep for its length"
            lists += filter(None, compress(batch, map(is_, types, repeat(list))))
            dicts += filter(None, compress(batch, map(is_, types, repeat(dict))))
    return None


@functools.lru_cache(maxsize=64)
def _validator(schema_text: str) -> Any | None:
    """Return the gateway's validator for a schema, or None when it holds replies only to JSON.

    Keyed by the schema's JSON text: a batch sends one schema thousands of
    times. The schema's own ``$schema`` and ``$id`` are dropped -- the check
    is draft 2020-12 with the gateway's keywords, and references resolve
    within the schema, from its root -- and a schema past the limits of
    :func:`_schema_past_limits` is not used. A reference never leaves the
    schema: jsonschema would fetch a remote ``$ref`` itself, from wherever it
    points, on the event loop and with no timeout.
    """
    try:
        schema = json.loads(schema_text)
    except RecursionError:
        # Decoded a few calls deeper than it was encoded, so a schema nested
        # near the interpreter's recursion limit can encode and then fail to
        # decode: far past _MAX_SCHEMA_DEPTH either way.
        _unchecked("schema nested too deep to decode")
        return None
    if isinstance(schema, dict):
        schema.pop("$schema", None)
        schema.pop("$id", None)
    reason = _schema_past_limits(schema)
    if reason is not None:
        _unchecked(reason)
        return None
    try:
        resolver = Registry().resolver_with_root(DRAFT202012.create_resource(schema))
        return _GatewayValidator(schema, format_checker=None, _resolver=resolver)
    except Exception as exc:
        _unchecked(type(exc).__name__)
        return None


@functools.lru_cache(maxsize=128)
def _checked_schema_refusal(text: str) -> str | None:
    try:
        schema = json.loads(text)
        Draft202012Validator.check_schema(schema, format_checker=None)
    except (SchemaError, RecursionError, ValueError):
        return "invalid JSON Schema (draft 2020-12)"

    # The meta-schema checks the shape of a $ref, not its destination. Use
    # the same local root as _validator and visit schema positions only:
    # a $ref in an example or const can be ordinary data.
    schema.pop("$schema", None)
    schema.pop("$id", None)
    resolver = Registry().resolver_with_root(DRAFT202012.create_resource(schema))
    pending = [schema]
    targets = []
    seen: set[int] = set()
    while pending or targets:
        # Walk all subschemas covered by check_schema before following refs.
        # An unseen target (e.g. #/custom) needs its own meta-schema check.
        from_ref = not pending
        node = targets.pop() if from_ref else pending.pop()
        if isinstance(node, bool) or id(node) in seen:
            continue
        if not isinstance(node, dict):
            return "schema $ref must resolve to a local schema"
        seen.add(id(node))
        if from_ref:
            try:
                Draft202012Validator.check_schema(node, format_checker=None)
            except (SchemaError, RecursionError, ValueError):
                return "schema $ref must resolve to a valid JSON Schema (draft 2020-12)"
        try:
            if "$ref" in node:
                targets.append(resolver.lookup(node["$ref"]).contents)
            pending.extend(DRAFT202012.subresources_of(node))
        except (Unresolvable, ValueError, TypeError, AttributeError):
            return "schema $ref must resolve to a local schema"
    return None


async def schema_refusal(schema: dict[str, Any]) -> str | None:
    """Explain why a Messages schema cannot be checked, before provider I/O.

    Bound the work before running meta-schema validation off the event loop.
    Chat keeps its existing best-effort policy for unchecked schemas.
    """
    root = {k: v for k, v in schema.items() if k not in ("$id", "$schema")}
    if reason := _schema_past_limits(root):
        return reason
    try:
        text = json.dumps(schema, allow_nan=False)
    except (ValueError, RecursionError):
        return "schema must be finite JSON"
    if len(text) > MAX_CHECKED_SCHEMA_CHARS:
        return f"schema exceeds {MAX_CHECKED_SCHEMA_CHARS} JSON characters"
    return await asyncio.to_thread(_checked_schema_refusal, text)


def _is_plain_json(content: str) -> bool:
    """Whether *content* is exactly one JSON value, whitespace aside."""
    try:
        json.loads(content)
    except (ValueError, RecursionError):
        return False
    return True


def instruction_text(wanted: RequestedFormat) -> str:
    """Return the prompt text that asks the model for the requested format."""
    if wanted.schema is None:
        return "Respond with a single JSON object only, with no other text."
    schema = json.dumps(wanted.schema, ensure_ascii=False, separators=(",", ":"))
    return (
        "Respond with a single JSON value that matches this JSON Schema, "
        f"with no other text:\n{schema}"
    )


def has_instruction(messages: list[dict[str, Any]], wanted: RequestedFormat) -> bool:
    """Whether the last user turn holds the instruction :func:`with_instruction` adds."""
    text = instruction_text(wanted)
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        parts = content if isinstance(content, list) else [content]
        texts = (part.get("text") if isinstance(part, dict) else part for part in parts)
        return any(isinstance(part, str) and text in part for part in texts)
    return False


def with_instruction(
    messages: list[dict[str, Any]], wanted: RequestedFormat
) -> list[dict[str, Any]]:
    """Return *messages* with the format instruction added to the last user turn.

    The instruction goes into the user turn rather than a system message
    because some chat templates refuse a system role or a second system
    message. The caller's list is not modified, and is returned as it is when
    it holds the instruction already: a retry of :func:`conform_reply` that
    reaches an adapter which describes the format itself.
    """
    if has_instruction(messages, wanted):
        return messages
    text = instruction_text(wanted)
    updated = copy.deepcopy(messages)
    for message in reversed(updated):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            # A re-ask already carries the instruction when the adapter
            # also needs to fall back to describing the schema in the prompt.
            if not content.endswith(text):
                message["content"] = f"{content}\n\n{text}"
        elif isinstance(content, list):
            block = {"type": "text", "text": text}
            if not content or content[-1] != block:
                message["content"] = [*content, block]
        else:
            continue
        return updated
    return [*updated, {"role": "user", "content": text}]


def reply_content(response: Any) -> tuple[Any, str | None, bool]:
    """Return ``(content, finish_reason, has_tool_calls)`` of a chat response."""
    if not isinstance(response, dict):
        return None, None, False
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None, None, False
    choice = choices[0]
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    return message.get("content"), choice.get("finish_reason"), bool(message.get("tool_calls"))


def set_reply_content(response: dict[str, Any], content: str) -> None:
    """Replace the first choice's message content in place."""
    response["choices"][0]["message"]["content"] = content


def worth_retrying(response: Any) -> bool:
    """Whether another attempt could produce a conforming reply.

    A reply that called tools is not a format miss. A reply that ran out of
    tokens -- spent on reasoning, or cut off partway through the JSON -- runs
    out the same way next time on the same ``max_tokens``.
    """
    _, finish_reason, has_tool_calls = reply_content(response)
    return not has_tool_calls and finish_reason != "length"


async def conform_reply(
    response: Any,
    wanted: RequestedFormat,
    retry: Callable[[list[dict[str, Any]]], Awaitable[Any]],
    messages: list[dict[str, Any]],
) -> tuple[Any, dict[str, Any]]:
    """Return a reply that matches *wanted* if one can be had, and a log summary.

    *response* is the first attempt's reply. A miss is asked again through
    *retry* -- the same routed call, so another endpoint may answer -- with the
    format spelled out in the prompt, up to ``MAX_STRUCTURED_RETRIES`` times.
    When no attempt conforms, or a retry fails outright, the last reply the
    caller could have been given is returned unchanged: the gateway never
    turns a reply into an error just because it is not the requested shape.
    Every attempt's reply is checked out of one :class:`CheckBudget`.
    """
    attempts = 1
    budget = CheckBudget()
    check = check_reply(reply_content(response)[0], wanted, budget)
    while not check.ok and attempts <= MAX_STRUCTURED_RETRIES and worth_retrying(response):
        logger.info(
            "structured_output_retry",
            extra={"event": "structured_output_retry", "attempt": attempts, "reason": check.reason},
        )
        try:
            candidate = await retry(with_instruction(messages, wanted))
        except Exception as exc:
            logger.info(
                "structured_output_retry_failed",
                extra={"event": "structured_output_retry_failed", "error": type(exc).__name__},
            )
            break
        attempts += 1
        response = candidate
        check = check_reply(reply_content(response)[0], wanted, budget)
    if (
        check.ok
        and check.content is not None
        and isinstance(response, dict)
        and check.content != reply_content(response)[0]
    ):
        set_reply_content(response, check.content)
    summary = {"attempts": attempts, "conforms": check.ok}
    if not check.ok:
        summary["reason"] = check.reason
    return response, summary
