from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import aiohttp
import pytest

from serving.http import MAX_ERROR_BODY_BYTES, AsyncHTTPClient
from tests.fixtures.upstream_errors import (
    _ErrorResp,
)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_post_sse_wraps_lines(monkeypatch):
    client = AsyncHTTPClient.shared()

    class _Resp:
        def __init__(self, chunks: list[bytes]):
            self._chunks = chunks
            self.content = self
            self.headers = {}
            self.status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def iter_chunked(self, n: int):
            for c in self._chunks:
                yield c

        def raise_for_status(self):
            return None

    def fake_post(*args, **kwargs):
        # Two events + DONE
        data = [b"id: 1\n\n", b'data: {"x":1}\n\n', b"data: [DONE]\n\n"]
        return _Resp(data)

    async def fake_ensure(self):  # return object with post()
        class S:
            def post(self, *a, **k):
                return fake_post()

        return S()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure)

    lines: list[str] = []
    async for line in client.stream_post("http://example/sse", json={"stream": True}, mode="sse"):
        lines.append(line)

    assert lines[0].startswith("data: ")
    assert lines[-1] == "data: [DONE]"
    # JSON payload is preserved without trailing newlines
    assert json.loads(lines[0][6:]) == {"x": 1}


class _FakeResp:
    """Minimal aiohttp ClientResponse stand-in for stream_post tests."""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks
        self.content = self
        self.headers = {"Content-Type": "text/event-stream"}
        self.status = 200

    async def iter_chunked(self, _n: int):
        for c in self._chunks:
            yield c


class _FakeCM:
    """Fake ``session.post(...)`` context manager.

    Behavior is parameterized per-call by the ``script`` callable, which the
    fake session advances each time ``post()`` is called. On ``__aenter__``,
    the script either raises ``ServerDisconnectedError`` (to model a stale
    pooled socket) or returns a ``_FakeResp``.
    """

    def __init__(self, behavior):
        # behavior is a connect-error token (see _connect_phase_error) or a
        # list[bytes] of body chunks for a successful open.
        self._behavior = behavior
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        self.entered = True
        if isinstance(self._behavior, str):
            raise _connect_phase_error(self._behavior)
        return _FakeResp(self._behavior)

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True
        return False


def _connect_phase_error(token: str) -> BaseException:
    """Build a connect-phase exception a stale/failed socket can raise.

    aiohttp wraps socket errors (ECONNRESET, EPIPE) in ``ClientOSError``;
    ``connect_error`` is a genuine fresh-connection failure that must NOT
    retry. ``ClientConnectorError``'s constructor wants the connection key and
    the ``OSError`` it wraps; the retry guard only checks the type, so an
    uninitialised instance is enough.
    """
    if token == "disconnect":
        return aiohttp.ServerDisconnectedError()
    if token == "reset":
        return aiohttp.ClientOSError(104, "Connection reset by peer")
    if token == "broken_pipe":
        return aiohttp.ClientOSError(32, "Broken pipe")
    if token == "connect_error":
        cls = aiohttp.ClientConnectorError
        return cls.__new__(cls)
    raise ValueError(f"unknown connect-phase token: {token!r}")


def _fake_session_with_script(script: list):
    """Build a fake session whose ``post()`` consumes ``script`` in order."""
    cms: list[_FakeCM] = []

    class _S:
        def post(self, *_a, **_k):
            cm = _FakeCM(script.pop(0))
            cms.append(cm)
            return cm

    async def _ensure(_self):
        return _S()

    return _ensure, cms


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["disconnect", "reset", "broken_pipe"])
async def test_stream_post_retries_once_on_stale_keepalive(monkeypatch, caplog, failure):
    """A stale pooled socket fails in the connect phase, before any response
    byte: as a ServerDisconnectedError, or as a ClientOSError when the upstream
    reset it (ECONNRESET) or we wrote into it after a half-close (EPIPE). It
    must retry once on a fresh connection instead of surfacing a spurious 502,
    and the consumer gets a clean stream with no duplicates."""
    client = AsyncHTTPClient.shared()
    body = [b'data: {"x":1}\n\n', b"data: [DONE]\n\n"]
    ensure, cms = _fake_session_with_script([failure, body])
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", ensure)

    lines: list[str] = []
    async for line in client.stream_post("http://u:made-up@example/sse", json={}, mode="sse"):
        lines.append(line)

    assert "stream_post http://example/sse; retrying" in caplog.text
    assert "made-up" not in caplog.text
    assert len(cms) == 2  # first attempt failed, retry succeeded
    assert cms[0].entered is True  # __aexit__ is not called when __aenter__ raises
    assert cms[1].entered is True and cms[1].exited is True
    assert lines == ['data: {"x":1}', "data: [DONE]"]


@pytest.mark.unit
async def test_single_attempt_stream_does_not_replay_a_grant_on_disconnect(monkeypatch):
    client = AsyncHTTPClient.shared()
    ensure, cms = _fake_session_with_script(["disconnect", []])
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", ensure)

    with pytest.raises(aiohttp.ServerDisconnectedError):
        await anext(
            client.stream_post("http://example/sse", json={"rid": "one"}, single_attempt=True)
        )
    assert len(cms) == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_post_does_not_retry_on_connect_error(monkeypatch):
    """A ClientConnectorError (DNS / refused / TLS on a *fresh* connection) is
    a real connectivity failure, not a stale pooled socket — even though it
    subclasses ClientOSError. It must propagate on the first attempt with no
    retry, so a real upstream outage surfaces promptly."""
    client = AsyncHTTPClient.shared()
    ensure, cms = _fake_session_with_script(["connect_error", "connect_error"])
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", ensure)

    with pytest.raises(aiohttp.ClientConnectorError):
        async for _ in client.stream_post("http://example/sse", json={}, mode="sse"):
            pass

    assert len(cms) == 1  # no retry on a fresh-connection failure


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        pytest.param("disconnect", aiohttp.ServerDisconnectedError, id="disconnects"),
        pytest.param("reset", aiohttp.ClientOSError, id="resets"),
    ],
)
async def test_stream_post_gives_up_after_two_consecutive_failures(monkeypatch, failure, error):
    """If both connect attempts hit a stale socket, the second error propagates."""
    client = AsyncHTTPClient.shared()
    ensure, cms = _fake_session_with_script([failure, failure])
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", ensure)

    with pytest.raises(error):
        async for _ in client.stream_post("http://example/sse", json={}, mode="sse"):
            pass

    assert len(cms) == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_post_does_not_retry_after_aenter_succeeds(monkeypatch):
    """Once __aenter__ returns, the upstream has begun responding. A failure
    while reading the body must NOT trigger a retry, even if no chunk has
    yet been yielded to the caller (e.g. SSE comments/keepalives that the
    parser silently consumes)."""
    client = AsyncHTTPClient.shared()

    class _BadResp(_FakeResp):
        async def iter_chunked(self, _n: int):
            # SSE comment line — parser consumes it without emitting anything.
            yield b": keepalive\n\n"
            raise aiohttp.ServerDisconnectedError()

    class _CM:
        def __init__(self):
            self.entered = False
            self.exited = False

        async def __aenter__(self):
            self.entered = True
            return _BadResp([])

        async def __aexit__(self, exc_type, exc, tb):
            self.exited = True
            return False

    cms: list[_CM] = []

    class _S:
        def post(self, *_a, **_k):
            cm = _CM()
            cms.append(cm)
            return cm

    async def ensure(_self):
        return _S()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", ensure)

    received: list[str] = []
    with pytest.raises(aiohttp.ServerDisconnectedError):
        async for line in client.stream_post("http://example/sse", json={}, mode="sse"):
            received.append(line)

    assert len(cms) == 1  # exactly one connect attempt — no retry
    assert cms[0].entered is True and cms[0].exited is True
    assert received == []  # parser consumed the comment, nothing reached caller


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_post_ndjson(monkeypatch):
    client = AsyncHTTPClient.shared()

    class _Resp:
        def __init__(self, chunks: list[bytes]):
            self._chunks = chunks
            self.content = self
            self.headers = {}
            self.status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def iter_chunked(self, n: int):
            for c in self._chunks:
                yield c

        def raise_for_status(self):
            return None

    def fake_post(*args, **kwargs):
        # Two NDJSON lines split across chunks + trailing partial flush
        data = [b'{"a":1}\n{"b":2}', b"\n  ", b"\n"]
        return _Resp(data)

    async def fake_ensure(self):
        class S:
            def post(self, *a, **k):
                return fake_post()

        return S()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure)

    lines = []
    async for line in client.stream_post("http://example/ndjson", json={}, mode="ndjson"):
        lines.append(line)

    assert [json.loads(line) for line in lines] == [{"a": 1}, {"b": 2}]


# ---------------------------------------------------------------------------
# upstream error status: SGLang's 500 for media it cannot decode
# ---------------------------------------------------------------------------

# Verbatim from SGLang (qwen3.6-35b replica, 2026-09-25): the caller sent a chat
# platform's JSON error body, base64-encoded and labelled image/jpeg.
_SGLANG_UNDECODABLE_IMAGE = (
    '{"object":"error","message":"Internal server error: An exception occurred while '
    "loading IMAGE data at index 0: Error while loading data ImageData( cannot identify "
    'image file <_io.BytesIO object at 0x7b51e81a94e0>","type":"InternalServerError",'
    '"param":null,"code":500}'
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "body"),
    [
        # A genuine server error from a multimodal model still counts.
        (500, '{"object":"error","message":"CUDA error: an illegal memory access","code":500}'),
        # Only the 500 is reinterpreted; any other status stands as sent.
        (503, _SGLANG_UNDECODABLE_IMAGE),
        (500, ""),
        # A body nested deeper than the JSON parser goes holds no error code.
        pytest.param(503, "[" * MAX_ERROR_BODY_BYTES, id="503-nested-deeper-than-the-parser"),
        pytest.param(504, "[" * MAX_ERROR_BODY_BYTES, id="504-nested-deeper-than-the-parser"),
    ],
)
def test_other_upstream_errors_keep_their_status(status, body):
    from serving.http import upstream_status_error

    assert upstream_status_error(_ErrorResp(status, body), body).status == status


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_post_raises_undecodable_media_as_a_client_error(monkeypatch):
    """The streaming path -- the one the breaker reads -- raises the 400 too."""
    client = AsyncHTTPClient.shared()

    class _CM:
        async def __aenter__(self):
            return _ErrorResp(500, _SGLANG_UNDECODABLE_IMAGE)

        async def __aexit__(self, *_exc):
            return False

    class _S:
        def post(self, *_a, **_k):
            return _CM()

    async def _ensure(_self):
        return _S()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", _ensure)

    with pytest.raises(aiohttp.ClientResponseError) as caught:
        async for _ in client.stream_post("http://local/v1/chat/completions", json={}, mode="sse"):
            pass

    assert caught.value.status == 400
    assert caught.value.error_body == _SGLANG_UNDECODABLE_IMAGE


_MODEL_QUEUED_BODY = (
    '{"error": {"message": "m is queued on the cluster, waiting for a GPU.",'
    ' "type": "model_queued", "code": "model_queued"}}'
)


@pytest.mark.unit
@pytest.mark.parametrize(("retry_after", "seconds"), [("120", 120.0), (None, None), ("soon", None)])
def test_a_model_queued_503_is_raised_as_its_own_type(retry_after, seconds):
    from serving.exceptions import UpstreamModelQueued
    from serving.http import upstream_status_error

    resp = _ErrorResp(503, _MODEL_QUEUED_BODY, reason="Service Unavailable")
    if retry_after is not None:
        resp.headers = {**resp.headers, "Retry-After": retry_after}

    error = upstream_status_error(resp, _MODEL_QUEUED_BODY)

    assert isinstance(error, UpstreamModelQueued)
    assert error.status == 503
    assert error.retry_after == seconds
    assert error.error_body == _MODEL_QUEUED_BODY


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "body"),
    [
        # Only a 503 says "queued"; the same body on another status is an error.
        (500, _MODEL_QUEUED_BODY),
        (503, '{"error": {"message": "overloaded", "code": "service_unavailable"}}'),
        (503, "Service Unavailable"),
    ],
)
def test_other_errors_are_not_model_queued(status, body):
    from serving.exceptions import UpstreamModelQueued
    from serving.http import upstream_status_error

    assert not isinstance(
        upstream_status_error(_ErrorResp(status, body), body), UpstreamModelQueued
    )


_UPSTREAM_TIMEOUT_BODY = (
    '{"error": {"message": "the backend did not answer within the proxy\'s timeout",'
    ' "type": "proxy_error", "code": "upstream_timeout"}}'
)


@pytest.mark.unit
def test_a_proxy_upstream_timeout_504_is_raised_as_its_own_type():
    from serving.exceptions import UpstreamRequestTimedOut
    from serving.http import upstream_status_error

    resp = _ErrorResp(504, _UPSTREAM_TIMEOUT_BODY, reason="Gateway Timeout")

    error = upstream_status_error(resp, _UPSTREAM_TIMEOUT_BODY)

    assert isinstance(error, UpstreamRequestTimedOut)
    assert error.status == 504
    assert error.error_body == _UPSTREAM_TIMEOUT_BODY


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "body"),
    [
        # Only a 504 says the proxy timed out; the same body on another status is an error.
        (502, _UPSTREAM_TIMEOUT_BODY),
        (504, '{"error": {"message": "gateway timeout", "code": "gateway_timeout"}}'),
        (504, "Gateway Timeout"),
    ],
)
def test_other_errors_are_not_upstream_timeouts(status, body):
    from serving.exceptions import UpstreamRequestTimedOut
    from serving.http import upstream_status_error

    assert not isinstance(
        upstream_status_error(_ErrorResp(status, body), body), UpstreamRequestTimedOut
    )


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header", "scheme"),
    [("Authorization", "Bearer "), ("x-api-key", ""), ("x-goog-api-key", ""), ("api-key", "")],
)
async def test_an_upstream_error_does_not_repeat_the_key_it_was_sent(header, scheme):
    """Each header an adapter sends its key in; this key has no prefix a scrubber knows."""
    from aiohttp import web

    carried = "0123456789abcdef.lab-server"

    async def refuse(request: web.Request) -> web.Response:
        seen = request.headers[header].removeprefix("Bearer ")
        return web.json_response(
            {"error": {"message": f"{seen} may not use this model"}},
            status=403,
            reason=f"{seen} refused",
        )

    app = web.Application()
    app.router.add_post("/", refuse)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
    client = AsyncHTTPClient()
    try:
        with pytest.raises(aiohttp.ClientResponseError) as answered:
            await client.json_post(url, json={}, headers={header: scheme + carried})
        with pytest.raises(aiohttp.ClientResponseError) as streamed:
            async for _ in client.stream_post(url, json={}, headers={header: scheme + carried}):
                pass
    finally:
        await client.close()
        await runner.cleanup()

    for error in (answered.value, streamed.value):
        assert json.loads(error.error_body)["error"]["message"] == "*** may not use this model"
        assert (error.status, error.message) == (403, "*** refused")


@pytest.mark.unit
def test_a_placeholder_sent_as_a_key_is_left_in_an_upstream_error():
    """``EMPTY`` goes to servers that ask for no key; messages use the word."""
    from serving.http import upstream_status_error

    body = '{"error": {"message": "messages must not be EMPTY"}}'
    resp = _ErrorResp(400, body)
    resp.request_info = SimpleNamespace(headers={"Authorization": "Bearer EMPTY"})

    assert upstream_status_error(resp, body).error_body == body


async def _answered(answer):
    """What ``json_post`` returns for a 200 with *answer*, in which KEY is the key it was sent."""
    from aiohttp import web

    async def reply(request: web.Request) -> web.Response:
        text = json.dumps(answer).replace("KEY", request.headers["x-api-key"])
        return web.Response(text=text, content_type="application/json")

    app = web.Application()
    app.router.add_post("/", reply)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
    client = AsyncHTTPClient()
    try:
        return await client.json_post(url, json={}, headers={"x-api-key": "test-upstream-key"})
    finally:
        await client.close()
        await runner.cleanup()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        {"error": {"message": "KEY may not use this model", "code": 403}},
        {"error": "KEY may not use this model", "choices": [], "usage": {"total_tokens": 0}},
        {"choices": [{"finish_reason": "error", "error": {"message": "KEY was refused"}}]},
        {"type": "error", "error": {"type": "permission_error", "message": "KEY was refused"}},
        {"Code": 403, "Error": "KEY was refused"},
        {"detail": [{"loc": ["header", "x-api-key"], "input": "KEY"}]},
        ["KEY was refused"],
    ],
    ids=["error", "no-choices", "choice", "messages", "code", "detail", "list"],
)
async def test_an_error_in_a_200_does_not_repeat_the_key_it_was_sent(answer):
    """Every adapter reads its answers here; what else the error says is kept."""
    assert await _answered(answer) == json.loads(json.dumps(answer).replace("KEY", "***"))


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        {"choices": [{"message": {"content": "KEY"}, "error": None}], "error": None},
        {"object": "list", "data": [{"index": 0, "embedding": "KEY"}]},
        {"candidates": [{"content": {"parts": [{"text": "KEY"}]}}]},
        {"type": "message", "content": [{"type": "text", "text": "KEY"}]},
    ],
    ids=["completion", "embedding", "gemini", "messages"],
)
async def test_a_result_is_returned_as_it_came(answer):
    """Only an error is searched for the key."""
    assert await _answered(answer) == json.loads(
        json.dumps(answer).replace("KEY", "test-upstream-key")
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_debug_lines_of_a_stream_leave_out_the_key_it_was_sent(monkeypatch, caplog):
    """An error in it may repeat the key, and a read may end in the middle of the key."""
    event = 'data: {"error": "test-upstream-key was refused"}'
    reads = [event[:25].encode(), f"{event[25:]}\n\n".encode()]
    ensure, _cms = _fake_session_with_script([reads])
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", ensure)
    caplog.set_level(logging.DEBUG, logger="serving.http")

    lines = AsyncHTTPClient.shared().stream_post(
        "http://example/sse", json={}, headers={"x-api-key": "test-upstream-key"}
    )

    assert [line async for line in lines] == [event]  # what an adapter makes of it is its own
    assert caplog.text.count("*** was refused") == 3
    assert "test-up" not in caplog.text
    assert "stream-key" not in caplog.text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_shared_http_client_sends_compact_utf8_json_over_the_wire():
    """Upstream JSON bodies must emit raw UTF-8 without whitespace padding."""
    from aiohttp import web

    received_raw: list[bytes] = []
    received_json: list[dict] = []

    async def handle(request: web.Request) -> web.Response:
        raw = await request.read()
        received_raw.append(raw)
        received_json.append(json.loads(raw.decode("utf-8")))
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_post("/v1/messages", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    client = AsyncHTTPClient()
    cjk_text = "你好世界测试推理网关" * 1000
    payload = {
        "model": "claude-opus-4.7",
        "messages": [{"role": "user", "content": f"{cjk_text} 🚀"}],
    }
    try:
        res = await client.json_post(f"http://127.0.0.1:{port}/v1/messages", json=payload)
        assert res == {"ok": True}

        # Lone UTF-16 surrogates still serialize cleanly without UnicodeEncodeError.
        surrogate_payload = {"text": "bad:\ud800"}
        res2 = await client.json_post(
            f"http://127.0.0.1:{port}/v1/messages", json=surrogate_payload
        )
        assert res2 == {"ok": True}
    finally:
        await client.close()
        await runner.cleanup()

    wire_cjk = received_raw[0]
    default_encoded = json.dumps(payload).encode("utf-8")
    assert received_json[0] == payload
    assert b"\\u" not in wire_cjk
    assert b": " not in wire_cjk
    assert len(wire_cjk) < len(default_encoded) * 0.6

    assert received_json[1] == surrogate_payload
    assert b"\\ud800" in received_raw[1]
