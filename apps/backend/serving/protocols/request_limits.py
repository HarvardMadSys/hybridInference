"""How many elements an inference request body may hold, checked before it is validated.

The body is bounded in bytes (``REQUEST_MAX_BODY_MB``, 32 MiB), but the work
the gateway does on it is per element, and 32 MiB holds about two million
``{"role":"user"}`` messages. Each became a Pydantic model, was dumped back to a
dict and was walked again by every later step, so one such request to an
unknown model held the event loop for 7-16 s before its 404. These limits are
checked on the decoded JSON, before Pydantic sees it; every list's length is
compared before the list is walked, so a check costs no more than the limits
allow, whatever was sent.

The limits are generous, far above what a real client sends, and so each is
alone: a request at all of them at once holds more values than the bound below
admits, while 50,000 one-line messages pass it and are served in 0.3 s of loop
time (measured on the chat route).

* :data:`MAX_MESSAGES`: context windows reach about a million tokens. A
  coding agent's message averages hundreds of tokens (a tool result, a file),
  so a whole million-token session is a few thousand messages, and even a
  minimal tool round trip (a call and an "ok") takes some 40 tokens: 50,000
  messages fit in no context window.
* :data:`MAX_PARTS_PER_MESSAGE` and :data:`MAX_PARTS_PER_REQUEST`: content
  parts (text, images, tool results) and tool calls. A message holds a few, a
  turn after many parallel tool calls a few dozen: 10,000 in one message, and
  100,000 in a request, two per message at the message limit.
* :data:`MAX_TOOLS`: agents send a few dozen tools, MCP-heavy setups a few
  hundred; OpenAI's Chat Completions accepts at most 128.
* :data:`MAX_STOP_SEQUENCES`: OpenAI accepts at most 4.

:data:`MAX_LOGPROB_TOKEN_IDS` is not generous. It is vLLM's own limit on the
token ids whose logprobs a request may ask for
(``vllm.sampling_params.MAX_LOGPROB_TOKEN_IDS``), and vLLM refuses a longer
list, so the gateway refuses it first.

A request over a limit is answered 400, naming the limit, in the surface's own
error shape.

Those counts are taken on the decoded body, and the JSON decoder builds every
value a body holds first, so the body's values are bounded before it is
decoded as well (:data:`MAX_BODY_VALUES`, :func:`body_values_problem`).

That bound takes the arguments of a tool call as one string. They are JSON,
which the conversion to a provider's format decodes, so the values in all of a
request's calls are counted as well, by the same rule and against the same
bound, once the body is decoded. A request over it is answered 413
(:class:`TooManyValues`), as one whose body holds too many values is.

The options of a Chat Completions request are bounded in size, where the
request schema validates them (:class:`serving.schemas.ChatCompletionRequest`).
They steer the request rather than carry its conversation. A request holds them
for as long as it is served, for minutes if it streams, and a route that does
not take one drops it: ``thinking`` and ``reasoning_effort`` travel only to a
route that declares them, ``tool_choice`` only to one that takes tools.
Unbounded, an option a route drops would hold a stream's memory for nothing.

* :data:`MAX_EFFORT_CHARS`: a reasoning level is a short token.
* :data:`MAX_STOP_CHARS`: a stop sequence is a delimiter, a few characters.
* :data:`MAX_OPTION_CHARS`: ``thinking`` and ``tool_choice`` are a mode or a
  small object; a choice of allowed tools names hundreds of tools in this.
* :data:`MAX_RESPONSE_FORMAT_CHARS`: ``response_format`` carries a JSON schema,
  which a route forwards or describes to the model; this holds thousands of
  properties.
"""

from __future__ import annotations

import json
import re
from typing import Any

__all__ = [
    "MAX_BODY_VALUES",
    "MAX_EFFORT_CHARS",
    "MAX_LOGPROB_TOKEN_IDS",
    "MAX_MESSAGES",
    "MAX_OPTION_CHARS",
    "MAX_PARTS_PER_MESSAGE",
    "MAX_PARTS_PER_REQUEST",
    "MAX_RESPONSE_FORMAT_CHARS",
    "MAX_STOP_CHARS",
    "MAX_STOP_SEQUENCES",
    "MAX_TOOLS",
    "VALUES_ADVICE",
    "VALUES_RULE",
    "TooManyValues",
    "body_values_problem",
    "chat_limit_problem",
    "counted_values",
    "json_chars_over",
    "messages_limit_problem",
    "number_chars",
    "responses_limit_problem",
    "text_values",
    "too_many_values",
]

MAX_MESSAGES = 50_000
MAX_PARTS_PER_MESSAGE = 10_000
MAX_PARTS_PER_REQUEST = 100_000
MAX_TOOLS = 2_000
MAX_STOP_SEQUENCES = 64
MAX_LOGPROB_TOKEN_IDS = 128

#: Longest ``reasoning_effort``: as long as the longest level a route's
#: ``reasoning_effort_map`` may hold (``serving.adapters.reasoning_effort``).
MAX_EFFORT_CHARS = 32

#: Longest stop sequence.
MAX_STOP_CHARS = 1_024

#: Characters of JSON that ``thinking`` may take, and ``tool_choice``, as
#: :func:`json_chars_over` counts them.
MAX_OPTION_CHARS = 65_536

#: Characters of JSON that ``response_format`` may take, its schema included.
MAX_RESPONSE_FORMAT_CHARS = 1_048_576

#: How many JSON values a request body may hold, as :func:`counted_values`
#: weighs and counts them on its raw bytes.
MAX_BODY_VALUES = 1_500_000

#: How :func:`counted_values` weighs a body, as a refusal tells it.
VALUES_RULE = (
    "each string counts 2, whatever its text, and outside strings each comma counts 2"
    " and each colon, [ or { 4"
)

#: What the refusal of a body of too many values tells the client to do. Text
#: counts as one string, whatever it holds, so a request reaches the bound only
#: with hundreds of thousands of elements.
VALUES_ADVICE = "Send fewer elements in one request, or structured data as text in a string"

#: What a ``,`` counts for. It starts a list item or an object member, and a
#: number after it is an object of its own (a float, or an int past 256).
_COMMA_WEIGHT = 2

#: What a ``[``, a ``{`` or a ``:`` counts for. Each builds what costs a decoder
#: most: a list or a dict, which the garbage collector tracks, or an object
#: member, whose key is decoded, remembered and inserted.
_CONTAINER_WEIGHT = 4

#: Brackets and braces become colons, so that one count covers all three.
_AS_COLON = bytes.maketrans(b"[{", b"::")
_UNCOUNTED = bytes(sorted(set(range(256)) - set(b',":[{')))

#: The encodings ``json`` detects and reads a body in whose bytes below 0x80
#: are the ASCII characters they look like: only in these can a body's strings
#: be found on its bytes.
_ASCII_ENCODINGS = frozenset({"utf-8", "utf-8-sig"})

#: Bytes of a body counted at a time without its strings' text, which bounds
#: the memory that counting takes besides the body.
_SPLIT_CHUNK = 1 << 20

#: The backslashes at a position, none or more: a chunk that would end in a
#: run of them takes the rest of the run and the byte after it.
_BACKSLASHES = re.compile(rb"\\*")
_BACKSLASH = ord("\\")

#: How JSON text begins that holds more than one value.
_CONTAINER_START = re.compile(r"[ \t\n\r]*[\[{]")


class TooManyValues(str):
    """The refusal of a request whose tool calls hold too many JSON values.

    A route answers it 413, as it does a body of too many values. Every other
    refusal of the functions below is a 400.
    """

    __slots__ = ()


def too_many_values(subject: str, counted: int) -> str:
    """The refusal of *subject* (``Request body``, ``Line 3``) for counting *counted* values.

    *counted* is what :func:`counted_values` returned, which can stop past the
    bound: hence "at least".
    """
    return (
        f"{subject} holds too many JSON values: at least {counted:,}, more than the"
        f" {MAX_BODY_VALUES:,} a request body may hold; {VALUES_RULE}"
    )


def body_values_problem(raw: bytes | bytearray) -> str | None:
    """Describe a body that holds more JSON values than :data:`MAX_BODY_VALUES`, or None.

    The refusal says how they are counted (:data:`VALUES_RULE`) and what to do
    instead (:data:`VALUES_ADVICE`); the count is :func:`counted_values`.
    """
    counted = counted_values(raw)
    if counted is None:
        return None
    return f"{too_many_values('Request body', counted)}. {VALUES_ADVICE}."


def counted_values(raw: bytes | bytearray) -> int | None:
    """How many JSON values *raw* counts as, if more than :data:`MAX_BODY_VALUES`; else None.

    Counted on the raw bytes before anything decodes them, each byte outside
    the body's strings weighed by what it has the decoder build: a ``"``
    counts one, a ``,`` two, and a ``[``, ``{`` or ``:`` four. Each value but a
    container's first follows a comma, each container opens with a bracket and
    each string, key or value, has two quotes, so a number counts at least
    two, a string four, a list or an object six, and an object member eight
    besides its value. A closing bracket is not counted: it closes a container
    already counted.

    The text of a string is not counted: whatever it holds, it decodes into one
    string, about as fast as base64 text, while what is outside the strings
    builds a value for each. The bytes are counted in two passes. The first
    counts them all, text included, in one ``translate``: a body within the
    bound there is within it, and one of at most 375,000 bytes cannot reach it
    and is not counted. A body past it is counted again without its strings'
    text, if it is UTF-8 (``json`` also reads UTF-16 and UTF-32, in whose bytes
    strings cannot be found, so their text counts), a megabyte at a time
    (:func:`_count_outside_strings`), so that it takes no more memory than the
    first, whose ``translate`` takes up to the body's size. It stops once past
    the bound, before splitting a megabyte at each of its quotes, and returns
    that count, a lower bound. For a body that is not valid JSON, the count is
    exact up to its first error, which is as far as a decoder gets.

    Measured on a busy four-core host, the costliest shapes at the bound -- an
    object of distinct keys, lists nested fifty deep -- decode in at most
    0.11 s of CPU, and no body it admits decodes into more than 38 MiB, the
    characters of its strings aside, which the 32 MiB body limit bounds.
    Under that limit alone, lists nested two thousand deep took 2 s and
    770 MiB. The first pass takes 30 to 120 ms on 32 MiB. The second, run
    only on a body past the bound in the first that holds a quote, takes 0.1
    to 0.35 s more, the most on 32 MiB of escaped quotes, which then decode in
    0.15 s; 30 MiB of prompts of source code take 0.23 s more and decode in
    0.15 s.
    Both passes run where the body is then decoded, on the event loop for a
    request body, and take less there than the long numbers below take to
    decode.

    The digits of a number are not counted, since base64 text is full of them:
    numbers of 4,300 digits, the most ``int`` converts, decode in about 1 s
    of CPU per 32 MiB of body.
    """
    if len(raw) * _CONTAINER_WEIGHT <= MAX_BODY_VALUES:
        return None
    counted = raw.translate(_AS_COLON, _UNCOUNTED)
    count = _weigh(counted)
    if count <= MAX_BODY_VALUES:
        return None
    # Without a quote a body has no strings to leave out, and in UTF-16 or
    # UTF-32 they cannot be found on its bytes.
    if b'"' not in counted or json.detect_encoding(raw) not in _ASCII_ENCODINGS:
        return count
    del counted  # as large as the body at most: not held through the second pass
    count = _count_outside_strings(raw)
    return count if count > MAX_BODY_VALUES else None


def _weigh(counted: bytes | bytearray) -> int:
    """What the bytes of a body that :data:`_UNCOUNTED` leaves count for."""
    return (
        len(counted)
        + (_COMMA_WEIGHT - 1) * counted.count(b",")
        + (_CONTAINER_WEIGHT - 1) * counted.count(b":")
    )


def _count_outside_strings(raw: bytes | bytearray) -> int:
    """What a UTF-8 body counts as without its strings' text (:func:`counted_values`).

    Counted a chunk (:data:`_SPLIT_CHUNK`) at a time. In each, escaped
    backslashes are dropped and then escaped quotes, so that a backslash
    before a closing quote is not taken for one that escapes it: a quote is
    then left only where a string opens or closes, and the bytes between each
    such pair are left out. A chunk does not end in a run of backslashes, so
    each escape is read whole. Counting stops once past the bound: a chunk of
    more quotes than the bound has left is not split at each one.
    """
    count = 0
    inside = False
    start, size = 0, len(raw)
    while start < size:
        end = start + _SPLIT_CHUNK
        if end < size and raw[end - 1] == _BACKSLASH:
            run = _BACKSLASHES.match(raw, end)  # matches no backslash as well: never None
            end = (run.end() if run else end) + 1
        text = raw[start:end].replace(b"\\\\", b"").replace(b'\\"', b"")
        count += text.count(b'"')
        if count > MAX_BODY_VALUES:
            return count
        pieces = text.split(b'"')
        outside = b"".join(pieces[1 if inside else 0 :: 2])
        count += _weigh(outside.translate(_AS_COLON, _UNCOUNTED))
        if count > MAX_BODY_VALUES:
            return count
        if len(pieces) % 2 == 0:  # an odd number of quotes: the next chunk starts across one
            inside = not inside
        start = end
    return count


def text_values(text: str) -> int:
    """How many JSON values decoding *text* builds, weighed as :func:`counted_values` weighs a body.

    0 for text that begins neither a list nor an object: a decoder reads one
    value of it at most. Counting stops once past :data:`MAX_BODY_VALUES`, and
    the count is then a lower bound.
    """
    if not _CONTAINER_START.match(text):
        return 0
    return _count_outside_strings(text.encode("utf-8", "surrogatepass"))


def _tool_calls_problem(texts: list[str]) -> TooManyValues | None:
    """Describe tool calls whose JSON *texts* hold more than :data:`MAX_BODY_VALUES` values, or None.

    Texts too short to reach the bound together are not counted.
    """
    if sum(map(len, texts)) * _CONTAINER_WEIGHT <= MAX_BODY_VALUES:
        return None
    count = 0
    for text in texts:
        count += text_values(text)
        if count > MAX_BODY_VALUES:
            subject = "The JSON text of the request's tool calls"
            return TooManyValues(f"{too_many_values(subject, count)}. {VALUES_ADVICE}.")
    return None


def _objects(items: Any) -> list[dict[str, Any]]:
    """The objects in *items*, if that is a list."""
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def json_chars_over(value: Any, limit: int) -> bool:
    """Whether the decoded JSON *value* takes more than *limit* characters as JSON.

    Counted as compact JSON is written, a string by its decoded characters: a
    string's characters and its quotes, a key's with its quotes and colon, two
    brackets for a list or an object, a separator after each value, and four
    characters for a number, ``true``, ``false`` or ``null``, or the digits of
    an integer longer than 64 bits (:func:`number_chars`). The walk keeps
    its own stack, weighs a list by its length before it takes its items, and
    stops once the count passes *limit*: its cost is bounded by *limit*, never
    by the size or the depth of *value*.
    """
    left = limit
    stack = [value]
    while stack:
        node = stack.pop()
        # What each value takes, its separator included.
        if isinstance(node, str):
            left -= len(node) + 3
        elif isinstance(node, dict):
            left -= 3
            for key in node:
                left -= len(key) + 3 if isinstance(key, str) else 7
                if left < 0:
                    return True
            stack.extend(node.values())
        elif isinstance(node, list | tuple):
            left -= 3
            # Each item takes three characters at least, so a list longer
            # than what is left is over before its items are put on the stack.
            if 3 * len(node) > left:
                return True
            stack.extend(node)
        elif isinstance(node, int):
            left -= number_chars(node.bit_length()) + 1
        else:
            left -= 5
        if left < 0:
            return True
    return False


def number_chars(bits: int) -> int:
    """The characters a number of *bits* bits is counted as.

    Four up to 64 bits, which hold the ids, seeds and timestamps a request
    carries. Above that its digits, or one more: worked out from the bits,
    because writing out a long integer costs far more than counting it.
    """
    # log10(2) is just under 0.30103.
    return 4 if bits <= 64 else bits * 30103 // 100_000 + 1


def chat_limit_problem(body: Any) -> str | None:
    """Describe the first count in a Chat Completions body over its limit, or None.

    Counts ``messages``, each message's ``content`` parts and ``tool_calls``,
    ``tools``, ``stop`` and ``logprob_token_ids``, and last the JSON values in
    the arguments of the tool calls. A field of another type is left to
    validation.
    """
    if not isinstance(body, dict):
        return None
    return (
        _length_problem(body.get("messages"), MAX_MESSAGES, "messages")
        or _parts_problem(
            body.get("messages"),
            "messages",
            ("content", "tool_calls"),
            noun="content parts and tool calls",
        )
        or _length_problem(body.get("tools"), MAX_TOOLS, "tools")
        or _length_problem(body.get("stop"), MAX_STOP_SEQUENCES, "stop sequences")
        or _length_problem(
            body.get("logprob_token_ids"), MAX_LOGPROB_TOKEN_IDS, "logprob token ids"
        )
        or _tool_calls_problem(
            [
                arguments
                for message in _objects(body.get("messages"))
                for call in _objects(message.get("tool_calls"))
                if isinstance(function := call.get("function"), dict)
                and isinstance(arguments := function.get("arguments"), str)
            ]
        )
    )


def messages_limit_problem(body: dict[str, Any]) -> str | None:
    """Describe the first count in an Anthropic Messages body over its limit, or None.

    Counts ``messages``, the content blocks of each (with the blocks nested in
    a ``tool_result``), the ``system`` blocks, ``tools`` and
    ``stop_sequences``, and last the JSON values in the input of the
    ``tool_use`` blocks where a client sends it as text.
    """
    system = body.get("system")
    return (
        _length_problem(body.get("messages"), MAX_MESSAGES, "messages")
        or _length_problem(system, MAX_PARTS_PER_MESSAGE, "system blocks")
        or _parts_problem(
            body.get("messages"),
            "messages",
            ("content",),
            noun="content blocks",
            nested=True,
            already=len(system) if isinstance(system, list) else 0,
        )
        or _length_problem(body.get("tools"), MAX_TOOLS, "tools")
        or _length_problem(body.get("stop_sequences"), MAX_STOP_SEQUENCES, "stop sequences")
        or _tool_calls_problem(
            [
                text
                for message in _objects(body.get("messages"))
                for block in _objects(message.get("content"))
                if block.get("type") == "tool_use" and isinstance(text := block.get("input"), str)
            ]
        )
    )


def responses_limit_problem(body: dict[str, Any]) -> str | None:
    """Describe the first count in a Responses body over its limit, or None.

    Counts ``input`` items (each becomes a message, or a tool call), the parts
    of each item's ``content`` or ``output``, and ``tools``. Checked before
    the request is translated, which walks every item; the translated request
    is checked again as a chat request, with any stored conversation it
    continues. The values in its tool calls are counted only then.
    """
    return (
        _length_problem(body.get("input"), MAX_MESSAGES, "input items")
        or _parts_problem(body.get("input"), "input", ("content", "output"), noun="content parts")
        or _length_problem(body.get("tools"), MAX_TOOLS, "tools")
    )


def _length_problem(value: Any, limit: int, what: str) -> str | None:
    if isinstance(value, list) and len(value) > limit:
        return f"Too many {what}: {len(value)}, at most {limit}"
    return None


def _parts_problem(
    items: Any,
    field: str,
    keys: tuple[str, ...],
    *,
    noun: str,
    nested: bool = False,
    already: int = 0,
) -> str | None:
    """Check the parts in each item's *keys* lists, per item and in all.

    *nested* also counts a ``content`` list inside a part (an Anthropic
    ``tool_result``'s blocks). *already* is how many parts the request holds
    outside *items*. Each list's length is added before the list is walked,
    and the walk stops at the first count over its limit.
    """
    if not isinstance(items, list):
        return None
    total = already
    for index, item in enumerate(items):
        count = _item_parts(item, keys, nested=nested) if isinstance(item, dict) else 0
        if count > MAX_PARTS_PER_MESSAGE:
            return f"Too many {noun} in {field}[{index}]: more than {MAX_PARTS_PER_MESSAGE}"
        total += count
        if total > MAX_PARTS_PER_REQUEST:
            return f"Too many {noun}: more than {MAX_PARTS_PER_REQUEST} in all"
    return None


def _item_parts(item: dict[str, Any], keys: tuple[str, ...], *, nested: bool) -> int:
    """How many parts *item* holds, counted up to just past ``MAX_PARTS_PER_MESSAGE``."""
    count = 0
    for key in keys:
        parts = item.get(key)
        if not isinstance(parts, list):
            continue
        count += len(parts)
        if count > MAX_PARTS_PER_MESSAGE:
            return count
        if not nested:
            continue
        for part in parts:
            inner = part.get("content") if isinstance(part, dict) else None
            if isinstance(inner, list):
                count += len(inner)
                if count > MAX_PARTS_PER_MESSAGE:
                    return count
    return count
