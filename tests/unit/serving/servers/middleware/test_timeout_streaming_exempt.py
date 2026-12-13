"""Regression tests: TimeoutMiddleware must not cancel healthy SSE streams.

The total request timeout used to wrap the entire ASGI call including the
StreamingResponse body iteration, so long-but-healthy event streams were killed
mid-body at the total cap. These tests drive the middleware directly with stub
ASGI apps and a tiny timeout to lock the behaviour in.
"""

from __future__ import annotations

import anyio

from apps.backend.serving.servers.middleware.timeout import TimeoutMiddleware
from apps.backend.serving.servers.streaming_state import (
    STREAMING_RESPONSE_MARKER_HEADER,
)


def _make_scope() -> dict:
    return {"type": "http", "method": "GET", "path": "/"}


async def _noop_receive() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}


async def test_sse_stream_obeys_stream_timeout() -> None:
    """A started stream is still bounded by STREAM_REQUEST_TIMEOUT_SECONDS."""

    async def sse_app(scope, receive, send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await anyio.sleep(0.2)
        await send({"type": "http.response.body", "body": b"data: too-late\n\n"})

    sent: list[dict] = []

    async def capture(message: dict) -> None:
        sent.append(message)

    mw = TimeoutMiddleware(sse_app, timeout_s=0.05, stream_timeout_s=0.05)
    await mw(_make_scope(), _noop_receive, capture)

    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert len(starts) == 1
    assert starts[0]["status"] == 200
    assert not any(m.get("body") == b"data: too-late\n\n" for m in sent)


async def test_internal_stream_marker_extends_json_stream_and_is_stripped() -> None:
    """Forced non-stream-client streaming returns JSON but still uses stream timeout."""

    async def force_streaming_app(scope, receive, send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (STREAMING_RESPONSE_MARKER_HEADER, b"1"),
                ],
            }
        )
        await anyio.sleep(0.1)
        await send({"type": "http.response.body", "body": b"{}"})

    sent: list[dict] = []

    async def capture(message: dict) -> None:
        sent.append(message)

    mw = TimeoutMiddleware(force_streaming_app, timeout_s=0.05, stream_timeout_s=1.0)
    await mw(_make_scope(), _noop_receive, capture)

    starts = [m for m in sent if m["type"] == "http.response.start"]
    assert len(starts) == 1
    assert starts[0]["status"] == 200
    assert (STREAMING_RESPONSE_MARKER_HEADER, b"1") not in starts[0]["headers"]
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert any(m.get("body") == b"{}" for m in bodies)
