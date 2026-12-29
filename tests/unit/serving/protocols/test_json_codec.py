"""Unit tests for stateless msgspec JSON/SSE streaming helpers."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from routing.streaming import has_non_empty_content
from serving.adapters.anthropic_translator import OpenAIToAnthropicStreamTranslator
from serving.protocols.json_codec import (
    JSON_DECODE_ERRORS,
    dumps_json_bytes,
    dumps_json_str,
    format_sse_data_bytes,
    is_stream_msgspec_enabled,
    loads_json,
)
from serving.servers.sse import SSEParser
from serving.stream import (
    AnnotatedSSEBytes,
    ContentSSEBytes,
    FramingSSEBytes,
    format_sse_bytes,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("env_updates", "expected"),
    [
        ({}, True),
        ({"HI_STREAM_MSGSPEC_JSON": "1"}, True),
        ({"HI_STREAM_MSGSPEC_JSON": "true"}, True),
        ({"HI_STREAM_MSGSPEC_JSON": "0"}, False),
        ({"HI_STREAM_MSGSPEC_JSON": "false"}, False),
        ({"HI_STREAM_MSGSPEC_JSON": " NO "}, False),
        ({"HI_STREAM_MSGSPEC_JSON": "OFF"}, False),
        ({"HI_STREAM_BATCH_CODEC": "0"}, False),
        ({"HI_STREAM_BATCH_CODEC": "false"}, False),
        ({"HI_STREAM_BATCH_CODEC": "off"}, False),
        ({"HI_STREAM_BATCH_CODEC": "1"}, True),
        ({"HI_STREAM_CODEC_BACKEND": "python"}, False),
        ({"HI_STREAM_CODEC_BACKEND": "STDLIB"}, False),
        ({"HI_STREAM_CODEC_BACKEND": "msgspec"}, True),
        ({"HI_STREAM_MSGSPEC_JSON": "1", "HI_STREAM_BATCH_CODEC": "0"}, False),
        ({"HI_STREAM_MSGSPEC_JSON": "1", "HI_STREAM_CODEC_BACKEND": "python"}, False),
    ],
)
def test_is_stream_msgspec_enabled_env_toggles(
    monkeypatch: pytest.MonkeyPatch,
    env_updates: dict[str, str],
    expected: bool,
) -> None:
    for var in ("HI_STREAM_MSGSPEC_JSON", "HI_STREAM_BATCH_CODEC", "HI_STREAM_CODEC_BACKEND"):
        monkeypatch.delenv(var, raising=False)
    for key, val in env_updates.items():
        monkeypatch.setenv(key, val)
    assert is_stream_msgspec_enabled() is expected


@pytest.mark.parametrize("enabled", ["1", "0"])
def test_loads_and_dumps_roundtrip_and_formatting(
    monkeypatch: pytest.MonkeyPatch,
    enabled: str,
) -> None:
    monkeypatch.setenv("HI_STREAM_MSGSPEC_JSON", enabled)
    monkeypatch.delenv("HI_STREAM_BATCH_CODEC", raising=False)
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)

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
    if enabled == "1":
        assert b'{"id":"chatcmpl-1"' in raw_bytes
        assert "中文".encode() in raw_bytes
    else:
        assert b'{"id": "chatcmpl-1"' in raw_bytes
    assert loads_json(raw_bytes) == payload
    assert loads_json(raw_str) == payload

    sse = format_sse_data_bytes(payload)
    assert sse.startswith(b"data: ") and sse.endswith(b"\n\n")
    assert loads_json(sse[6:-2]) == payload


def test_loads_json_surrogates_nan_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HI_STREAM_MSGSPEC_JSON", "1")
    monkeypatch.delenv("HI_STREAM_BATCH_CODEC", raising=False)
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)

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


def test_dumps_json_surrogates_and_unserializable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HI_STREAM_MSGSPEC_JSON", "1")
    monkeypatch.delenv("HI_STREAM_BATCH_CODEC", raising=False)
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)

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
    monkeypatch.setenv("HI_STREAM_MSGSPEC_JSON", "1")
    monkeypatch.delenv("HI_STREAM_BATCH_CODEC", raising=False)
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)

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


def test_format_sse_bytes_and_annotated_sse_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HI_STREAM_MSGSPEC_JSON", "1")
    monkeypatch.delenv("HI_STREAM_BATCH_CODEC", raising=False)
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)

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


@pytest.mark.parametrize("enabled", ["1", "0"])
@pytest.mark.parametrize("marker", ["\u2028", "\u2029", "\u0085", "界"])
def test_line_separators_escaped_for_httpx_iter_lines_and_sse_parser(
    monkeypatch: pytest.MonkeyPatch,
    enabled: str,
    marker: str,
) -> None:
    """U+2028, U+2029, and U+0085 stay JSON-escaped while normal Unicode stays raw UTF-8."""
    monkeypatch.setenv("HI_STREAM_MSGSPEC_JSON", enabled)
    monkeypatch.delenv("HI_STREAM_BATCH_CODEC", raising=False)
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)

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
        if enabled == "1" and marker == "界":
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
