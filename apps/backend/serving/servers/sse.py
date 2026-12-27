"""Incremental Server-Sent Events (SSE) parser for streaming responses."""

from __future__ import annotations

import codecs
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

    def _normalize_chunk(self, chunk: bytes) -> str:
        decoded = self._decoder.decode(chunk, final=False)
        if not chunk.isascii() or self._decoder_dirty:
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
        return data

    def feed(self, chunk: bytes) -> list[SSEMessage]:
        """Feed raw bytes and yield complete SSE messages when available.

        Raises:
            SSEFrameTooLarge: In ``raise`` mode (the default), the frame being
                received passed ``max_frame_chars`` without its closing blank
                line. In ``discard`` mode the partial frame is dropped and
                parsing resumes after the next blank line.
        """
        data = self._normalize_chunk(chunk)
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

    def feed_data(self, chunk: bytes) -> list[str]:
        """Feed raw bytes and return non-empty ``data`` payloads without allocating ``SSEMessage``."""
        if not chunk:
            return []
        if (
            not self._pending
            and not self._pending_cr
            and not self._discarding
            and not self._decoder_dirty
            and chunk.startswith(b"data: {")
            and chunk.endswith(b"\n\n")
            and len(chunk) - 2 <= self._max_frame_chars
            and chunk.find(b"\n", 7, len(chunk) - 2) < 0
            and b"\r" not in chunk
        ):
            if chunk.isascii():
                return [chunk[6:-2].decode("ascii")]
            try:
                return [chunk[6:-2].decode("utf-8")]
            except UnicodeDecodeError:
                pass
        data = self._normalize_chunk(chunk)
        payloads: list[str] = []
        if not data:
            return payloads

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
                    return payloads
                self._discarding = False
                self._discard_ended_with_nl = False
                pos = end + 2

        if self._pending:
            if data[0] == "\n" and self._pending[-1][-1] == "\n":
                self._add_data_frame(self._take_pending()[:-1], payloads)
                pos = 1
            else:
                end = data.find("\n\n", pos)
                if end < 0:
                    self._append_pending_data(data, payloads)
                    return payloads
                self._add_data_frame(self._take_pending() + data[pos:end], payloads)
                pos = end + 2

        while (end := data.find("\n\n", pos)) >= 0:
            self._add_data_frame(data[pos:end], payloads)
            pos = end + 2
        if pos < len(data):
            self._append_pending_data(data[pos:], payloads)
        return payloads

    def flush_data(self) -> list[str]:
        """Flush an unterminated trailing frame at clean EOF, returning non-empty ``data``."""
        if self._discarding:
            self._discarding = False
            self._discard_ended_with_nl = False
            self._pending_cr = ""
            self._decoder.reset()
            self._decoder_dirty = False
            return []
        residue = self._take_pending() if self._pending else ""
        if self._pending_cr:
            residue += "\n"
        self._pending_cr = ""
        self._decoder.reset()
        self._decoder_dirty = False
        if not residue or residue.isspace():
            return []
        payload = self._extract_normalized_data(residue)
        return [payload] if payload else []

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
        buffered, _ = self._decoder.getstate()
        return bool(buffered)

    @property
    def oversized_frames_dropped(self) -> int:
        """Number of unterminated frames discarded in ``discard`` mode."""
        return self._oversized_frames_dropped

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

    def _append_pending_data(self, rest: str, payloads: list[str]) -> None:
        self._pending_chars += len(rest)
        if self._pending_chars > self._max_frame_chars:
            if self._on_frame_too_large == "discard":
                self._oversized_frames_dropped += 1
                self._pending.clear()
                self._pending_chars = 0
                self._discarding = True
                self._discard_ended_with_nl = rest[-1] == "\n"
                return
            self._pending.append(rest)
            raise SSEFrameTooLarge(
                f"upstream SSE frame exceeded {self._max_frame_chars} characters without ending",
                messages=[SSEMessage(data=p) for p in payloads],
            )
        self._pending.append(rest)

    def _add_frame(self, frame: str, messages: list[SSEMessage]) -> None:
        if frame and not frame.isspace():
            messages.append(self._parse_normalized_frame(frame))

    def _add_data_frame(self, frame: str, payloads: list[str]) -> None:
        if frame:
            payload = self._extract_normalized_data(frame)
            if payload:
                payloads.append(payload)

    @staticmethod
    def _extract_normalized_data(frame: str) -> str:
        """Extract the ``data`` payload of an LF-normalized frame without allocating ``SSEMessage``."""
        nl = frame.find("\n")
        if nl < 0:
            if frame.startswith("data:"):
                if len(frame) > 6 and frame[5] == " " and frame[6] == "{":
                    return frame[6:]
                return frame[5:].lstrip()
            return ""
        if (
            frame.startswith("event:")
            and frame.startswith("data:", nl + 1)
            and frame.find("\n", nl + 1) < 0
        ):
            start = nl + 6
            if len(frame) > start + 1 and frame[start] == " " and frame[start + 1] == "{":
                return frame[start + 1 :]
            return frame[start:].lstrip()
        data_first: str | None = None
        data_lines: list[str] | None = None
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
        if data_lines is not None:
            return "\n".join(data_lines)
        return data_first if data_first is not None else ""

    @staticmethod
    def _parse_normalized_frame(frame: str) -> SSEMessage:
        """Parse an LF-normalized frame without allocating temporary lists on common shapes."""
        nl = frame.find("\n")
        if nl < 0:
            if frame.startswith("data:"):
                if len(frame) > 6 and frame[5] == " " and frame[6] == "{":
                    return SSEMessage(data=frame[6:])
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

    def __init__(self) -> None:
        # Grows in place: an event in many reads is not copied on each of them.
        self._held = bytearray()
        self._limit = _MAX_OPENING_BYTES
        # How much of what is held has been handed on already.
        self._sent = 0

    def feed(self, chunk: bytes) -> bytes:
        """Return what has come up to the last blank line, and hold the rest."""
        held = self._held
        if not held and not self._sent and type(chunk) is bytes and chunk.endswith(b"\n\n"):
            self._limit = MAX_FRAME_CHARS
            return chunk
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
            end = len(held)
            self._limit = 0
        else:
            return b""
        whole = bytes(held[self._sent : end])
        # Past the limit the last two bytes stay, for a blank line that they begin.
        self._sent = 0 if self._limit else 2
        del held[: end - self._sent]
        return whole

    def flush(self) -> bytes:
        """Return what is still held, as it came."""
        rest = bytes(self._held[self._sent :])
        self._held.clear()
        self._sent = 0
        return rest
