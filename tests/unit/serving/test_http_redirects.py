"""An upstream's redirect is refused, never followed.

The shared session that serves inference followed redirects, as aiohttp does by
default. aiohttp drops ``Authorization`` when a redirect leaves the origin, but
not the other headers a provider key rides in (``x-api-key``,
``x-goog-api-key``, ``api-key``, an operator's own header), and a 307 or 308
sends the body again. So an upstream, or whoever answered for its name, could
send a request and its key anywhere, the gateway's own network included. Every
request through the shared session now raises ``UpstreamRedirectRefused``
instead, which its caller is answered as a 502.

The upstreams here are local aiohttp servers. Nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from aiohttp import web

from routing.endpoint_health import http_status_of, is_client_error_status
from serving import http as http_mod
from serving.exceptions import scrub_error_for_user
from serving.http import AsyncHTTPClient, UpstreamRedirectRefused
from serving.servers.routers.routing_info import _status_code_from_exception

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

KEY = "sk-redirect-test-key-0123456789"
REDIRECTS = (301, 302, 303, 307, 308)


class Server:
    """A local server that records each request it is sent."""

    def __init__(self) -> None:
        self.app = web.Application()
        self.runner: web.AppRunner | None = None
        self.port = 0
        self.seen: list[dict[str, str]] = []

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()


@pytest_asyncio.fixture
async def elsewhere() -> AsyncIterator[Server]:
    """Another origin, where the upstream's redirects point."""
    server = Server()

    async def anything(request: web.Request) -> web.StreamResponse:
        server.seen.append(dict(request.headers))
        return web.json_response({"ok": True})

    server.app.router.add_route("*", "/{tail:.*}", anything)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest_asyncio.fixture
async def upstream(elsewhere: Server) -> AsyncIterator[Server]:
    """An upstream whose ``/moved/<status>`` answers that redirect to *elsewhere*."""
    server = Server()

    async def moved(request: web.Request) -> web.StreamResponse:
        server.seen.append(dict(request.headers))
        return web.Response(
            status=int(request.match_info["status"]),
            headers={"Location": elsewhere.url("/stolen")},
        )

    async def ok(request: web.Request) -> web.StreamResponse:
        return web.json_response({"ok": True})

    server.app.router.add_route("*", "/moved/{status}", moved)
    server.app.router.add_route("*", "/ok", ok)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncHTTPClient]:
    """A shared client of the test's own, with a session of its own."""
    http = AsyncHTTPClient()
    try:
        yield http
    finally:
        await http.close()


async def _stream(http: AsyncHTTPClient, url: str) -> None:
    async for _line in http.stream_post(url, json={"stream": True}, headers={"x-api-key": KEY}):
        pass


async def _direct(http: AsyncHTTPClient, url: str) -> None:
    """As an adapter that posts through the session itself does (Anthropic's streams)."""
    session = await http._ensure_session()
    async with session.post(url, json={"prompt": "secret"}, headers={"x-api-key": KEY}):
        pass


CALLS = {
    "json_post": lambda http, url: http.json_post(
        url, json={"prompt": "secret"}, headers={"x-api-key": KEY}
    ),
    "json_get": lambda http, url: http.json_get(url, headers={"x-goog-api-key": KEY}),
    "stream_post": _stream,
    "request": lambda http, url: http.request(
        "POST", url, data=b'{"prompt": "secret"}', headers={"api-key": KEY}
    ),
    "session": _direct,
}


@pytest.mark.parametrize(
    ("call", "status"),
    # One hook refuses every status for every call. A 307 sends the body again.
    [
        *(("json_post", status) for status in REDIRECTS),
        *((c, 307) for c in CALLS if c != "json_post"),
    ],
)
async def test_a_redirect_is_refused_and_nothing_reaches_where_it_points(
    client, upstream, elsewhere, call, status
):
    with pytest.raises(UpstreamRedirectRefused) as refused:
        await CALLS[call](client, upstream.url(f"/moved/{status}"))

    assert len(upstream.seen) == 1
    # Neither the body nor the key went where the redirect pointed.
    assert elsewhere.seen == []
    assert refused.value.status == 502
    assert refused.value.redirect_status == status
    # Where it pointed is not kept.
    assert "/stolen" not in str(refused.value)
    assert str(elsewhere.port) not in str(refused.value)


async def test_the_caller_is_answered_502_and_the_endpoint_is_charged(client, upstream):
    with pytest.raises(UpstreamRedirectRefused) as refused:
        await client.json_post(upstream.url("/moved/307"), json={}, headers={"x-api-key": KEY})
    exc = refused.value

    assert _status_code_from_exception(exc) == 502
    # Not the request's fault: the breaker counts it against the endpoint.
    assert http_status_of(exc) == 502
    assert not is_client_error_status(http_status_of(exc))
    message = scrub_error_for_user(exc, "req-1", 502)
    assert message == (
        "upstream answered with a redirect (HTTP 307), which is not followed (request_id: req-1)"
    )


async def test_a_refused_redirect_gives_its_connection_back(client, upstream, monkeypatch):
    # One connection in all: a refusal that kept it would hold up the next request.
    monkeypatch.setattr(http_mod, "upstream_connection_limit", lambda: 1)
    for _ in range(3):
        with pytest.raises(UpstreamRedirectRefused):
            await client.json_post(upstream.url("/moved/308"), json={})

    answer = await asyncio.wait_for(client.json_get(upstream.url("/ok")), timeout=5)

    assert answer == {"ok": True}
