"""Tests for lightweight DisconnectWatcher, ClosingStreamingResponse, and close_body."""

from __future__ import annotations

import asyncio
from typing import Any

import anyio
import pytest
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect

from serving.servers import streaming_response
from serving.servers.streaming_response import (
    ClosingStreamingResponse,
    DisconnectWatcher,
    close_body,
)

pytestmark = pytest.mark.unit

_SCOPE: dict[str, Any] = {
    "type": "http",
    "asgi": {"version": "3.0", "spec_version": "2.3"},
    "http_version": "1.1",
    "method": "POST",
    "path": "/v1/chat/completions",
    "headers": [],
}


async def test_close_body_skips_shield_for_already_exhausted_async_generator():
    """Exhausted async generators return True immediately; suspended ones still close."""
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


async def test_closing_streaming_response_streams_and_runs_background_in_caller_task():
    """On ASGI < 2.4, stream_response runs directly in the caller task with background support."""
    caller_task = asyncio.current_task()
    stream_task: asyncio.Task[Any] | None = None
    bg_ran = False
    sent: list[dict[str, Any]] = []

    async def body():
        nonlocal stream_task
        stream_task = asyncio.current_task()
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

    assert stream_task is caller_task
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


async def test_handed_off_disconnect_watcher_handles_pre_response_disconnect():
    """If client disconnects between prime() and response __call__, stream closes without send."""
    disconnect = asyncio.Event()
    sent: list[dict[str, Any]] = []
    closed = False

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def body():
        nonlocal closed
        try:
            yield b"one"
        finally:
            closed = True

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    watcher = DisconnectWatcher(receive)
    gen = body()
    first, was_disc = await watcher.run(anext(gen), ignore_receive_errors=True)
    assert first == b"one" and not was_disc

    # Client disconnects before ClosingStreamingResponse.__call__ runs.
    disconnect.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert watcher.disconnected

    resp = ClosingStreamingResponse(gen, disconnect_watcher=watcher)
    await resp(_SCOPE, receive, send)

    assert sent == []
    assert closed is True


async def test_asgi_24_closes_handed_off_watcher_and_translates_oserror():
    """ASGI 2.4+ closes any handed-off watcher and translates OSError to ClientDisconnect."""
    watcher_cancelled = False

    async def receive():
        nonlocal watcher_cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            watcher_cancelled = True
            raise
        return {"type": "http.disconnect"}

    async def body():
        yield b"one"

    async def broken_send(msg: dict[str, Any]) -> None:
        if msg["type"] == "http.response.body":
            raise BrokenPipeError("peer gone")

    watcher = DisconnectWatcher(receive)
    await asyncio.sleep(0)
    scope_24 = {**_SCOPE, "asgi": {"version": "3.0", "spec_version": "2.4"}}
    with pytest.raises(ClientDisconnect):
        await ClosingStreamingResponse(body(), disconnect_watcher=watcher)(
            scope_24, receive, broken_send
        )
    assert watcher_cancelled is True


async def test_disconnect_watcher_receive_error_policy():
    """ignore_receive_errors=True ignores OSError/RuntimeError; default propagates."""

    async def failing_receive():
        raise RuntimeError("broken receive")

    watcher1 = DisconnectWatcher(failing_receive)
    result, disc = await watcher1.run(asyncio.sleep(0.01, result="ok"), ignore_receive_errors=True)
    await watcher1.aclose()
    assert result == "ok" and disc is False

    watcher2 = DisconnectWatcher(failing_receive)
    with pytest.raises(RuntimeError, match="broken receive"):
        await watcher2.run(asyncio.sleep(1.0))
    await watcher2.aclose()
