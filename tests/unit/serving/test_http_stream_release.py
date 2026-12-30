"""A finished stream lets its request go.

A router keeps the error of a refused attempt while another route streams its answer. If
that error and the frame it passed through referred to each other, they would grow old
together, and the request body in the frame would wait for a full garbage collection.
"""

from __future__ import annotations

import gc
import weakref
from typing import TYPE_CHECKING

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from serving.http import AsyncHTTPClient

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.unit


DROPPED = web.AppKey("dropped", list)


class _Body(dict):  # type: ignore[type-arg]
    """A request body a weak reference can follow."""


@pytest.fixture
def no_collector() -> Iterator[None]:
    """Only reference counts free anything."""
    gc.collect()
    gc.disable()
    yield
    gc.enable()


async def _reply(request: web.Request) -> web.Response:
    if request.path == "/refuses":
        return web.Response(status=400, text="no")
    if request.path == "/drops_once" and not request.app[DROPPED]:
        # As a stale pooled connection does; the client sends the request again.
        request.app[DROPPED].append(request.path)
        assert request.transport is not None
        request.transport.abort()
    return web.Response(text="data: 1\n\ndata: 2\n\n", content_type="text/event-stream")


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("path", ["/refuses", "/answers", "/drops_once"])
async def test_a_stream_that_ends_early_does_not_keep_its_request_body(path: str) -> None:
    app = web.Application()
    app[DROPPED] = []
    app.router.add_post(path, _reply)
    client = AsyncHTTPClient()

    async def request(url: str) -> weakref.ref[_Body]:
        body = _Body(model="m")
        stream = client.stream_post(url, json=body)
        try:
            async for _ in stream:
                break
        except aiohttp.ClientResponseError as exc:
            assert exc.status == 400
        await stream.aclose()
        return weakref.ref(body)

    async with TestServer(app) as server:
        try:
            body = await request(str(server.make_url(path)))
            assert body() is None
        finally:
            await (await client._ensure_session()).close()
