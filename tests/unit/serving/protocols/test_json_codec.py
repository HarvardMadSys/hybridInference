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
def test_responses_stream_translator_bytes_coalescing_and_line_separators(marker: str) -> None:
    """ResponsesStreamTranslator feed_bytes/feed_batch_bytes coalesce events and escape line breaks."""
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
    batch_wire = t_bytes.feed_batch_bytes([c1, c2]) + t_bytes.finalize_bytes()
    assert b"\xe2\x80\xa8" not in batch_wire
    assert b"\xe2\x80\xa9" not in batch_wire
    assert b"\xc2\x85" not in batch_wire
    if marker == "界":
        assert marker.encode("utf-8") in batch_wire

    resp = httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=batch_wire)
    data_lines = [line for line in resp.iter_lines() if line.startswith("data: ")]
    parsed = [json.loads(line[6:]) for line in data_lines]
    assert any(p.get("delta") == f"a{marker}b" for p in parsed)
    assert parsed[-1]["type"] == "response.completed"

    # String feed() produces the exact same sequence of event types and text.
    str_events = [*t_str.feed(c1), *t_str.feed(c2), *t_str.finalize()]
    assert len(str_events) == len(parsed)


@pytest.mark.asyncio
async def test_chat_and_responses_coalesce_ready_burst_and_preserve_frames_before_error() -> None:
    """Ready bursts coalesce into fewer wire yields while preserving frames before an exception."""
    ready_burst = [
        {"_routing": {"provider": "openai", "endpoint_id": "ep-1", "base_url": "http://up"}},
        {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "tok1 "}, "finish_reason": None}],
        },
        {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "tok2 "}, "finish_reason": None}],
        },
        {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "tok3"}, "finish_reason": None}],
        },
    ]

    async def burst_then_boom():
        for chunk in ready_burst:
            yield chunk
        raise RuntimeError("upstream reset after burst")

    session = _make_session()
    stream = ChatStream(
        session=session,
        adapter_chunks=burst_then_boom(),
        buffered=False,
        request_id="req-burst",
        model="demo",
        request_headers={},
        provider_header=None,
    )
    await stream.prime()
    yields: list[bytes] = []
    async for wire in stream.frames_bytes():
        yields.append(wire)
    await stream.aclose()

    full_wire = b"".join(yields).decode("utf-8")
    assert "tok1 " in full_wire and "tok2 " in full_wire and "tok3" in full_wire
    assert '"error"' in full_wire
    # 1 head role yield + 1 coalesced yield for tok1..tok3 + 1 error yield = at most 3 yields (vs 5).
    assert len(yields) <= 3

    # Also verify /v1/responses chunk_batches() coalesces a normal multi-frame burst cleanly.
    async def clean_burst():
        for chunk in ready_burst:
            yield chunk
        yield {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        }
        yield "data: [DONE]\n\n"

    resp_session = _make_session()
    resp_stream = ChatStream(
        session=resp_session,
        adapter_chunks=clean_burst(),
        buffered=False,
        request_id="req-resp-burst",
        model="demo",
        request_headers={},
        provider_header=None,
    )
    await resp_stream.prime()
    resp_yields: list[bytes] = []
    async for wire in _response_events(
        resp_stream.chunk_batches(),
        response_store=None,
        body={},
        model="demo",
        response_id="resp_burst",
        created_at=1700000000,
        previous_response_id=None,
        store=False,
        convo_messages=[],
        user_id="u-1",
    ):
        resp_yields.append(wire)
    await resp_stream.aclose()

    resp_text = b"".join(resp_yields).decode("utf-8")
    assert "tok1 " in resp_text and "tok2 " in resp_text and "tok3" in resp_text
    assert "event: response.completed" in resp_text
    # Opening + burst + finalize coalesced into far fewer yields than the 9 individual SSE events.
    assert len(resp_yields) <= 3


@pytest.mark.asyncio
async def test_chat_wire_coalescing_keeps_done_standalone_for_playground_route_badge() -> None:
    """Coalescing ready content chunks must keep [DONE] standalone so playground badges precede it."""
    from serving.servers.routers import playground
    from serving.servers.streaming_response import ClosingStreamingResponse

    async def burst_with_done():
        yield {"_routing": {"provider": "openai", "endpoint_id": "ep-1", "base_url": "http://up"}}
        yield {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "tok1 "}, "finish_reason": None}],
        }
        yield {
            "id": "u1",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "tok2"}, "finish_reason": "stop"}],
        }
        yield "data: [DONE]\n\n"

    session = _make_session()
    stream = ChatStream(
        session=session,
        adapter_chunks=burst_with_done(),
        buffered=False,
        request_id="req-pg-done",
        model="demo",
        request_headers={},
        provider_header=None,
    )
    await stream.prime()
    wrapped = playground._with_route_frame(
        ClosingStreamingResponse(stream.frames_bytes(), media_type="text/event-stream"),
        stream,
        show_host=False,
    )
    raw_yields: list[bytes | str] = []
    async for chunk in wrapped.body_iterator:
        raw_yields.append(chunk)

    wire = b"".join(c if isinstance(c, bytes) else c.encode("utf-8") for c in raw_yields).decode(
        "utf-8"
    )
    data_events = [line[6:] for line in wire.splitlines() if line.startswith("data: ")]
    assert data_events[-1] == "[DONE]"
    assert '"_playground_route"' in data_events[-2]
    # tok1 and tok2 coalesced into one yield while [DONE] stayed standalone.
    assert any(
        isinstance(c, bytes) and b"tok1 " in c and b"tok2" in c and b"[DONE]" not in c
        for c in raw_yields
    )
