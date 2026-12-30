"""Incremental Server-Sent Events (SSE) parser for streaming responses."""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass
from typing import Literal

#: The longest frame, in characters, the parser holds while it waits for the
#: blank line that ends it. Generous: one frame can carry a whole tool call
#: (an upstream that buffers a call sends its arguments in one delta), and a
#: model's longest output escaped as JSON fits several times over. What it
#: bounds is an upstream that never ends its frame, which would otherwise keep
#: every byte it sends for as long as the stream stays open.
MAX_FRAME_CHARS = 16 * 1024 * 1024

#: The most bytes :class:`WholeEvents` holds of a body before its first blank
#: line. The first event of a stream is far shorter; what goes on without a
#: blank line is no event stream.
_MAX_OPENING_BYTES = 64 * 1024

_SSE_STANDARD_LINE_RE = re.compile(rb"(?:\A(?:\xef\xbb\xbf)?|[\r\n])(?:event:|data:|id:|retry:|:)")
_SSE_EXT_HEAD_RE = re.compile(rb"\A(?:\xef\xbb\xbf)?[\r\n]*[^\r\n:\s\{\[\"<']{1,1024}:")
_SSE_EXT_LINE_RE = re.compile(rb"(?:\A(?:\xef\xbb\xbf)?|[\r\n])[^\r\n:\s\{\[\"<']{1,1024}:(?!//)")


def _is_sse_opening(buf: bytearray) -> bool:
    """Return whether *buf* opens an SSE stream rather than a raw non-SSE body.

    Once any line begins with a standard SSE field (``event:``, ``data:``,
    ``id:``, ``retry:``) or comment (``:``), unknown sibling extension fields
    of any character set or length never revoke SSE buffering. Also accepts
    opening extension ``field: value`` lines (including a leading ``field://``
    line followed by a non-URL extension field) while preserving 64 KiB
    passthrough for single-line URLs, JSON, HTML, prose, and raw bytes.
    """
    return _SSE_STANDARD_LINE_RE.search(buf) is not None or (
        _SSE_EXT_HEAD_RE.match(buf) is not None and _SSE_EXT_LINE_RE.search(buf) is not None
    )


class SSEFrameTooLarge(ValueError):
    """An upstream frame grew past the parser's limit without ending."""

    def __init__(
        self,
        message: str,
        *,
        messages: list[SSEMessage] | tuple[SSEMessage, ...] = (),
    ) -> None:
        """Record *message* alongside any frames already completed before the overflow."""
        super().__init__(message)
        self.messages: tuple[SSEMessage, ...] = tuple(messages)


@dataclass(slots=True)
class SSEMessage:
    """Represents a single SSE frame."""

    data: str
    event: str | None = None
    id: str | None = None


class SSEParser:
    """Incremental parser for Server-Sent Events streams."""

    __slots__ = (
        "_decoder",
        "_decoder_dirty",
        "_discard_ended_with_nl",
        "_discarding",
        "_max_frame_chars",
        "_on_frame_too_large",
        "_oversized_frames_dropped",
        "_pending",
        "_pending_chars",
        "_pending_cr",
    )

    def __init__(
        self,
        *,
        max_frame_chars: int = MAX_FRAME_CHARS,
        on_frame_too_large: Literal["raise", "discard"] = "raise",
    ) -> None:
        if on_frame_too_large not in ("raise", "discard"):
            raise ValueError(
                f"on_frame_too_large must be 'raise' or 'discard', got {on_frame_too_large!r}"
            )
        # ``errors="replace"``, not the default strict mode: one malformed byte
        # must not cost the whole read. The strict decoder raises for the entire
        # chunk, and the only thing a caller can do with that is drop all 4 KiB
        # of it -- including, when the damage lands in the final read, the
        # stream's terminal frame, which the consumer then reports as a
        # truncated generation. ``final=False`` still *buffers* a multibyte
        # sequence merely split across chunks (that is not an error), so
        # replacement applies only to genuinely invalid bytes, and costs one
        # U+FFFD inside a field instead of every frame in the chunk.
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._decoder_dirty = False
        # The frame still waiting for its blank line, kept as the pieces it
        # arrived in and joined once, when it ends. Appending each read to one
        # string instead copied the whole frame per read, and searching all of
        # it for the blank line rescanned it per read: quadratic in the frame.
        # Only the new text is searched, plus the one character before it.
        self._pending: list[str] = []
        self._pending_chars = 0
        self._pending_cr: str = ""
        self._max_frame_chars = max_frame_chars
        self._on_frame_too_large = on_frame_too_large
        self._discarding = False
        self._discard_ended_with_nl = False
        self._oversized_frames_dropped = 0

    def feed(self, chunk: bytes) -> list[SSEMessage]:
        """Feed raw bytes and yield complete SSE messages when available.

        Raises:
            SSEFrameTooLarge: In ``raise`` mode (the default), the frame being
                received passed ``max_frame_chars`` without its closing blank
                line. In ``discard`` mode the partial frame is dropped and
                parsing resumes after the next blank line.
        """
        if not self._decoder_dirty:
            try:
                decoded = chunk.decode("utf-8")
            except UnicodeDecodeError:
                decoded = self._decoder.decode(chunk, final=False)
                self._decoder_dirty = bool(self._decoder.getstate()[0])
        else:
            decoded = self._decoder.decode(chunk, final=False)
            self._decoder_dirty = bool(self._decoder.getstate()[0])

        # Providers use CRLF; normalise to LF so frame boundaries are stable.
        # A CRLF delimiter can straddle two chunks (chunk ends '\r', next starts
        # '\n'); hold back a trailing CR so the split pair rejoins and the frame
        # boundary isn't missed. A lone CR is only ever a line terminator in SSE,
        # so mapping it to LF is spec-safe.
        if self._pending_cr:
            data = self._pending_cr + decoded
            self._pending_cr = ""
        else:
            data = decoded
        if "\r" in data:
            if data.endswith("\r"):
                self._pending_cr = "\r"
                data = data[:-1]
            if "\r" in data:
                data = data.replace("\r\n", "\n").replace("\r", "\n")

        messages: list[SSEMessage] = []
        if not data:
            return messages

        pos = 0
        if self._discarding:
            if self._discard_ended_with_nl and data[0] == "\n":
                self._discarding = False
                self._discard_ended_with_nl = False
                pos = 1
            else:
                end = data.find("\n\n")
                if end < 0:
                    self._discard_ended_with_nl = data[-1] == "\n"
                    return messages
                self._discarding = False
                self._discard_ended_with_nl = False
                pos = end + 2

        # The blank line can straddle two reads: the held frame ends with the
        # LF of its last line, and this read starts with the empty line's LF.
        if self._pending:
            if data[0] == "\n" and self._pending[-1][-1] == "\n":
                self._add_frame(self._take_pending()[:-1], messages)
                pos = 1
            else:
                end = data.find("\n\n", pos)
                if end < 0:
                    return self._append_pending(data, messages)
                self._add_frame(self._take_pending() + data[pos:end], messages)
                pos = end + 2

        while (end := data.find("\n\n", pos)) >= 0:
            self._add_frame(data[pos:end], messages)
            pos = end + 2
        if pos < len(data):
            return self._append_pending(data[pos:], messages)
        return messages

    @property
    def unfinished(self) -> str:
        """The first characters, at most 64, of the frame still waiting for its blank line."""
        start = ""
        for piece in self._pending:
            start += piece[:64]
            if len(start) >= 64:
                break
        return start[:64]

    @property
    def has_incomplete_utf8(self) -> bool:
        """Whether the incremental UTF-8 decoder still buffers an incomplete multibyte sequence."""
        if self._decoder_dirty:
            return True
        buffered, _ = self._decoder.getstate()
        return bool(buffered)

    @property
    def oversized_frames_dropped(self) -> int:
        """Number of unterminated frames discarded in ``discard`` mode."""
        return self._oversized_frames_dropped

    def resolve_trailing_cr(self) -> list[SSEMessage]:
        r"""Resolve a held trailing CR as a line end and emit a completed frame if any.

        ``feed`` holds a final ``\r`` in case the next chunk opens with ``\n``
        to form CRLF. When the stream aborts right after a bare-CR blank line
        (``\r\r``) or LF+CR blank line (``\n\r``), that trailing ``\r``
        completed the event before the error. Resolving it returns that
        completed event while leaving genuinely incomplete frames unemitted.
        """
        if not self._pending_cr:
            return []
        self._pending_cr = ""
        if self._discarding:
            if self._discard_ended_with_nl:
                self._discarding = False
                self._discard_ended_with_nl = False
            else:
                self._discard_ended_with_nl = True
            return []
        messages: list[SSEMessage] = []
        if self._pending and self._pending[-1].endswith("\n"):
            self._add_frame(self._take_pending()[:-1], messages)
            return messages
        return self._append_pending("\n", messages)

    def flush(self) -> list[SSEMessage]:
        """Return the frame the end of the body left unterminated.

        SSE delimits frames with a blank line, so ``feed`` cannot know a frame is
        complete until it sees one. An upstream that closes the body straight
        after its last frame -- ``data: [DONE]`` with a single trailing newline,
        or a final chunk carrying ``finish_reason`` -- leaves that frame in the
        buffer, and dropping it loses the stream's only terminal signal: the
        consumer then reports a generation that finished as truncated. At end of
        body there is nothing left to wait for, so the residue is a whole frame
        by definition.

        Call this only on a *clean* end of body. On an aborted read the residue
        is a genuinely partial frame, and emitting it would dress a real
        truncation up as a complete answer.

        Bytes still held by the incremental decoder are an incomplete multibyte
        sequence -- a truncated body, nothing to recover -- and are dropped.
        Returns at most one message, and nothing for a residue carrying no
        ``data:`` payload (a trailing ``id:``/``event:``/comment line): that is
        metadata, not a frame a consumer can act on. Idempotent -- a second call
        returns nothing.
        """
        if self._discarding:
            self._discarding = False
            self._discard_ended_with_nl = False
            self._pending_cr = ""
            self._decoder.reset()
            self._decoder_dirty = False
            return []
        residue = self._take_pending() if self._pending else ""
        if self._pending_cr:
            # A held-back trailing CR is itself a line terminator (see feed).
            residue += "\n"
        self._pending_cr = ""
        self._decoder.reset()
        self._decoder_dirty = False
        if not residue or residue.isspace():
            return []
        message = self._parse_normalized_frame(residue)
        return [message] if message.data else []

    def _append_pending(self, rest: str, messages: list[SSEMessage]) -> list[SSEMessage]:
        self._pending_chars += len(rest)
        if self._pending_chars > self._max_frame_chars:
            if self._on_frame_too_large == "discard":
                self._oversized_frames_dropped += 1
                self._pending.clear()
                self._pending_chars = 0
                self._discarding = True
                self._discard_ended_with_nl = rest[-1] == "\n"
                return messages
            self._pending.append(rest)
            raise SSEFrameTooLarge(
                f"upstream SSE frame exceeded {self._max_frame_chars} characters without ending",
                messages=messages,
            )
        self._pending.append(rest)
        return messages

    def _take_pending(self) -> str:
        """Return the held frame text, joined, and start a new frame."""
        text = self._pending[0] if len(self._pending) == 1 else "".join(self._pending)
        self._pending.clear()
        self._pending_chars = 0
        return text

    def _add_frame(self, frame: str, messages: list[SSEMessage]) -> None:
        if frame and not frame.isspace():
            messages.append(self._parse_normalized_frame(frame))

    @staticmethod
    def _parse_normalized_frame(frame: str) -> SSEMessage:
        """Parse an LF-normalized frame without allocating temporary lists on common shapes."""
        nl = frame.find("\n")
        if nl < 0:
            if frame.startswith("data:"):
                return SSEMessage(data=frame[5:].lstrip())
            if frame.startswith("event:"):
                return SSEMessage(data="", event=frame[6:].lstrip())
            if frame.startswith("id:"):
                return SSEMessage(data="", id=frame[3:].lstrip())
            return SSEMessage(data="")

        if (
            frame.startswith("event:")
            and frame.startswith("data:", nl + 1)
            and frame.find("\n", nl + 1) < 0
        ):
            return SSEMessage(data=frame[nl + 6 :].lstrip(), event=frame[6:nl].lstrip())

        data_first: str | None = None
        data_lines: list[str] | None = None
        event: str | None = None
        msg_id: str | None = None

        # Split on LF only: ``feed`` has already turned CR and CRLF into LF, the
        # only line ends SSE knows. ``str.splitlines`` would also break on
        # U+2028, U+2029 and U+0085, which JSON carries raw inside strings, and
        # cut the payload in two.
        for line in frame.split("\n"):
            if not line or line[0] == ":":
                continue
            if line.startswith("data:"):
                value = line[5:].lstrip()
                if data_first is None:
                    data_first = value
                elif data_lines is None:
                    data_lines = [data_first, value]
                else:
                    data_lines.append(value)
            elif line.startswith("event:"):
                event = line[6:].lstrip()
            elif line.startswith("id:"):
                msg_id = line[3:].lstrip()

        if data_lines is not None:
            data = "\n".join(data_lines)
        elif data_first is not None:
            data = data_first
        else:
            data = ""
        return SSEMessage(data=data, event=event, id=msg_id)


class WholeEvents:
    """Hand an SSE byte stream on in whole events, every byte as it came.

    For a relay that also sends events of its own, which must not land inside
    one of the upstream's. An event ends with a blank line, in every form that
    :class:`SSEParser` reads.

    A body that opens without a blank line, or an event longer than
    :data:`MAX_FRAME_CHARS`, is not held to its end: until the next blank line
    its bytes are handed on as they come.
    """

    __slots__ = ("_held", "_limit", "_sent")

    def __init__(self, *, opening_limit: int = _MAX_OPENING_BYTES) -> None:
        # Grows in place: an event in many reads is not copied on each of them.
        self._held = bytearray()
        self._limit = opening_limit
        # How much of what is held has been handed on already.
        self._sent = 0

    @property
    def in_passthrough(self) -> bool:
        """Whether the buffer passed its limit and is handing bytes on as they come."""
        return self._limit == 0

    def feed(self, chunk: bytes) -> bytes:
        """Return what has come up to the last blank line, and hold the rest."""
        held = self._held
        # A blank line is two line ends in a row, which two reads may share.
        start = max(0, len(held) - 2)
        held += chunk
        # A CR that comes last may be the first half of a CRLF.
        stop = len(held) - held.endswith(b"\r")
        blank = max(held.rfind(ends, start, stop) for ends in (b"\n\n", b"\n\r", b"\r\r"))
        if blank >= 0:
            end = blank + 2
            if held[end - 1 : end + 1] == b"\r\n":
                end += 1
            self._limit = MAX_FRAME_CHARS
        elif len(held) > self._limit:
            if 0 < self._limit < MAX_FRAME_CHARS and _is_sse_opening(held):
                self._limit = MAX_FRAME_CHARS
                if len(held) <= self._limit:
                    return b""
            end = len(held)
            self._limit = 0
        else:
            return b""
        whole = bytes(held[self._sent : end])
        # Past the limit the last two bytes stay, for a blank line that they begin.
        self._sent = 0 if self._limit else 2
        del held[: end - self._sent]
        return whole

    def take_completed_cr(self) -> bytes:
        """If buffered bytes end at a CR-terminated blank line, return and clear them."""
        if (
            self._limit
            and len(self._held) - self._sent >= 2
            and self._held.endswith((b"\r\r", b"\n\r"))
        ):
            return self.flush_complete()
        return b""

    def flush_complete(self) -> bytes:
        """Return buffered complete events without trailing-CR holdback, dropping partial tail."""
        held = self._held
        if not held:
            return b""
        blank = max(held.rfind(ends) for ends in (b"\n\n", b"\n\r", b"\r\r"))
        if blank >= 0:
            end = blank + 2
            if held[end - 1 : end + 1] == b"\r\n":
                end += 1
            ready = bytes(held[self._sent : end]) if end > self._sent else b""
        else:
            ready = b""
        self._held.clear()
        self._sent = 0
        return ready

    def flush(self) -> bytes:
        """Return what is still held, as it came."""
        rest = bytes(self._held[self._sent :])
        self._held.clear()
        self._sent = 0
        return rest
