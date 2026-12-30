"""End-of-body handling for the /v1/messages streaming surface.

This surface frames forwarded SSE bytes with its own accounting parser
(``_MessagesSSEParser``, wrapping ``SSEParser``) and never goes through
``stream_post``, so the parser flush on the chat path cannot reach it.
``SSEParser`` only emits an event once it sees the blank line SSE delimits
events with, so an upstream that closes straight after its last event leaves
it pending until ``flush()`` -- typically ``message_delta`` / ``message_stop``,
carrying ``stop_reason`` and the output-token total. When that event also holds
the only content-bearing delta, dropping it costs the endpoint its success
credit as well.
"""

from __future__ import annotations

import asyncio
import json
import re

import aiohttp
import pytest

from routing.endpoints import endpoint_id_for_adapter
from serving.adapters.anthropic import AnthropicAdapter
from serving.servers.routers import anthropic_messages as amod
from serving.servers.sse import SSEParser
from serving.surfaces.messages import (
    settlement as messages_settlement,
    streaming as messages_streaming,
)

NATIVE_MODEL = "claude-opus-4.7"


def _auth():
    from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

    return {"x-api-key": ANTHROPIC_TEST_API_KEY}


def _body(**overrides):
    body = {
        "model": NATIVE_MODEL,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }
    body.update(overrides)
    return body


def _endpoint_id(router):
    adapter, _weight = router.routes[NATIVE_MODEL].adapters[0]
    return endpoint_id_for_adapter(adapter)


@pytest.fixture
def quiet_alerts(monkeypatch):
    from unittest.mock import AsyncMock

    from serving.observability import alerts

    monkeypatch.setattr(alerts, "alert_slack", AsyncMock())
    yield


@pytest.fixture
def captured_log(monkeypatch):
    """Capture what would have been persisted, so usage is inspectable."""
    captured: dict = {}
    monkeypatch.setattr(
        messages_settlement, "_schedule_log_store_task", lambda **kwargs: captured.update(kwargs)
    )
    return captured


def _fake_session_from_iter(iter_factory):
    class _FakeContent:
        def iter_any(self):
            return iter_factory()

    class _FakeResp:
        status = 200
        content = _FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class _FakeSession:
        def post(self, url, json=None, headers=None, timeout=None):
            return _FakeResp()

    async def fake_ensure_session(self):
        return _FakeSession()

    return fake_ensure_session


_MESSAGE_START = (
    b"event: message_start\n"
    b'data: {"type":"message_start","message":{"id":"msg_eof","model":"claude-opus-4-7",'
    b'"role":"assistant","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
    b"event: content_block_start\n"
    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
)
_TEXT_DELTA = (
    b"event: content_block_delta\n"
    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
)
# A terminal event deliberately missing SSE's trailing blank line.
_UNTERMINATED_MESSAGE_DELTA = (
    b"event: message_delta\n"
    b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
    b'"usage":{"output_tokens":7}}\n'
)


async def _drain(client, body=None):
    chunks: list[bytes] = []
    async with client.stream(
        "POST", "/v1/messages", json=body or _body(stream=True), headers=_auth()
    ) as r:
        assert r.status_code == 200
        async for chunk in r.aiter_bytes():
            chunks.append(chunk)
    return b"".join(chunks)


@pytest.mark.asyncio
async def test_unterminated_terminal_event_is_still_accounted(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, captured_log
):
    """``message_delta``'s output tokens survive a body that ends without a blank line."""

    async def _iter():
        yield _MESSAGE_START + _TEXT_DELTA
        yield _UNTERMINATED_MESSAGE_DELTA

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    # Both halves of what the dropped event carried.
    assert captured_log["usage"]["output_tokens"] == 7
    assert captured_log["response"]["stop_reason"] == "end_turn"


@pytest.mark.asyncio
async def test_truncated_residue_is_neither_credited_nor_terminated(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, captured_log
):
    """An upstream that stopped mid-event is not dressed up as a complete one.

    Completing the frame here would hand a compliant client a truncated
    ``data:`` line to choke on, and crediting it would report content nobody
    can read. Neither happens: the wire and the accounting agree that this
    event was never delivered.
    """
    registry = anthropic_compat_router.endpoint_health_registry
    calls: list[str] = []
    monkeypatch.setattr(
        registry, "record_success", lambda endpoint_id, **_kw: calls.append(endpoint_id)
    )
    # Cut mid-JSON, after the delta that would otherwise have credited success.
    body_bytes = _MESSAGE_START + b'event: content_block_delta\ndata: {"type":"content_bl'

    async def _iter():
        yield body_bytes

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    out = await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    # The error event follows the last whole one.
    assert out.startswith(_MESSAGE_START + b"\nevent: error\n")
    assert calls == []


@pytest.mark.asyncio
async def test_properly_terminated_stream_records_success_once(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, captured_log
):
    """The drain must not double-count a stream that ended correctly."""
    registry = anthropic_compat_router.endpoint_health_registry
    calls: list[str] = []
    monkeypatch.setattr(
        registry, "record_success", lambda endpoint_id, **_kw: calls.append(endpoint_id)
    )

    async def _iter():
        yield _MESSAGE_START + _TEXT_DELTA + _UNTERMINATED_MESSAGE_DELTA + b"\n"

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    assert calls == [_endpoint_id(anthropic_compat_router)]
    assert captured_log["usage"]["output_tokens"] == 7


@pytest.mark.asyncio
async def test_large_split_tool_call_past_64kb_is_accounted_and_credits_success(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, captured_log
):
    """A >64 KiB tool-call delta split across reads survives into logs and health credit."""
    registry = anthropic_compat_router.endpoint_health_registry
    calls: list[str] = []
    monkeypatch.setattr(
        registry, "record_success", lambda endpoint_id, **_kw: calls.append(endpoint_id)
    )

    large_args = json.dumps({"blob": "a" * (100 * 1024)})
    body_bytes = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_big","model":"claude-opus-4-7",'
        b'"role":"assistant","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
        b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":0,'
        b'"content_block":{"type":"tool_use","id":"toolu_1","name":"write","input":{}}}\n\n'
        + (
            "event: content_block_delta\ndata: "
            + json.dumps(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": large_args},
                }
            )
            + "\n\n"
        ).encode()
        + b"event: content_block_stop\n"
        b'data: {"type":"content_block_stop","index":0}\n\n' + _UNTERMINATED_MESSAGE_DELTA + b"\n"
    )

    async def _iter():
        for offset in range(0, len(body_bytes), 4096):
            yield body_bytes[offset : offset + 4096]

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    out = await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    assert out == body_bytes
    assert calls == [_endpoint_id(anthropic_compat_router)]
    assert captured_log["response"]["content"][0]["input"] == {"blob": "a" * (100 * 1024)}
    assert captured_log["usage"]["output_tokens"] == 7


@pytest.mark.asyncio
async def test_comment_keepalive_frames_do_not_disrupt_accounting_or_emit_eof_delimiter(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, captured_log
):
    """SSE comment frames mid-stream or trailing at EOF must not fail JSON parsing or add bytes."""
    body_bytes = (
        _MESSAGE_START
        + b": keepalive\n\n"
        + _TEXT_DELTA
        + _UNTERMINATED_MESSAGE_DELTA
        + b"\n: trailing-comment\n"
    )

    async def _iter():
        yield body_bytes

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    out = await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    assert out == body_bytes
    assert captured_log["response"]["content"][0]["text"] == "hi"
    assert captured_log["usage"]["output_tokens"] == 7


@pytest.mark.asyncio
async def test_oversized_accounting_frame_does_not_disrupt_client_stream(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, captured_log
):
    """An accounting frame past ``max_frame_chars`` degrades logging without aborting the stream."""
    registry = anthropic_compat_router.endpoint_health_registry
    failures: list[str] = []
    monkeypatch.setattr(
        registry,
        "record_failure",
        lambda endpoint_id, **_kwargs: failures.append(endpoint_id),
    )

    orig_parser = amod._MessagesSSEParser
    monkeypatch.setattr(
        messages_streaming, "_MessagesSSEParser", lambda: orig_parser(max_frame_chars=128)
    )

    oversized_partial = b"event: content_block_delta\ndata: " + b"x" * 256
    trailing_event = _UNTERMINATED_MESSAGE_DELTA + b"\n"
    chunks = [_MESSAGE_START, oversized_partial, b"\n\n", trailing_event]

    async def _stream_messages(self, body, **kwargs):
        sink = kwargs.get("usage_sink")
        if sink is not None:
            sink.update({"input_tokens": 4, "output_tokens": 7})
        for chunk in chunks:
            yield chunk

    monkeypatch.setattr(AnthropicAdapter, "stream_messages", _stream_messages)

    out = await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    assert out == b"".join(chunks)
    assert failures == []
    assert captured_log["status_code"] == 200
    assert captured_log["response"]["stop_reason"] == "end_turn"
    assert captured_log["usage"]["output_tokens"] == 7


@pytest.mark.asyncio
async def test_truncated_utf8_at_eof_is_neither_credited_nor_terminated(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, captured_log
):
    """Valid JSON followed by incomplete UTF-8 bytes at EOF is truncated on the wire."""
    registry = anthropic_compat_router.endpoint_health_registry
    calls: list[str] = []
    monkeypatch.setattr(
        registry, "record_success", lambda endpoint_id, **_kw: calls.append(endpoint_id)
    )

    body_bytes = _MESSAGE_START + _TEXT_DELTA.rstrip(b"\n") + b"\xe2\x82"

    async def _iter():
        yield body_bytes

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    out = await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    # The error event follows the last whole one.
    assert out.startswith(_MESSAGE_START + b"\nevent: error\n")
    assert calls == []


@pytest.mark.asyncio
async def test_deeply_nested_large_split_frame_does_not_abort_stream_or_logging(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, captured_log
):
    """Deeply nested JSON (>64 KiB) must not escape accounting with RecursionError."""
    deep_json = ("[" * 15000) + ("]" * 15000)
    deep_event = b"event: content_block_delta\ndata: " + (b"[" * 40000) + (b"]" * 40000) + b"\n\n"
    tool_delta = (
        "event: content_block_delta\ndata: "
        + json.dumps(
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": deep_json},
            }
        )
        + "\n\n"
    ).encode()
    body_bytes = (
        _MESSAGE_START + deep_event + b"event: content_block_start\n"
        b'data: {"type":"content_block_start","index":1,'
        b'"content_block":{"type":"tool_use","id":"toolu_deep","name":"fn","input":{}}}\n\n'
        + tool_delta
        + _UNTERMINATED_MESSAGE_DELTA
        + b"\n"
    )

    async def _iter():
        for offset in range(0, len(body_bytes), 4096):
            yield body_bytes[offset : offset + 4096]

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    out = await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    assert out == body_bytes
    assert captured_log["status_code"] == 200
    assert captured_log["usage"]["output_tokens"] == 7
    assert captured_log["response"]["content"][1]["input"] == deep_json


# --- a body that closes before the message has ended --------------------------

_BLOCK_STOP = b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
_STOP_REASON = _UNTERMINATED_MESSAGE_DELTA + b"\n"
_MESSAGE_STOP = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
_DONE = b"data: [DONE]\n\n"
_TEXT = _MESSAGE_START + _TEXT_DELTA
# How a body can stop inside its next event.
_EVENT_LINE = b"event: content_block_delta\n"
_CUT_LINE = _EVENT_LINE + b'data: {"type":"content_bl'
_NO_BLANK_LINE = _TEXT_DELTA.removesuffix(b"\n")


@pytest.fixture
def outcomes(anthropic_compat_router, monkeypatch) -> list[str]:
    """What the endpoint's health record is told, in order."""
    registry = anthropic_compat_router.endpoint_health_registry
    told: list[str] = []
    monkeypatch.setattr(
        registry, "record_success", lambda _endpoint_id, **_kw: told.append("success")
    )
    monkeypatch.setattr(registry, "record_failure", lambda _endpoint_id, **_kw: told.append("fail"))
    return told


@pytest.fixture
def relay(anthropic_test_client, monkeypatch, quiet_alerts):
    """Stream one request whose upstream sends *body*, then closes it, raises *exc* or goes silent."""
    from serving.http import AsyncHTTPClient

    async def _relay(body: bytes, exc: Exception | None = None, silent: bool = False) -> bytes:
        async def _iter():
            yield body
            if silent:
                await asyncio.Event().wait()
            if exc is not None:
                raise exc

        if silent:
            monkeypatch.setattr(messages_streaming, "_KEEPALIVE_INTERVAL", 0.01)
            monkeypatch.setattr(messages_streaming, "_MAX_STREAM_IDLE", 0.02)
        monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))
        out = await _drain(anthropic_test_client)
        await asyncio.sleep(0)
        return out

    return _relay


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"", id="empty"),
        pytest.param(_MESSAGE_START, id="no-content"),
        pytest.param(_TEXT, id="text"),
        pytest.param(_TEXT + _BLOCK_STOP, id="whole-block"),
        pytest.param(_TEXT + _STOP_REASON.replace(b'"end_turn"', b"null"), id="no-stop-reason"),
        pytest.param(_TEXT + _EVENT_LINE, id="inside-an-event"),
    ],
)
async def test_a_body_that_closes_before_the_message_has_ended_is_a_failed_stream(
    relay, captured_log, outcomes, body
):
    """The client gets an error event, the endpoint a failure, and nothing is charged."""
    out = await relay(body)

    *whole, error = SSEParser().feed(out)
    assert whole == SSEParser().feed(body)
    assert error.event == "error"
    assert json.loads(error.data)["error"]["type"] == "api_error"
    assert captured_log["status_code"] == 502
    assert captured_log["error"]
    assert "ended without" in captured_log["operator_error"]
    assert captured_log["charge"] is False
    # The row's cost is computed from its usage.
    assert not any(captured_log["usage"].values())
    assert outcomes.count("fail") == 1


_BREAKS = {"exc": aiohttp.ClientPayloadError("cut")}
_GOES_SILENT = {"silent": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unfinished", "end", "status"),
    [
        pytest.param(_CUT_LINE, {}, 502, id="cut-line-closes"),
        pytest.param(_CUT_LINE, _BREAKS, 502, id="cut-line-breaks"),
        pytest.param(_CUT_LINE, _GOES_SILENT, 504, id="cut-line-goes-silent"),
        pytest.param(_NO_BLANK_LINE, _BREAKS, 502, id="no-blank-line-breaks"),
        pytest.param(_NO_BLANK_LINE, _GOES_SILENT, 504, id="no-blank-line-goes-silent"),
    ],
)
async def test_the_error_after_an_unfinished_event_is_an_event_of_its_own(
    relay, captured_log, outcomes, unfinished, end, status
):
    """The client gets every whole event and then the error, and nothing of the unfinished one."""
    out = await relay(_TEXT + unfinished, **end)

    *whole, error = (event for event in SSEParser().feed(out) if event.data)
    assert whole == SSEParser().feed(_TEXT)
    assert (error.event, json.loads(error.data)["type"]) == ("error", "error")
    assert captured_log["status_code"] == status
    assert outcomes == ["success", "fail"]


@pytest.mark.asyncio
async def test_the_error_after_a_body_that_is_no_event_stream_can_be_read(relay, captured_log):
    """A long one is passed on as it comes, and this one stops inside a line."""
    document = json.dumps({"type": "message", "content": "x" * 70_000}).encode()

    out = await relay(document)

    assert out.startswith(document)
    (error,) = SSEParser().feed(out)
    assert (error.event, json.loads(error.data)["type"]) == ("error", "error")
    assert captured_log["status_code"] == 502


@pytest.mark.asyncio
async def test_a_last_delta_without_its_blank_line_reaches_the_client_before_the_error(
    relay, captured_log, outcomes
):
    out = await relay(_TEXT.rstrip(b"\n"))

    *_, delta, error = SSEParser().feed(out)
    assert json.loads(delta.data)["delta"]["text"] == "hi"
    assert (error.event, json.loads(error.data)["type"]) == ("error", "error")
    assert outcomes == ["success", "fail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending",
    [
        pytest.param(_DONE, id="done"),
        pytest.param(_DONE.rstrip(b"\n"), id="done-no-blank-line"),
        pytest.param(_MESSAGE_STOP, id="message-stop"),
        pytest.param(_MESSAGE_STOP.rstrip(b"\n"), id="message-stop-no-blank-line"),
        pytest.param(b'data: {"type":"message_stop"}\n\n', id="message-stop-no-event-line"),
        pytest.param(_MESSAGE_STOP[:-1] + _DONE, id="message-stop-and-done-in-one-event"),
        pytest.param(_STOP_REASON, id="stop-reason"),
        pytest.param(_STOP_REASON.replace(b"end_turn", b"pause_turn"), id="pause-turn"),
        pytest.param(_STOP_REASON.replace(b"end_turn", b"refusal"), id="refusal"),
    ],
)
async def test_each_sign_that_the_message_has_ended_is_enough_alone(
    relay, captured_log, outcomes, ending
):
    out = await relay(_TEXT + ending)

    assert out.rstrip(b"\n") == (_TEXT + ending).rstrip(b"\n")
    assert captured_log["status_code"] == 200
    assert captured_log["charge"] is True
    assert captured_log["usage"]["input_tokens"] == 4
    assert outcomes == ["success"]


# --- a pause in the middle of the body ----------------------------------------

_WHOLE_STREAM = _TEXT + _TEXT_DELTA + _STOP_REASON + _MESSAGE_STOP


def _pauses_between(before: bytes, after: bytes, out: bytes) -> bool:
    """Whether *out* is *before*, a heartbeat or more, and *after*; others may stand at its ends."""
    beat = rb"(: keepalive\n\n)"
    pattern = beat + b"*" + re.escape(before) + beat + b"+" + re.escape(after) + beat + b"*"
    return re.fullmatch(pattern, out) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    ("whole", "begun"),
    [
        pytest.param(b"", b"", id="nothing-yet"),
        pytest.param(_TEXT, b"", id="between-events"),
        pytest.param(_TEXT, _EVENT_LINE, id="between-lines"),
        pytest.param(_TEXT, _CUT_LINE, id="inside-a-line"),
        pytest.param(_TEXT, _NO_BLANK_LINE, id="before-the-blank-line"),
    ],
)
async def test_a_heartbeat_always_goes_between_two_events(
    anthropic_test_client, monkeypatch, quiet_alerts, captured_log, whole, begun, newline
):
    """The upstream may pause anywhere: the client still reads every event whole."""
    from serving.http import AsyncHTTPClient

    body, whole, begun = (part.replace(b"\n", newline) for part in (_WHOLE_STREAM, whole, begun))

    async def _iter():
        if whole:
            yield whole + begun
        # A heartbeat falls due on every turn of the event loop.
        for _ in range(100):
            await asyncio.sleep(0)
        yield body.removeprefix(whole + begun)

    monkeypatch.setattr(messages_streaming, "_KEEPALIVE_INTERVAL", 0)
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    out = await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    assert _pauses_between(whole, body.removeprefix(whole), out)
    assert [event for event in SSEParser().feed(out) if event.data] == SSEParser().feed(body)
    assert captured_log["status_code"] == 200


@pytest.mark.asyncio
async def test_a_heartbeat_goes_out_while_one_long_event_arrives(
    anthropic_test_client, monkeypatch, quiet_alerts, captured_log
):
    """Nothing of it can be sent yet, and each read starts the wait for the next one anew."""
    from serving.http import AsyncHTTPClient

    async def _iter():
        yield _TEXT
        for byte in _TEXT_DELTA:
            await asyncio.sleep(0.001)
            yield bytes([byte])
        yield _STOP_REASON + _MESSAGE_STOP

    monkeypatch.setattr(messages_streaming, "_KEEPALIVE_INTERVAL", 0.05)
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    out = await _drain(anthropic_test_client)
    await asyncio.sleep(0)

    assert _pauses_between(_TEXT, _WHOLE_STREAM.removeprefix(_TEXT), out)
    assert captured_log["status_code"] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["input", "output", "zero_input", "zero_output", "cached"])
@pytest.mark.parametrize("data_only", [False, True])
async def test_native_stream_estimates_only_missing_counts(relay, captured_log, side, data_only):
    start = _MESSAGE_START
    end = _STOP_REASON
    if side == "input":
        end = _MESSAGE_STOP
    if side == "output":
        start = start.replace(b'"input_tokens":4,', b"")
    if side == "zero_input":
        start = start.replace(b'"input_tokens":4', b'"input_tokens":0')
    if side == "zero_output":
        start = start.replace(b'"output_tokens":0', b'"output_tokens":1')
        end = end.replace(b'"output_tokens":7', b'"output_tokens":0')
    if side == "cached":
        start = start.replace(b'"input_tokens":4', b'"input_tokens":0,"cache_read_input_tokens":80')
        end = _MESSAGE_STOP
    wire = start + _TEXT_DELTA.replace(b'"hi"', b'"a long enough answer to count"') + end
    if data_only:
        wire = re.sub(rb"event: [^\n]+\n", b"", wire)
    assert await relay(wire) == wire
    usage = captured_log["usage"]
    assert captured_log["charge"]
    if side == "output":
        assert usage["input_tokens"] > 0
    else:
        assert usage["input_tokens"] == (0 if side in ("zero_input", "cached") else 4)
    if side == "cached":
        assert usage["cache_read_input_tokens"] == 80
    if side in ("input", "cached"):
        assert usage["output_tokens"] > 0
    else:
        assert usage["output_tokens"] == (0 if side == "zero_output" else 7)
    assert bool(captured_log["metadata"].get("usage_estimated")) == (
        side in ("input", "output", "cached")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [False, True])
async def test_close_at_unfinished_eof_keeps_the_failure(
    relay,
    captured_log,
    outcomes,
    monkeypatch,
    anthropic_app_services,
    anthropic_compat_router,
    routed,
):
    """Simulate the response consumer closing exactly at the flushed final delta."""
    if routed:
        from routing.model_router_registry import ModelRouterRegistry

        anthropic_app_services.model_router_registry = ModelRouterRegistry(
            {NATIVE_MODEL: {"router": "routewise"}}, shared_fixed_router=anthropic_compat_router
        )
        router = anthropic_app_services.model_router_registry.get_router(NATIVE_MODEL)
        monkeypatch.setattr(
            router._health_registry, "record_failure", lambda *a, **kw: outcomes.append("fail")
        )
    original = messages_streaming.run_messages_stream_gen

    async def close_at_delta(*args, **kwargs):
        frames = original(*args, **kwargs)
        async for frame in frames:
            yield frame
            if b"content_block_delta" in frame:
                await frames.aclose()
                return

    monkeypatch.setattr(messages_streaming, "run_messages_stream_gen", close_at_delta)
    out = await relay(_TEXT.rstrip(b"\n"))
    assert b"content_block_delta" in out
    assert b"event: error" not in out
    assert captured_log["status_code"] == 502
    assert captured_log["charge"] is False
    assert not any(captured_log["usage"].values())
    assert outcomes.count("fail") == 1
