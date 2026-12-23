"""Endpoint-health recording contracts for the Anthropic Messages surface.

/v1/messages picks its own adapter and dispatches directly, so nothing in
FixedRouter observes the outcome. Until this surface recorded its own, an
endpoint served only through /v1/messages -- the bulk of Claude Code traffic --
could fail every request without ever opening the breaker that the chat path
reads on the same ``endpoint_id``.

Companion to test_anthropic_messages_provider_admission.py, which covers the
read side (which adapter the surface is allowed to pick).
"""

from __future__ import annotations

import asyncio
import json
import logging

import aiohttp
import pytest

from routing.endpoint_health import _CircuitState
from routing.endpoints import endpoint_id_for_adapter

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
    """Return the endpoint id the surface will dispatch NATIVE_MODEL to."""
    adapter, _weight = router.routes[NATIVE_MODEL].adapters[0]
    return endpoint_id_for_adapter(adapter)


@pytest.fixture
def quiet_alerts(monkeypatch):
    """Keep a tripped breaker from trying to page Slack during a test."""
    from unittest.mock import AsyncMock

    from serving.observability import alerts

    monkeypatch.setattr(alerts, "alert_slack", AsyncMock())
    yield


@pytest.fixture
def no_log_store(monkeypatch):
    """Swap DB logging for an in-memory capture so tests stay unit-fast."""
    captured: dict = {}
    from serving.servers.routers import anthropic_messages as amod

    monkeypatch.setattr(
        amod, "_schedule_log_store_task", lambda log_store, **kwargs: captured.update(kwargs)
    )
    return captured


def _fake_session_from_iter(iter_factory):
    """Monkeypatch target for AsyncHTTPClient._ensure_session driving an SSE body."""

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
    b'data: {"type":"message_start","message":{"id":"msg_h","model":"claude-opus-4-7",'
    b'"role":"assistant","content":[],"usage":{"input_tokens":4,"output_tokens":0}}}\n\n'
    b"event: content_block_start\n"
    b'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
)
_TEXT_DELTA = (
    b"event: content_block_delta\n"
    b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}\n\n'
)
_MESSAGE_STOP = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'


# --- non-streaming ---------------------------------------------------------


@pytest.mark.asyncio
async def test_non_streaming_success_closes_an_open_circuit(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """A completed non-streaming response must report success to the registry.

    Asserted through the circuit rather than a spy: a breaker left open by the
    chat path is exactly what this surface's success has to be able to close.
    Zero cooldown so the seeded-open circuit admits the request as a half-open
    probe -- ``_pick_dispatch_adapter`` refuses an endpoint still in its
    cooldown, so a probe is the only way a success ever reaches an open circuit.
    """
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "0")
    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)
    for _ in range(5):
        registry.record_failure(endpoint_id, reason="seeded")
    assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.OPEN

    upstream_resp = {
        "id": "msg_ok",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-4-7",
        "content": [{"type": "text", "text": "Hi"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        return upstream_resp

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())
    assert r.status_code == 200

    assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.CLOSED
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_non_streaming_key_pool_exhausted_leaves_the_circuit_closed(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """KeyPoolExhausted on this surface answers 429 but must not trip the breaker.

    It is raised by ``KeyPool.acquire`` before anything is sent — a local
    precondition refusal, not evidence against the endpoint (issue #1440). The
    pool's own mutes keep the provider quiet while they last, and the upstream
    failures that did the muting were counted when they happened. Counting the
    echo let one muted key pool open the circuit on every route sharing the
    provider's keys, ending streams in ``AllCircuitsOpenError``.
    """
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "300")
    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)

    from serving.adapters.key_pool import KeyPoolExhausted

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise KeyPoolExhausted("all keys muted")

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    for _ in range(2):
        r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())
        assert r.status_code == 429

    snapshot = registry.snapshot()[endpoint_id]
    assert snapshot["circuit_state"] == _CircuitState.CLOSED
    # Skipped before any accounting, so availability is untouched too.
    assert snapshot["availability"] == 1.0
    assert registry.allow_request(endpoint_id) is True
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_non_streaming_client_error_leaves_the_circuit_closed(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """An upstream 400 is one caller's bad request, not an endpoint outage.

    The exception is handed to ``record_failure`` as ``exc=`` precisely so the
    registry can apply that exemption; passing only a detail string would let a
    single malformed request open the circuit for every other caller.
    """
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise aiohttp.ClientResponseError(
            request_info=None, history=None, status=400, message="bad request"
        )

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    for _ in range(4):
        r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())
        assert r.status_code == 400

    snapshot = registry.snapshot()[endpoint_id]
    assert snapshot["circuit_state"] == _CircuitState.CLOSED
    # Exempted before the EWMA update, so availability is untouched too.
    assert snapshot["availability"] == 1.0
    await asyncio.sleep(0)


# --- streaming -------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_first_content_delta_closes_an_open_circuit(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """First non-empty content delta is the stream's success signal.

    Mirrors FixedRouter.stream_chat_completion, which treats the first chunk
    carrying content -- not the accepted connection -- as proof of health.
    Zero cooldown so the seeded-open circuit admits this as a half-open probe.
    """
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "0")
    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)
    for _ in range(5):
        registry.record_failure(endpoint_id, reason="seeded")
    assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.OPEN

    async def _iter():
        yield _MESSAGE_START + _TEXT_DELTA + _MESSAGE_STOP

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=_body(stream=True), headers=_auth()
    ) as r:
        assert r.status_code == 200
        async for _ in r.aiter_bytes():
            pass

    assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.CLOSED
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_streaming_success_recorded_once_per_stream(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """Many content deltas must not inflate the endpoint's success count."""
    registry = anthropic_compat_router.endpoint_health_registry
    calls: list[str] = []
    monkeypatch.setattr(registry, "record_success", lambda endpoint_id: calls.append(endpoint_id))

    async def _iter():
        yield _MESSAGE_START
        yield _TEXT_DELTA
        yield _TEXT_DELTA
        yield _MESSAGE_STOP

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=_body(stream=True), headers=_auth()
    ) as r:
        async for _ in r.aiter_bytes():
            pass

    assert calls == [_endpoint_id(anthropic_compat_router)]


@pytest.mark.asyncio
async def test_streaming_client_error_leaves_the_circuit_closed(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """An upstream 400 mid-stream is exempt here too, via ``exc=``."""
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)

    async def _iter():
        raise aiohttp.ClientResponseError(
            request_info=None, history=None, status=400, message="bad request"
        )
        yield b""

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    for _ in range(4):
        async with anthropic_test_client.stream(
            "POST", "/v1/messages", json=_body(stream=True), headers=_auth()
        ) as r:
            async for _ in r.aiter_bytes():
                pass

    snapshot = registry.snapshot()[endpoint_id]
    assert snapshot["circuit_state"] == _CircuitState.CLOSED
    assert snapshot["availability"] == 1.0
    await asyncio.sleep(0)


# --- how an upstream's refusal is logged (#2173) ----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("status", "callers"),
    [(400, True), (413, True), (422, True), (401, False), (403, False), (404, False), (500, False)],
)
async def test_only_a_refusal_of_the_request_itself_is_logged_without_a_traceback(
    anthropic_test_client, monkeypatch, quiet_alerts, no_log_store, caplog, stream, status, callers
):
    """A 400, 413 or 422 is the caller's to fix; the rest is the operator's to see."""

    def refusal():
        return aiohttp.ClientResponseError(
            request_info=None, history=None, status=status, message="refused"
        )

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise refusal()

    async def _iter():
        raise refusal()
        yield b""

    from serving.http import AsyncHTTPClient
    from serving.servers.routers import anthropic_messages as amod

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    with caplog.at_level(logging.INFO, logger=amod.logger.name):
        async with anthropic_test_client.stream(
            "POST", "/v1/messages", json=_body(stream=stream), headers=_auth()
        ) as r:
            async for _ in r.aiter_bytes():
                pass

    what = "Streaming dispatch" if stream else "Adapter messages()"
    records = [r for r in caplog.records if what in r.getMessage()]
    assert len(records) == 1
    if callers:
        assert records[0].levelno == logging.INFO
        assert records[0].exc_info is None
        assert records[0].getMessage().endswith(f"refused: ClientResponseError, status {status}")
    else:
        assert records[0].levelno == logging.ERROR
        assert records[0].exc_info is not None
    await asyncio.sleep(0)


def test_a_request_the_gateway_could_not_translate_keeps_its_traceback(caplog):
    """A translation bug on a valid body is the same 400; its frame is only here."""
    from serving.adapters.anthropic_translator import UntranslatableRequest
    from serving.servers.routers import anthropic_messages as amod

    with caplog.at_level(logging.INFO, logger=amod.logger.name):
        try:
            try:
                {}["role"]
            except KeyError as cause:
                raise UntranslatableRequest() from cause
        except UntranslatableRequest as exc:
            amod._log_upstream_status_error("rid", "Adapter messages()", exc)

    (record,) = caplog.records
    assert record.levelno == logging.ERROR
    assert isinstance(record.exc_info[1].__cause__, KeyError)


# --- client disconnect must never be charged to the upstream ---------------


@pytest.mark.asyncio
async def test_streaming_client_disconnect_is_not_an_upstream_failure(
    anthropic_test_app, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """Cancelling the server task mid-stream must not degrade endpoint health.

    This is the real shape of a client disconnect: the ASGI task is cancelled
    while the generator awaits the next chunk, raising CancelledError inside it.
    Recording that would let flaky client networks open a circuit every other
    caller -- including the chat path -- then routes around.

    Driven over raw ASGI rather than the httpx test client, which buffers the
    whole response and so can never be cancelled mid-stream.
    """
    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)
    failure_calls: list[str] = []
    success_calls: list[str] = []
    monkeypatch.setattr(registry, "record_failure", lambda eid, **kw: failure_calls.append(eid))
    monkeypatch.setattr(registry, "record_success", lambda eid: success_calls.append(eid))

    async def _iter():
        yield _MESSAGE_START + _TEXT_DELTA
        await asyncio.sleep(30)  # upstream still open; the client gives up first

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    payload = json.dumps(_body(stream=True)).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/messages",
        "raw_path": b"/v1/messages",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"x-api-key", _auth()["x-api-key"].encode()),
        ],
        "client": ("127.0.0.1", 45678),
        "server": ("test", 80),
    }

    disconnected = asyncio.Event()
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        # Starlette's StreamingResponse races the body against this; returning
        # http.disconnect is what cancels the generator mid-stream.
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and b"content_block_delta" in message.get(
            "body", b""
        ):
            disconnected.set()

    await asyncio.wait_for(anthropic_test_app(scope, receive, send), timeout=10)

    # The delivered content still counted as a success -- and proves the stream
    # really was cut mid-flight rather than never starting.
    assert success_calls == [endpoint_id]
    assert failure_calls == []


async def _cut_mid_stream(
    app, *, timed_out: bool = False, after: bytes = b"content_block_delta"
) -> None:
    """Drive one streaming request over raw ASGI and go away after the first *after*.

    *timed_out* stands in for the gateway's own deadline: TimeoutMiddleware
    records its cancel scope on the request state, and the route reads whether
    it fired to tell a gateway timeout from a client that left.
    """
    from types import SimpleNamespace

    from serving.servers.streaming_state import REQUEST_TIMEOUT_SCOPE_STATE_KEY

    payload = json.dumps(_body(stream=True)).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/messages",
        "raw_path": b"/v1/messages",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"x-api-key", _auth()["x-api-key"].encode()),
        ],
        "client": ("127.0.0.1", 45678),
        "server": ("test", 80),
        "state": {
            REQUEST_TIMEOUT_SCOPE_STATE_KEY: SimpleNamespace(cancel_called=timed_out),
        },
    }
    disconnected = asyncio.Event()
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and after in message.get("body", b""):
            disconnected.set()

    await asyncio.wait_for(app(scope, receive, send), timeout=10)


@pytest.mark.asyncio
@pytest.mark.parametrize(("timed_out", "status"), [(False, 499), (True, 504)])
async def test_a_stream_cut_short_is_not_logged_as_a_200(
    anthropic_test_app, monkeypatch, quiet_alerts, no_log_store, timed_out, status
):
    """A client that left is a 499 and the gateway's deadline a 504, as on chat.

    Neither is the upstream's failure: the row keeps the usage it is billed
    for, estimated from what was forwarded, and no error.
    """

    async def _iter():
        yield _MESSAGE_START + _TEXT_DELTA
        await asyncio.sleep(30)

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    await _cut_mid_stream(anthropic_test_app, timed_out=timed_out)

    assert no_log_store["status_code"] == status
    assert no_log_store["error"] is None
    assert no_log_store["usage"]["input_tokens"] > 0
    assert no_log_store["metadata"].get("usage_estimated") is True


# --- an error event inside the stream ---------------------------------------


def _error_event(error_type: str) -> bytes:
    data = {"type": "error", "error": {"type": error_type, "message": "upstream detail"}}
    return f"event: error\ndata: {json.dumps(data)}\n\n".encode()


@pytest.fixture
def failures(anthropic_compat_router, monkeypatch) -> list[BaseException | None]:
    """The exception of every failure recorded, which the registry still counts."""
    registry = anthropic_compat_router.endpoint_health_registry
    recorded: list[BaseException | None] = []
    record_failure = registry.record_failure

    def record(endpoint_id, **kwargs):
        recorded.append(kwargs.get("exc"))
        return record_failure(endpoint_id, **kwargs)

    monkeypatch.setattr(registry, "record_failure", record)
    return recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["closes", "breaks", "stalls"])
@pytest.mark.parametrize(
    "before", [b"", _MESSAGE_START, _MESSAGE_START + _TEXT_DELTA], ids=["first", "start", "text"]
)
async def test_an_error_event_is_a_failed_stream(
    anthropic_test_client, monkeypatch, quiet_alerts, no_log_store, failures, before, ending
):
    """An ``event: error`` after the 200 fails the stream, as on the chat surface.

    The client gets the upstream's own event and no second one, however the
    upstream then ends the body; the row is not a 200 and nothing is charged.
    """
    from serving.http import AsyncHTTPClient
    from serving.servers.routers import anthropic_messages as amod

    if ending == "stalls":
        monkeypatch.setattr(amod, "_KEEPALIVE_INTERVAL", 0.01)
        monkeypatch.setattr(amod, "_MAX_STREAM_IDLE", 0.02)
    body = before + _error_event("overloaded_error")

    async def _iter():
        yield body
        if ending == "breaks":
            raise aiohttp.ServerDisconnectedError()
        if ending == "stalls":
            await asyncio.sleep(30)

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=_body(stream=True), headers=_auth()
    ) as r:
        out = b"".join([chunk async for chunk in r.aiter_bytes()])

    assert out == body
    assert no_log_store["status_code"] == 529
    assert no_log_store["error"]
    assert "upstream detail" in no_log_store["operator_error"]
    assert no_log_store["charge"] is False
    assert [exc.status for exc in failures] == [529]


@pytest.mark.asyncio
async def test_an_error_event_without_its_closing_blank_line_is_a_failed_stream(
    anthropic_test_client, monkeypatch, quiet_alerts, no_log_store, failures
):
    from serving.http import AsyncHTTPClient

    async def _iter():
        yield _MESSAGE_START + _error_event("api_error")[:-1]

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=_body(stream=True), headers=_auth()
    ) as r:
        out = b"".join([chunk async for chunk in r.aiter_bytes()])

    assert out.count(b"event: error") == 1
    assert (no_log_store["status_code"], no_log_store["charge"]) == (500, False)
    assert len(failures) == 1


@pytest.mark.asyncio
async def test_an_error_event_about_the_request_leaves_the_circuit_closed(
    anthropic_test_client,
    anthropic_compat_router,
    monkeypatch,
    quiet_alerts,
    no_log_store,
    failures,
):
    """Its type's status reaches the registry, which exempts a caller's mistake."""
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    from serving.http import AsyncHTTPClient

    async def _iter():
        yield _error_event("invalid_request_error")

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    for _ in range(4):
        async with anthropic_test_client.stream(
            "POST", "/v1/messages", json=_body(stream=True), headers=_auth()
        ) as r:
            async for _ in r.aiter_bytes():
                pass

    assert no_log_store["status_code"] == 400
    assert [exc.status for exc in failures] == [400] * 4
    snapshot = anthropic_compat_router.endpoint_health_registry.snapshot()
    assert snapshot[_endpoint_id(anthropic_compat_router)]["circuit_state"] == _CircuitState.CLOSED


@pytest.mark.asyncio
async def test_a_client_closing_on_the_error_event_keeps_the_failure(
    anthropic_test_app, monkeypatch, quiet_alerts, no_log_store, failures
):
    """The stream had failed before the client left, so its row is no 499."""
    from serving.http import AsyncHTTPClient

    async def _iter():
        yield _MESSAGE_START + _error_event("overloaded_error")
        await asyncio.sleep(30)

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    await _cut_mid_stream(anthropic_test_app, after=b"event: error")

    assert no_log_store["status_code"] == 529
    assert no_log_store["charge"] is False
    assert len(failures) == 1


@pytest.mark.asyncio
async def test_streaming_upstream_cancellation_is_not_recorded(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """A CancelledError raised by the upstream iterator is not a failure either."""
    registry = anthropic_compat_router.endpoint_health_registry
    failure_calls: list[str] = []
    monkeypatch.setattr(registry, "record_failure", lambda eid, **kw: failure_calls.append(eid))

    async def _iter():
        yield _MESSAGE_START + _TEXT_DELTA
        raise asyncio.CancelledError()

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))

    try:
        async with anthropic_test_client.stream(
            "POST", "/v1/messages", json=_body(stream=True), headers=_auth()
        ) as r:
            async for _ in r.aiter_bytes():
                pass
    except Exception:
        # The client may observe the truncated stream as a transport error; the
        # server-side health accounting is what this asserts on.
        pass

    assert failure_calls == []


# --- helper unit -----------------------------------------------------------


# --- the half-open probe on this surface -----------------------------------


def _half_open(registry, endpoint_id: str) -> None:
    """Trip the endpoint and put it at the far end of its cooldown."""
    for _ in range(20):
        registry.record_failure(endpoint_id, reason="seeded")
        if registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.OPEN:
            break
    else:  # pragma: no cover - defensive
        raise AssertionError("circuit never opened")
    circuit = registry._circuits[endpoint_id]
    circuit.last_opened -= circuit.cooldown_seconds + 1


@pytest.mark.asyncio
async def test_resolution_does_not_spend_the_half_open_probe(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts
):
    """Resolving a model is not dispatching to it.

    ``_resolve`` runs hundreds of lines before an upstream is touched, and the
    reroute below it can resolve a *different* model and discard this adapter
    entirely. A probe claimed here would be one spent on an endpoint nothing is
    ever sent to -- the claim-without-dispatch that starves the recovery the
    probe exists to orchestrate.
    """
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    from serving.servers.routers import anthropic_messages

    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)
    _half_open(registry, endpoint_id)

    for _ in range(5):
        await anthropic_messages._resolve(NATIVE_MODEL, anthropic_compat_router, None)

    assert registry.allow_request(endpoint_id) is True
    assert registry.begin_dispatch(endpoint_id) is not None
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_client_error_probe_leaves_the_endpoint_probeable(
    anthropic_test_client, anthropic_compat_router, monkeypatch, quiet_alerts, no_log_store
):
    """A 400 ends the dispatch, so the next caller may probe.

    The breaker exempts client errors, so this probe records no outcome at all
    and the circuit stays half-open. The release has to come from the dispatch
    unwinding, not from an outcome -- otherwise one malformed body costs the
    endpoint a whole cooldown, and every request behind it a 503.
    """
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)
    _half_open(registry, endpoint_id)

    from fastapi import HTTPException

    from serving.http import AsyncHTTPClient

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        raise HTTPException(400, "bad request")

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)

    first = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())
    assert first.status_code == 400
    assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.HALF_OPEN

    second = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())
    # 400 again, not the 503 a held probe would produce.
    assert second.status_code == 400
    await asyncio.sleep(0)


# --- a client that leaves before the stream starts (issue #1690, T7) --------


def _raw_stream_scope(payload: bytes, spec_version: str) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/messages",
        "raw_path": b"/v1/messages",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"x-api-key", _auth()["x-api-key"].encode()),
        ],
        "client": ("127.0.0.1", 45679),
        "server": ("test", 80),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spec_version",
    [
        # uvicorn 0.46 (the locked server) reports 2.3: Starlette races the body
        # against a disconnect listener, which here wins before the body starts.
        "2.3",
        # 2.4+: Starlette sends directly; a peer already gone fails the first send.
        "2.4",
    ],
)
async def test_a_stream_the_client_left_before_it_started_frees_the_probe(
    anthropic_test_app,
    anthropic_compat_router,
    monkeypatch,
    quiet_alerts,
    no_log_store,
    spec_version,
):
    """The half-open probe claimed in preflight comes back when no byte was ever sent.

    The claim is taken before the response starts and released in the stream
    generator's ``finally``. A client that leaves while preflight runs (an ESC
    in Claude Code) means Starlette never starts that generator, and a
    generator that never started runs no ``finally``: without a release at the
    end of the request the endpoint would stay unprobeable for its whole
    cooldown, every request behind it answered 503. Nothing reaches upstream.
    """
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    registry = anthropic_compat_router.endpoint_health_registry
    endpoint_id = _endpoint_id(anthropic_compat_router)
    _half_open(registry, endpoint_id)
    contacted: list[str] = []

    async def _iter():
        contacted.append("upstream")
        yield _MESSAGE_START

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _fake_session_from_iter(_iter))
    payload = json.dumps(_body(stream=True)).encode()
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}  # already gone, without a wait

    sent: list[str] = []

    async def send(message):
        sent.append(message["type"])
        if spec_version == "2.4":
            raise OSError("peer closed")

    try:
        await asyncio.wait_for(
            anthropic_test_app(_raw_stream_scope(payload, spec_version), receive, send), timeout=10
        )
    except Exception as exc:  # the 2.4 path surfaces the dead peer as ClientDisconnect
        assert spec_version == "2.4", exc
    for _ in range(5):
        await asyncio.sleep(0)

    assert "http.response.body" not in sent
    if spec_version == "2.4":
        # The generator never started: nothing reached the upstream.
        assert contacted == []
    # (On 2.3 the generator does start before the listener's cancellation lands,
    # so its own ``finally`` returns the claim; the upstream may be contacted.)
    claim = registry.begin_dispatch(endpoint_id)
    assert claim is not None, "the probe is still held by a stream that never started"
    registry.end_dispatch(claim)
