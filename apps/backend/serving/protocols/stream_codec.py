r"""Buffer-batched streaming SSE frame codec contract and pure-Python reference codecs.

This module defines the shared interface consumed by streaming surfaces:

- :class:`StreamBatchStep`: frozen, slotted per-read output summarizing every
  complete SSE frame processed from one upstream byte chunk (or EOF flush).
- :class:`StreamFrameCodec`: runtime-checkable Protocol implemented by both
  ``msgspec`` and stdlib reference codecs (``feed_chunk``, ``flush_eof``,
  ``final_message``).
- :class:`PythonChatStreamCodec`: incremental UTF-8 + SSE + OpenAI chat
  sanitization/accumulation codec producing merged ``data: ...\n\n`` wire bytes.
- :class:`PythonOpenAIToAnthropicStreamCodec`: incremental UTF-8 + SSE +
  OpenAI-to-Anthropic Messages translation codec producing merged Anthropic SSE
  wire bytes.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Callable

from serving.protocols.openai_chat_serializer import SerializerMode, sanitize_chunk
from serving.servers.sse import MAX_FRAME_CHARS, SSEMessage, SSEParser
from serving.stream import StreamText, new_completion_id, stamp_completion_id
from serving.utils.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "MAX_FRAME_BYTES",
    "PythonChatStreamCodec",
    "PythonOpenAIToAnthropicStreamCodec",
    "StreamBatchStep",
    "StreamFrameCodec",
    "TerminalState",
    "create_chat_stream_codec",
    "create_openai_to_anthropic_stream_codec",
    "get_stream_codec_backend",
    "is_stream_batch_codec_enabled",
]

TerminalState = Literal["open", "done", "incomplete", "error"]

#: Maximum unterminated SSE frame size (16 MiB), matching :class:`SSEParser`.
MAX_FRAME_BYTES: int = MAX_FRAME_CHARS

_DISABLED_ENV_VALUES = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True, slots=True)
class StreamBatchStep:
    """Result of feeding one raw upstream byte chunk (or EOF) into a codec.

    Every field describes the batch processed during that single call:

    - ``downstream_bytes``: Concatenated UTF-8 SSE wire frames emitted for all
      forwardable events completed in this call (``b""`` when nothing is ready
      or every frame in the batch was internal/suppressed).
    - ``content_delta``: Concatenated visible text delta strings from this batch.
    - ``reasoning_delta``: Concatenated reasoning delta strings
      (``reasoning_content`` / ``reasoning`` / ``thinking``) from this batch,
      captured even in ``strict_openai`` mode for logging and accounting.
    - ``tool_call_deltas``: Raw OpenAI ``delta.tool_calls`` delta dicts observed
      in this batch, in arrival order.
    - ``saw_first_token``: Edge-triggered ``True`` on the batch that observes
      the first meaningful delta (content, tool_calls, or reasoning) of the
      current attempt; ``False`` on subsequent batches.
    - ``saw_hidden_reasoning``: Edge-triggered ``True`` once per stream when
      ``reasoning_asked=True`` and visible content or tool calls arrive before
      any reasoning delta.
    - ``usage_snapshot``: Latest merged upstream OpenAI usage dict if any frame
      in this batch carried ``usage``; ``None`` otherwise.
    - ``routing_meta``: Latest merged ``_routing`` dict if any frame in this
      batch carried ``_routing``; ``None`` otherwise.
    - ``pre_commit_error``: ``(http_status, message)`` when an upstream error
      frame arrived before any client-visible bytes were committed; ``None``
      otherwise (post-commit errors are emitted in-band or aborted).
    - ``terminal``: Stream lifecycle state after this step: ``"open"``,
      ``"done"``, ``"incomplete"``, or ``"error"``.
    """

    downstream_bytes: bytes = b""
    content_delta: str = ""
    reasoning_delta: str = ""
    tool_call_deltas: tuple[dict[str, Any], ...] = ()
    saw_first_token: bool = False
    saw_hidden_reasoning: bool = False
    usage_snapshot: dict[str, Any] | None = None
    routing_meta: dict[str, Any] | None = None
    pre_commit_error: tuple[int, str | None] | None = None
    terminal: TerminalState = "open"
    output_frame_count: int = 0
    usage_completion_tokens: int | None = None
    trailing_output_frames: int = 0
    data_frame_count: int = 0


@runtime_checkable
class StreamFrameCodec(Protocol):
    """Stateful, buffer-batched SSE stream codec contract."""

    def feed_chunk(self, raw_upstream_bytes: bytes) -> StreamBatchStep:
        """Consume raw upstream bytes and return one batched step."""
        ...

    def flush_eof(self) -> StreamBatchStep:
        """Finalize stream state on upstream EOF and return any trailing step."""
        ...

    def final_message(self) -> dict[str, Any]:
        """Return the assembled final message snapshot for logging/accounting."""
        ...


def _normalize_serializer_mode(mode: SerializerMode | str) -> SerializerMode:
    if isinstance(mode, SerializerMode):
        return mode
    normalized = str(mode).strip().lower()
    if normalized == SerializerMode.STRICT_OPENAI.value:
        return SerializerMode.STRICT_OPENAI
    if normalized == SerializerMode.REASONING_PASSTHROUGH.value:
        return SerializerMode.REASONING_PASSTHROUGH
    raise ValueError(f"Unsupported serializer_mode: {mode!r}")


_ABORTED_FINISH_REASON = "abort"
_ABORTED_ERROR = "Upstream aborted the generation before it finished"
_UNCLASSIFIED_STREAM_ERROR_STATUS = 502


def _extract_error_info(obj: dict[str, Any]) -> tuple[int, str, Any] | None:
    """Extract ``(status, message, raw_error)`` from an upstream error or abort frame.

    Mirrors :mod:`serving.adapters.openai_compat`'s non-batched stream error
    rules: recognizes error objects or strings when ``choices`` is empty, and
    recognizes ``finish_reason`` of ``"error"`` or ``"abort"`` even without an
    accompanying ``error`` dict.
    """
    raw_choices = obj.get("choices")
    errored = isinstance(raw_choices, list) and any(
        isinstance(choice, dict)
        and choice.get("finish_reason") in ("error", _ABORTED_FINISH_REASON)
        for choice in raw_choices
    )
    if not ((obj.get("error") and not raw_choices) or errored):
        return None

    raw_error = obj.get("error")
    if not raw_error and any(
        isinstance(choice, dict) and choice.get("finish_reason") == _ABORTED_FINISH_REASON
        for choice in (raw_choices or ())
    ):
        raw_error = _ABORTED_ERROR

    status = _UNCLASSIFIED_STREAM_ERROR_STATUS
    if isinstance(raw_error, dict):
        for key in ("code", "status", "status_code"):
            val = raw_error.get(key)
            if isinstance(val, bool):
                continue
            if isinstance(val, int) and 100 <= val <= 599:
                status = val
                break

    message = "Upstream reported an error mid-stream"
    if isinstance(raw_error, dict):
        msg = raw_error.get("message")
        if isinstance(msg, str) and msg.strip():
            message = msg.strip()
    elif isinstance(raw_error, str) and raw_error.strip():
        message = raw_error.strip()

    return (status, message, raw_error)


def _extract_error_tuple(obj: dict[str, Any]) -> tuple[int, str | None] | None:
    info = _extract_error_info(obj)
    if info is None:
        return None
    return (info[0], info[1])


def _valid_usage_token_count(value: object) -> int | None:
    """Accept only unsigned 64-bit integer token counts (matching lease protocol)."""
    return value if type(value) is int and 0 <= value < 2**64 else None


def _extract_reasoning_piece(delta: dict[str, Any]) -> str:
    for key in ("reasoning_content", "reasoning", "thinking"):
        val = delta.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _merge_routing_meta(
    current: dict[str, Any] | None, incoming: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    opens_new_attempt = bool(
        incoming.get("fallback") and ("provider" in incoming or "endpoint_id" in incoming)
    )
    incoming_ep = incoming.get("endpoint_id")
    prev_ep = (current or {}).get("endpoint_id")
    merged = dict(incoming) if opens_new_attempt else {**(current or {}), **incoming}
    if (
        not opens_new_attempt
        and incoming_ep is not None
        and prev_ep is not None
        and incoming_ep != prev_ep
        and "pricing" not in incoming
    ):
        merged.pop("pricing", None)
    return merged, opens_new_attempt


class _ToolCallBuffer:
    """Self-contained OpenAI tool_call delta accumulator indexed by ``index``."""

    __slots__ = ("_calls", "_pieces")

    def __init__(self) -> None:
        self._calls: dict[int, dict[str, Any]] = {}
        self._pieces: dict[int, tuple[StreamText, StreamText]] = {}

    def add(self, deltas: list[dict[str, Any]]) -> list[dict[str, Any]]:
        recorded: list[dict[str, Any]] = []
        for tc_delta in deltas:
            if not isinstance(tc_delta, dict):
                continue
            recorded.append(tc_delta)
            raw_idx = tc_delta.get("index", 0)
            idx = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else 0
            if idx not in self._calls:
                self._calls[idx] = {
                    "index": idx,
                    "id": tc_delta.get("id") or "",
                    "type": tc_delta.get("type") or "function",
                    "function": {"name": "", "arguments": ""},
                }
                self._pieces[idx] = (StreamText(), StreamText())
            id_delta = tc_delta.get("id")
            if not self._calls[idx]["id"] and isinstance(id_delta, str) and id_delta:
                self._calls[idx]["id"] = id_delta
            type_delta = tc_delta.get("type")
            if not self._calls[idx]["type"] and isinstance(type_delta, str) and type_delta:
                self._calls[idx]["type"] = type_delta
            fn_delta = tc_delta.get("function")
            if isinstance(fn_delta, dict):
                name, arguments = self._pieces[idx]
                name_delta = fn_delta.get("name")
                if isinstance(name_delta, str):
                    name.append(name_delta)
                arguments_delta = fn_delta.get("arguments")
                if isinstance(arguments_delta, str):
                    arguments.append(arguments_delta)
        return recorded

    def __bool__(self) -> bool:
        return bool(self._calls)

    def to_list(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for idx in sorted(self._calls):
            base = self._calls[idx]
            name, arguments = self._pieces[idx]
            result.append(
                {
                    "index": base["index"],
                    "id": base["id"],
                    "type": base["type"],
                    "function": {
                        "name": name.text,
                        "arguments": arguments.text,
                    },
                }
            )
        return result


class PythonChatStreamCodec:
    """Pure-Python reference implementation of :class:`StreamFrameCodec` for Chat SSE."""

    def __init__(
        self,
        *,
        model: str,
        completion_id: str | None = None,
        serializer_mode: SerializerMode | str = SerializerMode.REASONING_PASSTHROUGH,
        response_model: str | None = None,
        reasoning_asked: bool = False,
        max_frame_chars: int = MAX_FRAME_BYTES,
        emit_done_sentinel: bool = True,
        suppress_empty_terminal: bool = False,
        suppress_error_frame: bool | None = None,
        usage_transformer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._model = model
        self._completion_id = completion_id or new_completion_id()
        self._mode = _normalize_serializer_mode(serializer_mode)
        self._response_model = response_model
        self._reasoning_asked = bool(reasoning_asked)
        self._emit_done_sentinel = bool(emit_done_sentinel)
        self._suppress_empty_terminal = bool(suppress_empty_terminal)
        self._suppress_error_frame = (
            bool(suppress_empty_terminal)
            if suppress_error_frame is None
            else bool(suppress_error_frame)
        )
        self._usage_transformer = usage_transformer
        self._parser = SSEParser(max_frame_chars=max_frame_chars)

        self._content = StreamText()
        self._reasoning = StreamText()
        self._tool_calls = _ToolCallBuffer()
        self._finish_reason: str | None = None
        self._matched_stop: str | None = None
        self._upstream_provider: str | None = None
        self._usage_snapshot: dict[str, Any] | None = None
        self._routing_meta: dict[str, Any] | None = None
        self._last_error: tuple[int, str | None] | None = None
        self._last_error_raw: Any = None

        self._committed = False
        self._saw_first_token = False
        self._saw_reasoning = False
        self._hidden_reasoning_reported = False
        self._terminal: TerminalState = "open"

    @property
    def completion_id(self) -> str:
        """Uniform completion ID stamped on forwarded ``chat.completion.chunk`` frames."""
        return self._completion_id

    @property
    def matched_stop(self) -> str | None:
        """Matched stop string reported by upstream engine, if any."""
        return self._matched_stop

    @property
    def upstream_provider(self) -> str | None:
        """Upstream aggregator provider name reported on chunks, if any."""
        return self._upstream_provider

    @property
    def last_error(self) -> tuple[int, str | None] | None:
        """Last upstream error ``(status, message)`` seen on this stream, if any."""
        return self._last_error

    @property
    def last_error_raw(self) -> Any:
        """Raw upstream error payload or string seen on this stream, if any."""
        return self._last_error_raw

    def feed_chunk(self, raw_upstream_bytes: bytes) -> StreamBatchStep:
        """Consume raw upstream SSE bytes and return one batched step."""
        if self._terminal != "open":
            return StreamBatchStep(terminal=self._terminal)
        messages = self._parser.feed(raw_upstream_bytes)
        return self._process_messages(messages, at_eof=False)

    def flush_eof(self) -> StreamBatchStep:
        """Flush buffered state on upstream EOF and determine terminal status."""
        if self._terminal != "open":
            return StreamBatchStep(terminal=self._terminal)
        had_incomplete_utf8 = self._parser.has_incomplete_utf8
        messages = self._parser.flush()
        step = self._process_messages(
            messages,
            at_eof=True,
            had_incomplete_utf8=had_incomplete_utf8,
        )
        return step

    def final_message(self) -> dict[str, Any]:
        """Return the assembled OpenAI ``chat.completion`` message snapshot."""
        message: dict[str, Any] = {
            "role": "assistant",
            "content": self._content.text if self._content else None,
        }
        if self._reasoning:
            message["reasoning_content"] = self._reasoning.text
        if self._tool_calls:
            message["tool_calls"] = self._tool_calls.to_list()
        result: dict[str, Any] = {
            "id": self._completion_id,
            "object": "chat.completion",
            "model": self._response_model or self._model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": self._finish_reason or "stop",
                }
            ],
        }
        if self._usage_snapshot is not None:
            result["usage"] = dict(self._usage_snapshot)
        if self._routing_meta is not None:
            result["_routing"] = dict(self._routing_meta)
        return result

    def _process_messages(
        self,
        messages: list[SSEMessage],
        *,
        at_eof: bool,
        had_incomplete_utf8: bool = False,
    ) -> StreamBatchStep:
        out_parts: list[bytes] = []
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_deltas: list[dict[str, Any]] = []
        saw_first_token = False
        saw_hidden_reasoning = False
        batch_usage: dict[str, Any] | None = None
        batch_routing: dict[str, Any] | None = None
        pre_commit_error: tuple[int, str | None] | None = None
        truncated_json = False
        output_frame_count = 0
        usage_completion_tokens: int | None = None
        trailing_output_frames = 0
        data_frame_count = 0

        for msg in messages:
            if self._terminal != "open":
                break
            data = msg.data
            if not data:
                continue
            data_frame_count += 1
            if data == "[DONE]":
                self._terminal = "done"
                if self._emit_done_sentinel:
                    out_parts.append(b"data: [DONE]\n\n")
                break

            try:
                parsed = json.loads(data)
            except (json.JSONDecodeError, RecursionError):
                if at_eof:
                    truncated_json = True
                    break
                if self._suppress_empty_terminal:
                    logger.warning("[OpenAICompat] Failed to parse chunk: %s", data[:100])
                    continue
                out_parts.append(f"data: {data}\n\n".encode())
                self._committed = True
                continue

            if not isinstance(parsed, dict):
                if at_eof:
                    truncated_json = True
                    break
                if self._suppress_empty_terminal:
                    logger.warning("[OpenAICompat] Skipping non-object chunk: %s", data[:100])
                    continue
                out_parts.append(f"data: {data}\n\n".encode())
                self._committed = True
                continue

            err_info = _extract_error_info(parsed)
            if err_info is not None:
                err = (err_info[0], err_info[1])
                self._terminal = "error"
                self._last_error = err
                self._last_error_raw = err_info[2]
                if not self._committed:
                    pre_commit_error = err
                elif not self._suppress_error_frame:
                    out_parts.append(f"data: {json.dumps(parsed)}\n\n".encode())
                break

            raw_provider = parsed.get("provider")
            if isinstance(raw_provider, str) and raw_provider.strip():
                self._upstream_provider = raw_provider.strip()
            raw_matched = parsed.get("_matched_stop")
            if isinstance(raw_matched, str) and raw_matched:
                self._matched_stop = raw_matched

            choices = parsed.get("choices") or []
            content_piece = ""
            reasoning_piece = ""
            tc_list: list[dict[str, Any]] = []
            choice_has_logprobs = False
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                choice0 = choices[0]
                if choice0.get("logprobs") is not None:
                    choice_has_logprobs = True
                for ms_key in ("matched_stop", "stop_reason"):
                    ms_val = choice0.get(ms_key)
                    if isinstance(ms_val, str) and ms_val:
                        self._matched_stop = ms_val
                        break
                delta = choice0.get("delta")
                if isinstance(delta, dict):
                    raw_content = delta.get("content")
                    if isinstance(raw_content, str) and raw_content:
                        content_piece = raw_content
                    reasoning_piece = _extract_reasoning_piece(delta)
                    raw_tcs = delta.get("tool_calls")
                    if isinstance(raw_tcs, list) and raw_tcs:
                        tc_list = [tc for tc in raw_tcs if isinstance(tc, dict)]
                fr = choice0.get("finish_reason")
                if isinstance(fr, str) and fr:
                    self._finish_reason = fr

            result = sanitize_chunk(parsed, self._mode)
            frame_comp: int | None = None
            if isinstance(result.usage_data, dict) and result.usage_data:
                self._usage_snapshot = {**(self._usage_snapshot or {}), **result.usage_data}
                batch_usage = dict(self._usage_snapshot)
                frame_comp = _valid_usage_token_count(result.usage_data.get("completion_tokens"))
            if isinstance(result.routing_info, dict) and result.routing_info:
                self._routing_meta, opens_new_attempt = _merge_routing_meta(
                    self._routing_meta, result.routing_info
                )
                batch_routing = dict(self._routing_meta)
                if opens_new_attempt and not self._saw_first_token:
                    self._saw_first_token = False

            if content_piece:
                self._content.append(content_piece)
                content_parts.append(content_piece)
            if reasoning_piece:
                self._reasoning.append(reasoning_piece)
                reasoning_parts.append(reasoning_piece)
                self._saw_reasoning = True
            if tc_list:
                tool_deltas.extend(self._tool_calls.add(tc_list))

            has_meaningful = bool(content_piece or reasoning_piece or tc_list)
            if has_meaningful:
                output_frame_count += 1
            if frame_comp is not None:
                usage_completion_tokens = frame_comp
                trailing_output_frames = 0
            elif has_meaningful:
                trailing_output_frames += 1
            if has_meaningful and not self._saw_first_token:
                self._saw_first_token = True
                saw_first_token = True

            if (
                self._reasoning_asked
                and not self._saw_reasoning
                and not self._hidden_reasoning_reported
                and (bool(content_piece) or bool(tc_list))
            ):
                self._hidden_reasoning_reported = True
                saw_hidden_reasoning = True

            if result.should_forward and not (
                self._suppress_empty_terminal
                and (not choices or (not has_meaningful and not choice_has_logprobs))
            ):
                out_json = result.chunk_json if result.chunk_json is not None else parsed
                stamp_completion_id(out_json, self._completion_id)
                if self._response_model is not None:
                    out_json.pop("provider", None)
                    if "model" in out_json:
                        out_json["model"] = self._response_model
                if self._suppress_empty_terminal:
                    out_json.pop("usage", None)
                    out_choices = out_json.get("choices")
                    if isinstance(out_choices, list):
                        for out_choice in out_choices:
                            if (
                                isinstance(out_choice, dict)
                                and out_choice.get("finish_reason") is not None
                            ):
                                out_choice["finish_reason"] = None
                elif isinstance(out_json.get("usage"), dict) and self._usage_transformer:
                    out_json["usage"] = self._usage_transformer(out_json["usage"])
                out_parts.append(f"data: {json.dumps(out_json)}\n\n".encode())
                self._committed = True

        if at_eof and self._terminal == "open":
            if not had_incomplete_utf8 and not truncated_json and self._finish_reason is not None:
                self._terminal = "done"
            else:
                self._terminal = "incomplete"

        return StreamBatchStep(
            downstream_bytes=b"".join(out_parts),
            content_delta="".join(content_parts),
            reasoning_delta="".join(reasoning_parts),
            tool_call_deltas=tuple(tool_deltas),
            saw_first_token=saw_first_token,
            saw_hidden_reasoning=saw_hidden_reasoning,
            usage_snapshot=batch_usage,
            routing_meta=batch_routing,
            pre_commit_error=pre_commit_error,
            terminal=self._terminal,
            output_frame_count=output_frame_count,
            usage_completion_tokens=usage_completion_tokens,
            trailing_output_frames=trailing_output_frames,
            data_frame_count=data_frame_count,
        )


class PythonOpenAIToAnthropicStreamCodec:
    """Pure-Python reference implementation of :class:`StreamFrameCodec` for Messages translation."""

    def __init__(
        self,
        *,
        model: str,
        input_tokens_estimate: int = 0,
        stop_sequences: list[str] | tuple[str, ...] | None = None,
        message_id: str | None = None,
        reasoning_asked: bool = False,
        max_frame_chars: int = MAX_FRAME_BYTES,
    ) -> None:
        from serving.adapters.anthropic_translator import OpenAIToAnthropicStreamTranslator

        self._model = model
        self._message_id = message_id or f"msg_{uuid.uuid4().hex[:24]}"
        self._reasoning_asked = bool(reasoning_asked)
        self._parser = SSEParser(max_frame_chars=max_frame_chars)
        self._translator = OpenAIToAnthropicStreamTranslator(
            model=model,
            input_tokens_estimate=input_tokens_estimate,
            stop_sequences=list(stop_sequences) if stop_sequences is not None else None,
        )
        self._translator._message_id = self._message_id

        self._content = StreamText()
        self._reasoning = StreamText()
        self._tool_text = StreamText()
        self._tool_calls = _ToolCallBuffer()
        self._finish_reason: str | None = None
        self._usage_snapshot: dict[str, Any] | None = None
        self._routing_meta: dict[str, Any] | None = None
        self._blocks: dict[int, dict[str, Any]] = {}
        self._block_buffers: dict[int, StreamText] = {}
        self._stop_reason: str | None = None
        self._stop_sequence: str | None = None
        self._upstream_provider: str | None = None
        self._matched_stop: str | None = None
        self._deferred_abort_bytes: bytes = b""
        self._last_error: tuple[int, str | None] | None = None
        self._last_error_raw: Any = None

        self._committed = False
        self._saw_first_token = False
        self._saw_reasoning = False
        self._hidden_reasoning_reported = False
        self._terminal: TerminalState = "open"

    @property
    def message_id(self) -> str:
        """Anthropic message identifier emitted in ``message_start``."""
        return self._message_id

    @property
    def upstream_provider(self) -> str | None:
        """Upstream sub-provider name observed in stream frames, if any."""
        return self._upstream_provider

    @property
    def last_error(self) -> tuple[int, str | None] | None:
        """Last upstream error ``(status, message)`` seen on this stream, if any."""
        return self._last_error

    @property
    def last_error_raw(self) -> Any:
        """Raw upstream error payload or string seen on this stream, if any."""
        return self._last_error_raw

    def abort(self) -> bytes:
        """Flush buffered events and close open blocks on abnormal stream abort."""
        prefix = self._deferred_abort_bytes
        self._deferred_abort_bytes = b""
        self._terminal = "error"
        abort_frames = list(self._translator.abort())
        self._record_emitted_frames(abort_frames)
        return prefix + b"".join(abort_frames)

    def feed_chunk(self, raw_upstream_bytes: bytes) -> StreamBatchStep:
        """Consume raw upstream OpenAI SSE bytes and return translated Anthropic SSE bytes."""
        if self._terminal != "open":
            return StreamBatchStep(terminal=self._terminal)
        messages = self._parser.feed(raw_upstream_bytes)
        return self._process_messages(messages, at_eof=False)

    def flush_eof(self) -> StreamBatchStep:
        """Finalize or abort the translated Anthropic stream on upstream EOF."""
        if self._terminal != "open":
            return StreamBatchStep(terminal=self._terminal)
        had_incomplete_utf8 = self._parser.has_incomplete_utf8
        messages = self._parser.flush()
        return self._process_messages(
            messages,
            at_eof=True,
            had_incomplete_utf8=had_incomplete_utf8,
        )

    def final_message(self) -> dict[str, Any]:
        """Return the assembled Anthropic ``message`` snapshot."""
        content_blocks: list[dict[str, Any]] = []
        for idx in sorted(self._blocks):
            blk = dict(self._blocks[idx])
            btype = blk.get("type")
            buf = self._block_buffers.get(idx)
            if btype == "thinking":
                blk["thinking"] = buf.text if buf is not None else ""
            elif btype == "text":
                blk["text"] = buf.text if buf is not None else ""
            elif btype == "tool_use":
                raw_json = buf.text if buf is not None else ""
                if raw_json:
                    try:
                        parsed_input = json.loads(raw_json)
                        blk["input"] = parsed_input if isinstance(parsed_input, dict) else {}
                    except json.JSONDecodeError:
                        blk["input"] = {}
                else:
                    blk["input"] = {}
            content_blocks.append(blk)

        result: dict[str, Any] = {
            "id": self._message_id,
            "type": "message",
            "role": "assistant",
            "model": self._model,
            "content": content_blocks,
            "stop_reason": self._stop_reason,
            "stop_sequence": self._stop_sequence,
            "usage": dict(self._translator.usage),
        }
        if self._routing_meta is not None:
            result["_routing"] = dict(self._routing_meta)
        return result

    def _record_emitted_frames(self, frames: list[bytes]) -> None:
        for frame in frames:
            if not frame or frame.startswith(b":"):
                continue
            self._committed = True
            data_idx = frame.find(b"data: ")
            if data_idx < 0:
                continue
            json_end = frame.find(b"\n", data_idx)
            raw_json = frame[data_idx + 6 : json_end if json_end >= 0 else len(frame)]
            try:
                evt = json.loads(raw_json)
            except json.JSONDecodeError:
                continue
            if not isinstance(evt, dict):
                continue
            etype = evt.get("type")
            if etype == "content_block_start":
                idx = evt.get("index")
                cb = evt.get("content_block")
                if isinstance(idx, int) and isinstance(cb, dict):
                    self._blocks[idx] = dict(cb)
                    self._block_buffers[idx] = StreamText()
            elif etype == "content_block_delta":
                idx = evt.get("index")
                delta = evt.get("delta")
                if isinstance(idx, int) and isinstance(delta, dict) and idx in self._block_buffers:
                    dtype = delta.get("type")
                    if dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                        self._block_buffers[idx].append(delta["thinking"])
                    elif dtype == "text_delta" and isinstance(delta.get("text"), str):
                        self._block_buffers[idx].append(delta["text"])
                    elif dtype == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                        self._block_buffers[idx].append(delta["partial_json"])
            elif etype == "message_delta":
                delta = evt.get("delta")
                if isinstance(delta, dict):
                    self._stop_reason = delta.get("stop_reason")
                    self._stop_sequence = delta.get("stop_sequence")

    def _finalize_translator(self) -> list[bytes]:
        has_tools = bool(self._tool_calls)
        eff_fr = (
            "tool_calls"
            if (has_tools and self._finish_reason in (None, "", "stop"))
            else (self._finish_reason or "stop")
        )
        needs_fallback_usage = (
            self._usage_snapshot is None or self._usage_snapshot.get("completion_tokens") is None
        )
        synthetic_frames: list[bytes] = []
        if needs_fallback_usage:
            from serving.utils.tokens import estimate_text_tokens

            total_content = self._content.text + self._reasoning.text
            fallback_out = int(estimate_text_tokens(total_content)) + int(
                estimate_text_tokens(self._tool_text.text)
            )
            synthetic_frames.extend(
                self._translator.feed(
                    {
                        "choices": [],
                        "usage": {"completion_tokens": fallback_out},
                    }
                )
            )
        self._translator._finish_reason = eff_fr
        synthetic_frames.extend(self._translator.finalize())
        return synthetic_frames

    def _process_messages(
        self,
        messages: list[SSEMessage],
        *,
        at_eof: bool,
        had_incomplete_utf8: bool = False,
    ) -> StreamBatchStep:
        out_parts: list[bytes] = []
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_deltas: list[dict[str, Any]] = []
        saw_first_token = False
        saw_hidden_reasoning = False
        batch_usage: dict[str, Any] | None = None
        batch_routing: dict[str, Any] | None = None
        pre_commit_error: tuple[int, str | None] | None = None
        truncated_json = False
        output_frame_count = 0
        usage_completion_tokens: int | None = None
        trailing_output_frames = 0
        data_frame_count = 0

        for msg in messages:
            if self._terminal != "open":
                break
            data = msg.data
            if not data:
                continue
            data_frame_count += 1
            if data == "[DONE]":
                self._terminal = "done"
                fin_frames = self._finalize_translator()
                self._record_emitted_frames(fin_frames)
                out_parts.extend(fin_frames)
                break

            try:
                parsed = json.loads(data)
            except (json.JSONDecodeError, RecursionError):
                if at_eof:
                    truncated_json = True
                    break
                continue

            if not isinstance(parsed, dict):
                if at_eof:
                    truncated_json = True
                    break
                continue

            err_info = _extract_error_info(parsed)
            if err_info is not None:
                err = (err_info[0], err_info[1])
                self._terminal = "error"
                self._last_error = err
                self._last_error_raw = err_info[2]
                if not self._committed:
                    pre_commit_error = err
                    list(self._translator.abort())
                else:
                    abort_frames = list(self._translator.abort())
                    self._record_emitted_frames(abort_frames)
                    out_parts.extend(abort_frames)
                break

            raw_usage = parsed.get("usage")
            frame_comp: int | None = None
            if isinstance(raw_usage, dict) and raw_usage:
                self._usage_snapshot = {**(self._usage_snapshot or {}), **raw_usage}
                batch_usage = dict(self._usage_snapshot)
                frame_comp = _valid_usage_token_count(raw_usage.get("completion_tokens"))

            raw_routing = parsed.get("_routing")
            if isinstance(raw_routing, dict) and raw_routing:
                self._routing_meta, _ = _merge_routing_meta(self._routing_meta, raw_routing)
                batch_routing = dict(self._routing_meta)

            raw_provider = parsed.get("provider")
            if isinstance(raw_provider, str) and raw_provider.strip():
                self._upstream_provider = raw_provider.strip()
            raw_matched = parsed.get("_matched_stop")
            if isinstance(raw_matched, str) and raw_matched:
                self._matched_stop = raw_matched

            choices = parsed.get("choices") or []
            content_piece = ""
            reasoning_piece = ""
            tc_list: list[dict[str, Any]] = []
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                choice0 = choices[0]
                for ms_key in ("matched_stop", "stop_reason"):
                    ms_val = choice0.get(ms_key)
                    if isinstance(ms_val, str) and ms_val:
                        self._matched_stop = ms_val
                        break
                delta = choice0.get("delta")
                if isinstance(delta, dict):
                    raw_content = delta.get("content")
                    if isinstance(raw_content, str) and raw_content:
                        content_piece = raw_content
                    reasoning_piece = _extract_reasoning_piece(delta)
                    raw_tcs = delta.get("tool_calls")
                    if isinstance(raw_tcs, list) and raw_tcs:
                        tc_list = [tc for tc in raw_tcs if isinstance(tc, dict)]
                fr = choice0.get("finish_reason")
                if isinstance(fr, str) and fr:
                    self._finish_reason = fr

            if content_piece:
                self._content.append(content_piece)
                content_parts.append(content_piece)
            if reasoning_piece:
                self._reasoning.append(reasoning_piece)
                reasoning_parts.append(reasoning_piece)
                self._saw_reasoning = True
            if tc_list:
                tool_deltas.extend(self._tool_calls.add(tc_list))
                for tc in tc_list:
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        fn_name = fn.get("name")
                        if isinstance(fn_name, str) and fn_name:
                            self._tool_text.append(fn_name)
                        fn_args = fn.get("arguments")
                        if isinstance(fn_args, str) and fn_args:
                            self._tool_text.append(fn_args)
                        elif isinstance(fn_args, dict):
                            self._tool_text.append(json.dumps(fn_args))

            has_meaningful = bool(content_piece or reasoning_piece or tc_list)
            if has_meaningful:
                output_frame_count += 1
            if frame_comp is not None:
                usage_completion_tokens = frame_comp
                trailing_output_frames = 0
            elif has_meaningful:
                trailing_output_frames += 1
            if has_meaningful and not self._saw_first_token:
                self._saw_first_token = True
                saw_first_token = True

            if (
                self._reasoning_asked
                and not self._saw_reasoning
                and not self._hidden_reasoning_reported
                and (bool(content_piece) or bool(tc_list))
            ):
                self._hidden_reasoning_reported = True
                saw_hidden_reasoning = True

            try:
                if self._matched_stop and "_matched_stop" not in parsed:
                    feed_obj = {**parsed, "_matched_stop": self._matched_stop}
                else:
                    feed_obj = parsed
                frames = list(self._translator.feed(feed_obj))
            except Exception:
                self._deferred_abort_bytes = b"".join(out_parts)
                raise
            if self._translator.routing is not None and raw_routing:
                self._routing_meta = dict(self._translator.routing)
                batch_routing = dict(self._routing_meta)
            self._record_emitted_frames(frames)
            out_parts.extend(frames)

        if at_eof and self._terminal == "open":
            if not had_incomplete_utf8 and not truncated_json and self._finish_reason is not None:
                self._terminal = "done"
                fin_frames = self._finalize_translator()
                self._record_emitted_frames(fin_frames)
                out_parts.extend(fin_frames)
            else:
                self._terminal = "incomplete"
                abort_frames = list(self._translator.abort())
                self._record_emitted_frames(abort_frames)
                out_parts.extend(abort_frames)

        return StreamBatchStep(
            downstream_bytes=b"".join(out_parts),
            content_delta="".join(content_parts),
            reasoning_delta="".join(reasoning_parts),
            tool_call_deltas=tuple(tool_deltas),
            saw_first_token=saw_first_token,
            saw_hidden_reasoning=saw_hidden_reasoning,
            usage_snapshot=batch_usage,
            routing_meta=batch_routing,
            pre_commit_error=pre_commit_error,
            terminal=self._terminal,
            output_frame_count=output_frame_count,
            usage_completion_tokens=usage_completion_tokens,
            trailing_output_frames=trailing_output_frames,
            data_frame_count=data_frame_count,
        )


def is_stream_batch_codec_enabled() -> bool:
    """Return whether ``HI_STREAM_BATCH_CODEC`` allows buffer-batched SSE encoding."""
    raw = os.environ.get("HI_STREAM_BATCH_CODEC", "1").strip().lower()
    return raw not in _DISABLED_ENV_VALUES


def get_stream_codec_backend() -> Literal["msgspec", "python"]:
    """Return the configured pure-Python buffer-batched streaming codec backend.

    Defaults to ``msgspec``. Honors ``HI_STREAM_CODEC_BACKEND`` (``msgspec`` or
    ``python``/``stdlib``).
    """
    explicit = os.environ.get("HI_STREAM_CODEC_BACKEND", "").strip().lower()
    if explicit in ("python", "stdlib"):
        return "python"
    return "msgspec"


def create_chat_stream_codec(
    *,
    model: str,
    completion_id: str | None = None,
    serializer_mode: SerializerMode | str = SerializerMode.REASONING_PASSTHROUGH,
    response_model: str | None = None,
    reasoning_asked: bool = False,
    max_frame_chars: int = MAX_FRAME_BYTES,
    emit_done_sentinel: bool = True,
    suppress_empty_terminal: bool = False,
    suppress_error_frame: bool | None = None,
    usage_transformer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    prefer_native: bool = True,
) -> StreamFrameCodec:
    """Create a Chat SSE :class:`StreamFrameCodec` for the active backend."""
    cid = completion_id or new_completion_id()
    mode = _normalize_serializer_mode(serializer_mode)
    backend = get_stream_codec_backend() if prefer_native else "python"
    if backend == "msgspec":
        from serving.protocols.msgspec_stream_codec import MsgspecChatStreamCodec

        return MsgspecChatStreamCodec(
            model=model,
            completion_id=cid,
            serializer_mode=mode,
            response_model=response_model,
            reasoning_asked=reasoning_asked,
            max_frame_chars=max_frame_chars,
            emit_done_sentinel=emit_done_sentinel,
            suppress_empty_terminal=suppress_empty_terminal,
            suppress_error_frame=suppress_error_frame,
            usage_transformer=usage_transformer,
        )
    return PythonChatStreamCodec(
        model=model,
        completion_id=cid,
        serializer_mode=mode,
        response_model=response_model,
        reasoning_asked=reasoning_asked,
        max_frame_chars=max_frame_chars,
        emit_done_sentinel=emit_done_sentinel,
        suppress_empty_terminal=suppress_empty_terminal,
        suppress_error_frame=suppress_error_frame,
        usage_transformer=usage_transformer,
    )


def create_openai_to_anthropic_stream_codec(
    *,
    model: str,
    input_tokens_estimate: int = 0,
    stop_sequences: list[str] | tuple[str, ...] | None = None,
    message_id: str | None = None,
    reasoning_asked: bool = False,
    max_frame_chars: int = MAX_FRAME_BYTES,
    prefer_native: bool = True,
) -> StreamFrameCodec:
    """Create an OpenAI-to-Anthropic :class:`StreamFrameCodec` for the active backend."""
    mid = message_id or f"msg_{uuid.uuid4().hex[:24]}"
    seq_list = list(stop_sequences) if stop_sequences is not None else None
    backend = get_stream_codec_backend() if prefer_native else "python"
    if backend == "msgspec":
        from serving.protocols.msgspec_stream_codec import MsgspecOpenAIToAnthropicStreamCodec

        return MsgspecOpenAIToAnthropicStreamCodec(
            model=model,
            input_tokens_estimate=input_tokens_estimate,
            stop_sequences=seq_list,
            message_id=mid,
            reasoning_asked=reasoning_asked,
            max_frame_chars=max_frame_chars,
        )
    return PythonOpenAIToAnthropicStreamCodec(
        model=model,
        input_tokens_estimate=input_tokens_estimate,
        stop_sequences=seq_list,
        message_id=mid,
        reasoning_asked=reasoning_asked,
        max_frame_chars=max_frame_chars,
    )
