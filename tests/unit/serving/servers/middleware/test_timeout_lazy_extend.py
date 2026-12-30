"""Regression tests for TimeoutMiddleware lazy deadline extension and header handling."""

from __future__ import annotations

import asyncio
import math

import pytest

from serving.servers.middleware.timeout import TimeoutMiddleware
from serving.servers.streaming_state import (
    REQUEST_TIMEOUT_SCOPE_STATE_KEY,
    STREAMING_RESPONSE_SCOPE_STATE_KEY,
)


def _scope() -> dict:
    return {"type": "http", "method": "POST", "path": "/v1/chat/completions"}


async def _recv() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_lazy_extended_stream_survives_initial_timeout_and_completes() -> None:
    """When stream_timeout_s > timeout_s, lazy rescheduling keeps healthy streams alive."""
    captured_scope = []
    handles: list[object] = []

    async def sse_app(scope, receive, send) -> None:
        cs = scope["state"][REQUEST_TIMEOUT_SCOPE_STATE_KEY]
        captured_scope.append(cs)
        before_handle = getattr(cs, "_timeout_handle", None)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
            }
        )
        after_handle = getattr(cs, "_timeout_handle", None)
        handles.append((before_handle, after_handle))
        # Outlive the 0.04s initial timeout_s, stay under the 0.30s stream_timeout_s.
        await asyncio.sleep(0.08)
        await send({"type": "http.response.body", "body": b"data: ok\n\n"})

    sent: list[dict] = []

    async def capture(msg: dict) -> None:
        sent.append(msg)

    mw = TimeoutMiddleware(sse_app, timeout_s=0.04, stream_timeout_s=0.30)
    await mw(_scope(), _recv, capture)

    assert len(captured_scope) == 1
    assert captured_scope[0].cancel_called is False
    # Lazy extension leaves the initial TimerHandle in place until it fires.
    assert handles[0][0] is not None
    assert handles[0][0] is handles[0][1]
    assert any(m.get("body") == b"data: ok\n\n" for m in sent)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_lazy_extended_stream_still_cancels_at_stream_timeout() -> None:
    """Lazy rescheduling still cancels a stream that exceeds stream_timeout_s."""
    captured_scope = []

    async def stuck_sse_app(scope, receive, send) -> None:
        cs = scope["state"][REQUEST_TIMEOUT_SCOPE_STATE_KEY]
        captured_scope.append(cs)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await asyncio.sleep(0.5)
        await send({"type": "http.response.body", "body": b"data: too-late\n\n"})

    sent: list[dict] = []

    async def capture(msg: dict) -> None:
        sent.append(msg)

    mw = TimeoutMiddleware(stuck_sse_app, timeout_s=0.04, stream_timeout_s=0.10)
    await mw(_scope(), _recv, capture)

    assert len(captured_scope) == 1
    assert captured_scope[0].cancel_called is True
    assert not any(m.get("body") == b"data: too-late\n\n" for m in sent)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_uncapped_stream_survives_initial_timeout_with_infinite_deadline() -> None:
    """stream_timeout_s <= 0 sets deadline to math.inf and survives past timeout_s."""
    captured_scope = []

    async def sse_app(scope, receive, send) -> None:
        cs = scope["state"][REQUEST_TIMEOUT_SCOPE_STATE_KEY]
        captured_scope.append(cs)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"Content-Type", b"TEXT/EVENT-STREAM")],
            }
        )
        assert cs.deadline == math.inf
        await asyncio.sleep(0.08)
        await send({"type": "http.response.body", "body": b"data: done\n\n"})

    sent: list[dict] = []

    async def capture(msg: dict) -> None:
        sent.append(msg)

    mw = TimeoutMiddleware(sse_app, timeout_s=0.04, stream_timeout_s=0.0)
    await mw(_scope(), _recv, capture)

    assert captured_scope[0].cancel_called is False
    assert any(m.get("body") == b"data: done\n\n" for m in sent)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_shortened_stream_timeout_cancels_eagerly() -> None:
    """When stream_timeout_s < timeout_s, shortening reschedules eagerly."""
    captured_scope = []

    async def sse_app(scope, receive, send) -> None:
        cs = scope["state"][REQUEST_TIMEOUT_SCOPE_STATE_KEY]
        captured_scope.append(cs)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await asyncio.sleep(0.5)
        await send({"type": "http.response.body", "body": b"data: too-late\n\n"})

    sent: list[dict] = []

    async def capture(msg: dict) -> None:
        sent.append(msg)

    mw = TimeoutMiddleware(sse_app, timeout_s=5.0, stream_timeout_s=0.04)
    await mw(_scope(), _recv, capture)

    assert captured_scope[0].cancel_called is True
    assert not any(m.get("body") == b"data: too-late\n\n" for m in sent)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scope_state_streaming_flag_lazily_extends_without_sse_header() -> None:
    """Scope state streaming flag triggers lazy deadline extension for JSON streams."""
    captured_scope = []

    async def json_stream_app(scope, receive, send) -> None:
        cs = scope["state"][REQUEST_TIMEOUT_SCOPE_STATE_KEY]
        captured_scope.append(cs)
        scope["state"][STREAMING_RESPONSE_SCOPE_STATE_KEY] = True
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"x-keep", b"yes"),
                ],
            }
        )
        await asyncio.sleep(0.08)
        await send({"type": "http.response.body", "body": b"{}"})

    sent: list[dict] = []

    async def capture(msg: dict) -> None:
        sent.append(msg)

    mw = TimeoutMiddleware(json_stream_app, timeout_s=0.04, stream_timeout_s=0.30)
    await mw(_scope(), _recv, capture)

    assert captured_scope[0].cancel_called is False
    assert sent[0]["headers"] == [
        (b"content-type", b"application/json"),
        (b"x-keep", b"yes"),
    ]
    assert any(m.get("body") == b"{}" for m in sent)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_504_timeout_headers_are_not_shared_across_requests_under_mutable_headers() -> None:
    """Sequential 504 responses through MutableHeaders must never leak prior request headers."""
    from starlette.datastructures import MutableHeaders

    async def slow_app(scope, receive, send) -> None:
        await asyncio.sleep(0.5)

    mw = TimeoutMiddleware(slow_app, timeout_s=0.02, stream_timeout_s=1.0)
    captured_headers: list[list[tuple[bytes, bytes]]] = []

    for req_id in ("req-1", "req-2"):
        sent: list[dict] = []

        async def outer_send(msg: dict, _rid: str = req_id, _sent: list[dict] = sent) -> None:
            if msg["type"] == "http.response.start":
                headers = MutableHeaders(scope=msg)
                headers.append("x-request-id", _rid)
            _sent.append(msg)

        await mw(_scope(), _recv, outer_send)
        starts = [m for m in sent if m["type"] == "http.response.start"]
        assert len(starts) == 1 and starts[0]["status"] == 504
        captured_headers.append(list(starts[0]["headers"]))

    assert (b"x-request-id", b"req-1") in captured_headers[0]
    assert (b"x-request-id", b"req-1") not in captured_headers[1]
    assert (b"x-request-id", b"req-2") in captured_headers[1]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_one_shot_header_iterable_is_materialized_before_forwarding() -> None:
    """A one-shot ASGI headers generator must not be exhausted before reaching downstream send."""

    async def gen_headers_app(scope, receive, send) -> None:
        def _gen():
            yield (b"content-type", b"text/event-stream")
            yield (b"x-custom", b"ok")

        await send({"type": "http.response.start", "status": 200, "headers": _gen()})
        await send({"type": "http.response.body", "body": b"data: hi\n\n"})

    sent: list[dict] = []

    async def capture(msg: dict) -> None:
        sent.append(msg)

    mw = TimeoutMiddleware(gen_headers_app, timeout_s=0.5, stream_timeout_s=1.0)
    await mw(_scope(), _recv, capture)

    assert list(sent[0]["headers"]) == [
        (b"content-type", b"text/event-stream"),
        (b"x-custom", b"ok"),
    ]
