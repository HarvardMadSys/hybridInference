"""What the remote-media fetcher may use of the process, whatever URLs a caller names.

The fetcher resolved host names with aiohttp's ``ThreadedResolver``, on the event
loop's default executor. A name whose DNS never answers holds its thread past
the fetch that asked, so three requests naming black-holed hosts stalled every
other lookup in the process -- provider hosts, database reconnects -- for 20 s.
Nothing bounded how many fetches one caller, or all of them, ran at once, every
attempt at a request fetched its media again, and the base64 encoding ran in
one piece on the event loop.

Then a fetch held its slots for the whole 30 s on a server that accepted the
connection and never answered, four callers held all of the process's fetch
slots and two callers all of its lookup threads, so a handful of accounts kept
everyone else's media waiting or refused. Requests with no caller identity had
no share of their own, and the lookup that judges a route's host was counted
against the caller who asked: one caller with stuck lookups turned a provider's
host internal for everyone.
"""

from __future__ import annotations

import asyncio
import base64
import socket
import threading
import time
from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web

from serving.adapters import remote_media
from serving.adapters.remote_media import RemoteMediaRefused, inline_remote_media
from serving.utils import context as req_ctx
from tests.fixtures.remote_media import (
    PNG,
    _image,
    _MediaServer,
    _serve_bytes,
    _user,
)

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit


@pytest.fixture
async def media(monkeypatch):
    """A local media server, and a guard that admits 127.0.0.1 and nothing else."""
    real = remote_media.is_public_address
    monkeypatch.setattr(remote_media, "is_public_address", lambda a: a == "127.0.0.1" or real(a))
    server = _MediaServer()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", server.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    server.port = site._server.sockets[0].getsockname()[1]
    server.base = f"http://127.0.0.1:{server.port}"
    try:
        yield server
    finally:
        await runner.cleanup()


_REAL_GETADDRINFO = socket.getaddrinfo


class _FakeDNS:
    """``socket.getaddrinfo``: ``*.blackhole.test`` never answers, ``*.media.test`` is local.

    ``*.provider.test`` is a provider's host on a public address.
    """

    def __init__(self) -> None:
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.running: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.threads: set[str] = set()
        self.thread_of: dict[str, str] = {}

    def __call__(self, host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(host, str) and host.endswith(".provider.test"):
            # A provider's host: one public address (the documentation range
            # stands for one; the tests admit it).
            with self.lock:
                self.thread_of[host] = threading.current_thread().name
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", port or 0))]
        if not isinstance(host, str) or not host.endswith((".blackhole.test", ".media.test")):
            return _REAL_GETADDRINFO(host, port, *args, **kwargs)
        caller = host.split(".")[-3]  # <n>.<caller>.blackhole.test
        with self.lock:
            self.threads.add(threading.current_thread().name)
            self.running[caller] = self.running.get(caller, 0) + 1
            self.peak[caller] = max(self.peak.get(caller, 0), self.running[caller])
        try:
            if host.endswith(".blackhole.test"):
                self.release.wait(10)
                raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
            return _REAL_GETADDRINFO("127.0.0.1", port, *args, **kwargs)
        finally:
            with self.lock:
                self.running[caller] -= 1


@pytest.fixture
def dns(monkeypatch):
    fake = _FakeDNS()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    monkeypatch.setattr(remote_media, "_DNS_TIMEOUT_S", 0.3, raising=False)
    monkeypatch.setattr(remote_media, "FETCH_TIMEOUT_S", 2.0)
    try:
        yield fake
    finally:
        fake.release.set()  # let the stuck threads go


async def _fetch_as(caller: str, messages: list[dict[str, Any]], request_id: str | None = None):
    with req_ctx.push(user_id=caller, request_id=request_id or f"req-{caller}"):
        return await inline_remote_media(messages)


@pytest.mark.asyncio
async def test_hosts_that_never_resolve_leave_the_default_executor_free(media, dns):
    loop = asyncio.get_running_loop()
    attack = asyncio.gather(
        *(
            _fetch_as(
                f"c{r}",
                _user(*(_image(f"http://{i}.c{r}.blackhole.test/x.png") for i in range(8))),
            )
            for r in range(3)
        ),
        return_exceptions=True,
    )
    await asyncio.sleep(0.1)

    # Every thread of the default executor is still there for everything else.
    free = await asyncio.wait_for(
        asyncio.gather(*(loop.run_in_executor(None, lambda: "free") for _ in range(16))), 1.0
    )
    results = await attack

    assert free == ["free"] * 16
    assert all(isinstance(r, RemoteMediaRefused) for r in results)
    assert dns.threads and all(name.startswith("media-dns") for name in dns.threads)


@pytest.mark.asyncio
async def test_one_caller_holds_no_more_than_two_resolver_threads(media, dns):
    """Its lookups that never end hold two threads; another caller's still resolve."""
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    stuck = asyncio.gather(
        _fetch_as("u1", _user(*(_image(f"http://{i}.u1.blackhole.test/x.png") for i in range(4)))),
        return_exceptions=True,
    )
    await asyncio.sleep(0.1)

    out = await _fetch_as("u2", _user(_image(f"http://a.u2.media.test:{media.port}/cat.png")))

    assert out[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    (refused,) = await stuck
    assert isinstance(refused, RemoteMediaRefused)
    assert dns.peak["u1"] == remote_media._DNS_LOOKUPS_PER_CALLER == 2


@pytest.mark.asyncio
async def test_a_request_naming_several_hosts_waits_for_its_lookups_rather_than_failing(media, dns):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    parts = [_image(f"http://{i}.u3.media.test:{media.port}/cat.png") for i in range(6)]

    out = await _fetch_as("u3", _user(*parts))

    assert all(
        part["image_url"]["url"].startswith("data:image/png;base64,")
        for part in out[0]["content"][1:]
    )
    assert dns.peak["u3"] <= 2


async def _until(condition: Callable[[], bool]) -> None:
    """Wait, a turn of the event loop at a time, until *condition* holds (at most 10 s)."""
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_two_callers_whose_hosts_never_resolve_leave_lookups_to_another(media, dns):
    """Two callers' stuck lookups held every thread there was; it takes sixteen now."""
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    stuck = asyncio.gather(
        *(
            _fetch_as(
                f"a{a}",
                _user(*(_image(f"http://{i}.a{a}.blackhole.test/x.png") for i in range(4))),
            )
            for a in range(2)
        ),
        return_exceptions=True,
    )
    await _until(lambda: dns.running.get("a0") == dns.running.get("a1") == 2)

    out = await _fetch_as(
        "victim", _user(_image(f"http://a.victim.media.test:{media.port}/cat.png"))
    )

    assert out[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert all(isinstance(r, RemoteMediaRefused) for r in await stuck)


@pytest.mark.asyncio
async def test_requests_with_no_caller_hold_no_more_than_their_share_of_lookups(
    media, dns, monkeypatch
):
    """Clients that cannot be told apart share one budget, which leaves threads to callers."""
    monkeypatch.setattr(remote_media, "_DNS_ANONYMOUS_LOOKUPS", 3, raising=False)
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    stuck = asyncio.gather(
        *(
            inline_remote_media(
                _user(*(_image(f"http://{r}-{i}.anon.blackhole.test/x.png") for i in range(4)))
            )
            for r in range(2)
        ),
        return_exceptions=True,
    )
    await _until(lambda: dns.running.get("anon", 0) >= 3)
    await asyncio.sleep(0.1)  # time for a lookup past the share to show itself

    out = await _fetch_as("named", _user(_image(f"http://a.named.media.test:{media.port}/cat.png")))

    assert dns.peak["anon"] == 3
    assert out[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert all(isinstance(r, RemoteMediaRefused) for r in await stuck)


@pytest.fixture
def provider_host(monkeypatch):
    """``api.provider.test``'s base URL, its address admitted as public; no verdict kept."""
    real = remote_media.is_public_address
    monkeypatch.setattr(remote_media, "is_public_address", lambda a: a == "203.0.113.7" or real(a))
    monkeypatch.setattr(remote_media, "_ROUTE_HOSTS", {})
    return "https://api.provider.test/v1"


@pytest.mark.asyncio
async def test_a_callers_stuck_lookups_do_not_decide_a_route_hosts_verdict(dns, provider_host):
    """The verdict is everyone's for five minutes: the caller's lookups must not fail it."""
    stuck = asyncio.gather(
        _fetch_as("u4", _user(*(_image(f"http://{i}.u4.blackhole.test/x.png") for i in range(2)))),
        return_exceptions=True,
    )
    await _until(lambda: dns.running.get("u4") == 2)

    with req_ctx.push(user_id="u4", request_id="req-u4-route"):
        reads = await remote_media.engine_reads_our_network(provider_host, provider="openai")
    await stuck

    assert reads is False  # a public host: its media goes to the provider as it is
    assert dns.thread_of["api.provider.test"].startswith("route-host-dns")


@pytest.mark.asyncio
async def test_route_hosts_are_judged_while_every_fetch_lookup_thread_is_held(dns, provider_host):
    """Route hosts have lookup threads of their own, which no caller's names can hold."""
    callers = remote_media._DNS_THREADS // remote_media._DNS_LOOKUPS_PER_CALLER
    stuck = asyncio.gather(
        *(
            _fetch_as(
                f"h{c}", _user(*(_image(f"http://{i}.h{c}.blackhole.test/x.png") for i in range(2)))
            )
            for c in range(callers)
        ),
        return_exceptions=True,
    )
    await _until(lambda: sum(dns.running.values()) == remote_media._DNS_THREADS)

    with req_ctx.push(user_id="someone-else", request_id="req-route"):
        reads = await remote_media.engine_reads_our_network(provider_host, provider="openai")
    await stuck

    assert reads is False


class _Tarpit:
    """A server that reads each request, sends *head* and then nothing, until released."""

    def __init__(self, head: bytes) -> None:
        self.head = head
        self.held: list[asyncio.StreamWriter] = []
        self.release = asyncio.Event()
        self.url = ""

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.held.append(writer)
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(self.head)
            await self.release.wait()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


@pytest.fixture
async def tarpit():
    """Start a :class:`_Tarpit` on 127.0.0.1 (the ``media`` fixture's guard admits it)."""
    started: list[tuple[_Tarpit, asyncio.Server]] = []

    async def start(head: bytes = b"") -> _Tarpit:
        pit = _Tarpit(head)
        server = await asyncio.start_server(pit.handle, "127.0.0.1", 0)
        pit.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        started.append((pit, server))
        return pit

    yield start
    for pit, server in started:
        pit.release.set()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head",
    [
        b"",
        b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 1000\r\n\r\n" + PNG,
    ],
    ids=["no-response", "stops-within-its-body"],
)
async def test_a_server_that_stops_sending_frees_the_fetch_within_seconds(
    media, tarpit, monkeypatch, head
):
    """Accepting the connection held the fetch's slots for the request's whole 30 s."""
    monkeypatch.setattr(remote_media, "_READ_TIMEOUT_S", 0.3, raising=False)
    monkeypatch.setattr(remote_media, "FETCH_TIMEOUT_S", 5.0)
    pit = await tarpit(head)
    started = time.monotonic()

    with pytest.raises(RemoteMediaRefused, match=r"sent nothing for 0\.3 s"):
        await _fetch_as("u5", _user(_image(f"{pit.url}/x.png")))

    assert time.monotonic() - started < 3.0


@pytest.fixture
def unaccepting_host(monkeypatch):
    """``stalled.media.test``: eight addresses, none of which ever accepts a connection.

    Each is a listener on 127.0.0.1 whose one-connection backlog is already
    full, so the kernel drops every further SYN and a connect waits.
    """
    listeners: list[socket.socket] = []
    fillers: list[socket.socket] = []
    for _ in range(8):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(0)
        listeners.append(listener)
        fillers.append(socket.create_connection(listener.getsockname(), timeout=1))
    ports = [listener.getsockname()[1] for listener in listeners]

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "stalled.media.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)) for p in ports]
        return _REAL_GETADDRINFO(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    try:
        yield "http://stalled.media.test"
    finally:
        for sock in fillers + listeners:
            sock.close()


@pytest.mark.asyncio
async def test_a_host_whose_addresses_never_accept_frees_the_fetch_within_the_connect_timeout(
    media, unaccepting_host, monkeypatch
):
    """The connect timeout was each address's: eight addresses held the fetch for eight."""
    monkeypatch.setattr(remote_media, "_CONNECT_TIMEOUT_S", 0.3, raising=False)
    monkeypatch.setattr(remote_media, "FETCH_TIMEOUT_S", 10.0)
    started = time.monotonic()

    with pytest.raises(RemoteMediaRefused, match=r"did not accept a connection within 0\.3 s"):
        await _fetch_as("u7", _user(_image(f"{unaccepting_host}/x.png")))

    assert time.monotonic() - started < 1.5


@pytest.mark.asyncio
async def test_a_slow_download_that_keeps_arriving_is_fetched(media, monkeypatch):
    """The read timeout bounds each wait for the server, not the download."""
    monkeypatch.setattr(remote_media, "_READ_TIMEOUT_S", 1.0, raising=False)
    body = PNG + bytes(range(256)) * 8
    pieces = [body[start : start + 400] for start in range(0, len(body), 400)]

    async def trickle(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "image/png"})
        await response.prepare(request)
        for piece in pieces:
            await asyncio.sleep(0.25)
            await response.write(piece)
        await response.write_eof()
        return response

    media.routes["/slow.png"] = trickle
    started = time.monotonic()

    out = await _fetch_as("u6", _user(_image(f"{media.base}/slow.png")))

    assert time.monotonic() - started > 1.0  # longer than the read timeout, all told
    assert out[0]["content"][1]["image_url"]["url"] == (
        "data:image/png;base64," + base64.b64encode(body).decode()
    )


@pytest.mark.asyncio
async def test_four_callers_on_servers_that_never_answer_leave_fetches_to_another(media, tarpit):
    """Four callers held every fetch slot of the process; it takes sixteen now."""
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    pit = await tarpit()
    attack = asyncio.gather(
        *(
            _fetch_as(f"t{a}", _user(*(_image(f"{pit.url}/{a}/{i}.png") for i in range(4))))
            for a in range(4)
        ),
        return_exceptions=True,
    )
    await _until(lambda: len(pit.held) == 16)

    out = await asyncio.wait_for(_fetch_as("victim", _user(_image(f"{media.base}/cat.png"))), 5)

    assert out[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert not attack.done()  # the sixteen were held all the while
    pit.release.set()
    assert all(isinstance(r, RemoteMediaRefused) for r in await attack)


@pytest.fixture
def slow_media(media):
    """Media that is served only once the test lets it, counting fetches in flight."""
    state = {"running": 0, "peak": 0, "go": asyncio.Event()}

    async def handler(_request):
        state["running"] += 1
        state["peak"] = max(state["peak"], state["running"])
        try:
            await state["go"].wait()
            return await _serve_bytes(PNG, "image/png")(_request)
        finally:
            state["running"] -= 1

    for i in range(16):
        media.routes[f"/{i}.png"] = handler
    return media, state


async def _peak_while_held(state: dict[str, Any], limit: int) -> int:
    """The most fetches the media server held at once, read once *limit* are held.

    Waits for *limit* fetches to reach the server, then a while longer for any
    fetch past the limit to show itself. Reading the peak after a fixed sleep
    alone read 0 whenever the event loop stalled (a garbage collection, a busy
    CI runner): the sleep's deadline passed during the stall, before any fetch
    had had a turn to reach the server.
    """
    try:
        async with asyncio.timeout(10):
            while state["running"] < limit:
                await asyncio.sleep(0.01)
    except TimeoutError:
        return state["peak"]  # the limit was never reached; the assertion says how far
    await asyncio.sleep(0.3)
    return state["peak"]


@pytest.mark.asyncio
async def test_a_caller_runs_at_most_four_fetches_across_its_requests(slow_media, monkeypatch):
    media, state = slow_media
    monkeypatch.setattr(remote_media, "_FETCH_SLOTS", remote_media._FetchSlots())

    async def request(n: int):
        parts = [_image(f"{media.base}/{n * 4 + i}.png") for i in range(4)]
        return await _fetch_as("same-user", _user(*parts), request_id=f"r{n}")

    requests = asyncio.gather(*(request(n) for n in range(3)))
    peak_while_held = await _peak_while_held(state, remote_media.MAX_CALLER_FETCHES)
    state["go"].set()
    await requests

    assert peak_while_held == remote_media.MAX_CALLER_FETCHES == 4


@pytest.mark.asyncio
async def test_all_callers_together_run_at_most_the_global_number(slow_media, monkeypatch):
    media, state = slow_media
    monkeypatch.setattr(remote_media, "MAX_GLOBAL_FETCHES", 6)
    monkeypatch.setattr(remote_media, "_FETCH_SLOTS", remote_media._FetchSlots())

    async def request(n: int):
        parts = [_image(f"{media.base}/{n * 4 + i}.png") for i in range(4)]
        return await _fetch_as(f"user-{n}", _user(*parts))

    requests = asyncio.gather(*(request(n) for n in range(3)))
    peak_while_held = await _peak_while_held(state, 6)
    state["go"].set()
    await requests

    assert peak_while_held == 6


@pytest.mark.asyncio
async def test_requests_with_no_caller_hold_no_more_than_their_share_of_fetches(
    slow_media, monkeypatch
):
    """Only the process's limit bounded them, so one such client could take every fetch."""
    media, state = slow_media
    monkeypatch.setattr(remote_media, "MAX_GLOBAL_FETCHES", 6)
    monkeypatch.setattr(remote_media, "_ANONYMOUS_FETCHES", 3, raising=False)
    monkeypatch.setattr(remote_media, "_FETCH_SLOTS", remote_media._FetchSlots())

    anonymous = asyncio.gather(
        *(
            inline_remote_media(_user(*(_image(f"{media.base}/{n * 4 + i}.png") for i in range(4))))
            for n in range(2)
        )
    )
    held_without_a_caller = await _peak_while_held(state, 3)
    named = asyncio.ensure_future(
        _fetch_as("named", _user(*(_image(f"{media.base}/{8 + i}.png") for i in range(3))))
    )
    held_with_a_caller = await _peak_while_held(state, 6)
    state["go"].set()
    await anonymous
    await named

    assert held_without_a_caller == 3
    assert held_with_a_caller == 6


def test_all_fetches_together_hold_what_sixteen_held_before():
    """Sixty-four fetches of 20 MiB could hold 1.25 GiB; together they hold 320 MiB at most.

    One caller's hold what one request may fetch, a tenth of that: four
    callers' fetches of 20 MiB would hold it all.
    """
    assert remote_media.MAX_GLOBAL_FETCHES * remote_media.MAX_MEDIA_BYTES == 1280 * 2**20
    assert remote_media.MAX_BUFFERED_MEDIA_BYTES == 320 * 2**20
    assert remote_media.MAX_CALLER_BUFFERED_BYTES == remote_media.MAX_TOTAL_MEDIA_BYTES
    assert remote_media.MAX_CALLER_BUFFERED_BYTES == 32 * 2**20
    assert remote_media._ANONYMOUS_BUFFERED_BYTES == 160 * 2**20


@pytest.fixture
def held_media(media, monkeypatch):
    """Images whose server sends 96 KiB and then waits for the test, under a 160 KiB budget."""
    monkeypatch.setattr(remote_media, "MAX_BUFFERED_MEDIA_BYTES", 160 * 1024)
    monkeypatch.setattr(remote_media, "_BUFFERED", remote_media._BufferedMedia())
    state = {"sent": 0, "go": asyncio.Event()}
    head = PNG + bytes(96 * 1024 - len(PNG))

    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "image/png"})
        await response.prepare(request)
        await response.write(head)
        state["sent"] += 1
        await state["go"].wait()
        await response.write(b"tail")
        await response.write_eof()
        return response

    for name in ("a", "b"):
        media.routes[f"/{name}.png"] = handler
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    return media, state


@pytest.mark.asyncio
async def test_a_fetch_past_what_all_fetches_may_hold_is_refused_at_once(held_media):
    """What the fetches hold is bounded apart from their slots: refused, not queued."""
    media, state = held_media
    first = asyncio.ensure_future(_fetch_as("u-a", _user(_image(f"{media.base}/a.png"))))
    await _until(lambda: remote_media._BUFFERED.held == 96 * 1024)
    started = time.monotonic()

    with pytest.raises(RemoteMediaRefused) as refused:
        await _fetch_as("u-b", _user(_image(f"{media.base}/b.png")))

    assert time.monotonic() - started < 2
    assert "holds as much fetched media as it may right now" in str(refused.value)
    assert "data: URL" in str(refused.value)
    assert not first.done()
    assert remote_media._BUFFERED.held == 96 * 1024  # the refused fetch gave its bytes back
    state["go"].set()
    out = await first
    assert out[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert remote_media._BUFFERED.held == 0
    again = await _fetch_as("u-b", _user(_image(f"{media.base}/cat.png")))
    assert again[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_a_fetch_that_fails_gives_back_what_it_held(held_media, monkeypatch):
    media, state = held_media
    monkeypatch.setattr(remote_media, "MAX_MEDIA_BYTES", 64 * 1024)

    with pytest.raises(RemoteMediaRefused, match="larger than"):
        await _fetch_as("u-a", _user(_image(f"{media.base}/a.png")))

    assert remote_media._BUFFERED.held == 0
    assert remote_media._BUFFERED.callers == {}
    state["go"].set()


@pytest.mark.asyncio
async def test_one_caller_holds_no_more_than_its_share_of_fetched_media(held_media, monkeypatch):
    """Four callers' fetches of 20 MiB would fill everyone's; it takes ten callers' shares."""
    media, state = held_media
    monkeypatch.setattr(remote_media, "MAX_BUFFERED_MEDIA_BYTES", 1024 * 1024)
    monkeypatch.setattr(remote_media, "MAX_CALLER_BUFFERED_BYTES", 160 * 1024)
    first = asyncio.ensure_future(
        _fetch_as("u-a", _user(_image(f"{media.base}/a.png")), request_id="r1")
    )
    await _until(lambda: remote_media._BUFFERED.held == 96 * 1024)

    with pytest.raises(RemoteMediaRefused) as refused:
        await _fetch_as("u-a", _user(_image(f"{media.base}/b.png")), request_id="r2")

    assert "the requests of this caller hold" in str(refused.value)
    assert "data: URL" in str(refused.value)
    assert list(remote_media._BUFFERED.callers.values()) == [96 * 1024]  # u-a's first fetch
    other = await _fetch_as("u-b", _user(_image(f"{media.base}/cat.png")))
    assert other[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    state["go"].set()
    await first
    assert (remote_media._BUFFERED.held, remote_media._BUFFERED.callers) == (0, {})


@pytest.mark.asyncio
async def test_requests_with_no_caller_hold_no_more_than_their_share_of_fetched_media(
    held_media, monkeypatch
):
    """As with the fetches, half of everyone's: they never hold all of it."""
    media, state = held_media
    monkeypatch.setattr(remote_media, "MAX_BUFFERED_MEDIA_BYTES", 1024 * 1024)
    monkeypatch.setattr(remote_media, "_ANONYMOUS_BUFFERED_BYTES", 160 * 1024)
    first = asyncio.ensure_future(inline_remote_media(_user(_image(f"{media.base}/a.png"))))
    await _until(lambda: remote_media._BUFFERED.held == 96 * 1024)

    with pytest.raises(RemoteMediaRefused, match="the requests of this caller hold"):
        await inline_remote_media(_user(_image(f"{media.base}/b.png")))

    named = await _fetch_as("named", _user(_image(f"{media.base}/cat.png")))
    assert named[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    state["go"].set()
    await first
    assert (remote_media._BUFFERED.held, remote_media._BUFFERED.callers) == (0, {})


@pytest.mark.asyncio
async def test_a_later_attempt_at_the_same_request_fetches_nothing_again(media):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    messages = _user(_image(f"{media.base}/cat.png"))
    paused: list[int] = []

    with req_ctx.push(user_id="u", request_id="req-memo-1"):
        first = await inline_remote_media(messages, before_fetch=lambda: paused.append(1))
        again = await inline_remote_media(messages, before_fetch=lambda: paused.append(1))
    with req_ctx.push(user_id="u", request_id="req-memo-2"):
        other = await inline_remote_media(messages)

    assert first == again == other
    assert media.hits == ["/cat.png", "/cat.png"]  # once per request
    assert paused == [1]  # the second attempt waited for no fetch


def test_the_memo_drops_the_oldest_media_past_its_size(monkeypatch):
    monkeypatch.setattr(remote_media, "_MEMO_MAX_CHARS", 10)
    memo = remote_media._MediaMemo()

    memo.put(("r", "u"), "image_url", "a", "x" * 6)
    memo.put(("r", "u"), "image_url", "b", "y" * 6)

    assert memo.get(("r", "u"), "image_url", "a") is None
    assert memo.get(("r", "u"), "image_url", "b") == "y" * 6
    assert memo.get(("other", "u"), "image_url", "b") is None


def test_the_memo_forgets_media_after_its_time(monkeypatch):
    memo = remote_media._MediaMemo()
    now = [1000.0]
    monkeypatch.setattr(remote_media.time, "monotonic", lambda: now[0])

    memo.put(("r", "u"), "image_url", "a", "x")
    now[0] += remote_media._MEMO_TTL_S + 1

    assert memo.get(("r", "u"), "image_url", "a") is None


@pytest.mark.asyncio
async def test_large_media_is_encoded_a_slice_at_a_time():
    body = bytes(range(256)) * (3 * 1024 * 1024 // 256 + 7)  # 3 MiB and a bit
    ticks = 0
    done = False

    async def ticker() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    before = ticks
    url = await remote_media._data_url("image/png", body)
    during = ticks - before
    done = True
    await task

    assert url == f"data:image/png;base64,{base64.b64encode(body).decode()}"
    assert during >= 4  # one turn of the loop per 768 KiB
