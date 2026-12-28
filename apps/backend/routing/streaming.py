"""Streaming helpers shared by routing implementations."""

from __future__ import annotations

import contextlib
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


def has_non_empty_content(chunk: Any) -> bool:
    """Return True if the stream ``chunk`` carries a non-empty delta.

    Structured chunks arrive as dicts (and the terminal sentinel as a string).
    We consider a chunk as having started output
    when delta.content, delta.reasoning_content, delta.reasoning, or
    delta.thinking is a non-empty string **or** delta.tool_calls is a non-empty
    list.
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
        if stripped.startswith(b":") and b"\nevent:" not in stripped and b"\ndata:" not in stripped:
            return False
        if b"event: content_block_delta" in chunk:
            return True
        return not (
            b"event: " in chunk
            and any(
                marker in chunk
                for marker in (
                    b"event: message_start",
                    b"event: ping",
                    b"event: content_block_start",
                    b"event: content_block_stop",
                    b"event: message_delta",
                    b"event: message_stop",
                )
            )
        )
    return True
