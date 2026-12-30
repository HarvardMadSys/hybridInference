"""Leave out of a stored conversation the inline media an earlier request already stored.

A chat client resends its whole conversation on every turn, and an image it was
given once travels along as base64 each time. Text of that kind compresses to
about a third in the database; base64 does not compress at all. So a few
screenshots early in an agent's conversation came to outweigh everything else
``api_logs`` stores: every later turn wrote them again.

The media of the newest turn, everything after the last answer the client sent
back, is new to this request and is stored whole. Media before that answer was
part of the request the answer replied to, whose row holds it. Its data is
replaced by a short marker, which keeps the shape of the message, the media
type, the length, and a fingerprint to look for the original by
(:func:`media_marker`). Text, links to media, and the rest of each part stay as
they were sent, and so does media in an assistant message: a model made it, and
no earlier request need have carried it.

The data of older media is in no row when the earlier turn has none: it never
went through this gateway (an imported history, or examples written as earlier
turns), its request was refused or not logged, or its row was deleted since, by
age or by hand. To compare media across rows, pass the corresponding media
string from each row to :func:`media_marker`, not the whole message.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from serving.utils.messages import MEDIA_PART_TYPES

#: Shorter data than this is left alone: a marker would save next to nothing.
#: It also bounds how many markers a body within the request limits can take.
MIN_OMITTED_CHARS = 8192

#: Parts that hold media or a file: those the gateway routes by, and documents.
_MEDIA_KINDS = MEDIA_PART_TYPES | {"document", "file", "input_file"}

#: The fingerprint reads this many characters at each of this many places, spread
#: evenly from the start of the data to its end, so that its cost does not grow
#: with what was sent.
_FINGERPRINT_SPAN = 1024
_FINGERPRINT_PLACES = 8

#: The keys of a media part that hold bare base64.
_DATA_KEYS = ("data", "file_data")

#: How far a data URL's media type may reach before its comma.
_MAX_PREFIX_CHARS = 256

# len() has at most 19 decimal digits. Match at an offset without copying or
# scanning the rest of a potentially large media string.
_MARKER = re.compile(r"\[omitted: (?:0|[1-9][0-9]{0,18}) chars, [0-9a-f]{16}\]")

#: How deep a part is followed for its data (``source.content[0].source.data``),
#: and a tool result for its parts. No client nests deeper.
_MAX_DEPTH = 6


def media_marker(data: str) -> str:
    """Return the marker for a ``data:`` URL or bare base64, leaving a marker unchanged.

    ``data:image/png;base64,[omitted: 183204 chars, 3f2a9c…]``: the start of a
    data URL up to its comma, the length, and 16 hex digits of a SHA-256 over
    samples of the data. Compare the results for the corresponding media strings
    in each row. Different data of the same length that is alike at every
    sampled place has the same marker too: a match is not proof.
    """
    prefix = ""
    if data.startswith("data:"):
        # If the original comma was missing or too far away, only "data:" was
        # kept. The first comma is then inside the marker, not the URL prefix.
        if _MARKER.fullmatch(data, len("data:")):
            return data
        prefix = data[: data.find(",", 0, _MAX_PREFIX_CHARS) + 1] or "data:"
    if _MARKER.fullmatch(data, len(prefix)):
        return data
    last = max(0, len(data) - _FINGERPRINT_SPAN)
    starts = (last * place // (_FINGERPRINT_PLACES - 1) for place in range(_FINGERPRINT_PLACES))
    sample = "".join(data[start : start + _FINGERPRINT_SPAN] for start in starts)
    digest = hashlib.sha256(sample.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return f"{prefix}[omitted: {len(data)} chars, {digest}]"


def _without_data(node: Any, depth: int) -> tuple[Any, int]:
    """*node*, inside a media part, with its data replaced; and how much was."""
    if depth >= _MAX_DEPTH or not isinstance(node, dict | list):
        return node, 0
    if isinstance(node, dict) and node.get("type") == "text":
        # A document's plain text sits under ``data`` too, and is not media.
        return node, 0
    out = node
    omitted = 0
    for key, value in node.items() if isinstance(node, dict) else enumerate(node):
        if isinstance(value, str):
            if len(value) < MIN_OMITTED_CHARS or not (
                key in _DATA_KEYS or value.startswith("data:")
            ):
                continue
            new, count = media_marker(value), 1
        else:
            new, count = _without_data(value, depth + 1)
        if count:
            if out is node:
                out = node.copy()
            out[key] = new
            omitted += count
    return out, omitted


def _content_without_media(content: Any, depth: int = 0) -> tuple[Any, int]:
    """A message's content with the data of its media parts replaced; and how many."""
    if isinstance(content, dict):
        parts, omitted = _content_without_media([content], depth)
        return (parts[0], omitted) if omitted else (content, 0)
    if depth >= _MAX_DEPTH or not isinstance(content, list):
        return content, 0
    out = content
    omitted = 0
    for index, part in enumerate(content):
        kind = part.get("type") if isinstance(part, dict) else None
        if not isinstance(kind, str):
            continue
        if kind in _MEDIA_KINDS:
            new, count = _without_data(part, 0)
        elif kind == "tool_result":
            held, count = _content_without_media(part.get("content"), depth + 1)
            new = {**part, "content": held} if count else part
        else:
            continue
        if count:
            if out is content:
                out = list(content)
            out[index] = new
            omitted += count
    return out, omitted


def _newest_turn_start(messages: list[Any]) -> int:
    """Index of the first message after the last answer the client sent back.

    An assistant message at the very end is a reply to continue (a prefill), not
    an answer to an earlier request, so the messages before it are still new.
    """

    def is_answer(message: Any) -> bool:
        return isinstance(message, dict) and message.get("role") == "assistant"

    index = len(messages)
    while index and is_answer(messages[index - 1]):
        index -= 1
    while index and not is_answer(messages[index - 1]):
        index -= 1
    return index


def omit_repeated_media(messages: Any) -> tuple[Any, int]:
    """*messages* without the inline media of its earlier turns; and how many were left out.

    Returns *messages* itself when there is nothing to leave out. The caller's
    messages are never modified, and only the changed ones are copied. Reads the
    content parts of the earlier messages, never the text or data in them, so its
    cost follows the number of parts and not their size.
    """
    if not isinstance(messages, list):
        return messages, 0
    out = messages
    omitted = 0
    for index in range(_newest_turn_start(messages)):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") == "assistant":
            continue
        content, count = _content_without_media(message.get("content"))
        if count:
            if out is messages:
                out = list(messages)
            out[index] = {**message, "content": content}
            omitted += count
    return out, omitted
