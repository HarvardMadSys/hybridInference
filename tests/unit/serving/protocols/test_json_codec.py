"""Unit tests for stateless msgspec JSON/SSE streaming helpers."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from routing.streaming import has_non_empty_content
from serving.adapters.anthropic_translator import OpenAIToAnthropicStreamTranslator
from serving.protocols import json_codec as json_codec_mod
from serving.protocols.json_codec import (
    JSON_DECODE_ERRORS,
    dumps_json_bytes,
    dumps_json_str,
    format_sse_data_bytes,
    format_sse_event_bytes,
    loads_json,
)
from serving.protocols.responses_translator import ResponsesStreamTranslator
from serving.servers.routers.completions import ChatStream
from serving.servers.routers.responses import _response_events
from serving.servers.sse import SSEParser
from serving.stream import (
    AnnotatedSSEBytes,
    ContentSSEBytes,
    FramingSSEBytes,
    format_sse_bytes,
)
from tests.fixtures.completions import _make_session

pytestmark = pytest.mark.unit


def test_unconditional_msgspec_has_no_dynamic_env_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streaming JSON uses msgspec unconditionally without runtime env-var polling."""
    assert not hasattr(json_codec_mod, "is_stream_msgspec_enabled")
    monkeypatch.setenv("HI_STREAM_MSGSPEC_JSON", "0")
    monkeypatch.setenv("HI_STREAM_BATCH_CODEC", "0")
    monkeypatch.setenv("HI_STREAM_CODEC_BACKEND", "stdlib")

    raw = dumps_json_bytes({"id": "chatcmpl-1", "text": "中文"})
    assert raw == b'{"id":"chatcmpl-1","text":"\xe4\xb8\xad\xe6\x96\x87"}'


def test_loads_and_dumps_roundtrip_and_formatting() -> None:
    payload: dict[str, Any] = {
        "id": "chatcmpl-1",
        "choices": [{"index": 0, "delta": {"content": 'hello 中文 🚀 \n\t"\\'}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
    }
    raw_bytes = dumps_json_bytes(payload)
    raw_str = dumps_json_str(payload)
    assert isinstance(raw_bytes, bytes)
    assert isinstance(raw_str, str)
    assert raw_bytes.decode("utf-8") == raw_str
    assert b'{"id":"chatcmpl-1"' in raw_bytes
    assert "中文".encode() in raw_bytes
    assert loads_json(raw_bytes) == payload
    assert loads_json(raw_str) == payload

    sse = format_sse_data_bytes(payload)
    assert sse.startswith(b"data: ") and sse.endswith(b"\n\n")
    assert loads_json(sse[6:-2]) == payload


def test_loads_json_surrogates_nan_and_errors() -> None:
    # Lone UTF-16 surrogates (escaped and raw) and NaN fall back cleanly to stdlib json.
    assert loads_json('{"s":"\\ud800"}') == {"s": "\ud800"}
    assert loads_json('{"s":"\ud800"}') == {"s": "\ud800"}
    nan_obj = loads_json('{"score": NaN}')
    assert nan_obj["score"] != nan_obj["score"]

    # Malformed JSON strings and invalid UTF-8 bytes raise JSON_DECODE_ERRORS.
    with pytest.raises(JSON_DECODE_ERRORS):
        loads_json("{not valid json")
    with pytest.raises(JSON_DECODE_ERRORS):
        loads_json(b"\xff\xfe")
    with pytest.raises(JSON_DECODE_ERRORS):
        loads_json("[" * 2000)


def test_dumps_json_surrogates_and_unserializable() -> None:
    lone_surrogate = {"text": "\ud800"}
    encoded_bytes = dumps_json_bytes(lone_surrogate)
    encoded_str = dumps_json_str(lone_surrogate)
    assert json.loads(encoded_bytes) == lone_surrogate
    assert json.loads(encoded_str) == lone_surrogate

    surrogate_pair = {"text": "\ud800\udfff"}
    assert json.loads(dumps_json_bytes(surrogate_pair)) == json.loads(json.dumps(surrogate_pair))

    with pytest.raises(TypeError):
        dumps_json_bytes({"bad": object()})
    with pytest.raises(TypeError):
        dumps_json_str({"bad": object()})


def test_json_monkeypatch_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"loads": 0, "dumps": 0}
    real_loads = json.loads
    real_dumps = json.dumps

    def spy_loads(*args: Any, **kwargs: Any) -> Any:
        calls["loads"] += 1
        return real_loads(*args, **kwargs)

    def spy_dumps(*args: Any, **kwargs: Any) -> str:
        calls["dumps"] += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(json, "loads", spy_loads)
    monkeypatch.setattr(json, "dumps", spy_dumps)

    assert loads_json('{"a": 1}') == {"a": 1}
    assert dumps_json_bytes({"a": 1}) == b'{"a": 1}'
    assert dumps_json_str({"a": 1}) == '{"a": 1}'
    assert format_sse_data_bytes({"a": 1}) == b'data: {"a": 1}\n\n'
    assert calls == {"loads": 1, "dumps": 3}


def test_format_sse_bytes_and_annotated_sse_bytes() -> None:
    chunk = {"id": "c1", "choices": [{"delta": {"content": "hi"}}]}
    assert (
        format_sse_bytes(chunk) == b'data: {"id":"c1","choices":[{"delta":{"content":"hi"}}]}\n\n'
    )
    assert format_sse_bytes("data: [DONE]\n\n") == b"data: [DONE]\n\n"
    assert format_sse_bytes(b": keepalive\n\n") == b": keepalive\n\n"
    assert format_sse_bytes(bytearray(b"abc")) == b"abc"

    content_frame = ContentSSEBytes(
        b'event: content_block_delta\ndata: {"type":"content_block_delta"}\n\n'
    )
    framing_frame = FramingSSEBytes(b'event: message_start\ndata: {"type":"message_start"}\n\n')
    assert isinstance(content_frame, AnnotatedSSEBytes)
    assert isinstance(content_frame, bytes)
    assert isinstance(framing_frame, AnnotatedSSEBytes)
    assert has_non_empty_content(content_frame) is True
    assert has_non_empty_content(framing_frame) is False


@pytest.mark.parametrize("marker", ["\u2028", "\u2029", "\u0085", "界"])
def test_line_separators_escaped_for_httpx_iter_lines_and_sse_parser(
    marker: str,
) -> None:
    """U+2028, U+2029, and U+0085 stay JSON-escaped while normal Unicode stays raw UTF-8."""
    chunk = {
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": f"a{marker}b"}, "finish_reason": None}],
    }
    chat_raw = format_sse_bytes(chunk)
    msg_translator = OpenAIToAnthropicStreamTranslator(model="demo", input_tokens_estimate=9)
    msg_raw = b"".join(msg_translator.feed(chunk))

    for raw in (chat_raw, msg_raw, dumps_json_bytes(chunk), dumps_json_str(chunk).encode("utf-8")):
        assert b"\xe2\x80\xa8" not in raw
        assert b"\xe2\x80\xa9" not in raw
        assert b"\xc2\x85" not in raw
        if marker == "界":
            assert marker.encode("utf-8") in raw

    for protocol, raw in (("chat", chat_raw), ("messages", msg_raw)):
        resp = httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=raw)
        lines = [line for line in resp.iter_lines() if line.startswith("data: ")]
        parsed = [json.loads(line[6:]) for line in lines]
        if protocol == "chat":
            assert any(f"a{marker}b" == p["choices"][0]["delta"]["content"] for p in parsed)
        else:
            assert any(f"a{marker}b" == p.get("delta", {}).get("text") for p in parsed)

        sse_msgs = SSEParser().feed(raw)
        assert sse_msgs
        assert all(isinstance(json.loads(msg.data), dict) for msg in sse_msgs)


def test_format_sse_event_bytes_and_annotated_frames() -> None:
    """Typed SSE event encoder formats compact UTF-8 event+data frames with content flags."""
    payload = {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "ok"},
    }
    raw = format_sse_event_bytes("content_block_delta", payload)
    assert raw.startswith(b"event: content_block_delta\ndata: {") and raw.endswith(b"\n\n")

    translator = OpenAIToAnthropicStreamTranslator(model="demo", input_tokens_estimate=5)
    frames = list(
        translator.feed(
            {
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}],
            }
        )
    )
    assert frames
    assert all(isinstance(f, AnnotatedSSEBytes) and type(f).__slots__ == () for f in frames)
    assert any(f.has_content for f in frames)


@pytest.mark.parametrize("marker", ["\u2028", "\u2029", "\u0085", "界"])
def test_responses_stream_translator_iter_bytes_and_line_separators(marker: str) -> None:
    """ResponsesStreamTranslator iter_feed_bytes/iter_finalize_bytes emit per-event UTF-8 bytes."""
    t_str = ResponsesStreamTranslator(
        response_id="resp_1",
        created_at=1700000000,
        model="demo",
        request_body={},
        store=False,
    )
    t_bytes = ResponsesStreamTranslator(
        response_id="resp_1",
        created_at=1700000000,
        model="demo",
        request_body={},
        store=False,
    )
    c1 = {
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": f"a{marker}b"}}],
    }
    c2 = {
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": " tail"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
    }
    byte_events = [
        *t_bytes.iter_feed_bytes(c1),
        *t_bytes.iter_feed_bytes(c2),
        *t_bytes.iter_finalize_bytes(),
    ]
    joined_wire = b"".join(byte_events)
    assert b"\xe2\x80\xa8" not in joined_wire
    assert b"\xe2\x80\xa9" not in joined_wire
    assert b"\xc2\x85" not in joined_wire
    if marker == "界":
        assert marker.encode("utf-8") in joined_wire

    resp = httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=joined_wire)
    data_lines = [line for line in resp.iter_lines() if line.startswith("data: ")]
    parsed = [json.loads(line[6:]) for line in data_lines]
    assert any(p.get("delta") == f"a{marker}b" for p in parsed)
    assert parsed[-1]["type"] == "response.completed"

    # Per-event yield count and structure match string feed()/finalize() 1-to-1.
    str_events = [*t_str.feed(c1), *t_str.feed(c2), *t_str.finalize()]
    assert len(str_events) == len(byte_events) == len(parsed)


@pytest.mark.asyncio
async def test_responses_stream_delivers_preceding_text_when_same_burst_has_malformed_tool_call() -> (
    None
):
    """Same-burst text followed by non-str tool arguments delivers hello-prefix and stops before tail."""
    burst = [
        {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "hello-prefix"}, "finish_reason": None}],
        },
        {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "fn", "arguments": {"bad": 1}},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "after-error"}, "finish_reason": "stop"}],
        },
    ]

    async def burst_stream():
        for chunk in burst:
            yield chunk

    session = _make_session()
    stream = ChatStream(
        session=session,
        adapter_chunks=burst_stream(),
        buffered=False,
        request_id="req-resp-p1",
        model="demo",
        request_headers={},
        provider_header=None,
    )
    await stream.prime()
    delivered: list[bytes] = []
    with pytest.raises(TypeError, match="arguments delta is dict"):
        async for wire in _response_events(
            stream.chunks(),
            response_store=None,
            body={},
            model="demo",
            response_id="resp_p1",
            created_at=1700000000,
            previous_response_id=None,
            store=False,
            convo_messages=[],
            user_id="u-1",
        ):
            delivered.append(wire)
    await stream.aclose()

    delivered_text = b"".join(delivered).decode("utf-8")
    assert "hello-prefix" in delivered_text
    assert "after-error" not in delivered_text
    assert session._final_text == "hello-prefix"
