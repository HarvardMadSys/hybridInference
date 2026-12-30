"""Shared format translation between OpenAI Chat Completions and Anthropic Messages API.

Extracted from ClaudeAdapter (claude.py) so that both the Vertex AI adapter
and the Claude subscription adapter can share identical translation logic.

Three categories:
  - Request:   OpenAI messages/tools → Claude messages/tools
  - Response:  Claude response → OpenAI-compatible dict
  - Streaming: Claude SSE events → OpenAI-compatible deltas
"""

from __future__ import annotations

import base64
import json
import time
from contextlib import suppress
from io import StringIO
from typing import TYPE_CHECKING, Any

import aiohttp

from serving.http import mask_sent_keys
from serving.protocols.structured_output import (
    has_instruction,
    instruction_text,
    requested_format,
)
from serving.stream import StreamChunk, done_sentinel
from serving.utils.token_utils import optional_token_count
from serving.utils.tokens import INLINE_ESTIMATE_MAX_CHARS, estimate_text_tokens

from .anthropic_translator import _normalize_tool_input
from .base import (
    ModelConfig,
    UsageInfo,
    converts_client_body,
    estimate_request_prompt_tokens,
)
from .dispatch_watch import report_first_token, report_hidden_reasoning, report_usage

if TYPE_CHECKING:
    from collections.abc import Mapping

# ---------------------------------------------------------------------------
# Image constants
# ---------------------------------------------------------------------------

SUPPORTED_IMAGE_TYPES = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
}

MIME_TYPE_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/jpeg": "image/jpeg",
    "image/png": "image/png",
    "image/gif": "image/gif",
    "image/webp": "image/webp",
}

# ---------------------------------------------------------------------------
# Request translation
# ---------------------------------------------------------------------------


def convert_content_block(block: dict[str, Any] | str) -> dict[str, Any]:
    """Convert a single content block from OpenAI format to Claude format."""
    if isinstance(block, str):
        return {"type": "text", "text": block}

    if not isinstance(block, dict):
        return {"type": "text", "text": str(block)}

    block_type = block.get("type")

    if block_type == "text":
        return {"type": "text", "text": block.get("text", "")}

    if block_type == "image_url":
        image_url_obj = block.get("image_url", {})
        url = image_url_obj if isinstance(image_url_obj, str) else image_url_obj.get("url", "")

        if not url:
            return {"type": "text", "text": "[Invalid image: no URL provided]"}

        if url.startswith("data:"):
            return parse_data_url(url)
        else:
            return {
                "type": "image",
                "source": {"type": "url", "url": url},
            }

    if "text" in block:
        return {"type": "text", "text": block["text"]}

    with suppress(Exception):
        return {"type": "text", "text": json.dumps(block)}
    return {"type": "text", "text": str(block)}


def parse_data_url(data_url: str) -> dict[str, Any]:
    """Parse a data URL and convert to Claude image format.

    RFC 2397: data:[<mediatype>][;base64],<data>
    """
    comma_idx = data_url.find(",")
    if comma_idx == -1 or not data_url.startswith("data:"):
        return {"type": "text", "text": "[Invalid data URL format]"}

    metadata = data_url[5:comma_idx]
    raw_data = data_url[comma_idx + 1 :]

    is_base64 = ";base64" in metadata.lower()
    media_type = metadata.split(";")[0].strip() if ";" in metadata else metadata.strip()

    if not media_type:
        media_type = "image/jpeg"

    normalized_media_type = media_type.lower().strip()
    if normalized_media_type in MIME_TYPE_ALIASES:
        media_type = MIME_TYPE_ALIASES[normalized_media_type]
    elif normalized_media_type in SUPPORTED_IMAGE_TYPES:
        media_type = normalized_media_type
    else:
        return {"type": "text", "text": f"[Unsupported image type: {media_type}]"}

    if is_base64:
        base64_data = raw_data
    else:
        try:
            from urllib.parse import unquote_to_bytes

            decoded_bytes = unquote_to_bytes(raw_data)
            base64_data = base64.b64encode(decoded_bytes).decode("ascii")
        except Exception:
            return {"type": "text", "text": "[Failed to decode non-base64 data URL]"}

    return {
        "type": "image",
        "source": {"type": "base64", "media_type": media_type, "data": base64_data},
    }


def convert_content_blocks(content: str | list[Any] | Any) -> list[dict[str, Any]]:
    """Convert content from OpenAI format to Claude content block list."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}]

    if isinstance(content, list):
        return [convert_content_block(item) for item in content]

    if content is None:
        return []

    with suppress(Exception):
        return [{"type": "text", "text": json.dumps(content)}]
    return [{"type": "text", "text": str(content)}]


@converts_client_body
def extract_system(messages: list[dict[str, Any]]) -> str | None:
    """Extract system text from input messages if present."""
    parts: list[str] = []
    for msg in messages:
        if msg.get("role") != "system":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                else:
                    with suppress(Exception):
                        parts.append(json.dumps(block))
        elif content is not None:
            with suppress(Exception):
                parts.append(json.dumps(content))
    joined = "\n\n".join([p for p in parts if p])
    return joined if joined else None


def _input_schema(parameters: Any) -> dict[str, Any]:
    """Return a tool's ``input_schema``, which Anthropic requires to be an object schema.

    OpenAI lets a function without arguments leave ``parameters`` out.
    """
    if not parameters:
        return {"type": "object", "properties": {}}
    if isinstance(parameters, dict) and "type" not in parameters:
        return {"type": "object", **parameters}
    return parameters


@converts_client_body
def convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert OpenAI tool format to Claude tool format."""
    claude_tools = []
    for tool in tools:
        if tool.get("type") == "function":
            func = tool.get("function", {})
            if func.get("name"):
                claude_tools.append(
                    {
                        "name": func.get("name"),
                        "description": func.get("description", ""),
                        "input_schema": _input_schema(func.get("parameters")),
                    }
                )
    return claude_tools


@converts_client_body
def convert_tool_choice(tool_choice: str | dict[str, Any] | None, payload: dict[str, Any]) -> None:
    """Convert OpenAI tool_choice to Claude format, mutating payload in place.

    Keep tool declarations when ``tool_choice`` is ``"none"``: prior tool-use
    history may still refer to them.
    """
    if isinstance(tool_choice, str):
        if tool_choice == "auto":
            pass  # default
        elif tool_choice in ("required", "any"):
            payload["tool_choice"] = {"type": "any"}
        elif tool_choice == "none":
            payload["tool_choice"] = {"type": "none"}
    elif isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        func_name = tool_choice.get("function", {}).get("name")
        if func_name:
            payload["tool_choice"] = {"type": "tool", "name": func_name}


def convert_stop(stop: str | list[str]) -> list[str]:
    """Return OpenAI's ``stop`` as Claude's ``stop_sequences``, which is always a list."""
    return [stop] if isinstance(stop, str) else stop


def chat_fields(
    config: ModelConfig,
    messages: list[dict[str, Any]],
    params: dict[str, Any],
    validated: dict[str, Any],
) -> dict[str, Any]:
    """Return what an OpenAI chat request sets in a Messages body beside its messages.

    Chat and stream, direct and through Vertex, all send these fields. Each
    caller adds the converted messages and what its own API wants beside them
    (the model, the API version, ``stream``). *messages* are the client's own,
    before remote media is fetched: a system message's picture is sent as its
    link, not as its data. *validated* is ``validate_params(params)``.
    """
    fields: dict[str, Any] = {
        "max_tokens": validated.get("max_tokens", config.max_output_length),
    }
    system = params.get("system") or extract_system(messages)
    # Not forwarded, so the model is told the shape in the prompt instead.
    wanted = requested_format(params)
    if wanted is not None and not has_instruction(messages, wanted):
        instruction = instruction_text(wanted)
        if isinstance(system, list):
            system = [*system, {"type": "text", "text": instruction}]
        else:
            system = f"{system}\n\n{instruction}" if system else instruction
    if system:
        fields["system"] = system
    for key in ("temperature", "top_p"):
        if key in validated:
            fields[key] = validated[key]
    # top_k is never emitted by validate_params -- read the raw params
    # (same as openai_compat's supported-params passthrough).
    if "top_k" in params and "top_k" in config.supported_params:
        fields["top_k"] = params["top_k"]
    if "stop" in validated:
        fields["stop_sequences"] = convert_stop(validated["stop"])

    tools = convert_tools(params["tools"]) if params.get("tools") and config.supports_tools else []
    if tools:
        fields["tools"] = tools
        convert_tool_choice(params.get("tool_choice"), fields)
        if params.get("parallel_tool_calls") is False:
            choice = fields.setdefault("tool_choice", {"type": "auto"})
            if choice["type"] != "none":
                choice["disable_parallel_tool_use"] = True
    return fields


@converts_client_body
def convert_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert OpenAI-format messages to Claude format.

    Handles:
    - System message filtering (extracted separately)
    - Alternating user/assistant roles
    - Tool_use / tool_result ordering
    - Content block conversion (text, images, tool results)
    """
    # Phase 1: Convert all messages to Claude format
    raw_converted: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")

        if role == "system":
            continue

        if role == "user":
            content_blocks = convert_content_blocks(content)
            raw_converted.append({"role": "user", "content": content_blocks, "_type": "user"})

        elif role == "assistant":
            text_blocks: list[dict[str, Any]] = []
            tool_use_blocks: list[dict[str, Any]] = []

            if isinstance(content, str) and content.strip():
                text_blocks.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for b in content:
                    text_blocks.append(convert_content_block(b))
            elif content:
                with suppress(Exception):
                    text_blocks.append({"type": "text", "text": json.dumps(content)})

            tool_calls = msg.get("tool_calls")
            tool_use_ids: list[str] = []
            if isinstance(tool_calls, list) and tool_calls:
                for tc in tool_calls:
                    func = (tc or {}).get("function", {})
                    name = func.get("name")
                    tool_id = tc.get("id")
                    tool_use_blocks.append(
                        {
                            "type": "tool_use",
                            "id": tool_id,
                            "name": name,
                            "input": _normalize_tool_input(func.get("arguments")),
                        }
                    )
                    if tool_id:
                        tool_use_ids.append(tool_id)

            blocks = text_blocks + tool_use_blocks
            if blocks:
                raw_converted.append(
                    {
                        "role": "assistant",
                        "content": blocks,
                        "_type": "assistant",
                        "_tool_use_ids": tool_use_ids,
                    }
                )

        elif role == "tool":
            tool_use_id = msg.get("tool_call_id") or msg.get("id")
            tool_result_block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "is_error": False,
            }
            if isinstance(content, str):
                result_blocks = [{"type": "text", "text": content}]
            elif isinstance(content, list):
                result_blocks = [convert_content_block(item) for item in content]
            else:
                result_blocks = [{"type": "text", "text": json.dumps(content or "")}]
            # Anthropic rejects a blank text block, and a result may have no content.
            result_blocks = [
                b for b in result_blocks if b["type"] != "text" or str(b["text"] or "").strip()
            ]
            if result_blocks:
                tool_result_block["content"] = result_blocks

            raw_converted.append(
                {
                    "role": "user",
                    "content": [tool_result_block],
                    "_type": "tool_result",
                    "_tool_use_id": tool_use_id,
                }
            )

    # Phase 2: Build tool_result map for reordering
    tool_result_map: dict[str, dict[str, Any]] = {}
    for msg in raw_converted:
        if msg.get("_type") == "tool_result":
            tool_use_id = msg.get("_tool_use_id")
            if tool_use_id:
                tool_result_map[tool_use_id] = msg

    # Phase 3: Build final message list with correct ordering
    converted: list[dict[str, Any]] = []
    pending_tool_use_ids: list[str] = []
    used_tool_result_ids: set[str] = set()

    for msg in raw_converted:
        msg_type = msg.get("_type")
        role = msg["role"]
        content = msg["content"]

        if msg_type == "tool_result":
            tool_use_id = msg.get("_tool_use_id")
            if tool_use_id in used_tool_result_ids:
                continue
            if converted and converted[-1]["role"] == "user":
                converted[-1]["content"].extend(content)
            else:
                converted.append({"role": "user", "content": list(content)})
            used_tool_result_ids.add(tool_use_id)
            continue

        if role == "assistant":
            tool_use_ids = msg.get("_tool_use_ids", [])

            if converted and converted[-1]["role"] == "assistant":
                converted[-1]["content"].extend(content)
                pending_tool_use_ids.extend(tool_use_ids)
            else:
                if pending_tool_use_ids:
                    tool_result_blocks = []
                    for tid in pending_tool_use_ids:
                        if tid in tool_result_map and tid not in used_tool_result_ids:
                            result_msg = tool_result_map[tid]
                            tool_result_blocks.extend(result_msg["content"])
                            used_tool_result_ids.add(tid)
                    if tool_result_blocks:
                        if converted and converted[-1]["role"] == "user":
                            converted[-1]["content"].extend(tool_result_blocks)
                        else:
                            converted.append({"role": "user", "content": tool_result_blocks})
                    pending_tool_use_ids.clear()

                converted.append({"role": "assistant", "content": list(content)})
                pending_tool_use_ids.extend(tool_use_ids)

        elif role == "user":
            if pending_tool_use_ids:
                tool_result_blocks = []
                for tid in pending_tool_use_ids:
                    if tid in tool_result_map and tid not in used_tool_result_ids:
                        result_msg = tool_result_map[tid]
                        tool_result_blocks.extend(result_msg["content"])
                        used_tool_result_ids.add(tid)
                if tool_result_blocks:
                    if converted and converted[-1]["role"] == "user":
                        converted[-1]["content"].extend(tool_result_blocks)
                        converted[-1]["content"].extend(content)
                    else:
                        converted.append(
                            {"role": "user", "content": tool_result_blocks + list(content)}
                        )
                    pending_tool_use_ids.clear()
                else:
                    pending_tool_use_ids.clear()
                    if converted and converted[-1]["role"] == "user":
                        converted[-1]["content"].extend(content)
                    else:
                        converted.append({"role": "user", "content": list(content)})
            else:
                if converted and converted[-1]["role"] == "user":
                    converted[-1]["content"].extend(content)
                else:
                    converted.append({"role": "user", "content": list(content)})

    # Handle remaining pending tool_results
    if pending_tool_use_ids:
        tool_result_blocks = []
        for tid in pending_tool_use_ids:
            if tid in tool_result_map and tid not in used_tool_result_ids:
                result_msg = tool_result_map[tid]
                tool_result_blocks.extend(result_msg["content"])
                used_tool_result_ids.add(tid)
        if tool_result_blocks:
            if converted and converted[-1]["role"] == "user":
                converted[-1]["content"].extend(tool_result_blocks)
            else:
                converted.append({"role": "user", "content": tool_result_blocks})

    # Text before tool calls, also in an assistant message merged from several.
    # Once, at the end: at each merge it would copy every block merged so far.
    for msg in converted:
        if msg["role"] == "assistant":
            msg["content"].sort(key=lambda block: block["type"] == "tool_use")

    return converted


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def parse_response_content(
    content_blocks: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]] | None]:
    """Parse Claude content blocks into text and OpenAI-format tool_calls.

    Returns:
        (text_content, tool_calls_or_none)
    """
    text = ""
    tool_calls: list[dict[str, Any]] | None = None
    tool_index = 0

    for block in content_blocks:
        if block.get("type") == "text":
            text += block.get("text", "")
        elif block.get("type") == "tool_use":
            if tool_calls is None:
                tool_calls = []
            tool_calls.append(
                {
                    "index": tool_index,
                    "id": block.get("id"),
                    "type": "function",
                    "function": {
                        "name": block.get("name"),
                        "arguments": json.dumps(block.get("input", {})),
                    },
                }
            )
            tool_index += 1

    return text, tool_calls


def parse_usage(usage_data: dict[str, Any] | None) -> UsageInfo:
    """Parse Claude usage dict into UsageInfo with cache token separation."""
    usage_data = usage_data or {}
    input_tokens = int(usage_data.get("input_tokens", 0) or 0)
    cache_read = int(usage_data.get("cache_read_input_tokens", 0) or 0)
    cache_write = int(usage_data.get("cache_creation_input_tokens", 0) or 0)
    output_tokens = int(usage_data.get("output_tokens", 0) or 0)
    thinking_tokens = int(usage_data.get("thinking_tokens", 0) or 0)

    # Anthropic's input_tokens, cache_read_input_tokens, and cache_creation_input_tokens
    # are disjoint. Use the cache-inclusive (OpenAI-style) total here so storage and
    # cost calculation see a consistent prompt_tokens semantic across providers.
    prompt_tokens = input_tokens + cache_read + cache_write
    return UsageInfo(
        prompt_tokens=prompt_tokens,
        completion_tokens=output_tokens,
        total_tokens=prompt_tokens + output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reasoning_tokens=thinking_tokens,
        cache_read_reported=usage_data.get("cache_read_input_tokens") is not None,
        reasoning_reported=usage_data.get("thinking_tokens") is not None,
    )


def estimate_usage(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, output: str
) -> UsageInfo:
    """Estimate the usage of an answer whose upstream reported none."""
    prompt_tokens = estimate_request_prompt_tokens(messages, tools)
    completion_tokens = estimate_text_tokens(output)
    return UsageInfo(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )


def reply_usage(
    reply: dict[str, Any], messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None
) -> UsageInfo:
    """Return a whole reply's usage: what it reports, or an estimate if that is nothing."""
    if reply.get("usage"):
        return parse_usage(reply["usage"])
    output = "".join(
        (block.get("name") or "") + json.dumps(block.get("input") or {})
        if block.get("type") == "tool_use"
        else block.get("text") or block.get("thinking") or ""
        for block in reply.get("content") or []
    )
    return estimate_usage(messages, tools, output)


def map_stop_reason(claude_stop_reason: str) -> str:
    """Map Claude stop_reason to OpenAI finish_reason."""
    mapping = {
        "end_turn": "stop",
        "max_tokens": "length",
        "stop_sequence": "stop",
        "tool_use": "tool_calls",
        "refusal": "content_filter",
        "model_context_window_exceeded": "length",
    }
    return mapping.get(claude_stop_reason, "stop")


# ---------------------------------------------------------------------------
# Streaming helpers
# ---------------------------------------------------------------------------


class ToolCallAccumulator:
    """State machine for accumulating streaming tool_use blocks.

    Usage::

        acc = ToolCallAccumulator()
        # on content_block_start with type=tool_use:
        acc.start_tool(tool_id, tool_name)
        # on content_block_delta with type=input_json_delta:
        acc.accumulate_json(partial_json)
        # on content_block_stop:
        acc.finish_tool()
        # on message_stop or when done:
        tool_calls = acc.get_completed(finish_reason)
    """

    def __init__(self) -> None:
        self._current_tool: dict[str, Any] | None = None
        # The current tool's argument fragments, joined once when it finishes:
        # appending each to one string copied all of it per fragment, quadratic
        # in the size of a call (an agent writing a file sends thousands).
        self._input_pieces: list[str] = []
        self._current_index: int = 0
        self._completed: list[dict[str, Any]] = []

    def start_tool(self, tool_id: str, tool_name: str) -> None:
        """Begin accumulating a new tool_use block."""
        self._current_tool = {
            "index": self._current_index,
            "id": tool_id,
            "type": "function",
            "function": {"name": tool_name, "arguments": ""},
        }
        self._input_pieces = []

    def accumulate_json(self, partial_json: str) -> None:
        """Append a partial JSON fragment to the current tool's arguments."""
        if not isinstance(partial_json, str):
            # What appending it to the argument string raised, here, as before.
            raise TypeError(f"partial_json is {type(partial_json).__name__}, not str")
        self._input_pieces.append(partial_json)

    def finish_tool(self) -> None:
        """Finalize the current tool_use block and move to completed list."""
        if self._current_tool is not None:
            self._current_tool["function"]["arguments"] = "".join(self._input_pieces)
            self._completed.append(self._current_tool)
            self._current_tool = None
            self._input_pieces = []
            self._current_index += 1

    @property
    def has_active_tool(self) -> bool:
        """Return True if a tool call is currently being accumulated."""
        return self._current_tool is not None

    def get_completed(self, finish_reason: str | None = None) -> list[dict[str, Any]]:
        """Return all completed tool calls (may be empty).

        A call without arguments streams no JSON and gets ``"{}"``, as in a
        non-streamed answer. The exception is the last call of an answer that
        ``finish_reason`` says was cut off: its arguments may be missing rather
        than absent, so they stay empty and do not parse.
        """
        cut_off = finish_reason in ("length", "content_filter")
        for call in self._completed[:-1] if cut_off else self._completed:
            call["function"]["arguments"] = call["function"]["arguments"] or "{}"
        return self._completed


def is_output_event(event: dict[str, Any]) -> bool:
    """Return whether a Claude SSE event carries generated content.

    A content block starting, or a delta to one: text, thinking, or a tool call's
    JSON. The first such event is the model starting to answer, whatever the
    adapter then does with it -- :func:`handle_stream_event` keeps tool-use JSON
    until the message ends and drops thinking, so neither reaches the router
    until later, if at all.
    """
    return event.get("type") in ("content_block_start", "content_block_delta")


def _event_usage(usage: Any) -> dict[str, Any]:
    """Return the :class:`StreamEventResult` counts in one event's ``usage``.

    ``message_start`` and ``message_delta`` are read alike: the counts in a
    delta are cumulative, and some Anthropic-compatible servers know the
    prompt's size only by then. Keep a missing input or output count distinct
    from an explicit zero.
    """
    if not isinstance(usage, dict):
        return {}
    cache_read = optional_token_count(usage.get("cache_read_input_tokens"))
    return {
        "input_tokens": optional_token_count(usage.get("input_tokens")),
        "output_tokens": optional_token_count(usage.get("output_tokens")),
        "cache_read_tokens": cache_read or 0,
        "cache_write_tokens": optional_token_count(usage.get("cache_creation_input_tokens")) or 0,
        "cache_read_reported": cache_read is not None,
    }


def handle_stream_event(
    event: dict[str, Any],
    accumulator: ToolCallAccumulator,
    headers: Mapping[str, str] | None = None,
) -> StreamEventResult:
    """Dispatch a single Claude SSE event and return typed result.

    Returns a StreamEventResult with the relevant delta populated. An ``error``
    event raises :func:`stream_error`, without the key that *headers*, those of
    the request, carried.

    The chat stream leaves out ``thinking`` and ``redacted_thinking`` blocks,
    whose text is empty or a summary. The start of one sets
    ``hidden_reasoning``, for the adapter to report with the ``max_tokens`` it
    sent (``dispatch_watch.report_hidden_reasoning``): the upstream bills that
    thinking as output but counts it only when the message ends, so a stream
    cut off before then is billed for the output the request let it generate,
    or what the time it ran allows when less
    (``dispatch_watch.DispatchRecord.output_floor``), rather than for the text
    it relayed.
    """
    event_type = event.get("type")

    if event_type == "message_start":
        return StreamEventResult(**_event_usage(event.get("message", {}).get("usage")))

    if event_type == "content_block_start":
        block = event.get("content_block", {})
        if block.get("type") == "tool_use":
            accumulator.start_tool(
                tool_id=block.get("id", ""),
                tool_name=block.get("name", ""),
            )
        elif block.get("type") in ("thinking", "redacted_thinking"):
            return StreamEventResult(hidden_reasoning=True)
        return StreamEventResult()

    if event_type == "content_block_delta":
        delta = event.get("delta", {})
        delta_type = delta.get("type")

        if delta_type == "text_delta":
            return StreamEventResult(text_delta=delta.get("text", ""))

        if delta_type == "input_json_delta":
            accumulator.accumulate_json(delta.get("partial_json", ""))
            return StreamEventResult()

        return StreamEventResult()

    if event_type == "content_block_stop":
        if accumulator.has_active_tool:
            accumulator.finish_tool()
        return StreamEventResult()

    if event_type == "message_delta":
        stop_reason = event.get("delta", {}).get("stop_reason")
        finish_reason = map_stop_reason(stop_reason) if stop_reason else None
        return StreamEventResult(**_event_usage(event.get("usage")), finish_reason=finish_reason)

    if event_type == "message_stop":
        return StreamEventResult(is_done=True)

    if event_type == "error":
        raise stream_error(event.get("error"), headers)

    return StreamEventResult()


#: The status Anthropic answers each error type with before a stream starts.
#: Inside a stream the 200 is already sent, so the ``error`` event's type is
#: all that says which it was.
_ERROR_TYPE_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "overloaded_error": 529,
}


def stream_error(error: Any, headers: Mapping[str, str] | None = None) -> Exception:
    """Return the exception for an ``error`` event a Messages stream ended with.

    Skipped as an unknown event, it let the stream end as though complete
    (``finish_reason: "stop"``): a cut-off answer passed off as finished, a
    partial tool call dropped, nothing for the router to fall back from. An
    ``UpstreamStreamError`` carries the status the type stands for, so the
    circuit breaker classifies it as it would the same refusal before the
    stream began; an unknown type is a 502. Its text leaves out the key that
    the request's *headers* carried.
    """
    from .openai_compat import UpstreamStreamError

    error_type = error.get("type") if isinstance(error, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    status = _ERROR_TYPE_STATUS.get(error_type, 502) if isinstance(error_type, str) else 502
    text = message.strip() if isinstance(message, str) and message.strip() else None
    text = mask_sent_keys(text or "Upstream reported an error mid-stream", headers)
    return UpstreamStreamError(text, status)


class StreamEventResult:
    """Result from processing a single Claude SSE event.

    ``hidden_reasoning`` marks the start of a ``thinking`` or
    ``redacted_thinking`` block, which the chat stream leaves out.
    """

    __slots__ = (
        "cache_read_reported",
        "cache_read_tokens",
        "cache_write_tokens",
        "finish_reason",
        "hidden_reasoning",
        "input_tokens",
        "is_done",
        "output_tokens",
        "text_delta",
    )

    def __init__(
        self,
        *,
        text_delta: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        cache_read_reported: bool = False,
        finish_reason: str | None = None,
        is_done: bool = False,
        hidden_reasoning: bool = False,
    ) -> None:
        self.text_delta = text_delta
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_tokens = cache_read_tokens
        self.cache_write_tokens = cache_write_tokens
        self.cache_read_reported = cache_read_reported
        self.finish_reason = finish_reason
        self.is_done = is_done
        self.hidden_reasoning = hidden_reasoning


def build_final_usage(
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_read_reported: bool = False,
) -> dict[str, Any]:
    """Build final usage dict with cache token separation for streaming."""
    # Anthropic input/cache_read/cache_creation are disjoint; report
    # prompt_tokens cache-inclusive (OpenAI semantic) for consistent storage
    # and downstream cost calculation.
    prompt_tokens = input_tokens + cache_read_input_tokens + cache_creation_input_tokens
    usage: dict[str, Any] = {
        "prompt_tokens": int(prompt_tokens),
        "completion_tokens": int(output_tokens),
        "total_tokens": int(prompt_tokens + output_tokens),
    }
    if cache_read_reported or cache_read_input_tokens > 0:
        usage["cache_read_tokens"] = int(cache_read_input_tokens)
    if cache_creation_input_tokens > 0:
        usage["cache_write_tokens"] = int(cache_creation_input_tokens)
    return usage


#: The events of a stream that carry token counts.
USAGE_EVENTS = ("message_start", "message_delta")


def report_usage_so_far(event: dict[str, Any], usage: dict[str, Any]) -> None:
    """Report *usage*, a stream's counts up to *event*, for billing it if it is cut off.

    ``message_start`` counts the whole prompt, what was read from and written to
    the cache included. What it says of the output is a placeholder: that is
    counted when the answer ends (``message_delta``), so until then it is left
    out and billing estimates it. *usage* is :func:`build_final_usage`'s.
    """
    if not usage["prompt_tokens"]:
        return  # A server that knows the prompt's size only at the end.
    if _event_usage(event.get("usage")).get("output_tokens") is None:
        usage = {
            key: count
            for key, count in usage.items()
            if key not in ("completion_tokens", "total_tokens")
        }
    report_usage(usage)


class ClaudeChatStreamState:
    """Shared SSE-to-OpenAI Chat streaming state for Anthropic and Vertex Claude adapters."""

    def __init__(self, *, output_cap: int) -> None:
        self.output_cap = output_cap
        self.accumulator = ToolCallAccumulator()
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_input_tokens = 0
        self.cache_creation_input_tokens = 0
        self.cache_read_reported = False
        self.finish_reason = "stop"
        self.saw_output = False
        self.saw_end = False
        self._input_reported = False
        self._output_reported = False
        self._pending_output = StringIO()
        self._estimated_output = 0

    def _remember_output(self, text: str) -> None:
        """Keep at most one window of output pending the final count.

        Count full windows as needed, not individual deltas: a token can span
        several deltas. A short stream that reports usage needs no tokenization.
        """
        offset = 0
        while offset < len(text):
            if self._pending_output.tell() == INLINE_ESTIMATE_MAX_CHARS:
                self._estimated_output += estimate_text_tokens(self._pending_output.getvalue())
                self._pending_output = StringIO()
            end = offset + INLINE_ESTIMATE_MAX_CHARS - self._pending_output.tell()
            self._pending_output.write(text[offset:end])
            offset = end

    def usage_so_far(self) -> dict[str, Any]:
        """Return the OpenAI-shape usage dict accumulated so far."""
        return build_final_usage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens,
            cache_creation_input_tokens=self.cache_creation_input_tokens,
            cache_read_reported=self.cache_read_reported,
        )

    def mark_done(self) -> None:
        """Record an explicit ``[DONE]`` sentinel."""
        self.saw_end = True

    def handle_event(
        self,
        event: dict[str, Any],
        *,
        slot: Any,
        headers: Mapping[str, str],
    ) -> StreamEventResult:
        """Process one decoded Claude SSE event and update stream counters/signals."""
        # Before the handler keeps a tool call's JSON back: a router waiting on
        # a first token must hear it now.
        if not self.saw_output and is_output_event(event):
            self.saw_output = True
            report_first_token(slot)

        result = handle_stream_event(event, self.accumulator, headers)

        if result.hidden_reasoning:
            report_hidden_reasoning(self.output_cap)
        if result.input_tokens is not None:
            self._input_reported = True
            self.input_tokens = result.input_tokens or self.input_tokens
        # The opening output count (often 0 or 1) is only a placeholder.
        if event.get("type") == "message_delta" and result.output_tokens is not None:
            self._output_reported = True
            self.output_tokens = result.output_tokens
            self._pending_output.close()
        if result.cache_read_tokens:
            self.cache_read_input_tokens = result.cache_read_tokens
        if result.cache_read_reported:
            self.cache_read_reported = True
        if result.cache_write_tokens:
            self.cache_creation_input_tokens = result.cache_write_tokens
        if event.get("type") in USAGE_EVENTS:
            report_usage_so_far(event, self.usage_so_far())
        elif not self._output_reported and is_output_event(event):
            part = event.get("delta") or event.get("content_block") or {}
            for key in ("name", "text", "thinking", "partial_json"):
                if isinstance(part.get(key), str):
                    self._remember_output(part[key])

        if result.finish_reason:
            self.finish_reason = result.finish_reason
        if result.finish_reason or result.is_done:
            self.saw_end = True
        return result

    def ensure_finished(self, incomplete_error: str) -> None:
        """Raise ``aiohttp.ClientError`` if the upstream closed without ending the stream."""
        if not self.saw_end:
            # A clean close is no proof the generation finished: report it,
            # as openai_compat does, rather than end a cut-off answer as stop.
            raise aiohttp.ClientError(incomplete_error)

    def final_chunks(
        self,
        adapter: Any,
        *,
        completion_id: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        routing: dict[str, Any] | None = None,
    ) -> list[StreamChunk]:
        """Return the trailing tool-call chunk (if any), usage chunk, and ``[DONE]`` sentinel.

        *messages* and *tools* are what the prompt is estimated from if the
        upstream counted neither the input nor a cached prompt.
        """
        chunks: list[StreamChunk] = []
        finish_reason = self.finish_reason
        completed_tools = self.accumulator.get_completed(finish_reason)
        if completed_tools:
            chunks.append(
                adapter.format_tool_chunk(
                    completed_tools, adapter.config.id, completion_id=completion_id
                )
            )
            # Do NOT override a "length" finish: a tool call truncated at
            # max_tokens must stay "length" so the client sees max_tokens
            # (truncated/unparseable arguments) rather than a spuriously
            # complete tool call (same policy as openai_compat).
            if finish_reason in (None, "", "stop"):
                finish_reason = "tool_calls"

        # Only the final chunk fills in missing counts. The dispatch record
        # must keep just the upstream's measurements, not these estimates.
        usage = self.usage_so_far()
        if not self._input_reported and not usage["prompt_tokens"]:
            usage["prompt_tokens"] = estimate_request_prompt_tokens(messages, tools)
        if not self._output_reported:
            usage["completion_tokens"] = self._estimated_output + estimate_text_tokens(
                self._pending_output.getvalue()
            )
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        final_chunk: dict[str, Any] = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": adapter.config.id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
            "usage": usage,
        }
        if routing is not None:
            final_chunk["_routing"] = routing
        chunks.append(final_chunk)
        chunks.append(done_sentinel())
        return chunks
