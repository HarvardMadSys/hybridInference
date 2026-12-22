"""Flags for a response that came back as a success but is broken (issue #131).

An upstream can answer 200 with output no client can use: a repetition loop,
garbage characters, nothing at all, or no tool call where the request demanded
one. ``status_code`` says nothing of these, so the ``api_logs`` row names them
in its metadata, from which no response, charge or routing decision is made.
The checks don't judge whether an answer is good.

Computed as the row is written, from at most the last ``_TAIL_CHARS`` characters
of a few texts, so the cost doesn't grow with the response.
"""

from __future__ import annotations

import re
from typing import Any

REPETITIVE_OUTPUT = "repetitive_output"
GARBLED_OUTPUT = "garbled_output"
MISSING_TOOL_CALL = "missing_tool_call"

# A loop is what the output ends in: text repeated back to back at least
# _MIN_REPEATS times, over at least _MIN_LOOP_CHARS characters, so a ruled line,
# a table or a short refrain is not one. A longer unit than _MAX_UNIT_CHARS is
# not looked for.
_MIN_LOOP_CHARS = 1000
_MIN_REPEATS = 8
_MAX_UNIT_CHARS = 2000
_TAIL_CHARS = _MIN_REPEATS * _MAX_UNIT_CHARS

# Garbled: this share of the end of a text, and this many characters of it, are
# replacement characters, lone surrogates or control characters other than
# whitespace and the escape of a terminal color.
_MIN_GARBLED_SHARE = 0.1
_MIN_GARBLED_CHARS = 20
_GARBLED = re.compile(r"[\x00-\x08\x0e-\x1a\x1c-\x1f\x7f-\x9f\ud800-\udfff\ufffd]")

# How many of a response's texts are looked at: its last ones, where a loop is.
_MAX_TEXTS = 8

# How a model ends an answer of its own accord. A response cut short (by its
# token limit, a filter or the client) may have been about to call a tool.
_FINISHED = frozenset({"stop", "tool_calls", "function_call", "end_turn", "tool_use"})

# ``tool_choice`` values that oblige the model to call a tool, in the OpenAI and
# the Anthropic spelling: a mode, or the type of an object.
_FORCING_MODES = frozenset({"required", "any"})
_FORCING_TYPES = frozenset({"function", "custom", "tool", "any"})


def output_metadata(response: Any, *, status_code: int, tool_choice: Any) -> dict[str, Any]:
    """The ``api_logs`` metadata that flags a broken *response*; empty for a sound one.

    ``empty_completion`` is True when a 200 carries no text, reasoning or tool
    call. ``output_flags`` lists what else is wrong with the output. A partial
    response (a client that gave up on a loop) is checked for its text only.
    Reads a chat completion and an Anthropic message; anything else has no flags.
    """
    output = _read_output(response)
    if output is None:
        return {}
    texts, called, finish_reason = output
    metadata: dict[str, Any] = {}
    flags: list[str] = []
    if any(_ends_in_loop(text) for text in texts[-_MAX_TEXTS:]):
        flags.append(REPETITIVE_OUTPUT)
    if any(_is_garbled(text) for text in texts[-_MAX_TEXTS:]):
        flags.append(GARBLED_OUTPUT)
    if status_code == 200 and not called:
        if all(text.isspace() for text in texts):
            metadata["empty_completion"] = True
        # Tools offered and not used are an ordinary answer: only a request that
        # demanded a call can miss one.
        if finish_reason in _FINISHED and _forces_tool_call(tool_choice):
            flags.append(MISSING_TOOL_CALL)
    if flags:
        metadata["output_flags"] = flags
    return metadata


def _read_output(response: Any) -> tuple[list[str], bool, str] | None:
    """``(texts, whether it calls a tool, finish reason)``, or None for another shape."""
    if not isinstance(response, dict):
        return None
    texts: list[Any] = []
    called = False
    choices = response.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict) or isinstance(message.get("content"), list):
            return None
        finish_reason = choices[0].get("finish_reason")
        texts += [message.get("reasoning_content"), message.get("reasoning")]
        texts += [message.get("content"), message.get("refusal")]
        called = bool(message.get("tool_calls") or message.get("function_call"))
        tool_calls = message.get("tool_calls")
        for call in tool_calls if isinstance(tool_calls, list) else []:
            function = call.get("function") if isinstance(call, dict) else None
            if isinstance(function, dict):
                texts.append(function.get("arguments"))
    elif response.get("type") == "message" and isinstance(response.get("content"), list):
        finish_reason = response.get("stop_reason")
        for block in response["content"]:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if isinstance(kind, str) and kind.endswith("tool_use"):
                called = True
                # A string only when the call was cut off or malformed.
                texts.append(block.get("input"))
            else:
                # ``data``: the ciphertext of redacted thinking, output all the same.
                texts += [block.get("thinking"), block.get("text"), block.get("data")]
    else:
        return None
    texts = [text for text in texts if isinstance(text, str) and text]
    return texts, called, finish_reason if isinstance(finish_reason, str) else ""


def _forces_tool_call(tool_choice: Any) -> bool:
    if isinstance(tool_choice, str):
        return tool_choice in _FORCING_MODES
    if not isinstance(tool_choice, dict):
        return False
    kind = tool_choice.get("type")
    if kind == "allowed_tools":
        # The mode is inside on chat completions, beside the type on Responses.
        allowed = tool_choice.get("allowed_tools")
        return (allowed if isinstance(allowed, dict) else tool_choice).get("mode") == "required"
    return isinstance(kind, str) and kind in _FORCING_TYPES


def _ends_in_loop(text: str) -> bool:
    """Whether *text* ends in one unit repeated back to back."""
    # Backwards, so the end comes first: ``find`` stays linear on repetitive
    # text, which ``rfind`` does not.
    tail = text[-_TAIL_CHARS:][::-1]
    shortest, longest = 1, _MIN_LOOP_CHARS // _MIN_REPEATS
    while shortest <= _MAX_UNIT_CHARS:
        # What a loop of any unit this long has in common with itself one unit
        # on. It spans over three such units, so in a loop the first match is a
        # unit of it: a longer one can't hide behind the repeats inside it.
        window = max(_MIN_LOOP_CHARS - longest, (_MIN_REPEATS - 1) * shortest)
        if len(tail) < window + shortest:
            return False
        unit = tail.find(tail[:window], shortest, longest + window)
        if unit > 0:
            run = max(_MIN_LOOP_CHARS, _MIN_REPEATS * unit)
            if len(tail) >= run and tail[unit:run] == tail[: run - unit]:
                return True
        shortest, longest = longest + 1, min(2 * longest, _MAX_UNIT_CHARS)
    return False


def _is_garbled(text: str) -> bool:
    tail = text[-_TAIL_CHARS:]
    count = len(_GARBLED.findall(tail))
    return count >= _MIN_GARBLED_CHARS and count >= _MIN_GARBLED_SHARE * len(tail)
