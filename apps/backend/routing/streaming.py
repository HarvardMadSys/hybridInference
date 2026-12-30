"""Streaming helpers shared by routing implementations."""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any

from serving.stream import AnnotatedSSEBytes, stream_chunk_size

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
_ANTHROPIC_RECOGNIZED_DATA_TYPES = _ANTHROPIC_NON_CONTENT_EVENTS | frozenset(
    {"content_block_delta"}
)

# Zero-decode JSON-field probes for Anthropic SSE frames so ``has_non_empty_content``
# never performs a second ``json.loads`` on the hot streaming path.
_ANTHROPIC_NON_EMPTY_DELTA_RE = re.compile(r'"(?:text|thinking|partial_json)"\s*:\s*"(?!")')
_ANTHROPIC_NON_EMPTY_START_RE = re.compile(
    r'"type"\s*:\s*"tool_use"|"(?:text|thinking)"\s*:\s*"(?!")'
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

    Returns ``None`` when *chunk* is not valid UTF-8 or carries neither an
    ``event:`` SSE header nor a ``data:`` JSON payload with a recognized
    Anthropic event ``type``, so :func:`has_non_empty_content` stays
    conservative for unknown raw byte streams.
    """
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        return None
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.startswith("\ufeff"):
        normalized = normalized[1:]

    recognized = False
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
        parsed_payload: dict[str, Any] | None = None
        if event_type is not None:
            recognized = True
        elif data_lines:
            data_str = "\n".join(data_lines).strip()
            if data_str.startswith("{") and data_str.endswith("}"):
                try:
                    candidate = json.loads(data_str)
                except (ValueError, RecursionError):
                    candidate = None
                if isinstance(candidate, dict):
                    inferred = candidate.get("type")
                    if isinstance(inferred, str) and inferred in _ANTHROPIC_RECOGNIZED_DATA_TYPES:
                        event_type = inferred
                        parsed_payload = candidate
                        recognized = True
        if event_type is None:
            continue
        if event_type == "content_block_delta":
            if parsed_payload is not None:
                delta = parsed_payload.get("delta")
                if not isinstance(delta, dict):
                    continue
                if any(
                    isinstance(delta.get(k), str) and delta[k]
                    for k in ("text", "thinking", "partial_json")
                ):
                    return True
                continue
            data_str = "\n".join(data_lines).strip()
            if not data_str:
                continue
            if not (data_str.startswith("{") and data_str.endswith("}")):
                return True
            if _ANTHROPIC_NON_EMPTY_DELTA_RE.search(data_str) is not None:
                return True
            continue
        if event_type == "content_block_start":
            if parsed_payload is not None:
                cb = parsed_payload.get("content_block")
                if not isinstance(cb, dict):
                    continue
                if cb.get("type") == "tool_use" or any(
                    isinstance(cb.get(k), str) and cb[k] for k in ("text", "thinking")
                ):
                    return True
                continue
            data_str = "\n".join(data_lines).strip()
            if not data_str:
                continue
            if not (data_str.startswith("{") and data_str.endswith("}")):
                return True
            if _ANTHROPIC_NON_EMPTY_START_RE.search(data_str) is not None:
                return True
            continue
        if event_type in _ANTHROPIC_NON_CONTENT_EVENTS:
            continue
        return True
    return False if recognized else None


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
    if isinstance(chunk, AnnotatedSSEBytes):
        return chunk.has_content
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
        return not all(
            line.strip() in (b"[DONE]", b"data: [DONE]", b"data:[DONE]") or line.startswith(b":")
            for line in non_empty_lines
        )
    return True
