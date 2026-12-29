r"""Pure-Python ``msgspec`` buffer-batched streaming codecs.

Implements :class:`MsgspecChatStreamCodec` and
:class:`MsgspecOpenAIToAnthropicStreamCodec` conforming to
:class:`serving.protocols.stream_codec.StreamFrameCodec`, using:

- Zero-copy bytes-level SSE framing (fast-path ASCII tail check, C-speed
  ``bytes.find(b"\\n\\n")`` splitting, exact incremental UTF-8 split-sequence
  and CRLF straddling parity with :class:`serving.servers.sse.SSEParser`),
- C-accelerated ``msgspec.json.Decoder`` / ``msgspec.json.Encoder`` directly on
  ``bytes`` (with transparent stdlib ``json`` fallback for lone UTF-16
  surrogates and malformed UTF-8 replacement), and
- Direct Anthropic SSE emission in :class:`MsgspecOpenAIToAnthropicStreamCodec`
  (no double-parsing of emitted frames).
"""

from __future__ import annotations

import codecs
import json
import uuid
from collections import deque
from typing import TYPE_CHECKING, Any

import msgspec

from serving.protocols.openai_chat_serializer import SerializerMode, sanitize_chunk
from serving.protocols.stream_codec import (
    MAX_FRAME_BYTES,
    StreamBatchStep,
    TerminalState,
    _extract_error_info,
    _extract_reasoning_piece,
    _merge_routing_meta,
    _normalize_serializer_mode,
    _ToolCallBuffer,
    _valid_usage_token_count,
)

if TYPE_CHECKING:
    from collections.abc import Callable
from serving.servers.sse import SSEFrameTooLarge
from serving.stream import StreamText, new_completion_id, stamp_completion_id
from serving.utils.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "MsgspecChatStreamCodec",
    "MsgspecOpenAIToAnthropicStreamCodec",
]

_JSON_DECODER = msgspec.json.Decoder()
_JSON_ENCODER = msgspec.json.Encoder()

_ACTIVITY_FRAME = b": keepalive\n\n"
_MESSAGE_STOP_FRAME = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
_DONE_FRAME = b"data: [DONE]\n\n"
_REASONING_KEYS = ("reasoning_content", "reasoning", "thinking")


def _encode_json(obj: Any) -> bytes:
    """Encode *obj* to JSON bytes via ``msgspec``, falling back on lone surrogates."""
    try:
        return _JSON_ENCODER.encode(obj)
    except (UnicodeEncodeError, TypeError):
        return json.dumps(obj).encode("utf-8")


def _decode_json_bytes(raw: bytes) -> tuple[Any, bool]:
    """Decode JSON bytes via ``msgspec``, falling back to stdlib on surrogates/invalid UTF-8.

    Returns ``(decoded_value, ok)``.
    """
    try:
        return _JSON_DECODER.decode(raw), True
    except msgspec.DecodeError:
        try:
            return json.loads(raw.decode("utf-8", "replace")), True
        except (json.JSONDecodeError, ValueError, RecursionError):
            return None, False


def _extract_sse_data_payload(frame: bytes) -> bytes | None:
    """Extract the joined ``data:`` payload bytes from one raw SSE frame block."""
    if not frame:
        return None
    if b"\n" not in frame:
        if frame.startswith(b"data:"):
            val = frame[6:] if len(frame) > 5 and frame[5] == 32 else frame[5:]
            return val if val else None
        return None
    data_lines: list[bytes] = []
    for line in frame.split(b"\n"):
        if not line or line[0] == 58:  # ':'
            continue
        if line.startswith(b"data:"):
            data_lines.append(line[6:] if len(line) > 5 and line[5] == 32 else line[5:])
    if not data_lines:
        return None
    if len(data_lines) == 1:
        return data_lines[0] if data_lines[0] else None
    joined = b"\n".join(data_lines)
    return joined if joined else None


class _FastBytesSSEParser:
    """Bytes-native incremental SSE frame splitter matching :class:`SSEParser`."""

    __slots__ = (
        "_max_frame_chars",
        "_pending",
        "_pending_bytes",
        "_pending_cr",
        "_tail_decoder",
        "_utf8_tail",
    )

    def __init__(self, *, max_frame_chars: int = MAX_FRAME_BYTES) -> None:
        self._max_frame_chars = max_frame_chars
        self._pending: list[bytes] = []
        self._pending_bytes = 0
        self._pending_cr = False
        self._utf8_tail = b""
        self._tail_decoder = codecs.getincrementaldecoder("utf-8")("replace")

    @property
    def has_incomplete_utf8(self) -> bool:
        """Whether an incomplete trailing UTF-8 multibyte sequence is buffered."""
        return bool(self._utf8_tail)

    def _split_utf8_tail(self, data: bytes) -> bytes:
        """Hold any incomplete trailing UTF-8 sequence (1-3 bytes) until the next read."""
        if not data:
            return data
        if data[-1] < 0x80:
            return data
        probe = data[-4:] if len(data) > 4 else data
        dec = self._tail_decoder
        dec.reset()
        dec.decode(probe, final=False)
        buffered, _ = dec.getstate()
        if buffered:
            self._utf8_tail = buffered
            return data[: -len(buffered)]
        return data

    def _check_frame_size(self, frame: bytes) -> None:
        if len(frame) > self._max_frame_chars:
            char_len = len(frame.decode("utf-8", "replace"))
            if char_len > self._max_frame_chars:
                raise SSEFrameTooLarge(
                    f"SSE frame exceeded maximum size ({self._max_frame_chars} chars)"
                )

    def _append_pending(self, tail: bytes) -> None:
        self._pending.append(tail)
        self._pending_bytes += len(tail)
        if self._pending_bytes > self._max_frame_chars:
            joined = b"".join(self._pending)
            char_len = len(joined.decode("utf-8", "replace"))
            if char_len > self._max_frame_chars:
                self._pending.clear()
                self._pending_bytes = 0
                raise SSEFrameTooLarge(
                    f"SSE frame exceeded maximum size ({self._max_frame_chars} chars)"
                )

    def _take_pending(self) -> bytes:
        out = self._pending[0] if len(self._pending) == 1 else b"".join(self._pending)
        self._pending.clear()
        self._pending_bytes = 0
        return out

    def feed(self, chunk: bytes) -> list[bytes]:
        """Feed raw upstream bytes and return extracted ``data:`` payload byte blocks."""
        if not chunk:
            return []
        if self._utf8_tail:
            data = self._utf8_tail + chunk
            self._utf8_tail = b""
        else:
            data = chunk
        if data and data[-1] >= 0x80:
            data = self._split_utf8_tail(data)
            if not data:
                return []

        if self._pending_cr:
            data = b"\r" + data
            self._pending_cr = False
        if b"\r" in data:
            if data[-1] == 13:
                self._pending_cr = True
                data = data[:-1]
                if not data:
                    return []
            if b"\r" in data:
                data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")

        out: list[bytes] = []
        pos = 0
        n = len(data)

        if self._pending:
            if data[0] == 10 and self._pending[-1][-1] == 10:
                frame = self._take_pending()[:-1]
                self._check_frame_size(frame)
                payload = _extract_sse_data_payload(frame)
                if payload is not None:
                    out.append(payload)
                pos = 1
            else:
                end = data.find(b"\n\n", pos)
                if end < 0:
                    self._append_pending(data)
                    return out
                frame = self._take_pending() + data[pos:end]
                self._check_frame_size(frame)
                payload = _extract_sse_data_payload(frame)
                if payload is not None:
                    out.append(payload)
                pos = end + 2

        while pos < n:
            end = data.find(b"\n\n", pos)
            if end < 0:
                self._append_pending(data[pos:])
                break
            frame = data[pos:end]
            self._check_frame_size(frame)
            payload = _extract_sse_data_payload(frame)
            if payload is not None:
                out.append(payload)
            pos = end + 2

        return out

    def flush(self) -> list[bytes]:
        """Flush any unterminated frame at clean EOF (dropping incomplete trailing UTF-8)."""
        self._utf8_tail = b""
        if self._pending_cr:
            self._pending_cr = False
            self._pending.append(b"\n")
            self._pending_bytes += 1
        if not self._pending:
            return []
        frame = self._take_pending()
        self._check_frame_size(frame)
        payload = _extract_sse_data_payload(frame)
        return [payload] if payload is not None else []


class MsgspecChatStreamCodec:
    """Pure-Python ``msgspec`` buffer-batched codec for OpenAI Chat Completions SSE."""

    __slots__ = (
        "_committed",
        "_completion_id",
        "_content",
        "_emit_done_sentinel",
        "_finish_reason",
        "_hidden_reasoning_reported",
        "_last_error",
        "_last_error_raw",
        "_matched_stop",
        "_mode",
        "_model",
        "_parser",
        "_reasoning",
        "_reasoning_asked",
        "_response_model",
        "_routing_meta",
        "_saw_first_token",
        "_saw_reasoning",
        "_suppress_empty_terminal",
        "_suppress_error_frame",
        "_terminal",
        "_tool_calls",
        "_upstream_provider",
        "_usage_snapshot",
        "_usage_transformer",
    )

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
        self._parser = _FastBytesSSEParser(max_frame_chars=max_frame_chars)

        self._content = StreamText()
        self._reasoning = StreamText()
        self._tool_calls = _ToolCallBuffer()
        self._finish_reason: str | None = None
        self._usage_snapshot: dict[str, Any] | None = None
        self._routing_meta: dict[str, Any] | None = None
        self._matched_stop: str | None = None
        self._upstream_provider: str | None = None
        self._last_error: tuple[int, str | None] | None = None
        self._last_error_raw: Any = None

        self._committed = False
        self._saw_first_token = False
        self._saw_reasoning = False
        self._hidden_reasoning_reported = False
        self._terminal: TerminalState = "open"

    @property
    def completion_id(self) -> str:
        """Uniform completion identifier stamped onto every downstream frame."""
        return self._completion_id

    @property
    def matched_stop(self) -> str | None:
        """Stop string reported by the upstream engine, if any."""
        return self._matched_stop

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

    def feed_chunk(self, raw_upstream_bytes: bytes) -> StreamBatchStep:
        """Consume raw upstream bytes and emit one merged Chat SSE batch."""
        if self._terminal != "open":
            return StreamBatchStep(terminal=self._terminal)
        payloads = self._parser.feed(raw_upstream_bytes)
        return self._process_payloads(payloads, at_eof=False)

    def flush_eof(self) -> StreamBatchStep:
        """Finalize or mark incomplete on upstream EOF."""
        if self._terminal != "open":
            return StreamBatchStep(terminal=self._terminal)
        had_incomplete_utf8 = self._parser.has_incomplete_utf8
        payloads = self._parser.flush()
        return self._process_payloads(
            payloads,
            at_eof=True,
            had_incomplete_utf8=had_incomplete_utf8,
        )

    def final_message(self) -> dict[str, Any]:
        """Return the assembled OpenAI chat completion snapshot."""
        content_text = self._content.text
        reasoning_text = self._reasoning.text
        tool_calls = self._tool_calls.to_list()
        message: dict[str, Any] = {
            "role": "assistant",
            "content": content_text if content_text else None,
        }
        if reasoning_text:
            message["reasoning_content"] = reasoning_text
        if tool_calls:
            message["tool_calls"] = tool_calls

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

    def _process_payloads(
        self,
        payloads: list[bytes],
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

        strict_mode = self._mode is SerializerMode.STRICT_OPENAI
        resp_model = self._response_model
        cid = self._completion_id
        suppress_empty = self._suppress_empty_terminal
        suppress_error = self._suppress_error_frame

        for raw in payloads:
            if self._terminal != "open":
                break
            data_frame_count += 1
            if raw == b"[DONE]":
                self._terminal = "done"
                if self._emit_done_sentinel:
                    out_parts.append(_DONE_FRAME)
                break

            parsed, ok = _decode_json_bytes(raw)
            if not ok or not isinstance(parsed, dict):
                if at_eof:
                    truncated_json = True
                    break
                if suppress_empty:
                    logger.warning(
                        "[OpenAICompat] Failed to parse chunk: %s",
                        raw[:100].decode("utf-8", "replace"),
                    )
                    continue
                safe_raw = raw.decode("utf-8", "replace").encode("utf-8")
                out_parts.append(b"data: " + safe_raw + b"\n\n")
                self._committed = True
                continue

            # Fast path for common steady-state frames (no error, no _routing, no usage).
            if (
                "error" not in parsed
                and "_routing" not in parsed
                and "usage" not in parsed
                and "provider" not in parsed
                and "_matched_stop" not in parsed
            ):
                choices = parsed.get("choices")
                if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
                    c0 = choices[0]
                    fr = c0.get("finish_reason")
                    if fr not in ("error", "abort"):
                        delta = c0.get("delta")
                        if isinstance(delta, dict):
                            if isinstance(fr, str) and fr:
                                self._finish_reason = fr
                                for ms_key in ("matched_stop", "stop_reason"):
                                    ms_val = c0.get(ms_key)
                                    if isinstance(ms_val, str) and ms_val:
                                        self._matched_stop = ms_val
                                        break
                            raw_content = delta.get("content")
                            content_piece = (
                                raw_content if isinstance(raw_content, str) and raw_content else ""
                            )
                            reasoning_piece = _extract_reasoning_piece(delta)
                            raw_tcs = delta.get("tool_calls")
                            tc_list = (
                                [tc for tc in raw_tcs if isinstance(tc, dict)]
                                if isinstance(raw_tcs, list) and raw_tcs
                                else []
                            )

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

                            should_forward = True
                            if strict_mode:
                                has_r = (
                                    bool(delta.get("reasoning_content"))
                                    or bool(delta.get("reasoning"))
                                    or bool(delta.get("thinking"))
                                )
                                if has_r:
                                    if not delta.get("content") and not delta.get("tool_calls"):
                                        should_forward = False
                                    else:
                                        delta.pop("reasoning_content", None)
                                        delta.pop("reasoning", None)
                                        delta.pop("thinking", None)

                            if should_forward and not (
                                suppress_empty and not has_meaningful and c0.get("logprobs") is None
                            ):
                                if suppress_empty and fr is not None:
                                    c0["finish_reason"] = None
                                if parsed.get("object") == "chat.completion.chunk":
                                    parsed["id"] = cid
                                if resp_model is not None and "model" in parsed:
                                    parsed["model"] = resp_model
                                out_parts.append(b"data: " + _encode_json(parsed) + b"\n\n")
                                self._committed = True
                            continue

            # General path (errors, _routing, usage, provider, multi-choice, etc.).
            err_info = _extract_error_info(parsed)
            if err_info is not None:
                err = (err_info[0], err_info[1])
                self._terminal = "error"
                self._last_error = err
                self._last_error_raw = err_info[2]
                if not self._committed:
                    pre_commit_error = err
                elif not suppress_error:
                    out_parts.append(b"data: " + _encode_json(parsed) + b"\n\n")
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
            tc_list = []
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
                suppress_empty and (not choices or (not has_meaningful and not choice_has_logprobs))
            ):
                out_json = result.chunk_json if result.chunk_json is not None else parsed
                stamp_completion_id(out_json, cid)
                if resp_model is not None:
                    out_json.pop("provider", None)
                    if "model" in out_json:
                        out_json["model"] = resp_model
                if suppress_empty:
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
                out_parts.append(b"data: " + _encode_json(out_json) + b"\n\n")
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


class MsgspecOpenAIToAnthropicStreamCodec:
    """Pure-Python ``msgspec`` buffer-batched OpenAI Chat -> Anthropic Messages SSE codec."""

    __slots__ = (
        "_aborted",
        "_block_buffers",
        "_blocks",
        "_closed",
        "_committed",
        "_content",
        "_current_text_index",
        "_current_thinking_index",
        "_deferred_abort_bytes",
        "_finish_reason",
        "_hidden_reasoning_reported",
        "_last_error",
        "_last_error_raw",
        "_matched_stop",
        "_message_id",
        "_model",
        "_next_index",
        "_open_tool",
        "_parser",
        "_pending_events",
        "_reasoning",
        "_reasoning_asked",
        "_routing_meta",
        "_saw_first_token",
        "_saw_reasoning",
        "_started",
        "_stop_reason",
        "_stop_sequence",
        "_stop_sequences",
        "_terminal",
        "_tool_args_cls",
        "_tool_calls",
        "_tool_state",
        "_tool_text",
        "_upstream_provider",
        "_upstream_usage",
        "_usage",
        "_usage_snapshot",
    )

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
        from serving.adapters.anthropic_translator import _ToolArguments

        self._tool_args_cls = _ToolArguments
        self._model = model
        self._message_id = message_id or f"msg_{uuid.uuid4().hex[:24]}"
        self._stop_sequences = list(stop_sequences) if stop_sequences is not None else None
        self._reasoning_asked = bool(reasoning_asked)
        self._parser = _FastBytesSSEParser(max_frame_chars=max_frame_chars)

        self._started = False
        self._closed = False
        self._aborted = False
        self._current_thinking_index: int | None = None
        self._current_text_index: int | None = None
        self._pending_events: deque[tuple[str, Any]] = deque()
        self._tool_state: dict[int, dict[str, Any]] = {}
        self._open_tool: int | None = None
        self._next_index = 0
        self._finish_reason: str | None = None
        self._usage: dict[str, int] = {
            "input_tokens": max(0, int(input_tokens_estimate)),
            "output_tokens": 0,
        }
        self._upstream_usage: dict[str, Any] | None = None

        self._content = StreamText()
        self._reasoning = StreamText()
        self._tool_text = StreamText()
        self._tool_calls = _ToolCallBuffer()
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
        out: list[bytes] = []
        self._abort_translator(out)
        return prefix + b"".join(out)

    def feed_chunk(self, raw_upstream_bytes: bytes) -> StreamBatchStep:
        """Consume raw upstream OpenAI SSE bytes and return translated Anthropic SSE bytes."""
        if self._terminal != "open":
            return StreamBatchStep(terminal=self._terminal)
        payloads = self._parser.feed(raw_upstream_bytes)
        return self._process_payloads(payloads, at_eof=False)

    def flush_eof(self) -> StreamBatchStep:
        """Finalize or abort the translated Anthropic stream on upstream EOF."""
        if self._terminal != "open":
            return StreamBatchStep(terminal=self._terminal)
        had_incomplete_utf8 = self._parser.has_incomplete_utf8
        payloads = self._parser.flush()
        return self._process_payloads(
            payloads,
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
                    parsed, ok = _decode_json_bytes(raw_json.encode("utf-8", "surrogatepass"))
                    blk["input"] = parsed if ok and isinstance(parsed, dict) else {}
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
            "usage": dict(self._usage),
        }
        if self._routing_meta is not None:
            result["_routing"] = dict(self._routing_meta)
        return result

    # --- Direct msgspec Anthropic SSE emission helpers ---

    def _emit_message_start(self, out: list[bytes]) -> None:
        self._started = True
        self._committed = True
        payload = {
            "type": "message_start",
            "message": {
                "id": self._message_id,
                "type": "message",
                "role": "assistant",
                "model": self._model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": dict(self._usage),
            },
        }
        out.append(b"event: message_start\ndata: " + _encode_json(payload) + b"\n\n")

    def _emit_block_stop(self, index: int, out: list[bytes]) -> None:
        self._committed = True
        out.append(
            b"event: content_block_stop\ndata: "
            + _encode_json({"type": "content_block_stop", "index": index})
            + b"\n\n"
        )

    def _close_visible_blocks(self, out: list[bytes]) -> None:
        if self._current_thinking_index is not None:
            self._emit_block_stop(self._current_thinking_index, out)
            self._current_thinking_index = None
        if self._current_text_index is not None:
            self._emit_block_stop(self._current_text_index, out)
            self._current_text_index = None

    def _emit_thinking(self, text: str, out: list[bytes]) -> None:
        if self._current_text_index is not None:
            self._emit_block_stop(self._current_text_index, out)
            self._current_text_index = None
        if self._current_thinking_index is None:
            idx = self._next_index
            self._next_index += 1
            self._current_thinking_index = idx
            self._blocks[idx] = {"type": "thinking", "thinking": "", "signature": ""}
            self._block_buffers[idx] = StreamText()
            self._committed = True
            out.append(
                b"event: content_block_start\ndata: "
                + _encode_json(
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
                    }
                )
                + b"\n\n"
            )
        idx = self._current_thinking_index
        self._block_buffers[idx].append(text)
        self._committed = True
        out.append(
            b"event: content_block_delta\ndata: "
            + _encode_json(
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {"type": "thinking_delta", "thinking": text},
                }
            )
            + b"\n\n"
        )

    def _emit_text(self, text: str, out: list[bytes]) -> None:
        if self._current_thinking_index is not None:
            self._emit_block_stop(self._current_thinking_index, out)
            self._current_thinking_index = None
        if self._current_text_index is None:
            idx = self._next_index
            self._next_index += 1
            self._current_text_index = idx
            self._blocks[idx] = {"type": "text", "text": ""}
            self._block_buffers[idx] = StreamText()
            self._committed = True
            out.append(
                b"event: content_block_start\ndata: "
                + _encode_json(
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {"type": "text", "text": ""},
                    }
                )
                + b"\n\n"
            )
        idx = self._current_text_index
        self._block_buffers[idx].append(text)
        self._committed = True
        out.append(
            b"event: content_block_delta\ndata: "
            + _encode_json(
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {"type": "text_delta", "text": text},
                }
            )
            + b"\n\n"
        )

    def _open_tool_block(self, tool_idx: int, out: list[bytes]) -> None:
        self._close_visible_blocks(out)
        call = self._tool_state[tool_idx]
        aidx = self._next_index
        self._next_index += 1
        call["anthropic_index"] = aidx
        call["opened"] = True
        self._open_tool = tool_idx
        self._blocks[aidx] = {
            "type": "tool_use",
            "id": call["id"],
            "name": call["name"],
            "input": {},
        }
        self._block_buffers[aidx] = StreamText()
        self._committed = True
        out.append(
            b"event: content_block_start\ndata: "
            + _encode_json(
                {
                    "type": "content_block_start",
                    "index": aidx,
                    "content_block": {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": {},
                    },
                }
            )
            + b"\n\n"
        )
        backlog = call["arguments"].text()
        if backlog:
            self._emit_tool_json_delta(aidx, backlog, out)

    def _emit_tool_json_delta(self, aidx: int, partial: str, out: list[bytes]) -> None:
        self._block_buffers[aidx].append(partial)
        self._committed = True
        out.append(
            b"event: content_block_delta\ndata: "
            + _encode_json(
                {
                    "type": "content_block_delta",
                    "index": aidx,
                    "delta": {"type": "input_json_delta", "partial_json": partial},
                }
            )
            + b"\n\n"
        )

    def _close_open_tool(self, out: list[bytes]) -> None:
        if self._open_tool is None:
            return
        tool_idx = self._open_tool
        self._open_tool = None
        call = self._tool_state[tool_idx]
        call["closed"] = True
        self._emit_block_stop(call["anthropic_index"], out)

    def _drain_pending_events(self, *, finalizing: bool, out: list[bytes]) -> None:
        while self._pending_events:
            kind, value = self._pending_events[0]
            if kind == "tool":
                call = self._tool_state[value]
                if call["opened"] or call["closed"]:
                    self._pending_events.popleft()
                    continue
                if self._open_tool is not None:
                    open_call = self._tool_state[self._open_tool]
                    if not finalizing and not open_call["arguments"].complete():
                        return
                    self._close_open_tool(out)
                    continue
                self._pending_events.popleft()
                if finalizing and not call["id"] and not call["name"] and not call["arguments"]:
                    continue
                self._open_tool_block(value, out)
                if finalizing or (self._pending_events and call["arguments"].complete()):
                    self._close_open_tool(out)
                    continue
                return

            if self._open_tool is not None:
                open_call = self._tool_state[self._open_tool]
                if not finalizing and not open_call["arguments"].complete():
                    return
                self._close_open_tool(out)
                continue
            self._pending_events.popleft()
            if kind == "thinking":
                self._emit_thinking(value, out)
            else:
                self._emit_text(value, out)

    def _handle_content_event(self, kind: str, text: str, out: list[bytes]) -> None:
        if self._open_tool is None and not self._pending_events:
            if kind == "thinking":
                self._emit_thinking(text, out)
            else:
                self._emit_text(text, out)
            return
        self._pending_events.append((kind, text))
        before = len(self._pending_events)
        self._drain_pending_events(finalizing=False, out=out)
        if len(self._pending_events) == before:
            out.append(_ACTIVITY_FRAME)

    def _emit_tool_call_delta(self, tc: dict[str, Any], out: list[bytes]) -> None:
        raw_idx = tc.get("index", 0)
        if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
            raise ValueError(
                f"tool call index must be an integer, got {type(raw_idx).__name__}; "
                "argument fragments cannot be attributed to a call"
            )
        idx = raw_idx
        call = self._tool_state.get(idx)
        if call is None:
            call = {
                "anthropic_index": None,
                "id": "",
                "name": "",
                "arguments": self._tool_args_cls(),
                "opened": False,
                "closed": False,
            }
            self._tool_state[idx] = call
            self._pending_events.append(("tool", idx))

        tc_id = tc.get("id")
        if isinstance(tc_id, str) and tc_id and not call["id"]:
            call["id"] = tc_id
        fn = tc.get("function")
        partial = ""
        if isinstance(fn, dict):
            fn_name = fn.get("name")
            if isinstance(fn_name, str) and fn_name and not call["name"]:
                call["name"] = fn_name
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                partial = raw_args
            elif isinstance(raw_args, dict):
                partial = _encode_json(raw_args).decode("utf-8")

        if call["closed"]:
            if partial and partial.strip():
                raise ValueError(
                    f"tool call index {idx} received non-whitespace arguments after its "
                    "tool_use block was closed; a complete JSON value cannot be extended"
                )
            return

        if partial:
            call["arguments"].append(partial)

        if call["opened"]:
            if partial:
                self._emit_tool_json_delta(call["anthropic_index"], partial, out)
            self._drain_pending_events(finalizing=False, out=out)
            return

        self._drain_pending_events(finalizing=False, out=out)
        if not call["opened"] and partial:
            out.append(_ACTIVITY_FRAME)

    def _update_usage(self, raw_usage: dict[str, Any]) -> None:
        from serving.adapters.anthropic_translator import (
            anthropic_output_tokens,
            extract_cache_tokens,
            openai_usage_record,
            usage_count,
        )

        if self._upstream_usage is None:
            self._upstream_usage = dict(raw_usage)
        else:
            self._upstream_usage.update(raw_usage)
        cache_read, cache_write = extract_cache_tokens(raw_usage)
        prompt_tokens = usage_count(raw_usage.get("prompt_tokens"), field="prompt_tokens")
        input_tokens = max(0, prompt_tokens - (cache_read or 0) - (cache_write or 0))
        if "prompt_tokens" in raw_usage:
            self._usage["input_tokens"] = input_tokens
        if self._upstream_usage.get("completion_tokens") is not None:
            self._usage["output_tokens"] = anthropic_output_tokens(
                openai_usage_record(self._upstream_usage)
            )
        if cache_read is not None:
            self._usage["cache_read_input_tokens"] = cache_read
        if cache_write is not None:
            self._usage["cache_creation_input_tokens"] = cache_write

    def _finalize_translator(self, out: list[bytes]) -> None:
        if self._closed or self._aborted:
            return
        from serving.adapters.anthropic_translator import _FINISH_REASON_MAP, _stop_sequence_hit

        if not self._started:
            self._emit_message_start(out)
        self._drain_pending_events(finalizing=True, out=out)
        self._close_open_tool(out)
        self._close_visible_blocks(out)

        has_tools = bool(self._tool_state) or bool(self._tool_calls)
        eff_fr = (
            "tool_calls"
            if (has_tools and self._finish_reason in (None, "", "stop"))
            else (self._finish_reason or "stop")
        )
        stop_reason = _FINISH_REASON_MAP.get(eff_fr, "end_turn")
        stop_sequence: str | None = None
        if stop_reason == "end_turn":
            stop_sequence = _stop_sequence_hit(self._matched_stop, self._stop_sequences)
            if stop_sequence is not None:
                stop_reason = "stop_sequence"
        self._stop_reason = stop_reason
        self._stop_sequence = stop_sequence
        self._committed = True

        if not self._upstream_usage or self._upstream_usage.get("completion_tokens") is None:
            from serving.utils.tokens import estimate_text_tokens

            total_content = self._content.text + self._reasoning.text
            self._usage["output_tokens"] = int(estimate_text_tokens(total_content)) + int(
                estimate_text_tokens(self._tool_text.text)
            )

        delta_usage: dict[str, int] = {
            "input_tokens": self._usage.get("input_tokens", 0),
            "output_tokens": self._usage["output_tokens"],
        }
        if "cache_read_input_tokens" in self._usage:
            delta_usage["cache_read_input_tokens"] = self._usage["cache_read_input_tokens"]
        if "cache_creation_input_tokens" in self._usage:
            delta_usage["cache_creation_input_tokens"] = self._usage["cache_creation_input_tokens"]

        out.append(
            b"event: message_delta\ndata: "
            + _encode_json(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": stop_sequence},
                    "usage": delta_usage,
                }
            )
            + b"\n\n"
        )
        out.append(_MESSAGE_STOP_FRAME)
        self._closed = True

    def _abort_translator(self, out: list[bytes]) -> None:
        if self._closed or self._aborted:
            return
        self._aborted = True
        if not self._started:
            return
        self._drain_pending_events(finalizing=True, out=out)
        self._close_open_tool(out)
        self._close_visible_blocks(out)

    def _process_payloads(
        self,
        payloads: list[bytes],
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

        for raw in payloads:
            if self._terminal != "open":
                break
            data_frame_count += 1
            if raw == b"[DONE]":
                self._terminal = "done"
                self._finalize_translator(out_parts)
                break

            parsed, ok = _decode_json_bytes(raw)
            if not ok or not isinstance(parsed, dict):
                if at_eof:
                    truncated_json = True
                    break
                continue

            if "error" in parsed or (
                isinstance(parsed.get("choices"), list)
                and any(
                    isinstance(c, dict) and c.get("finish_reason") in ("error", "abort")
                    for c in parsed["choices"]
                )
            ):
                err_info = _extract_error_info(parsed)
                if err_info is not None:
                    err = (err_info[0], err_info[1])
                    self._terminal = "error"
                    self._last_error = err
                    self._last_error_raw = err_info[2]
                    if not self._committed:
                        pre_commit_error = err
                        discarded: list[bytes] = []
                        self._abort_translator(discarded)
                    else:
                        self._abort_translator(out_parts)
                    break

            raw_usage = parsed.get("usage")
            frame_comp: int | None = None
            if isinstance(raw_usage, dict) and raw_usage:
                self._usage_snapshot = {**(self._usage_snapshot or {}), **raw_usage}
                batch_usage = dict(self._usage_snapshot)
                frame_comp = _valid_usage_token_count(raw_usage.get("completion_tokens"))
                if not self._closed and not self._aborted:
                    self._update_usage(raw_usage)
                if frame_comp is not None:
                    usage_completion_tokens = frame_comp
                    trailing_output_frames = 0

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

            choices = parsed.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                continue

            choice0 = choices[0]
            if self._matched_stop is None:
                for ms_key in ("matched_stop", "stop_reason"):
                    ms_val = choice0.get(ms_key)
                    if isinstance(ms_val, str) and ms_val:
                        self._matched_stop = ms_val
                        break

            delta = choice0.get("delta")
            content_piece = ""
            reasoning_piece = ""
            tc_list: list[dict[str, Any]] = []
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
                            self._tool_text.append(_encode_json(fn_args).decode("utf-8"))

            has_meaningful = bool(content_piece or reasoning_piece or tc_list)
            if has_meaningful:
                output_frame_count += 1
                if frame_comp is None:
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

            if self._closed or self._aborted:
                continue

            if not self._started:
                self._emit_message_start(out_parts)
            if reasoning_piece:
                self._handle_content_event("thinking", reasoning_piece, out_parts)
            if content_piece:
                self._handle_content_event("text", content_piece, out_parts)
            if tc_list:
                try:
                    for tc in tc_list:
                        self._emit_tool_call_delta(tc, out_parts)
                except Exception:
                    self._deferred_abort_bytes = b"".join(out_parts)
                    raise

        if at_eof and self._terminal == "open":
            if not had_incomplete_utf8 and not truncated_json and self._finish_reason is not None:
                self._terminal = "done"
                self._finalize_translator(out_parts)
            else:
                self._terminal = "incomplete"
                self._abort_translator(out_parts)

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
