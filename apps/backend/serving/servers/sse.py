"""Incremental Server-Sent Events (SSE) parser for streaming responses."""

from __future__ import annotations

import codecs
from dataclasses import dataclass

#: The longest frame, in characters, the parser holds while it waits for the
#: blank line that ends it. Generous: one frame can carry a whole tool call
#: (an upstream that buffers a call sends its arguments in one delta), and a
#: model's longest output escaped as JSON fits several times over. What it
#: bounds is an upstream that never ends its frame, which would otherwise keep
#: every byte it sends for as long as the stream stays open.
MAX_FRAME_CHARS = 16 * 1024 * 1024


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


@dataclass
class SSEMessage:
    """Represents a single SSE frame."""

    data: str
    event: str | None = None
    id: str | None = None


class SSEParser:
    """Incremental parser for Server-Sent Events streams."""

    def __init__(self, *, max_frame_chars: int = MAX_FRAME_CHARS) -> None:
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
        # The frame still waiting for its blank line, kept as the pieces it
        # arrived in and joined once, when it ends. Appending each read to one
        # string instead copied the whole frame per read, and searching all of
        # it for the blank line rescanned it per read: quadratic in the frame.
        # Only the new text is searched, plus the one character before it.
        self._pending: list[str] = []
        self._pending_chars = 0
        self._pending_cr: str = ""
        self._max_frame_chars = max_frame_chars

    def feed(self, chunk: bytes) -> list[SSEMessage]:
        """Feed raw bytes and yield complete SSE messages when available.

        Raises:
            SSEFrameTooLarge: The frame being received passed ``max_frame_chars``
                without its closing blank line.
        """
        decoded = self._decoder.decode(chunk, final=False)

        # Providers use CRLF; normalise to LF so frame boundaries are stable.
        # A CRLF delimiter can straddle two chunks (chunk ends '\r', next starts
        # '\n'); hold back a trailing CR so the split pair rejoins and the frame
        # boundary isn't missed. A lone CR is only ever a line terminator in SSE,
        # so mapping it to LF is spec-safe.
        data = self._pending_cr + decoded
        self._pending_cr = ""
        if data.endswith("\r"):
            self._pending_cr = "\r"
            data = data[:-1]
        data = data.replace("\r\n", "\n").replace("\r", "\n")

        messages: list[SSEMessage] = []
        pos = 0
        # The blank line can straddle two reads: the held frame ends with the
        # LF of its last line, and this read starts with the empty line's LF.
        if data.startswith("\n") and self._pending and self._pending[-1].endswith("\n"):
            self._add_frame(self._take_pending()[:-1], messages)
            pos = 1
        while (end := data.find("\n\n", pos)) >= 0:
            self._add_frame(self._take_pending() + data[pos:end], messages)
            pos = end + 2
        if pos < len(data):
            rest = data[pos:]
            self._pending.append(rest)
            self._pending_chars += len(rest)
            if self._pending_chars > self._max_frame_chars:
                raise SSEFrameTooLarge(
                    f"upstream SSE frame exceeded {self._max_frame_chars} characters without ending",
                    messages=messages,
                )
        return messages

    @property
    def has_incomplete_utf8(self) -> bool:
        """Whether the incremental UTF-8 decoder still buffers an incomplete multibyte sequence."""
        buffered, _ = self._decoder.getstate()
        return bool(buffered)

    @property
    def trailing_eol_bytes(self) -> bytes:
        """Return any pending line-ending bytes at the end of the unfinished frame."""
        nl = b"\n" if self._pending and self._pending[-1].endswith("\n") else b""
        cr = b"\r" if self._pending_cr else b""
        return nl + cr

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
        residue = self._take_pending()
        if self._pending_cr:
            # A held-back trailing CR is itself a line terminator (see feed).
            residue += "\n"
        self._pending_cr = ""
        if not residue.strip():
            return []
        message = self._parse_frame(residue)
        return [message] if message.data else []

    def _take_pending(self) -> str:
        """Return the held frame text, joined, and start a new frame."""
        text = "".join(self._pending)
        self._pending = []
        self._pending_chars = 0
        return text

    def _add_frame(self, frame: str, messages: list[SSEMessage]) -> None:
        if frame.strip():
            messages.append(self._parse_frame(frame))

    @staticmethod
    def _parse_frame(frame: str) -> SSEMessage:
        data_lines: list[str] = []
        event: str | None = None
        msg_id: str | None = None

        # Split on LF only: ``feed`` has already turned CR and CRLF into LF, the
        # only line ends SSE knows. ``str.splitlines`` would also break on
        # U+2028, U+2029 and U+0085, which JSON carries raw inside strings, and
        # cut the payload in two.
        for raw_line in frame.split("\n"):
            line = raw_line.rstrip("\r")
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line.startswith("event:"):
                event = line[6:].lstrip()
            elif line.startswith("id:"):
                msg_id = line[3:].lstrip()

        return SSEMessage(data="\n".join(data_lines), event=event, id=msg_id)
