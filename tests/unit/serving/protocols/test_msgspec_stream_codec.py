"""Parity, fuzzing, and adversarial tests for pure-Python ``msgspec`` streaming codecs.

Verifies semantic/event/metadata parity of ``MsgspecChatStreamCodec`` and
``MsgspecOpenAIToAnthropicStreamCodec`` against ``PythonChatStreamCodec``,
``PythonOpenAIToAnthropicStreamCodec``, and (when installed) native Rust
``RustChatStreamCodec`` / ``RustOpenAIToAnthropicStreamCodec`` across chunk
splits, CRLF straddling, split multibyte UTF-8, lone UTF-16 surrogates,
tool-call interleaving, ``_routing`` / usage / errors, and randomized streams.
"""

from __future__ import annotations

import json
import random
from typing import Any

import pytest

from serving.protocols.msgspec_stream_codec import (
    MsgspecChatStreamCodec,
    MsgspecOpenAIToAnthropicStreamCodec,
)
from serving.protocols.openai_chat_serializer import SerializerMode
from serving.protocols.stream_codec import (
    PythonChatStreamCodec,
    PythonOpenAIToAnthropicStreamCodec,
    create_chat_stream_codec,
    create_openai_to_anthropic_stream_codec,
    get_stream_codec_backend,
)
from serving.servers.sse import SSEFrameTooLarge, SSEParser

CHUNK_SPLITS = (1, 7, 4096, 65536)


def _iter_chunks(raw: bytes, size: int) -> list[bytes]:
    return [raw[i : i + size] for i in range(0, len(raw), size)] or [b""]


def _parse_sse_events(wire: bytes) -> list[tuple[str | None, Any]]:
    parser = SSEParser()
    msgs = parser.feed(wire) + parser.flush()
    out: list[tuple[str | None, Any]] = []
    for msg in msgs:
        if not msg.data:
            continue
        if msg.data == "[DONE]":
            out.append((msg.event, "[DONE]"))
        else:
            try:
                out.append((msg.event, json.loads(msg.data)))
            except json.JSONDecodeError:
                out.append((msg.event, msg.data))
    return out


def _drive(codec: Any, raw: bytes, chunk_size: int) -> dict[str, Any]:
    wire = bytearray()
    content: list[str] = []
    reasoning: list[str] = []
    tool_deltas: list[dict[str, Any]] = []
    first_token_count = 0
    hidden_count = 0
    last_usage = None
    last_routing = None
    pre_err = None
    terminal = "open"

    for piece in _iter_chunks(raw, chunk_size):
        step = codec.feed_chunk(piece)
        wire.extend(step.downstream_bytes)
        if step.content_delta:
            content.append(step.content_delta)
        if step.reasoning_delta:
            reasoning.append(step.reasoning_delta)
        tool_deltas.extend(step.tool_call_deltas)
        if step.saw_first_token:
            first_token_count += 1
        if step.saw_hidden_reasoning:
            hidden_count += 1
        if step.usage_snapshot is not None:
            last_usage = step.usage_snapshot
        if step.routing_meta is not None:
            last_routing = step.routing_meta
        if step.pre_commit_error is not None:
            pre_err = step.pre_commit_error
        terminal = step.terminal

    eof = codec.flush_eof()
    wire.extend(eof.downstream_bytes)
    if eof.content_delta:
        content.append(eof.content_delta)
    if eof.reasoning_delta:
        reasoning.append(eof.reasoning_delta)
    tool_deltas.extend(eof.tool_call_deltas)
    if eof.saw_first_token:
        first_token_count += 1
    if eof.saw_hidden_reasoning:
        hidden_count += 1
    if eof.usage_snapshot is not None:
        last_usage = eof.usage_snapshot
    if eof.routing_meta is not None:
        last_routing = eof.routing_meta
    if eof.pre_commit_error is not None:
        pre_err = eof.pre_commit_error
    terminal = eof.terminal

    return {
        "events": _parse_sse_events(bytes(wire)),
        "wire": bytes(wire),
        "content": "".join(content),
        "reasoning": "".join(reasoning),
        "tool_deltas": tool_deltas,
        "first_token_count": first_token_count,
        "hidden_count": hidden_count,
        "usage": last_usage,
        "routing": last_routing,
        "pre_err": pre_err,
        "terminal": terminal,
        "final_message": codec.final_message(),
    }


def _sse_frame(obj: Any, sep: bytes = b"\n\n") -> bytes:
    if isinstance(obj, str):
        return f"data: {obj}".encode() + sep
    return f"data: {json.dumps(obj, ensure_ascii=False)}".encode() + sep


@pytest.mark.parametrize("chunk_size", CHUNK_SPLITS)
@pytest.mark.parametrize(
    "mode", [SerializerMode.REASONING_PASSTHROUGH, SerializerMode.STRICT_OPENAI]
)
def test_msgspec_chat_parity_complex_stream(chunk_size: int, mode: SerializerMode) -> None:
    """MsgspecChatStreamCodec matches PythonChatStreamCodec across UTF-8, CRLF, tools, routing."""
    raw = b"".join(
        [
            _sse_frame({"_routing": {"provider": "p1", "endpoint_id": "m:p1"}}, b"\r\n\r\n"),
            _sse_frame(
                {
                    "id": "up-1",
                    "object": "chat.completion.chunk",
                    "model": "upstream-m",
                    "provider": "sub-prov",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "reasoning_content": "思考🤔"},
                            "finish_reason": None,
                        }
                    ],
                },
                b"\r\n\r\n",
            ),
            _sse_frame(
                {
                    "id": "up-2",
                    "object": "chat.completion.chunk",
                    "model": "upstream-m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "Hello 世界 🚀\u2028line"},
                            "finish_reason": None,
                        }
                    ],
                }
            ),
            _sse_frame(
                {
                    "id": "up-3",
                    "object": "chat.completion.chunk",
                    "model": "upstream-m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_0",
                                        "type": "function",
                                        "function": {"name": "search", "arguments": '{"q":'},
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            ),
            _sse_frame(
                {
                    "id": "up-4",
                    "object": "chat.completion.chunk",
                    "model": "upstream-m",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [{"index": 0, "function": {"arguments": '"hi"}'}}]
                            },
                            "finish_reason": "tool_calls",
                            "matched_stop": "STOP_SEQ",
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 9, "total_tokens": 21},
                }
            ),
            b"data: [DONE]\n\n",
        ]
    )

    py_codec = PythonChatStreamCodec(
        model="m",
        completion_id="chatcmpl-fixed",
        serializer_mode=mode,
        response_model="public-m",
        reasoning_asked=True,
    )
    ms_codec = MsgspecChatStreamCodec(
        model="m",
        completion_id="chatcmpl-fixed",
        serializer_mode=mode,
        response_model="public-m",
        reasoning_asked=True,
    )
    py_res = _drive(py_codec, raw, chunk_size)
    ms_res = _drive(ms_codec, raw, chunk_size)

    for key in (
        "events",
        "content",
        "reasoning",
        "tool_deltas",
        "first_token_count",
        "hidden_count",
        "usage",
        "routing",
        "pre_err",
        "terminal",
        "final_message",
    ):
        assert ms_res[key] == py_res[key], f"mismatch on {key} (split={chunk_size}, mode={mode})"
    assert ms_codec.upstream_provider == py_codec.upstream_provider == "sub-prov"
    assert ms_codec.matched_stop == py_codec.matched_stop == "STOP_SEQ"


@pytest.mark.parametrize("chunk_size", CHUNK_SPLITS)
def test_msgspec_anthropic_parity_thinking_text_parallel_tools(chunk_size: int) -> None:
    """MsgspecOpenAIToAnthropicStreamCodec matches PythonOpenAIToAnthropicStreamCodec."""
    raw = b"".join(
        [
            _sse_frame({"_routing": {"provider": "cloud", "endpoint_id": "m:cloud"}}),
            _sse_frame(
                {
                    "id": "1",
                    "provider": "sub-or",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"reasoning_content": "plan 思考"},
                            "finish_reason": None,
                        }
                    ],
                },
                b"\r\n\r\n",
            ),
            _sse_frame(
                {
                    "id": "1",
                    "choices": [{"index": 0, "delta": {"content": "ok 🚀"}, "finish_reason": None}],
                }
            ),
            _sse_frame(
                {
                    "id": "1",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "c0",
                                        "type": "function",
                                        "function": {"name": "f0", "arguments": '{"a":'},
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            ),
            _sse_frame(
                {
                    "id": "1",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 1,
                                        "id": "c1",
                                        "type": "function",
                                        "function": {"name": "f1", "arguments": "{}"},
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            ),
            _sse_frame(
                {
                    "id": "1",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 50,
                        "completion_tokens": 12,
                        "prompt_tokens_details": {"cached_tokens": 10},
                        "completion_tokens_details": {"reasoning_tokens": 5},
                    },
                }
            ),
            b"data: [DONE]\n\n",
        ]
    )

    py_codec = PythonOpenAIToAnthropicStreamCodec(
        model="claude-agent",
        input_tokens_estimate=20,
        stop_sequences=["END"],
        message_id="msg_fixed_1",
        reasoning_asked=True,
    )
    ms_codec = MsgspecOpenAIToAnthropicStreamCodec(
        model="claude-agent",
        input_tokens_estimate=20,
        stop_sequences=["END"],
        message_id="msg_fixed_1",
        reasoning_asked=True,
    )
    py_res = _drive(py_codec, raw, chunk_size)
    ms_res = _drive(ms_codec, raw, chunk_size)

    for key in (
        "events",
        "content",
        "reasoning",
        "tool_deltas",
        "first_token_count",
        "hidden_count",
        "usage",
        "routing",
        "pre_err",
        "terminal",
        "final_message",
    ):
        assert ms_res[key] == py_res[key], f"mismatch on {key} (split={chunk_size})"
    assert (b": keepalive\n\n" in ms_res["wire"]) == (b": keepalive\n\n" in py_res["wire"])
    assert ms_codec.upstream_provider == py_codec.upstream_provider == "sub-or"


def test_msgspec_adversarial_surrogates_invalid_utf8_and_limits() -> None:
    """Lone UTF-16 surrogates, invalid UTF-8 bytes, and max_frame_chars match Python codec."""
    # Lone surrogate escape in JSON payload
    surrogate_raw = (
        b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"hi\\ud800end"},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    py_c = PythonChatStreamCodec(model="m", completion_id="c1")
    ms_c = MsgspecChatStreamCodec(model="m", completion_id="c1")
    assert (
        _drive(ms_c, surrogate_raw, 7)["final_message"]
        == _drive(py_c, surrogate_raw, 7)["final_message"]
    )
    assert (
        _drive(MsgspecOpenAIToAnthropicStreamCodec(model="m", message_id="m1"), surrogate_raw, 7)[
            "final_message"
        ]
        == _drive(PythonOpenAIToAnthropicStreamCodec(model="m", message_id="m1"), surrogate_raw, 7)[
            "final_message"
        ]
    )

    # Invalid raw UTF-8 byte replaced with U+FFFD
    bad_utf8 = (
        b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"a\xffb"},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    assert (
        _drive(MsgspecChatStreamCodec(model="m", completion_id="c1"), bad_utf8, 3)["final_message"]
        == _drive(PythonChatStreamCodec(model="m", completion_id="c1"), bad_utf8, 3)[
            "final_message"
        ]
    )

    # Oversized frame raises SSEFrameTooLarge
    with pytest.raises(SSEFrameTooLarge):
        MsgspecChatStreamCodec(model="m", max_frame_chars=32).feed_chunk(b"data: " + b"x" * 64)

    # Factory honors HI_STREAM_CODEC_BACKEND=msgspec
    assert get_stream_codec_backend() in ("msgspec", "python")


def test_msgspec_factory_env_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default backend is msgspec; HI_STREAM_CODEC_BACKEND overrides deterministically."""
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)
    assert get_stream_codec_backend() == "msgspec"
    assert isinstance(create_chat_stream_codec(model="m"), MsgspecChatStreamCodec)
    assert isinstance(
        create_openai_to_anthropic_stream_codec(model="m"), MsgspecOpenAIToAnthropicStreamCodec
    )
    monkeypatch.setenv("HI_STREAM_CODEC_BACKEND", "msgspec")
    assert get_stream_codec_backend() == "msgspec"
    assert isinstance(create_chat_stream_codec(model="m"), MsgspecChatStreamCodec)
    assert isinstance(
        create_openai_to_anthropic_stream_codec(model="m"), MsgspecOpenAIToAnthropicStreamCodec
    )
    monkeypatch.setenv("HI_STREAM_CODEC_BACKEND", "python")
    assert get_stream_codec_backend() == "python"
    assert isinstance(create_chat_stream_codec(model="m"), PythonChatStreamCodec)
    assert isinstance(
        create_openai_to_anthropic_stream_codec(model="m"), PythonOpenAIToAnthropicStreamCodec
    )


def test_msgspec_differential_fuzz_500_streams() -> None:
    """Randomized differential fuzzing across Chat and Anthropic codecs against Python."""
    rng = random.Random(20261228)
    for trial in range(250):
        frames: list[bytes] = []
        sep = b"\r\n\r\n" if trial % 3 == 0 else b"\n\n"
        if trial % 4 == 0:
            frames.append(_sse_frame({"_routing": {"provider": "p", "endpoint_id": "m:p"}}, sep))
        n_deltas = rng.randint(1, 10)
        for i in range(n_deltas):
            kind = rng.choice(["text", "reasoning", "tool", "empty"])
            delta: dict[str, Any] = {}
            if kind == "text":
                delta["content"] = rng.choice(["hi ", "世界", "🔥", 'a"b\\c\n', ""])
            elif kind == "reasoning":
                delta[rng.choice(["reasoning_content", "reasoning", "thinking"])] = rng.choice(
                    ["step ", "思考", ""]
                )
            elif kind == "tool":
                idx = rng.choice([0, 1])
                delta["tool_calls"] = [
                    {
                        "index": idx,
                        "id": f"call_{idx}",
                        "type": "function",
                        "function": {
                            "name": f"fn_{idx}",
                            "arguments": rng.choice(['{"k":', '"v"}', "{}", " "]),
                        },
                    }
                ]
            fr = None
            if i == n_deltas - 1 and trial % 7 != 0:
                fr = rng.choice(["stop", "tool_calls", "length"])
            chunk: dict[str, Any] = {
                "id": f"c-{i}",
                "object": "chat.completion.chunk",
                "model": "up",
                "choices": [{"index": 0, "delta": delta, "finish_reason": fr}],
            }
            if i == n_deltas - 1 and trial % 2 == 0:
                chunk["usage"] = {"prompt_tokens": 10 + i, "completion_tokens": 5 + i}
            frames.append(_sse_frame(chunk, sep))

        end_kind = trial % 5
        if end_kind == 0:
            frames.append(b"data: [DONE]" + sep)
        elif end_kind == 1:
            frames.append(_sse_frame({"error": {"code": 502, "message": "boom"}}, sep))
        elif end_kind == 2:
            frames.append(b"data: [DONE]\n")  # unterminated clean EOF
        # else: truncated EOF (no DONE)

        raw = b"".join(frames)
        split = rng.choice([1, 2, 5, 19, 128, 4096])
        mode = (
            SerializerMode.STRICT_OPENAI if trial % 2 == 0 else SerializerMode.REASONING_PASSTHROUGH
        )
        py_c = PythonChatStreamCodec(
            model="m",
            completion_id="cid",
            serializer_mode=mode,
            suppress_empty_terminal=(trial % 3 == 0),
        )
        ms_c = MsgspecChatStreamCodec(
            model="m",
            completion_id="cid",
            serializer_mode=mode,
            suppress_empty_terminal=(trial % 3 == 0),
        )
        r_py = _drive(py_c, raw, split)
        r_ms = _drive(ms_c, raw, split)
        for k in (
            "events",
            "content",
            "reasoning",
            "usage",
            "routing",
            "pre_err",
            "terminal",
            "final_message",
        ):
            assert r_ms[k] == r_py[k], f"chat fuzz mismatch trial={trial} key={k}"

        py_a = PythonOpenAIToAnthropicStreamCodec(
            model="m", message_id="mid", input_tokens_estimate=7
        )
        ms_a = MsgspecOpenAIToAnthropicStreamCodec(
            model="m", message_id="mid", input_tokens_estimate=7
        )
        try:
            a_py = _drive(py_a, raw, split)
            py_exc = None
        except ValueError as exc:
            a_py = None
            py_exc = type(exc)
        try:
            a_ms = _drive(ms_a, raw, split)
            ms_exc = None
        except ValueError as exc:
            a_ms = None
            ms_exc = type(exc)
        assert ms_exc == py_exc, f"anthropic fuzz exc mismatch trial={trial}: {ms_exc} vs {py_exc}"
        if a_py is not None and a_ms is not None:
            for k in (
                "events",
                "content",
                "reasoning",
                "usage",
                "routing",
                "pre_err",
                "terminal",
                "final_message",
            ):
                assert a_ms[k] == a_py[k], f"anthropic fuzz mismatch trial={trial} key={k}"


# ---------------------------------------------------------------------------
# Stage 3 mandatory streaming edge-case invariants
# ---------------------------------------------------------------------------


def _make_stream_session_for_edge_cases(*, enable_batch_codec: bool = True):
    """Build a minimal StreamSession with spy log/router/cost recorders."""
    from unittest.mock import AsyncMock, MagicMock

    from serving.servers.routers.completions_stream import StreamSession
    from serving.servers.routers.routing_info import RoutingInfo

    logged_rows: list[dict[str, Any]] = []
    router_observations: list[dict[str, Any]] = []
    charged_calls: list[tuple[Any, Any]] = []

    log_store = MagicMock()

    completions_logger = MagicMock()
    completions_logger.schedule_log = MagicMock(
        side_effect=lambda _req_id, payload: logged_rows.append(payload)
    )
    completions_logger.record_routing_observation = MagicMock(
        side_effect=lambda *_a, **kw: router_observations.append(kw)
    )

    active_router = MagicMock()
    active_router.record_observation = MagicMock(
        side_effect=lambda obs: router_observations.append({"obs": obs})
    )

    cost_tracker = MagicMock()
    cost_tracker.charge = MagicMock(side_effect=lambda *a, **kw: charged_calls.append((a, kw)))
    cost_tracker.record_usage = MagicMock(
        side_effect=lambda *a, **kw: charged_calls.append((a, kw))
    )
    cost_tracker.calculate_cost = MagicMock(return_value=0.01)
    cost_tracker.log_request = AsyncMock()

    session = StreamSession(
        routing=RoutingInfo(request_id="req-edge-1", provider="p1", model="m", endpoint_id="m:p1"),
        model="m",
        messages=[{"role": "user", "content": "hi"}],
        params={"stream": True},
        request_id="req-edge-1",
        start_time=0.0,
        request_headers={},
        metadata={},
        user_id=None,
        is_synthetic_probe=False,
        suppress_synthetic_logging=False,
        log_store=log_store,
        active_router=active_router,
        cost_tracker=cost_tracker,
        completions_logger=completions_logger,
        pricing_lookup=lambda *_a, **_kw: None,
        get_adapter_config_for_provider=lambda *_a, **_kw: None,
        request_payload={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
        enable_batch_codec=enable_batch_codec,
    )
    return session, logged_rows, router_observations, charged_calls


@pytest.mark.asyncio
async def test_stream_session_truncated_raw_bytes_fails_unbilled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Truncated raw-bytes Chat stream raises incomplete error, logs non-200, and never bills."""
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    session, logged_rows, router_obs, charged = _make_stream_session_for_edge_cases()

    async def _upstream():
        yield {"_routing": {"provider": "p1", "endpoint_id": "m:p1"}}
        yield b'data: {"id":"1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n\n'

    emitted = [item async for item in session.stream(_upstream())]
    error_frames = [
        item for item in emitted if isinstance(item, dict) and isinstance(item.get("error"), dict)
    ]
    assert len(error_frames) == 1
    assert not charged
    assert logged_rows, "failure must be logged"
    last_log = logged_rows[-1]
    assert last_log.get("status_code", 200) != 200
    assert last_log.get("error") is not None
    assert any(obs.get("success") is False for obs in router_obs)


@pytest.mark.asyncio
async def test_stream_session_post_commit_raw_bytes_error_fails_unbilled_single_error_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-commit error frame in raw-bytes Chat stream emits once, logs failure, and never bills."""
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    session, logged_rows, router_obs, charged = _make_stream_session_for_edge_cases()

    async def _upstream():
        yield {"_routing": {"provider": "p1", "endpoint_id": "m:p1"}}
        yield b'data: {"id":"1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
        yield b'data: {"error":{"code":500,"message":"upstream boom"}}\n\n'

    emitted = [item async for item in session.stream(_upstream())]
    error_frames = [
        item for item in emitted if isinstance(item, dict) and isinstance(item.get("error"), dict)
    ]
    assert len(error_frames) == 1
    assert error_frames[0]["error"]["code"] == 500
    # 500 errors pass through scrub_error_for_user instead of leaking raw upstream details.
    assert "upstream boom" not in str(error_frames[0]["error"].get("message", ""))
    assert not charged
    assert logged_rows, "failure must be logged"
    last_log = logged_rows[-1]
    assert last_log.get("status_code") == 500
    assert "upstream boom" in str(last_log.get("error") or "")
    assert any(obs.get("success") is False for obs in router_obs)


@pytest.mark.asyncio
async def test_completions_gates_batch_codec_strictly_to_plain_sse() -> None:
    """enable_batch_codec=False never pushes CHAT_STREAM_CODEC_CONFIG into the reader context."""
    from serving.utils import context as req_ctx

    seen_disabled: list[Any] = []
    session_off, _, _, _ = _make_stream_session_for_edge_cases(enable_batch_codec=False)

    async def _upstream_off():
        seen_disabled.append(req_ctx.get().get(req_ctx.CHAT_STREAM_CODEC_CONFIG))
        yield {
            "id": "1",
            "object": "chat.completion.chunk",
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
        }
        yield "data: [DONE]\n\n"

    _ = [item async for item in session_off.stream(_upstream_off())]
    assert seen_disabled == [None]

    seen_enabled: list[Any] = []
    session_on, _, _, _ = _make_stream_session_for_edge_cases(enable_batch_codec=True)

    async def _upstream_on():
        seen_enabled.append(req_ctx.get().get(req_ctx.CHAT_STREAM_CODEC_CONFIG))
        yield b'data: {"id":"1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    _ = [item async for item in session_on.stream(_upstream_on())]
    assert isinstance(seen_enabled[0], dict)
    assert seen_enabled[0]["completion_id"] == session_on._completion_id


@pytest.mark.asyncio
async def test_stream_messages_from_chat_populates_usage_sink_before_message_stop_yield() -> None:
    """usage_sink is populated BEFORE the terminal message_stop frame is yielded."""
    from serving.adapters.anthropic_translator import (
        OPENAI_USAGE_SINK_KEY,
        ROUTING_SINK_KEY,
        stream_messages_from_chat,
    )

    sink: dict[str, Any] = {}

    async def _upstream():
        yield {"_routing": {"provider": "cloud", "endpoint_id": "m:cloud"}}
        yield (
            b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":40,"completion_tokens":12,'
            b'"prompt_tokens_details":{"cached_tokens":10}}}\n\n'
            b"data: [DONE]\n\n"
        )

    gen = stream_messages_from_chat(
        _upstream(),
        body={"model": "claude-agent", "messages": [{"role": "user", "content": "hi"}]},
        oai_messages=[{"role": "user", "content": "hi"}],
        oai_params={},
        usage_sink=sink,
    )
    first_frame = await anext(gen)
    assert b"event: message_stop" in first_frame
    # Immediately close after receiving the terminal frame (simulating client disconnect).
    await gen.aclose()
    assert sink["input_tokens"] == 30
    assert sink["output_tokens"] == 12
    assert sink["cache_read_input_tokens"] == 10
    assert sink[OPENAI_USAGE_SINK_KEY]["prompt_tokens"] == 40
    assert sink[OPENAI_USAGE_SINK_KEY]["completion_tokens"] == 12
    assert sink[ROUTING_SINK_KEY]["endpoint_id"] == "m:cloud"


@pytest.mark.asyncio
async def test_stream_messages_from_chat_post_commit_error_aborts_and_raises_with_status() -> None:
    """Post-commit error frame in raw-bytes Messages stream yields abort close and raises status."""
    from serving.adapters.anthropic_translator import stream_messages_from_chat
    from serving.adapters.openai_compat import UpstreamStreamError

    sink: dict[str, Any] = {}

    async def _upstream():
        yield b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
        yield b'data: {"error":{"code":502,"message":"upstream crashed"}}\n\n'

    collected: list[bytes] = []
    with pytest.raises(UpstreamStreamError) as exc_info:
        async for frame in stream_messages_from_chat(
            _upstream(),
            body={"model": "claude-agent", "messages": [{"role": "user", "content": "hi"}]},
            oai_messages=[{"role": "user", "content": "hi"}],
            oai_params={},
            usage_sink=sink,
        ):
            collected.append(frame)

    wire = b"".join(collected)
    assert b"event: content_block_stop" in wire
    assert b"event: message_stop" not in wire
    assert exc_info.value.status == 502
    assert "upstream crashed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_routed_messages_dispatcher_passes_codec_batch_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_RoutedMessagesDispatcher.stream_messages preserves CodecBatch when enabled."""
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    from routing.routers import FixedRouter
    from routing.routewise.config import RouteWiseConfig
    from routing.routewise.router import RouteWiseRouter
    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.servers.routers import anthropic_messages
    from serving.stream import CodecBatch
    from serving.utils import context as req_ctx

    cfg = ModelConfig(
        id="m-routed-batch",
        name="m-routed-batch",
        provider="cloud-oai",
        base_url="https://cloud.invalid/v1",
        endpoint_id="m-routed-batch:cloud-oai",
        deployment_type="provider_api",
        processor="default",
        pricing={"prompt": "1", "completion": "2"},
    )
    adapter = OpenAICompatAdapter(cfg)

    async def fake_stream_post_raw(*_args: Any, **_kwargs: Any):
        yield (
            b'data: {"id":"1","object":"chat.completion.chunk","model":"m-routed-batch",'
            b'"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":10,"completion_tokens":3}}\n\n'
            b"data: [DONE]\n\n"
        )

    monkeypatch.setattr(adapter.http, "stream_post_raw", fake_stream_post_raw)

    table = FixedRouter()
    table.register_route("m-routed-batch", [(adapter, 1.0)])
    rw = RouteWiseRouter(
        route_table=table,
        config=RouteWiseConfig(budget_alpha=0.0, fallback_mode="policy", random_seed=0),
    )
    dispatcher = anthropic_messages._RoutedMessagesDispatcher(
        router=rw,
        canonical="m-routed-batch",
        representative_adapter=adapter,
        modalities=frozenset({"text"}),
    )

    usage_sink: dict[str, Any] = {}
    with req_ctx.push(**{req_ctx.MESSAGES_STREAM_CODEC_CONFIG: True}):
        items = [
            item
            async for item in dispatcher.stream_messages(
                {
                    "model": "m-routed-batch",
                    "max_tokens": 32,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
                request_id="req-routed-batch-1",
                usage_sink=usage_sink,
            )
        ]

    batches = [it for it in items if isinstance(it, CodecBatch)]
    assert batches, f"expected CodecBatch items, got {[type(it).__name__ for it in items]}"
    wire = b"".join(b.wire_bytes for b in batches)
    assert b"event: message_start" in wire
    assert b'"text":"hello"' in wire or b'"text": "hello"' in wire
    assert b"event: message_stop" in wire
    assert usage_sink["output_tokens"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("winner", ["primary", "backup"])
async def test_hedged_messages_stream_no_cross_task_contextvar_error(
    winner: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hedged /v1/messages stream never raises ContextVar.reset ValueError across tasks."""
    import asyncio
    import os

    from routing.endpoint_health import EndpointHealthRegistry
    from routing.routewise.hedging import HedgedAdapter
    from serving.adapters.anthropic_translator import stream_messages_from_chat
    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.http import AsyncHTTPClient
    from serving.stream import CodecBatch
    from serving.utils import context as req_ctx

    def _make_adapter(label: str, delay_s: float) -> OpenAICompatAdapter:
        cfg = ModelConfig(
            id="m-hedged",
            name="m-hedged",
            provider=label,
            base_url=f"https://{label}.invalid/v1",
            endpoint_id=f"m-hedged:{label}",
            deployment_type="provider_api",
            processor="default",
            pricing={"prompt": "1", "completion": "2"},
        )
        ad = OpenAICompatAdapter(cfg)
        ad.http = AsyncHTTPClient()

        async def _fake_raw(*_args: Any, **_kwargs: Any):
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            yield (
                f'data: {{"id":"1","object":"chat.completion.chunk","model":"m-hedged",'
                f'"choices":[{{"index":0,"delta":{{"content":"from-{label}"}},"finish_reason":null}}]}}\n\n'
            ).encode()
            await asyncio.sleep(0.01)
            yield (
                b'data: {"id":"1","object":"chat.completion.chunk","model":"m-hedged",'
                b'"choices":[{"index":0,"delta":{"content":"-tail"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":8,"completion_tokens":4}}\n\n'
                b"data: [DONE]\n\n"
            )

        monkeypatch.setattr(ad.http, "stream_post_raw", _fake_raw)
        if os.environ.get("HI_STREAM_BATCH_CODEC", "1").strip().lower() in (
            "0",
            "false",
            "no",
            "off",
        ):

            async def _fake_str(*_args: Any, **_kwargs: Any):
                async for raw in _fake_raw():
                    for line in raw.decode("utf-8").splitlines():
                        if line:
                            yield line

            monkeypatch.setattr(ad.http, "stream_post", _fake_str)
        return ad

    msg_body = {
        "model": "m-hedged",
        "max_tokens": 32,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }

    class _TranslatedHedgeLeg:
        """Hedge leg running stream_messages_from_chat inside HedgedAdapter._race_streams."""

        def __init__(self, ad: OpenAICompatAdapter) -> None:
            self._ad = ad
            self.config = ad.config

        def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any):
            upstream = self._ad.stream_chat_completion(messages, **params)
            return stream_messages_from_chat(upstream, msg_body, messages, params, {})

    primary = _make_adapter("primary", 0.0 if winner == "primary" else 0.15)
    backup = _make_adapter("backup", 0.15 if winner == "primary" else 0.0)
    hedged = HedgedAdapter(
        primary=_TranslatedHedgeLeg(primary),  # type: ignore[arg-type]
        backup=_TranslatedHedgeLeg(backup),  # type: ignore[arg-type]
        hedge_threshold_sec=0.01,
        event_sink=EndpointHealthRegistry(),
    )

    with req_ctx.push(**{req_ctx.MESSAGES_STREAM_CODEC_CONFIG: True}):
        items = [
            it
            async for it in hedged.stream_chat_completion(
                [{"role": "user", "content": "hi"}],
                stream=True,
            )
        ]

    wire = b"".join(
        it.wire_bytes if isinstance(it, CodecBatch) else (it if isinstance(it, bytes) else b"")
        for it in items
    )
    assert f"from-{winner}".encode() in wire
    assert b"-tail" in wire
    assert b"event: message_stop" in wire


@pytest.mark.asyncio
async def test_codec_error_abort_status_string_and_refusal_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both Python and Msgspec codecs mirror non-batched abort/error/status/string/refusal rules."""
    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter, UpstreamStreamError
    from serving.http import AsyncHTTPClient
    from serving.utils import context as req_ctx

    cases: list[tuple[bytes, int, str]] = [
        (
            b'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"abort"}]}\n\n',
            502,
            "aborted",
        ),
        (
            b'data: {"id":"1","choices":[{"index":0,"delta":{},"finish_reason":"error"}]}\n\n',
            502,
            "error mid-stream",
        ),
        (
            b'data: {"error":{"status":429,"message":"concurrency limit reached"}}\n\n',
            429,
            "concurrency limit",
        ),
        (
            b'data: {"error":{"status_code":400,"message":"bad input"}}\n\n',
            400,
            "bad input",
        ),
        (
            b'data: {"error":{"code":"rate_limit_exceeded","message":"slow down"}}\n\n',
            502,
            "slow down",
        ),
        (
            b'data: {"error":"upstream exploded"}\n\n',
            502,
            "upstream exploded",
        ),
    ]

    for payload, expected_status, expected_substr in cases:
        for codec_cls in (PythonChatStreamCodec, MsgspecChatStreamCodec):
            c = codec_cls(model="m", completion_id="cid")
            step = c.feed_chunk(payload)
            assert step.terminal == "error", f"{codec_cls.__name__} missed error on {payload!r}"
            assert step.pre_commit_error is not None
            assert step.pre_commit_error[0] == expected_status
            assert expected_substr in (step.pre_commit_error[1] or "")
        for codec_cls in (PythonOpenAIToAnthropicStreamCodec, MsgspecOpenAIToAnthropicStreamCodec):
            c = codec_cls(model="m", message_id="mid")
            step = c.feed_chunk(payload)
            assert step.terminal == "error", f"{codec_cls.__name__} missed error on {payload!r}"
            assert step.pre_commit_error is not None
            assert step.pre_commit_error[0] == expected_status
            assert expected_substr in (step.pre_commit_error[1] or "")

    # Verify _stream_prepared_batched propagates status AND refusal_text onto UpstreamStreamError.
    cfg = ModelConfig(
        id="m-err",
        name="m-err",
        provider="cloud-err",
        base_url="https://err.invalid/v1",
        endpoint_id="m-err:cloud-err",
        deployment_type="provider_api",
        processor="default",
        pricing={"prompt": "1", "completion": "2"},
    )
    adapter = OpenAICompatAdapter(cfg)
    adapter.http = AsyncHTTPClient()

    async def _fake_err_raw(*_args: Any, **_kwargs: Any):
        yield b'data: {"error":{"status":429,"message":"concurrency limit exceeded"}}\n\n'

    monkeypatch.setattr(adapter.http, "stream_post_raw", _fake_err_raw)
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")

    with (
        req_ctx.push(
            **{
                req_ctx.CHAT_STREAM_CODEC_CONFIG: {
                    "completion_id": "cid-err",
                    "serializer_mode": "reasoning_passthrough",
                    "response_model": None,
                }
            }
        ),
        pytest.raises(UpstreamStreamError) as exc_info,
    ):
        _ = [
            it
            async for it in adapter.stream_chat_completion(
                [{"role": "user", "content": "hi"}], stream=True
            )
        ]
    assert exc_info.value.status == 429
    assert "concurrency limit" in exc_info.value.refusal


@pytest.mark.asyncio
async def test_combined_content_usage_strips_raw_and_direct_raw_sanitizes_billing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """suppress_empty_terminal strips raw usage; direct raw bytes sanitize+bill usage."""
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    combined = (
        b'data: {"id":"1","object":"chat.completion.chunk","model":"m",'
        b'"choices":[{"index":0,"delta":{"content":"done"},"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"cost":0.999}}\n\n'
        b"data: [DONE]\n\n"
    )
    for codec_cls in (PythonChatStreamCodec, MsgspecChatStreamCodec):
        codec = codec_cls(
            model="m",
            completion_id="cid",
            emit_done_sentinel=False,
            suppress_empty_terminal=True,
        )
        step = codec.feed_chunk(combined)
        assert step.usage_snapshot is not None
        assert step.usage_snapshot["completion_tokens"] == 5
        frames = [
            json.loads(line[6:])
            for line in step.downstream_bytes.decode("utf-8").splitlines()
            if line.startswith("data: ")
        ]
        assert len(frames) == 1
        assert frames[0]["choices"][0]["delta"]["content"] == "done"
        assert "usage" not in frames[0], f"raw usage leaked: {frames[0]}"

    # Direct raw bytes into StreamSession must sanitize (strip raw cost) and attach billing.
    from decimal import Decimal
    from unittest.mock import MagicMock

    session, _, _, _ = _make_stream_session_for_edge_cases()
    session._pricing_lookup = MagicMock(
        raw_dict_for_routing=lambda *_a, **_kw: {"prompt": "1", "completion": "2"}
    )
    session._cost_tracker.quote = lambda **_kw: Decimal("0.0042")

    async def _upstream():
        yield {"_routing": {"provider": "p1", "endpoint_id": "m:p1"}}
        yield combined

    emitted = [item async for item in session.stream(_upstream())]
    raw_wire = b"".join(
        item if isinstance(item, bytes) else item.encode("utf-8")
        for item in emitted
        if isinstance(item, (bytes, str))
    ).decode("utf-8")
    parsed_frames = [
        json.loads(line[6:])
        for line in raw_wire.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    usage_frames = [f for f in parsed_frames if "usage" in f]
    assert len(usage_frames) == 1
    u = usage_frames[0]["usage"]
    assert u["prompt_tokens"] == 10
    assert u["completion_tokens"] == 5
    assert u["total_tokens"] == 15
    assert "cost" not in u
    assert u["cost_usd"] == pytest.approx(0.0042)


@pytest.mark.asyncio
async def test_stream_prepared_batched_non_client_exception_does_not_mute_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-ClientError exceptions (ValueError/payload) do not release key lease as error 0."""
    from serving.adapters.base import ModelConfig
    from serving.adapters.key_pool import KeyPool
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.http import AsyncHTTPClient
    from serving.utils import context as req_ctx

    cfg = ModelConfig(
        id="m-nonclient",
        name="m-nonclient",
        provider="cloud-nc",
        base_url="https://nc.invalid/v1",
        endpoint_id="m-nonclient:cloud-nc",
        deployment_type="provider_api",
        processor="default",
        pricing={"prompt": "1", "completion": "2"},
    )
    adapter = OpenAICompatAdapter(cfg)
    adapter.http = AsyncHTTPClient()

    release_statuses: list[int | None] = []
    real_pool = KeyPool(["sk-test-key-12345678"], provider_label="cloud-nc")
    orig_release = real_pool.release

    def _spy_release(lease: Any, *, status_code: int | None = None) -> None:
        release_statuses.append(status_code)
        orig_release(lease, status_code=status_code)

    monkeypatch.setattr(real_pool, "release", _spy_release)
    adapter._key_pool = real_pool

    async def _fake_bad_tool_raw(*_args: Any, **_kwargs: Any):
        # Triggers ValueError inside codec (invalid non-int tool_calls index).
        yield (
            b'data: {"id":"1","choices":[{"index":0,"delta":'
            b'{"tool_calls":[{"index":"bad","id":"c1","function":{"name":"f","arguments":"{}"}}]},'
            b'"finish_reason":null}]}\n\n'
        )

    monkeypatch.setattr(adapter.http, "stream_post_raw", _fake_bad_tool_raw)
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")

    with (
        req_ctx.push(
            **{
                req_ctx.MESSAGES_STREAM_CODEC_CONFIG: {
                    "model": "m-nonclient",
                    "input_tokens_estimate": 5,
                    "stop_sequences": None,
                    "usage_sink": {},
                }
            }
        ),
        pytest.raises(ValueError, match="tool call index"),
    ):
        _ = [
            it
            async for it in adapter.stream_chat_completion(
                [{"role": "user", "content": "hi"}], stream=True
            )
        ]

    assert release_statuses == [200], f"healthy key must not be muted: {release_statuses}"


@pytest.mark.asyncio
async def test_stream_session_direct_raw_bytes_records_hidden_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct raw-bytes StreamSession propagates reasoning_asked and hidden_reasoning floor."""
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    session, _, _, _ = _make_stream_session_for_edge_cases()
    session._params = {"stream": True, "reasoning_effort": "high", "max_tokens": 500}

    async def _upstream():
        yield (
            b'data: {"id":"1","object":"chat.completion.chunk","model":"m",'
            b'"choices":[{"index":0,"delta":{"content":"direct answer"},"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n"
        )

    _ = [item async for item in session.stream(_upstream())]
    assert session._dispatch.hidden_reasoning is True
    assert session._dispatch.output_floor(10_000.0).tokens == 500


def test_messages_prompt_only_usage_snapshot_does_not_count_as_output_reported() -> None:
    """Prompt-only usage_snapshot (no completion_tokens) must not disable hidden-reasoning floor."""
    from serving.protocols.stream_codec import StreamBatchStep

    prompt_only = StreamBatchStep(usage_snapshot={"prompt_tokens": 100})
    with_completion = StreamBatchStep(
        usage_snapshot={"prompt_tokens": 100, "completion_tokens": 12}
    )
    assert not (
        prompt_only.usage_snapshot is not None
        and prompt_only.usage_snapshot.get("completion_tokens") is not None
    )
    assert (
        with_completion.usage_snapshot is not None
        and with_completion.usage_snapshot.get("completion_tokens") is not None
    )


# ---------------------------------------------------------------------------
# Adversarial streaming parity tests (mirroring #2588 review suite)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("second_cancel", [False, True])
async def test_adversarial_double_cancel_during_prime_bills_499_and_closes_slot(
    second_cancel: bool,
) -> None:
    """Single and double cancel during ChatStream.prime() close upstream slot and bill 499."""
    import asyncio
    from unittest.mock import MagicMock

    from routing.routers import FixedRouter
    from serving.adapters.base import BaseAdapter, ModelConfig
    from serving.adapters.upstream_limiter import (
        UpstreamConcurrencyLimiter,
        reset_upstream_limiter,
        upstream_slot,
    )
    from serving.servers.routers.completions import ChatStream
    from tests.fixtures.completions import _make_session

    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=8, max_limit=8, acquire_timeout=10.0)
    )
    try:
        logger = MagicMock()
        session = _make_session(completions_logger=logger)
        session._enable_batch_codec = True
        started = asyncio.Event()
        closing = asyncio.Event()
        closed = asyncio.Event()

        class _HoldingAdapter(BaseAdapter):
            async def chat_completion(self, messages: Any, **kwargs: Any) -> Any:
                raise NotImplementedError

            async def stream_chat_completion(self, messages: Any, **kwargs: Any):
                async with upstream_slot(
                    self.config.provider, "shared-key", base_url=self.config.base_url
                ):
                    started.set()
                    try:
                        await asyncio.Event().wait()
                        yield {}
                    finally:
                        closing.set()
                        await asyncio.sleep(0.03)
                        closed.set()

        cfg = ModelConfig(
            id="m",
            name="m",
            provider="provider_a",
            base_url="http://localhost:8000/v1",
            provider_model_id="m",
            endpoint_id="m:provider_a",
        )
        router = FixedRouter()
        router.register_route("m", [(_HoldingAdapter(cfg), 1.0)])
        stream = ChatStream(
            session=session,
            adapter_chunks=router.stream_chat_completion("m", [{"role": "user", "content": "hi"}]),
            buffered=False,
            request_id="req-cancel",
            model="m",
            request_headers={},
            provider_header=None,
        )
        task = asyncio.create_task(stream.prime())
        await asyncio.wait_for(started.wait(), 1.0)
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.wait_for(closing.wait(), 1.0)
        if second_cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await stream.aclose()
        row = logger.schedule_log.call_args.args[1]
        assert row["status_code"] == 499
        assert closed.is_set()
        assert session._dispatch.sent is True
        assert session._upstream_named is True
        assert session._cost_tracker.charge.call_count == 1
        assert row["provider"] == "provider_a"
    finally:
        reset_upstream_limiter()


@pytest.mark.asyncio
async def test_adversarial_same_packet_lone_surrogate_error_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lone surrogate error or usage in the same TCP read as prior content preserves both."""
    from unittest.mock import MagicMock

    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.http import AsyncHTTPClient
    from serving.servers.routers.completions import ChatStream
    from tests.fixtures.completions import _make_session

    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    hello = _sse_frame(
        {
            "id": "up-1",
            "object": "chat.completion.chunk",
            "model": "demo-model",
            "choices": [{"index": 0, "delta": {"content": "Hello"}, "finish_reason": None}],
        }
    )

    # Case 1: "Hello" + lone-surrogate 429 error frame in ONE raw TCP read.
    cfg = ModelConfig(
        id="demo-model",
        name="Demo",
        provider="openai",
        base_url="https://api.example.test/v1",
        provider_model_id="demo-model",
        api_key="test-key",
        processor="default",
    )
    ad1 = OpenAICompatAdapter(cfg)
    ad1.http = AsyncHTTPClient()

    async def _raw_unicode_err(*_a: Any, **_kw: Any):
        yield hello + b'data: {"error":{"code":429,"message":"no quota"},"extra":"\\uD800"}\n\n'

    monkeypatch.setattr(ad1.http, "stream_post_raw", _raw_unicode_err)
    log1 = MagicMock()
    s1 = _make_session(completions_logger=log1)
    s1._enable_batch_codec = True
    cs1 = ChatStream(
        session=s1,
        adapter_chunks=ad1.stream_chat_completion([{"role": "user", "content": "hi"}]),
        buffered=False,
        request_id="req-u1",
        model="demo-model",
        request_headers={},
        provider_header=None,
    )
    await cs1.prime()
    frames1 = [f async for f in cs1.frames()]
    joined1 = b"".join(f if isinstance(f, bytes) else f.encode() for f in frames1)
    assert b"Hello" in joined1
    assert b"error" in joined1
    row1 = log1.schedule_log.call_args.args[1]
    assert row1["status_code"] == 429
    assert row1.get("usage") is None
    assert s1._final_text == "Hello"

    # Case 2: "Hello" + lone-surrogate "world"+usage + [DONE] in ONE raw TCP read.
    ad2 = OpenAICompatAdapter(cfg)
    ad2.http = AsyncHTTPClient()

    async def _raw_escape_usage(*_a: Any, **_kw: Any):
        yield (
            hello
            + b'data: {"choices":[{"index":0,"delta":{"content":"world"},"finish_reason":"stop"}],'
            b'"extra":"\\uD800","usage":{"prompt_tokens":87,"completion_tokens":44}}\n\n'
            b"data: [DONE]\n\n"
        )

    monkeypatch.setattr(ad2.http, "stream_post_raw", _raw_escape_usage)
    log2 = MagicMock()
    s2 = _make_session(completions_logger=log2)
    s2._enable_batch_codec = True
    cs2 = ChatStream(
        session=s2,
        adapter_chunks=ad2.stream_chat_completion([{"role": "user", "content": "hi"}]),
        buffered=False,
        request_id="req-u2",
        model="demo-model",
        request_headers={},
        provider_header=None,
    )
    await cs2.prime()
    frames2 = [f async for f in cs2.frames()]
    joined2 = b"".join(f if isinstance(f, bytes) else f.encode() for f in frames2)
    assert b"Hello" in joined2 and b"world" in joined2 and b"[DONE]" in joined2
    row2 = log2.schedule_log.call_args.args[1]
    assert row2["status_code"] == 200
    assert row2["usage"]["prompt_tokens"] == 87
    assert row2["usage"]["completion_tokens"] == 44
    assert s2._final_text == "Helloworld"


@pytest.mark.asyncio
async def test_adversarial_empty_deltas_keepalive_and_socket_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty deltas do not suppress keepalives; mid-stream SocketTimeoutError closes response."""
    import asyncio
    from unittest.mock import MagicMock

    import aiohttp
    from aiohttp.base_protocol import BaseProtocol

    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.http import AsyncHTTPClient
    from serving.servers.routers import completions_stream
    from serving.servers.routers.completions import ChatStream
    from tests.fixtures.completions import _make_session

    monkeypatch.setattr(completions_stream, "_KEEPALIVE_INTERVAL", 0.04)
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "2.0")
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")

    class _ReaderResp:
        def __init__(self, reader: aiohttp.StreamReader) -> None:
            self.status = 200
            self.headers = {"Content-Type": "text/event-stream"}
            self.content = reader
            self.closed = False

        async def __aenter__(self) -> _ReaderResp:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            self.closed = True

    class _FakeSess:
        def __init__(self, resp: _ReaderResp) -> None:
            self._resp = resp

        def post(self, *_a: Any, **_kw: Any) -> _ReaderResp:
            return self._resp

    def _chunk(content: str, *, finish: str | None = None) -> bytes:
        return _sse_frame(
            {
                "id": "up-1",
                "object": "chat.completion.chunk",
                "model": "demo-model",
                "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": finish}],
            }
        )

    for kind in ("empty", "socket"):
        loop = asyncio.get_running_loop()
        proto = BaseProtocol(loop)
        proto.connection_made(MagicMock())
        reader = aiohttp.StreamReader(proto, limit=2**16, loop=loop)
        resp = _ReaderResp(reader)
        http = AsyncHTTPClient()

        async def _ensure(r: _ReaderResp = resp) -> _FakeSess:
            return _FakeSess(r)

        monkeypatch.setattr(http, "_ensure_session", _ensure)
        cfg = ModelConfig(
            id="demo-model",
            name="Demo",
            provider="openai",
            base_url="https://api.example.test/v1",
            provider_model_id="demo-model",
            api_key="test-key",
            processor="default",
        )
        ad = OpenAICompatAdapter(cfg)
        ad.http = http
        log = MagicMock()
        sess = _make_session(completions_logger=log)
        sess._enable_batch_codec = True
        cs = ChatStream(
            session=sess,
            adapter_chunks=ad.stream_chat_completion([{"role": "user", "content": "hi"}]),
            buffered=False,
            request_id=f"req-{kind}",
            model="demo-model",
            request_headers={},
            provider_header=None,
        )
        reader.feed_data(_chunk("hello"))
        await cs.prime()
        frames_gen = cs.frames()
        _ = await anext(frames_gen)
        _ = await anext(frames_gen)

        async def _feed(k: str = kind, r: aiohttp.StreamReader = reader) -> None:
            if k == "socket":
                await asyncio.sleep(0.01)
                r.set_exception(aiohttp.SocketTimeoutError("Timeout reading from socket"))
            else:
                for _ in range(10):
                    await asyncio.sleep(0.012)
                    r.feed_data(_chunk(""))
                r.feed_data(_chunk("hey", finish="stop"))
                r.feed_data(b"data: [DONE]\n\n")
                r.feed_eof()

        feeder = asyncio.create_task(_feed())
        collected: list[Any] = []
        try:
            async for it in frames_gen:
                collected.append(it)
        finally:
            await frames_gen.aclose()
            await feeder

        row = log.schedule_log.call_args.args[1]
        assert resp.closed is True
        if kind == "empty":
            assert any("keepalive" in str(it) for it in collected), collected
            assert row["status_code"] == 200
            assert sess._final_text == "hellohey"
        else:
            assert any("error" in str(it) for it in collected), collected
            assert row["status_code"] != 200


@pytest.mark.asyncio
async def test_adversarial_fallback_ttft_restarts_independently_of_from_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fallback routing restarts ttft_ms while preserving from_entry_ms."""
    import asyncio
    import time
    from unittest.mock import MagicMock

    from tests.fixtures.completions import _make_session

    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    log = MagicMock()
    sess = _make_session(completions_logger=log, start_time=time.time() - 0.25)
    sess._enable_batch_codec = True

    async def _feed():
        yield {"choices": [], "_routing": {"provider": "openai", "endpoint_id": "p"}}
        yield {
            "choices": [],
            "_routing": {"provider": "anthropic", "endpoint_id": "f", "fallback": True},
        }
        await asyncio.sleep(0.06)
        yield (
            b'data: {"id":"1","object":"chat.completion.chunk","model":"m",'
            b'"choices":[{"index":0,"delta":{"content":"test"},"finish_reason":"stop"}]}\n\n'
            b"data: [DONE]\n\n"
        )

    _ = [f async for f in sess.stream(_feed())]
    row = log.schedule_log.call_args.args[1]
    assert 40 <= row["ttft_ms"] < 200
    assert sess._ttft.from_entry_ms is not None
    assert sess._ttft.from_entry_ms >= row["ttft_ms"] + 150


@pytest.mark.asyncio
async def test_chat_batch_codec_runs_with_nimbus_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nimbus-admitted Chat streams use ``_stream_prepared_batched`` and settle leases."""
    from contextlib import asynccontextmanager

    from serving.adapters import openai_compat as compat_mod
    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.stream import CodecBatch
    from serving.utils import context as req_ctx

    class _FakeGrant:
        def __init__(self) -> None:
            self.prompt_tokens = 12
            self.engine_fields = {"rid": "r-batch-chat"}
            self.sent_called = 0
            self.observed: list[int] = []
            self.total = 0
            self.completed: list[tuple[int, int | None]] = []

        def sent(self) -> None:
            self.sent_called += 1

        def observe(self, produced: int = 0) -> int:
            self.observed.append(produced)
            self.total += produced
            return self.total

        def complete(self, output: int, cached: int | None = None) -> None:
            self.completed.append((output, cached))

    def _wire(delta: dict[str, Any], comp: int | None = None, finish: str | None = None) -> bytes:
        frame: dict[str, Any] = {
            "id": "up-1",
            "object": "chat.completion.chunk",
            "model": "test-model",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if comp is not None:
            frame["usage"] = {
                "prompt_tokens": 12,
                "completion_tokens": comp,
                "total_tokens": 12 + comp,
                "prompt_tokens_details": {"cached_tokens": 4},
            }
        return f"data: {json.dumps(frame)}\n\n".encode()

    # Case 1: continuous_usage_stats + intermediate usage stripped + exact lease settlement.
    grant1 = _FakeGrant()

    @asynccontextmanager
    async def _fake_lease(_path: str | None, payload: dict[str, Any], _url: str, *, timeout: Any):
        del timeout
        payload.update(grant1.engine_fields)
        yield grant1

    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    monkeypatch.setattr(compat_mod, "engine_lease", _fake_lease)

    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="test-model",
            name="test-model",
            provider="local",
            base_url="http://127.0.0.1:30000/v1",
            api_key="sk-local",
            deployment_type="self_hosted",
            admission="nimbus",
            admission_lease_socket="/tmp/fake-nimbus.sock",
        )
    )

    chunks_raw = [
        _wire({"role": "assistant"}, 0),
        _wire({"reasoning_content": "think"}, 3),
        _wire({"content": "yes"}, 5),
        _wire({}, 6, "stop"),
        b"data: [DONE]\n\n",
    ]

    async def _raw_post(*_args: Any, **_kwargs: Any):
        for b in chunks_raw:
            yield b

    monkeypatch.setattr(adapter.http, "stream_post_raw", _raw_post)

    with req_ctx.push(
        **{
            req_ctx.CHAT_STREAM_CODEC_CONFIG: {
                "completion_id": "chatcmpl-nimbus",
                "serializer_mode": "reasoning_passthrough",
                "response_model": "test-model",
            }
        }
    ):
        items = [
            item
            async for item in adapter.stream_chat_completion(
                messages=[{"role": "user", "content": "hi"}]
            )
        ]

    batches = [it for it in items if isinstance(it, CodecBatch)]
    assert batches, "expected Nimbus-admitted Chat stream to execute via _stream_prepared_batched"
    wire_bytes = b"".join(b.wire_bytes for b in batches)
    assert b'"usage"' not in wire_bytes, "intermediate continuous_usage_stats must be stripped"
    assert (
        b'"reasoning_content":"think"' in wire_bytes
        or b'"reasoning_content": "think"' in wire_bytes
    )
    assert b'"content":"yes"' in wire_bytes or b'"content": "yes"' in wire_bytes
    assert grant1.sent_called == 1
    assert grant1.observed == [0, 3, 2, 1]
    assert grant1.completed == [(6, 4)]
    assert items[-1] == "data: [DONE]\n\n"
    final_chunk = items[-2]
    assert isinstance(final_chunk, dict)
    assert final_chunk["usage"]["completion_tokens"] == 6
    assert final_chunk["choices"][0]["finish_reason"] == "stop"

    # Case 2: later content token without usage invalidates earlier cumulative total.
    grant2 = _FakeGrant()

    @asynccontextmanager
    async def _fake_lease2(_path: str | None, payload: dict[str, Any], _url: str, *, timeout: Any):
        del timeout
        payload.update(grant2.engine_fields)
        yield grant2

    monkeypatch.setattr(compat_mod, "engine_lease", _fake_lease2)

    chunks_raw2 = [
        _wire({"content": "first"}, 3),
        _wire({"content": " more"}),
        _wire({}, finish="stop"),
        b"data: [DONE]\n\n",
    ]

    async def _raw_post2(*_args: Any, **_kwargs: Any):
        for b in chunks_raw2:
            yield b

    monkeypatch.setattr(adapter.http, "stream_post_raw", _raw_post2)

    with req_ctx.push(
        **{
            req_ctx.CHAT_STREAM_CODEC_CONFIG: {
                "completion_id": "chatcmpl-nimbus-2",
                "serializer_mode": "strict_openai",
                "response_model": "test-model",
            }
        }
    ):
        items2 = [
            item
            async for item in adapter.stream_chat_completion(
                messages=[{"role": "user", "content": "hi"}]
            )
        ]

    assert grant2.observed == [3, 1]
    assert grant2.completed == [(4, 4)]
    assert items2[-2]["usage"]["completion_tokens"] == 4
    assert items2[-2]["usage"]["total_tokens"] == 16

    # Case 3: mid-stream client disconnect closes stream_iter and never calls grant.complete.
    grant3 = _FakeGrant()
    raw_closed = False

    @asynccontextmanager
    async def _fake_lease3(_path: str | None, payload: dict[str, Any], _url: str, *, timeout: Any):
        del timeout
        payload.update(grant3.engine_fields)
        yield grant3

    monkeypatch.setattr(compat_mod, "engine_lease", _fake_lease3)

    async def _raw_post3(*_args: Any, **_kwargs: Any):
        nonlocal raw_closed
        try:
            yield _wire({"content": "part1"}, 2)
            yield _wire({"content": "part2"}, 4)
            yield b"data: [DONE]\n\n"
        finally:
            raw_closed = True

    monkeypatch.setattr(adapter.http, "stream_post_raw", _raw_post3)

    with req_ctx.push(
        **{
            req_ctx.CHAT_STREAM_CODEC_CONFIG: {
                "completion_id": "chatcmpl-nimbus-3",
                "serializer_mode": "strict_openai",
                "response_model": "test-model",
            }
        }
    ):
        gen = adapter.stream_chat_completion(messages=[{"role": "user", "content": "hi"}])
        first_item = await anext(gen)
        assert isinstance(first_item, CodecBatch)
        await gen.aclose()

    assert raw_closed is True
    assert grant3.completed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_flag", ["1", "0"])
async def test_review_pr2598_responses_idle_malformed_and_single_finish(
    monkeypatch: pytest.MonkeyPatch,
    batch_flag: str,
) -> None:
    """Dual-mode regression covering Responses, single finish_reason, prefill, comments, malformed."""
    import asyncio
    from unittest.mock import MagicMock

    from aiohttp import web
    from fastapi import HTTPException

    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.http import AsyncHTTPClient
    from serving.servers.routers.completions import ChatStream
    from serving.servers.routers.responses import _response_events
    from tests.fixtures.completions import _make_session

    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.06")
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", batch_flag)

    def _chunk(delta: dict[str, Any], fr: str | None = None, extra: dict[str, Any] | None = None):
        payload: dict[str, Any] = {
            "id": "up",
            "model": "internal",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": fr}],
            **(extra or {}),
        }
        return b"data: " + json.dumps(payload).encode() + b"\n\n"

    async def _run_case(kind: str) -> dict[str, Any]:
        async def _handler(req: web.Request) -> web.StreamResponse:
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(req)
            if kind == "prefill":
                await resp.write(b": hello\n\n")
                await asyncio.sleep(0.12)
            if kind == "malformed":
                await resp.write(
                    b'data: invalid\n\ndata: {"error":{"code":429,"message":"slow"}}\n\n'
                )
                return resp
            await resp.write(_chunk({"content": "hello"}))
            if kind == "comments":
                for _ in range(10):
                    await asyncio.sleep(0.012)
                    await resp.write(b": heartbeat\n\n")
            if kind == "tool":
                await resp.write(
                    _chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "find", "arguments": "{}"},
                                }
                            ]
                        },
                        "tool_calls",
                        {"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
                    )
                )
            else:
                await resp.write(
                    _chunk(
                        {"content": "world"},
                        "stop",
                        {"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
                    )
                )
            await resp.write(b"data: [DONE]\n\n")
            return resp

        app = web.Application()
        app.router.add_post("/v1/chat/completions", _handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]

        cfg = ModelConfig(
            id="demo",
            name="demo",
            provider="openai",
            base_url=f"http://127.0.0.1:{port}/v1",
            provider_model_id="internal",
            api_key="test-key",
            processor="default",
        )
        adapter = OpenAICompatAdapter(cfg)
        adapter.http = AsyncHTTPClient()
        log_spy = MagicMock()
        sess = _make_session(completions_logger=log_spy)
        sess._enable_batch_codec = True
        source = adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
        stream = ChatStream(
            session=sess,
            adapter_chunks=source,
            buffered=False,
            request_id="demo",
            model="demo",
            request_headers={},
            provider_header=None,
        )
        try:
            try:
                await stream.prime()
            except HTTPException as exc:
                return {"early_status": exc.status_code}
            if kind in ("text", "tool"):
                events = _response_events(
                    stream.chunks(),
                    response_store=None,
                    body={},
                    model="demo",
                    response_id="demo",
                    created_at=123,
                    previous_response_id=None,
                    store=False,
                    convo_messages=[],
                    user_id="u",
                )
                wire = b"".join([x async for x in events])
                return {"wire": wire, "chat_log": sess._final_text}
            frames = [x async for x in stream.frames()]
            wire = b"".join(x if isinstance(x, bytes) else x.encode() for x in frames)
            return {
                "wire": wire,
                "status_code": log_spy.schedule_log.call_args.args[1]["status_code"],
            }
        finally:
            await stream.aclose()
            await adapter.http.close()
            await runner.cleanup()

    r_text = await _run_case("text")
    assert b"hello" in r_text["wire"] and b"world" in r_text["wire"]
    assert b"response.completed" in r_text["wire"]
    assert r_text["chat_log"] == "helloworld"

    r_tool = await _run_case("tool")
    assert b"hello" in r_tool["wire"] and b"call_1" in r_tool["wire"]
    assert b"response.completed" in r_tool["wire"]

    r_normal = await _run_case("normal")
    assert r_normal["status_code"] == 200
    assert b"[DONE]" in r_normal["wire"]
    assert r_normal["wire"].count(b'"stop"') == 1

    r_prefill = await _run_case("prefill")
    assert r_prefill["status_code"] == 200
    assert b"[DONE]" in r_prefill["wire"]
    assert r_prefill["wire"].count(b'"stop"') == 1

    r_comments = await _run_case("comments")
    assert r_comments["status_code"] == 500
    assert b"error" in r_comments["wire"]
    assert b"[DONE]" not in r_comments["wire"]

    r_malformed = await _run_case("malformed")
    assert r_malformed["early_status"] == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_mode", ["1-byte", "split", "together"])
@pytest.mark.parametrize("backend", ["msgspec", "python"])
async def test_nimbus_usage_and_lease_invariant_across_packet_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    chunk_mode: str,
    backend: str,
) -> None:
    """Cumulative usage followed by no-usage content yields identical lease & usage across splits."""
    from contextlib import asynccontextmanager

    from serving.adapters import openai_compat as compat_mod
    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.utils import context as req_ctx

    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    monkeypatch.setenv("HI_STREAM_CODEC_BACKEND", backend)

    class _Grant:
        prompt_tokens = 12
        counted = 0
        final: int | None = None

        def sent(self) -> None:
            pass

        def observe(self, n: int) -> int:
            self.counted += n
            return self.counted

        def complete(self, n: int, _cached: int | None = None) -> None:
            self.final = n

    grant = _Grant()

    @asynccontextmanager
    async def _lease(*_args: Any, **_kwargs: Any):
        yield grant

    monkeypatch.setattr(compat_mod, "engine_lease", _lease)

    def _frame(delta: dict[str, Any], fr: str | None = None, extra: dict[str, Any] | None = None):
        obj: dict[str, Any] = {
            "id": "up",
            "model": "internal",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": fr}],
            **(extra or {}),
        }
        return b"data: " + json.dumps(obj).encode() + b"\n\n"

    raw_frames = [
        _frame(
            {"content": "first"},
            extra={"usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}},
        ),
        _frame({"content": "more"}),
        _frame({}, "stop"),
        b"data: [DONE]\n\n",
    ]
    joined = b"".join(raw_frames)
    if chunk_mode == "1-byte":
        wire_chunks = [joined[i : i + 1] for i in range(len(joined))]
    elif chunk_mode == "split":
        wire_chunks = raw_frames
    else:
        wire_chunks = [joined]

    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="demo",
            name="demo",
            provider="local",
            base_url="http://127.0.0.1:30000/v1",
            provider_model_id="internal",
            api_key="test-key",
            processor="default",
            admission="nimbus",
            deployment_type="self_hosted",
            admission_lease_socket="/tmp/fake.sock",
        )
    )

    async def _raw_post(*_a: Any, **_kw: Any):
        for b in wire_chunks:
            yield b

    monkeypatch.setattr(adapter.http, "stream_post_raw", _raw_post)

    with req_ctx.push(
        **{
            req_ctx.CHAT_STREAM_CODEC_CONFIG: {
                "completion_id": "demo",
                "serializer_mode": "reasoning_passthrough",
                "response_model": "demo",
            }
        }
    ):
        frames_out = [
            x async for x in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
        ]

    assert grant.final == 4
    assert frames_out[-2]["usage"] == {
        "prompt_tokens": 12,
        "completion_tokens": 4,
        "total_tokens": 16,
    }


@pytest.mark.parametrize("backend", ["msgspec", "python"])
def test_messages_tool_calls_stop_reason_and_fallback_output_tokens(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Tool-call streams normalize stop->tool_use (preserving length->max_tokens) and estimate output."""
    monkeypatch.setenv("HI_STREAM_CODEC_BACKEND", backend)

    def _sse(obj: dict[str, Any]) -> bytes:
        return b"data: " + json.dumps(obj).encode() + b"\n\n"

    # Case 1: tool_calls + finish_reason="stop" + no usage -> tool_use + 8 output_tokens.
    codec = create_openai_to_anthropic_stream_codec(model="demo", input_tokens_estimate=9)
    raw = (
        _sse(
            {
                "id": "up",
                "object": "chat.completion.chunk",
                "model": "demo",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "find",
                                        "arguments": '{"file":"someFile.txt"}',
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            }
        )
        + _sse(
            {
                "id": "up",
                "object": "chat.completion.chunk",
                "model": "demo",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        )
        + b"data: [DONE]\n\n"
    )
    step = codec.feed_chunk(raw)
    assert step.terminal == "done"
    final = codec.final_message()
    assert final["stop_reason"] == "tool_use"
    assert final["usage"]["output_tokens"] == 8
    assert b'"stop_reason":"tool_use"' in step.downstream_bytes or (
        b'"stop_reason": "tool_use"' in step.downstream_bytes
    )

    # Case 2: tool_calls + finish_reason="length" -> must preserve max_tokens (not tool_use).
    codec_len = create_openai_to_anthropic_stream_codec(model="demo", input_tokens_estimate=9)
    raw_len = raw.replace(b'"stop"', b'"length"')
    step_len = codec_len.feed_chunk(raw_len)
    assert step_len.terminal == "done"
    assert codec_len.final_message()["stop_reason"] == "max_tokens"


@pytest.mark.asyncio
async def test_stream_post_raw_mode_sse_default_and_retry_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """stream_post_raw defaults to mode='sse' (no JSON sniffing) and logs structured http_retry."""
    import logging
    from unittest.mock import AsyncMock

    import aiohttp

    from serving.http import AsyncHTTPClient

    class _FakeContent:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def iter_any(self):
            for c in self._chunks:
                yield c

        async def iter_chunked(self, _n: int):
            for c in self._chunks:
                yield c

    class _FakeResp:
        def __init__(self, body: list[bytes], content_type: str) -> None:
            self.status = 200
            self.headers = {"Content-Type": content_type}
            self.content = _FakeContent(body)

    attempts = 0

    class _CM:
        def __init__(self, body: list[bytes], ct: str, fail_first: bool) -> None:
            self._body = body
            self._ct = ct
            self._fail_first = fail_first

        async def __aenter__(self):
            nonlocal attempts
            attempts += 1
            if self._fail_first and attempts == 1:
                raise aiohttp.ServerDisconnectedError("stale keep-alive")
            return _FakeResp(self._body, self._ct)

        async def __aexit__(self, *_a: Any) -> None:
            return None

    class _FakeSession:
        def __init__(self, body: list[bytes], ct: str, fail_first: bool) -> None:
            self._body = body
            self._ct = ct
            self._fail_first = fail_first

        def post(self, *_a: Any, **_kw: Any):
            return _CM(self._body, self._ct, self._fail_first)

    client = AsyncHTTPClient()
    fake_session = _FakeSession([b'{"raw":1}\n'], "application/json", fail_first=True)
    monkeypatch.setattr(client, "_ensure_session", AsyncMock(return_value=fake_session))

    with caplog.at_level(logging.INFO):
        out_sse = [c async for c in client.stream_post_raw("https://example.invalid/v1")]
    # Default mode="sse" does NOT wrap application/json into "data: ...\n\n".
    assert out_sse == [b'{"raw":1}\n']
    retry_records = [r for r in caplog.records if getattr(r, "event", None) == "http_retry"]
    assert len(retry_records) == 1
    assert getattr(retry_records[0], "reason", None) == "ServerDisconnectedError"
    assert getattr(retry_records[0], "attempt", None) == 1

    # Explicit mode="auto" wraps application/json lines as SSE data frames.
    fake_session2 = _FakeSession([b'{"raw":1}\n'], "application/json", fail_first=False)
    monkeypatch.setattr(client, "_ensure_session", AsyncMock(return_value=fake_session2))
    out_auto = [c async for c in client.stream_post_raw("https://example.invalid/v1", mode="auto")]
    assert out_auto == [b'data: {"raw":1}\n\n']


def test_stream_codec_backend_pure_python_and_env_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production codec registry is pure Python (no rust hook) and honors HI_STREAM_BATCH_CODEC."""
    from serving.protocols import stream_codec

    monkeypatch.setenv("HI_STREAM_CODEC_BACKEND", "rust")
    assert stream_codec.get_stream_codec_backend() == "msgspec"
    monkeypatch.setenv("HI_STREAM_CODEC_BACKEND", "python")
    assert stream_codec.get_stream_codec_backend() == "python"
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)
    assert stream_codec.get_stream_codec_backend() == "msgspec"

    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "0")
    assert stream_codec.is_stream_batch_codec_enabled() is False
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    assert stream_codec.is_stream_batch_codec_enabled() is True


@pytest.mark.asyncio
async def test_stream_session_raw_bytes_gated_by_enable_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct raw-bytes decoding in StreamSession requires both enable_batch_codec and env flag."""
    session_off, _, _, _ = _make_stream_session_for_edge_cases(enable_batch_codec=False)
    raw = b'data: {"id":"1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    async def _feed():
        yield raw

    emitted_off = [x async for x in session_off.stream(_feed())]
    # When enable_batch_codec=False, raw bytes pass through untouched rather than creating raw_codec.
    assert raw in emitted_off

    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "0")
    session_env_off, _, _, _ = _make_stream_session_for_edge_cases(enable_batch_codec=True)
    emitted_env_off = [x async for x in session_env_off.stream(_feed())]
    assert raw in emitted_env_off


@pytest.mark.asyncio
async def test_adapter_subclass_http_and_batch_codec_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AsyncHTTPClient subclasses qualify for batched path; _batch_codec_enabled=False opts out."""
    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter
    from serving.http import AsyncHTTPClient
    from serving.stream import CodecBatch
    from serving.utils import context as req_ctx

    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")

    class _SubHTTP(AsyncHTTPClient):
        pass

    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="demo",
            name="demo",
            provider="openai",
            base_url="http://127.0.0.1:1/v1",
            api_key="sk-test",
        )
    )
    adapter.http = _SubHTTP()

    async def _raw_post(*_a: Any, **_kw: Any):
        yield b'data: {"id":"1","object":"chat.completion.chunk","model":"demo","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    async def _str_post(*_a: Any, **_kw: Any):
        yield 'data: {"id":"1","object":"chat.completion.chunk","model":"demo","choices":[{"index":0,"delta":{"content":"fallback"},"finish_reason":"stop"}]}'
        yield "data: [DONE]"

    monkeypatch.setattr(adapter.http, "stream_post_raw", _raw_post)
    monkeypatch.setattr(adapter.http, "stream_post", _str_post)

    with req_ctx.push(
        **{
            req_ctx.CHAT_STREAM_CODEC_CONFIG: {
                "completion_id": "c1",
                "serializer_mode": "strict_openai",
                "response_model": "demo",
            }
        }
    ):
        items_sub = [
            x async for x in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
        ]
    assert any(isinstance(x, CodecBatch) for x in items_sub)

    adapter._batch_codec_enabled = False
    with req_ctx.push(
        **{
            req_ctx.CHAT_STREAM_CODEC_CONFIG: {
                "completion_id": "c2",
                "serializer_mode": "strict_openai",
                "response_model": "demo",
            }
        }
    ):
        items_off = [
            x async for x in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
        ]
    assert not any(isinstance(x, CodecBatch) for x in items_off)
    assert any(
        isinstance(x, dict)
        and (x.get("choices") or [{}])[0].get("delta", {}).get("content") == "fallback"
        for x in items_off
    )


@pytest.mark.asyncio
async def test_stream_session_post_commit_400_flows_through_callers_fault(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Post-commit 400 raises into except Exception so callers_fault emits stream_refused."""
    import logging

    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "1")
    session, logged_rows, router_obs, charged = _make_stream_session_for_edge_cases()

    async def _upstream():
        yield {"_routing": {"provider": "p1", "endpoint_id": "m:p1"}}
        yield b'data: {"id":"1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}\n\n'
        yield b'data: {"error":{"code":400,"message":"context length exceeded"}}\n\n'

    with caplog.at_level(logging.INFO):
        emitted = [item async for item in session.stream(_upstream())]

    error_frames = [
        item for item in emitted if isinstance(item, dict) and isinstance(item.get("error"), dict)
    ]
    assert len(error_frames) == 1
    assert error_frames[0]["error"]["code"] == 400
    events = [getattr(r, "event", None) for r in caplog.records]
    assert "stream_refused" in events
    assert "stream_failed" not in events
    assert not charged
    assert logged_rows[-1].get("status_code") == 400
    assert any(obs.get("success") is False for obs in router_obs)


def test_chat_options_delegated_endpoint_disables_batch_codec() -> None:
    """ChatOptions.delegated() uses v1/responses endpoint so batch codec stays disabled."""
    from serving.servers.routers.completions import ChatOptions

    assert ChatOptions(runtime_settings=None).chat_endpoint == "v1/chat/completions"
    assert ChatOptions.delegated(None).chat_endpoint == "v1/responses"


@pytest.mark.asyncio
async def test_routed_messages_dispatcher_forwards_codec_batch() -> None:
    """_RoutedMessagesDispatcher.stream_messages yields CodecBatch directly without dict fallback."""
    from unittest.mock import MagicMock

    from serving.protocols.stream_codec import StreamBatchStep
    from serving.servers.routers.anthropic_messages import (
        _MESSAGES_SINK_UPDATE_KEY,
        _RoutedMessagesDispatcher,
    )
    from serving.stream import CodecBatch

    wire = b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n'
    batch = CodecBatch(
        wire,
        StreamBatchStep(downstream_bytes=wire, content_delta="hello", saw_first_token=True),
    )

    class _FakeRouter:
        async def stream_chat_completion(self, *_args: Any, **_kwargs: Any):
            yield batch
            yield {
                _MESSAGES_SINK_UPDATE_KEY: {
                    "input_tokens": 5,
                    "output_tokens": 2,
                }
            }

    dispatcher = _RoutedMessagesDispatcher(
        router=_FakeRouter(),
        canonical="demo",
        representative_adapter=MagicMock(config=MagicMock()),
        modalities=frozenset({"text"}),
    )
    dispatcher._prepare_estimation_body = MagicMock(side_effect=lambda b, **_kw: b)
    dispatcher._prepare_openai_call = MagicMock(return_value=([], {}))
    dispatcher._build_leaf_executor = MagicMock(return_value=MagicMock())

    usage_sink: dict[str, Any] = {}
    out = [
        item
        async for item in dispatcher.stream_messages(
            {"model": "demo", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16},
            request_id="req-bridge",
            usage_sink=usage_sink,
        )
    ]
    assert out == [batch]
    assert usage_sink["input_tokens"] == 5
    assert usage_sink["output_tokens"] == 2
