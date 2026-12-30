"""Anthropic Messages SSE response accumulation and stream usage recovery.

Pure protocol helpers with zero network I/O, zero database access, and zero
routing reservation state.
"""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING, Any

from serving.adapters.anthropic_translator import (
    INPUT_SEED_SINK_KEY,
    OPENAI_USAGE_SINK_KEY,
    openai_usage_record,
)
from serving.adapters.dispatch_watch import (
    NO_FLOOR,
    OutputFloor,
    hidden_reasoning_rate,
)
from serving.protocols.anthropic.token_count import (
    _ESTIMATE_CHAR_CAP,
    _bounded_text_tokens,
    _estimate_request_input_tokens,
)
from serving.stream import StreamText
from serving.utils.logging import get_logger
from serving.utils.token_utils import optional_token_count, with_completion_at_least

if TYPE_CHECKING:
    from serving.adapters.dispatch_watch import DispatchRecord

logger = get_logger("serving.servers.routers.anthropic_messages")

# Upper bound on content blocks in one accumulated Anthropic message. The
# accumulator grows its list to whatever index the upstream names, so without a
# ceiling a single frame carrying index 100000000 -- a buggy provider, or a
# corrupted frame that still parses as JSON -- allocates hundreds of megabytes
# before any surrounding validation can matter. Far above any real message: heavy
# tool use runs to dozens of blocks, not thousands.
_MAX_CONTENT_BLOCKS = 1024

#: Anthropic's counts of a prompt. They are disjoint: what was read from or
#: written to the cache is not in ``input_tokens``.
_PROMPT_COUNTS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

__all__ = [
    "_ESTIMATE_CHAR_CAP",
    "_MAX_CONTENT_BLOCKS",
    "_PROMPT_COUNTS",
    "_Fragments",
    "_accumulated_output_text",
    "_anthropic_prompt_counts",
    "_append_fragment",
    "_apply_sse_payload",
    "_bounded_text_tokens",
    "_estimate_request_input_tokens",
    "_finalize_block",
    "_finalize_response_acc",
    "_hidden_reasoning_floor",
    "_is_content_delta",
    "_is_message_end",
    "_relayed_output",
    "_resolve_stream_usage",
    "_with_reported_usage",
]


def _is_content_delta(event_type: str, payload: Any) -> bool:
    """Return whether one Anthropic SSE event's parsed ``data`` carries generated content.

    The Anthropic-native equivalent of ``routing.streaming.has_non_empty_content``,
    which the chat path uses as its stream success signal: a delta that actually
    produced text, thinking, or tool-call JSON proves the upstream is generating,
    where ``message_start`` and keepalive pings prove only that it answered.
    """
    if event_type != "content_block_delta" or not isinstance(payload, dict):
        return False
    delta = payload.get("delta")
    if not isinstance(delta, dict):
        return False
    return any(delta.get(key) for key in ("text", "thinking", "partial_json"))


def _is_message_end(event_type: str, payload: Any) -> bool:
    """Return whether one Anthropic SSE event's parsed ``data`` says that the message is complete.

    ``message_stop`` does, and so does a stop reason: a compatible server may
    close the body after it.
    """
    if not isinstance(payload, dict):
        return False
    if "message_stop" in (event_type, payload.get("type")):
        return True
    delta = payload.get("delta")
    return isinstance(delta, dict) and bool(delta.get("stop_reason"))


class _Fragments(StreamText):
    """One streamed string field of a block, built up until the block finalizes.

    A block's ``text``, ``thinking`` and ``_partial_json`` arrive one delta at a
    time. Rebuilding the dict item's string per delta copied all of it on every
    token -- quadratic in the block, seconds of event loop for a long answer.
    The field is kept here instead (see :class:`~serving.stream.StreamText`)
    and read once, by :func:`_finalize_block`. A type of its own, so it is
    never mistaken for a value an upstream sent.
    """

    __slots__ = ()


def _append_fragment(block: dict[str, Any], key: str, piece: Any) -> None:
    """Append ``piece`` to the string ``block[key]`` builds, without copying it.

    Raises ``TypeError`` for what adding it to the string raised before -- a
    piece or a starting value that is not a string -- which drops the event.
    """
    if not isinstance(piece, str):
        raise TypeError(f"{key} delta is {type(piece).__name__}, not str")
    current = block.get(key, "")
    if isinstance(current, _Fragments):
        current.append(piece)
    elif isinstance(current, str):
        fragments = _Fragments(current)
        fragments.append(piece)
        block[key] = fragments
    else:
        raise TypeError(f"{key} is {type(current).__name__}, not str")


def _apply_sse_payload(
    acc: dict[str, Any] | None, event_type: str, payload: Any
) -> dict[str, Any] | None:
    """Update *acc* in place with one Anthropic SSE event's parsed ``data``; return it.

    Best-effort: an event of an unexpected shape is ignored, so streaming
    logging never affects the forwarded client stream. String fields are kept in
    :class:`_Fragments` until the block finalizes; read the accumulator through
    :func:`_finalize_response_acc`.
    """
    if event_type in ("ping", "message_stop", "error", ""):
        return acc
    if not isinstance(payload, dict):
        return acc

    try:
        if event_type == "message_start":
            msg = payload.get("message") or {}
            if not isinstance(msg, dict):
                return acc
            return {
                "id": msg.get("id"),
                "type": "message",
                "role": msg.get("role", "assistant"),
                "model": msg.get("model"),
                "content": list(msg.get("content") or []),
                "stop_reason": msg.get("stop_reason"),
                "stop_sequence": msg.get("stop_sequence"),
                "usage": dict(msg.get("usage") or {}),
            }

        if acc is None:
            return acc

        if event_type == "content_block_start":
            idx = payload.get("index")
            block_in = payload.get("content_block")
            if not isinstance(idx, int) or not isinstance(block_in, dict):
                return acc
            if not 0 <= idx < _MAX_CONTENT_BLOCKS:
                logger.warning(
                    f"Dropping content_block_start with out-of-range index {idx} "
                    f"(limit {_MAX_CONTENT_BLOCKS})"
                )
                return acc
            block = dict(block_in)
            if block.get("type") == "text":
                block.setdefault("text", "")
            elif block.get("type") == "tool_use":
                block.setdefault("input", {})
                block["_partial_json"] = ""
            content = acc["content"]
            while len(content) <= idx:
                content.append(None)
            content[idx] = block

        elif event_type == "content_block_delta":
            idx = payload.get("index")
            delta = payload.get("delta") or {}
            if not isinstance(idx, int) or not isinstance(delta, dict):
                return acc
            content = acc["content"]
            if 0 <= idx < len(content) and isinstance(content[idx], dict):
                block = content[idx]
                dtype = delta.get("type")
                if dtype == "text_delta":
                    _append_fragment(block, "text", delta.get("text") or "")
                elif dtype == "input_json_delta":
                    _append_fragment(block, "_partial_json", delta.get("partial_json") or "")
                elif dtype == "thinking_delta":
                    _append_fragment(block, "thinking", delta.get("thinking") or "")

        elif event_type == "content_block_stop":
            idx = payload.get("index")
            if not isinstance(idx, int):
                return acc
            content = acc["content"]
            if 0 <= idx < len(content) and isinstance(content[idx], dict):
                _finalize_block(content[idx])

        elif event_type == "message_delta":
            delta = payload.get("delta") or {}
            if isinstance(delta, dict):
                if "stop_reason" in delta:
                    acc["stop_reason"] = delta["stop_reason"]
                if "stop_sequence" in delta:
                    acc["stop_sequence"] = delta["stop_sequence"]
            extra_usage = payload.get("usage") or {}
            if isinstance(extra_usage, dict):
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                ):
                    count = optional_token_count(extra_usage.get(k))
                    if count or (count == 0 and k not in acc["usage"]):
                        acc["usage"][k] = count
    except Exception:
        # Logging must never disrupt the forwarded stream; drop this event.
        pass

    return acc


def _finalize_block(block: dict[str, Any]) -> None:
    """Read streamed fields, resolve a tool_use block's partial JSON, drop sentinel keys."""
    for key in ("text", "thinking", "_partial_json"):
        value = block.get(key)
        if isinstance(value, _Fragments):
            block[key] = value.text
    if block.get("type") == "tool_use" and "_partial_json" in block:
        raw = block.pop("_partial_json")
        try:
            block["input"] = json.loads(raw) if raw else block.get("input") or {}
        except (json.JSONDecodeError, ValueError, RecursionError):
            if raw:
                block["input"] = raw  # type: ignore[assignment]


def _finalize_response_acc(acc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize the accumulator for persistence: finalize partial blocks, drop sentinels."""
    if not isinstance(acc, dict):
        return acc
    for block in acc.get("content") or []:
        if isinstance(block, dict):
            _finalize_block(block)
    return acc


def _accumulated_output_text(response_acc: dict[str, Any] | None, *, thinking: bool = True) -> str:
    """Concatenate assistant text, thinking and tool calls from the accumulated response."""
    if not isinstance(response_acc, dict):
        return ""
    parts: list[str] = []
    for block in response_acc.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif btype == "thinking" and thinking and isinstance(block.get("thinking"), str):
            parts.append(block["thinking"])
        elif btype == "tool_use":
            name = block.get("name")
            if isinstance(name, str):
                parts.append(name)
            inp = block.get("input")
            if isinstance(inp, str):
                parts.append(inp)
            elif inp:
                with contextlib.suppress(TypeError, ValueError):
                    parts.append(json.dumps(inp, ensure_ascii=False))
    return "".join(parts)


def _relayed_output(response_acc: dict[str, Any] | None) -> bool:
    """Whether the stream relayed anything generated: text, thinking text or a tool call."""
    if not isinstance(response_acc, dict):
        return False
    return any(
        isinstance(block, dict) and block.get("type") == "tool_use"
        for block in response_acc.get("content") or []
    ) or bool(_accumulated_output_text(response_acc))


def _anthropic_prompt_counts(usage: dict[str, Any]) -> dict[str, int]:
    """The prompt's counts in an OpenAI-shaped *usage*, as :data:`_PROMPT_COUNTS`."""
    record = openai_usage_record(usage)
    cache_read = record.get("cache_read_tokens")
    cache_write = record.get("cache_write_tokens")
    counts = {
        "input_tokens": max(0, record["prompt_tokens"] - (cache_read or 0) - (cache_write or 0)),
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
    }
    return {key: count for key, count in counts.items() if count is not None}


def _resolve_stream_usage(
    request_usage: dict[str, Any],
    response_acc: dict[str, Any] | None,
    request_payload: dict[str, Any] | None,
    *,
    output_floor: int = 0,
    withheld_text: str = "",
    reported_prompt: dict[str, Any] | None = None,
    reported_output: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Resolve the usage to log for a streaming request, recovering lost counts."""
    base: dict[str, Any] = {
        "input_tokens": int(request_usage.get("input_tokens", 0) or 0),
        "output_tokens": int(request_usage.get("output_tokens", 0) or 0),
    }
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        value = optional_token_count(request_usage.get(key))
        if value is not None:
            base[key] = value
    openai_usage = request_usage.get(OPENAI_USAGE_SINK_KEY)
    if isinstance(openai_usage, dict):
        base[OPENAI_USAGE_SINK_KEY] = dict(openai_usage)
        return base, False
    if base["input_tokens"] and base["output_tokens"]:
        return base, False

    estimated = False

    seed = request_usage.get(INPUT_SEED_SINK_KEY)
    acc_usage = response_acc.get("usage") if isinstance(response_acc, dict) else None
    # The sink starts with two zeroes. Only an actual usage field can
    # distinguish a measured zero from an absent half of the report.
    prompt_known = bool(base["input_tokens"])
    if isinstance(acc_usage, dict):
        for key in _PROMPT_COUNTS:
            count = optional_token_count(acc_usage.get(key))
            if count is None:
                continue
            if key == "input_tokens":
                if seed is not None and count in (0, seed):
                    continue
                prompt_known = True
            if not base.get(key):
                base[key] = count
    if reported_prompt:
        base.update(_anthropic_prompt_counts(reported_prompt))
        prompt_known = True

    if not prompt_known and not any(base.get(key) for key in _PROMPT_COUNTS):
        est_in = _estimate_request_input_tokens(request_payload)
        if est_in > 0:
            base["input_tokens"] = est_in
            estimated = True

    # message_start.output_tokens is a placeholder. Only message_delta
    # measures final output, including a genuine zero. A translated stream
    # can synthesize that event, so retain its existing recovery path.
    if base["output_tokens"]:
        return base, estimated
    if reported_output is not None and seed is None:
        base["output_tokens"] = reported_output
        return base, estimated

    observed_output = 0
    if isinstance(acc_usage, dict):
        value = acc_usage.get("output_tokens")
        if isinstance(value, int) and value > 0:
            observed_output = value
    est_out = max(
        _bounded_text_tokens(_accumulated_output_text(response_acc) + withheld_text),
        output_floor,
    )
    base["output_tokens"] = max(observed_output, est_out)
    if est_out > observed_output:
        estimated = True

    return base, estimated


def _hidden_reasoning_floor(
    response_acc: dict[str, Any] | None, dispatch: DispatchRecord
) -> OutputFloor:
    """The least output a stream cut off before its usage is billed, when it reasoned out of sight."""
    if not _relayed_output(response_acc):
        return NO_FLOOR
    return dispatch.output_floor(hidden_reasoning_rate())


def _with_reported_usage(
    request_usage: dict[str, Any],
    reported: dict[str, Any] | None,
    response_acc: dict[str, Any] | None,
    *,
    withheld_text: str = "",
) -> tuple[dict[str, Any], bool]:
    """*request_usage*, or the usage an adapter reported mid-stream when it flushed none."""
    if (
        not reported
        or OPENAI_USAGE_SINK_KEY in request_usage
        or request_usage.get("input_tokens")
        or request_usage.get("output_tokens")
    ):
        return request_usage, False
    record = openai_usage_record(reported)
    reasoning_counted = bool(record.get("reasoning_tokens"))
    relayed = _accumulated_output_text(response_acc, thinking=not reasoning_counted)
    if not reasoning_counted:
        relayed += withheld_text
    record, raised = with_completion_at_least(record, _bounded_text_tokens(relayed))
    return {**request_usage, OPENAI_USAGE_SINK_KEY: record}, raised
