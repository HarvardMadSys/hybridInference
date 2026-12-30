"""Incremental SSE framing and stateless block parsing for Anthropic Messages streams."""

from __future__ import annotations

import re

from serving.servers.sse import MAX_FRAME_CHARS, SSEMessage, SSEParser
from serving.utils.logging import get_logger

logger = get_logger("serving.servers.routers.anthropic_messages")

_SSE_MAX_FRAME_CHARS = MAX_FRAME_CHARS
_SSE_EOL_RE = re.compile(rb"\r\n|\n|\r")
_SSE_BLANK_LINE_SUFFIXES = (b"\n\n", b"\r\n\r\n", b"\r\r", b"\r\n\n", b"\n\r\n", b"\n\r")

__all__ = [
    "_SSE_MAX_FRAME_CHARS",
    "MessagesSSEParser",
    "_MessagesSSEParser",
    "_ends_with_sse_blank_line",
    "_parse_complete_sse_block",
    "_split_complete_sse_events",
    "ends_with_sse_blank_line",
    "parse_complete_sse_block",
    "split_complete_sse_events",
]


def _ends_with_sse_blank_line(data: bytes) -> bool:
    """Return whether *data* ends with an SSE blank-line delimiter."""
    return data.endswith(_SSE_BLANK_LINE_SUFFIXES)


def _split_complete_sse_events(chunk: bytes) -> tuple[list[bytes], bytes]:
    r"""Split a ``WholeEvents`` chunk into complete SSE event blocks and any unclosed tail.

    Consumes ``\r\n`` atomically as one 2-byte line ending (never backtracking
    into ``\r`` + ``\n``) so a single CRLF between ``event:`` and ``data:`` is
    never mistaken for a blank line.
    """
    blocks: list[bytes] = []
    block_start = 0
    prev_eol_end = -1
    for match in _SSE_EOL_RE.finditer(chunk):
        start, end = match.span()
        if start == prev_eol_end:
            blocks.append(chunk[block_start:end])
            block_start = end
        prev_eol_end = end
    return blocks, chunk[block_start:]


class _MessagesSSEParser:
    """Incremental SSE framing for ``/v1/messages`` stream accounting.

    Delegates framing and oversized-frame recovery to the shared linear-time
    :class:`SSEParser` in ``discard`` mode so batched chunks, split CRLF/UTF-8
    sequences and large frames (such as buffered tool-call arguments past
    64 KiB) are parsed cleanly while keeping accounting best-effort.
    """

    __slots__ = ("_max_frame_chars", "_oversized_logged", "_parser")

    def __init__(self, *, max_frame_chars: int = _SSE_MAX_FRAME_CHARS) -> None:
        """Initialize the incremental SSE parser with *max_frame_chars* discard ceiling."""
        self._max_frame_chars = max_frame_chars
        self._oversized_logged = False
        self._parser = SSEParser(
            max_frame_chars=max_frame_chars,
            on_frame_too_large="discard",
        )

    def feed(self, raw: bytes) -> list[tuple[str, str]]:
        """Feed *raw* bytes and return complete ``(event_type, data)`` pairs."""
        messages = self._parser.feed(raw)
        if self._parser.oversized_frames_dropped and not self._oversized_logged:
            self._oversized_logged = True
            logger.warning(
                "Messages SSE accounting frame exceeded %d chars without ending; "
                "dropping oversized partial frame",
                self._max_frame_chars,
            )
        return self._to_events(messages)

    def resolve_trailing_cr(self) -> list[tuple[str, str]]:
        """Resolve a held trailing CR as a line end and return any completed event."""
        return self._to_events(self._parser.resolve_trailing_cr())

    def flush(self) -> list[tuple[str, str]]:
        """Flush any unterminated trailing event on a clean end of body."""
        if self._parser.has_incomplete_utf8:
            # The stream ended mid-multibyte UTF-8 sequence, so the trailing
            # frame on the wire is genuinely truncated and must not be credited
            # or terminated as a complete event.
            self._parser.flush()
            return []
        return self._to_events(self._parser.flush())

    @staticmethod
    def _to_events(messages: list[SSEMessage] | tuple[SSEMessage, ...]) -> list[tuple[str, str]]:
        events: list[tuple[str, str]] = []
        for message in messages:
            data = message.data
            if not data:
                continue
            event_type = message.event.strip() if message.event else ""
            if "\n" in data:
                data = "\n".join(line.strip() for line in data.split("\n"))
            else:
                data = data.rstrip()
            events.append((event_type, data))
        return events


def _parse_complete_sse_block(block: bytes) -> list[tuple[str, str]]:
    """Parse one complete SSE event block statelessly across LF, CRLF, and CR endings."""
    text = block.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    frame = text.rstrip("\n")
    if frame.startswith("\ufeff"):
        frame = frame[1:]
    if not frame or frame.isspace():
        return []
    return _MessagesSSEParser._to_events([SSEParser._parse_normalized_frame(frame)])


MessagesSSEParser = _MessagesSSEParser
ends_with_sse_blank_line = _ends_with_sse_blank_line
split_complete_sse_events = _split_complete_sse_events
parse_complete_sse_block = _parse_complete_sse_block
