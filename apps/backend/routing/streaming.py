"""Streaming helpers shared by routing implementations."""

from __future__ import annotations

import contextlib
import json
from typing import Any

from serving.stream import stream_chunk_size

#: Most a router holds of one stream before that stream's first content.
#:
#: A router that has not yet decided whether a stream is the one it will serve
#: holds what arrives before its first content -- a role delta, keep-alives,
#: empty frames -- because once a frame reaches the client the stream is
#: committed. The hedge race (``routing.routewise.hedging``) and FixedRouter's
#: first-token wait (``FixedRouter._await_first_token``) both stop holding at
#: this many bytes and release what they hold, as if content had arrived: an
#: upstream that streams that much before saying anything is answering, and a
#: buffer without a bound is one an upstream can grow without limit.
PRE_CONTENT_BUFFER_MAX_BYTES = 1_000_000

_ANTHROPIC_NON_CONTENT_EVENTS = frozenset(
    {
        "message_start",
        "ping",
        "content_block_start",
        "content_block_stop",
        "message_delta",
        "message_stop",
        "error",
    }
)


async def close_stream(stream: Any) -> None:
    """Close an async stream that may still be open; a failure to close is not raised.

    A no-op for a stream that already finished. Cancellation still propagates.
    """
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        with contextlib.suppress(Exception):
            await aclose()


def chunk_buffer_size(chunk: Any) -> int:
    """Return how much one held stream chunk counts against the pre-content bound."""
    return stream_chunk_size(chunk)


def _anthropic_sse_has_content(chunk: bytes) -> bool | None:
    """Return whether an Anthropic SSE ``bytes`` chunk carries generated content, or ``None``.

    Returns ``None`` when *chunk* is not valid UTF-8 or carries no ``event:``
    SSE header so :func:`has_non_empty_content` stays conservative for unknown
    raw byte streams.
    """
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        return None
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not any(line.startswith("event:") for line in lines):
        return None

    for block in normalized.split("\n\n"):
        if not block.strip():
            continue
        event_type: str | None = None
        data_lines: list[str] = []
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_type = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if event_type is None:
            continue
        if event_type == "content_block_delta":
            data_str = "\n".join(data_lines)
            if not data_str:
                continue
            try:
                payload = json.loads(data_str)
            except (json.JSONDecodeError, ValueError, RecursionError):
                return True
            if not isinstance(payload, dict):
                continue
            delta = payload.get("delta")
            if isinstance(delta, dict) and any(
                isinstance(delta.get(k), str) and bool(delta[k])
                for k in ("text", "thinking", "partial_json")
            ):
                return True
            continue
        if event_type == "content_block_start":
            data_str = "\n".join(data_lines)
            if not data_str:
                continue
            try:
                payload = json.loads(data_str)
            except (json.JSONDecodeError, ValueError, RecursionError):
                return True
            if not isinstance(payload, dict):
                continue
            cb = payload.get("content_block")
            if isinstance(cb, dict) and (
                cb.get("type") == "tool_use"
                or any(isinstance(cb.get(k), str) and bool(cb[k]) for k in ("text", "thinking"))
            ):
                return True
            continue
        if event_type in _ANTHROPIC_NON_CONTENT_EVENTS:
            continue
        return True
    return False


def has_non_empty_content(chunk: Any) -> bool:
    """Return True if the stream ``chunk`` carries a non-empty delta.

    Structured chunks arrive as dicts (and the terminal sentinel as a string).
    We consider a chunk as having started output
    when delta.content, delta.reasoning_content, delta.reasoning, or
    delta.thinking is a non-empty string **or** delta.tool_calls is a non-empty
    list. For Anthropic SSE ``bytes`` chunks, only a non-empty
    ``content_block_delta`` (text/thinking/partial_json) or a ``tool_use``
    ``content_block_start`` counts as content; framing events and ``error``
    events return ``False``.
    """
    if isinstance(chunk, dict):
        try:
            choices = chunk.get("choices") or []
            if not choices:
                return False
            delta = choices[0].get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                return True
            reasoning = (
                delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
            )
            if isinstance(reasoning, str) and reasoning:
                return True
            tool_calls = delta.get("tool_calls")
            return isinstance(tool_calls, list) and len(tool_calls) > 0
        except Exception:
            # Be conservative and treat as content to avoid missing TTFT altogether
            return True
    if isinstance(chunk, str) and "[DONE]" in chunk:
        return False
    if isinstance(chunk, bytes):
        if b"[DONE]" in chunk:
            return False
        stripped = chunk.strip()
        if not stripped:
            return False
        non_empty_lines = [
            line
            for line in chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
            if line.strip()
        ]
        if non_empty_lines and all(line.startswith(b":") for line in non_empty_lines):
            return False
        anthropic_result = _anthropic_sse_has_content(chunk)
        if anthropic_result is not None:
            return anthropic_result
        return True
    return True
