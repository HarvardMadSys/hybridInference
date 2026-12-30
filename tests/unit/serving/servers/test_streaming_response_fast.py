"""Behavioral tests for ClosingStreamingResponse and close_body."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import anyio
import pytest
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from serving.adapters.dispatch_watch import report_sent
from serving.routing_runtime.bundle import wrap_stream_with_bundle_lease
from serving.servers import streaming_response
from serving.servers.routers.completions import ChatStream, _render_chat_stream
from serving.servers.routers.completions_stream import StreamSession
from serving.servers.routers.routing_info import RoutingInfo
from serving.servers.streaming_response import (
    ClosingStreamingResponse,
    close_body,
)
from serving.stream import STREAM_QUEUE_MAX_ITEMS

pytestmark = pytest.mark.unit

_SCOPE: dict[str, Any] = {
    "type": "http",
    "asgi": {"version": "3.0", "spec_version": "2.3"},
    "http_version": "1.1",
    "method": "POST",
    "path": "/v1/chat/completions",
    "headers": [],
}


async def test_close_body_closes_exhausted_and_suspended_async_generators():
    """Exhausted async generators return True cleanly; suspended ones run finally."""
    closed_suspended = False

    async def finished():
        yield b"a"

    gen_done = finished()
    assert [chunk async for chunk in gen_done] == [b"a"]
    assert gen_done.ag_frame is None
    assert await close_body(gen_done) is True

    async def suspended():
        nonlocal closed_suspended
        try:
            yield b"a"
            yield b"b"
        finally:
            closed_suspended = True

    gen_live = suspended()
    assert await anext(gen_live) == b"a"
    assert gen_live.ag_frame is not None
    assert await close_body(gen_live) is True
    assert closed_suspended is True
    assert gen_live.ag_frame is None


async def test_closing_streaming_response_streams_and_runs_background():
    """Streaming finishes all chunks and executes the attached BackgroundTask."""
    bg_ran = False
    sent: list[dict[str, Any]] = []

    async def body():
        yield b"one"
        yield b"two"

    async def bg():
        nonlocal bg_ran
        bg_ran = True

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    resp = ClosingStreamingResponse(body(), background=BackgroundTask(bg))
    await resp(_SCOPE, receive, send)

    assert bg_ran is True
    assert [m.get("body") for m in sent if m["type"] == "http.response.body"] == [
        b"one",
        b"two",
        b"",
    ]


async def test_disconnect_inside_outer_anyio_timeout_is_distinct_from_timeout():
    """Client disconnect ends response cleanly without tripping outer anyio.move_on_after."""
    disconnect = asyncio.Event()
    body_closed = False
    first_sent = asyncio.Event()

    async def body():
        nonlocal body_closed
        try:
            yield b"one"
            await asyncio.Event().wait()
        finally:
            body_closed = True

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        if msg["type"] == "http.response.body":
            first_sent.set()

    async def trigger_disconnect():
        await first_sent.wait()
        disconnect.set()

    trigger = asyncio.create_task(trigger_disconnect())
    with anyio.move_on_after(5.0) as outer:
        await ClosingStreamingResponse(body())(_SCOPE, receive, send)
    await trigger

    assert not outer.cancelled_caught
    assert body_closed is True


async def test_outer_anyio_timeout_cancels_stream_and_still_closes_body_shielded():
    """Outer TimeoutMiddleware cancellation propagates to its scope after shielded body close."""
    body_closed = False

    async def body():
        nonlocal body_closed
        try:
            yield b"one"
            yield b"two"
        finally:
            await asyncio.sleep(0.01)
            body_closed = True

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        if msg["type"] == "http.response.body":
            await asyncio.Event().wait()

    with anyio.move_on_after(0.03) as outer:
        await ClosingStreamingResponse(body())(_SCOPE, receive, send)

    assert outer.cancelled_caught is True
    assert body_closed is True


async def test_send_timeout_ends_slow_read_and_closes_body():
    """A client that stops reading trips send_timeout and closes the body iterator."""
    body_closed = False

    async def body():
        nonlocal body_closed
        try:
            yield b"one"
            yield b"two"
        finally:
            body_closed = True

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def stalled_send(msg: dict[str, Any]) -> None:
        if msg["type"] == "http.response.body":
            await asyncio.Event().wait()

    resp = ClosingStreamingResponse(body(), send_timeout=0.03)
    await asyncio.wait_for(resp(_SCOPE, receive, stalled_send), timeout=1.0)
    assert body_closed is True


async def test_hung_body_close_increments_abandoned_closes(monkeypatch):
    """A close exceeding CLOSE_TIMEOUT_SECONDS is aborted and counted in abandoned_closes()."""
    monkeypatch.setattr(streaming_response, "CLOSE_TIMEOUT_SECONDS", 0.02)
    before = streaming_response.abandoned_closes()
    disconnect = asyncio.Event()
    entered_send = asyncio.Event()
    release_close = asyncio.Event()

    async def body():
        try:
            yield b"one"
            yield b"two"
        finally:
            await release_close.wait()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        if msg["type"] == "http.response.body":
            entered_send.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(ClosingStreamingResponse(body())(_SCOPE, receive, send))
    await entered_send.wait()
    disconnect.set()
    await asyncio.wait_for(task, 1.0)
    release_close.set()

    assert streaming_response.abandoned_closes() == before + 1


async def test_asgi_24_broken_pipe_closes_body_and_propagates_client_disconnect():
    """On ASGI 2.4+, BrokenPipeError closes the body and raises ClientDisconnect."""
    body_closed = False

    async def receive():
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def body():
        nonlocal body_closed
        try:
            yield b"one"
        finally:
            body_closed = True

    async def broken_send(msg: dict[str, Any]) -> None:
        if msg["type"] == "http.response.body":
            raise BrokenPipeError("peer gone")

    scope_24 = {**_SCOPE, "asgi": {"version": "3.0", "spec_version": "2.4"}}
    with pytest.raises(ClientDisconnect):
        await ClosingStreamingResponse(body())(scope_24, receive, broken_send)
    assert body_closed is True


@pytest.mark.parametrize("disconnect_during_close", [False, True])
async def test_full_queue_upstream_failure_with_late_disconnect_preserves_500_and_zero_charge(
    disconnect_during_close: bool,
):
    """Full 256-item StreamQueue + upstream failure + disconnect during close stays 500 with 0 charges.

    Reproduces the failure-attribution race where a late ``http.disconnect``
    arriving while ``StreamSession`` is tearing down its full-queue reader task
    must not convert an upstream 500 failure into a billed 499 disconnect.
    """
    closing = asyncio.Event()
    slow_client = asyncio.Event()
    upstream_failed = asyncio.Event()
    events: list[Any] = []

    class _Sinks:
        def charge(self, **kwargs: Any) -> Any:
            events.append(["charge", kwargs.get("prompt_tokens"), kwargs.get("completion_tokens")])
            return kwargs["routing"]

        def quote(self, **kwargs: Any) -> None:
            return None

        def raw_dict_for_routing(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def schedule_log(self, *args: Any, **_kwargs: Any) -> None:
            events.append(
                ["log", args[1]["status_code"], args[1].get("metadata", {}).get("usage_estimated")]
            )

        def record_routing_observation(self, *_args: Any, **kwargs: Any) -> None:
            events.append(["observation", kwargs["success"]])

    class _Lease:
        def enter_reader_close(self) -> None:
            closing.set()

        def exit_reader_close(self) -> None:
            pass

    async def adapter():
        report_sent()
        yield {"_routing": {"provider": "test"}}
        yield {"choices": [{"delta": {"content": "text"}}]}
        await slow_client.wait()
        for _ in range(STREAM_QUEUE_MAX_ITEMS - 1):
            yield {"choices": [{"delta": {"content": "x"}}]}
        upstream_failed.set()
        raise RuntimeError("synthetic upstream failure")

    sinks = _Sinks()
    source = wrap_stream_with_bundle_lease(adapter(), _Lease())
    session = StreamSession(
        routing=RoutingInfo(request_id="full-q", model="m"),
        model="m",
        messages=[{"role": "user", "content": "Hi"}],
        params={},
        request_id="full-q",
        start_time=time.time(),
        request_headers={},
        metadata={},
        user_id="u",
        is_synthetic_probe=False,
        suppress_synthetic_logging=False,
        log_store=True,
        active_router=None,
        cost_tracker=sinks,
        completions_logger=sinks,
        pricing_lookup=sinks,
        get_adapter_config_for_provider=lambda *_a, **_kw: None,
    )
    stream = ChatStream(
        session=session,
        adapter_chunks=source,
        buffered=False,
        request_id="full-q",
        model="m",
        request_headers={},
        provider_header=None,
    )

    async def receive():
        if not disconnect_during_close:
            await asyncio.Event().wait()
        await closing.wait()
        return {"type": "http.disconnect"}

    async def send(msg: dict[str, Any]) -> None:
        if b"text" in msg.get("body", b""):
            slow_client.set()
            await upstream_failed.wait()

    resp = await _render_chat_stream(stream, Request(_SCOPE, receive), Response())
    await resp(_SCOPE, receive, send)

    assert events == [["observation", False], ["log", 500, None]]
