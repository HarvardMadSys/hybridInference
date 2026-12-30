"""Remote media URLs on self-hosted routes are fetched by the gateway, never the engine.

vLLM and SGLang download whatever ``image_url`` / ``video_url`` / ``audio_url``
a request names, from the GPU network -- a server-side request forgery into the
deployment for any caller, and SGLang opens a local file for a "URL" that is a
path ending in an image extension. On a self-hosted route the gateway now
fetches each URL itself, through a client that connects only to public
addresses, and sends it on as a ``data:`` URL; anything it will not or cannot
fetch is the caller's 400. Cloud routes forward their URLs as before.

The fetch tests serve media from a local server, so they let the guard admit
127.0.0.1 -- and only it -- and check everything else the fetch enforces. The
guard's own verdicts are tested on addresses directly.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import errno
import json
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import pytest
from aiohttp import web

from serving.adapters import remote_media
from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.remote_media import (
    RemoteMediaRefused,
    has_remote_media,
    inline_remote_media,
    is_public_address,
)
from tests.fixtures.remote_media import (
    PNG,
    _image,
    _MediaServer,
    _serve_bytes,
    _user,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# The address guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "100.64.0.1",  # shared address space (CGNAT)
        "169.254.169.254",  # cloud metadata
        "100.100.100.200",  # Alibaba Cloud metadata
        "0.0.0.0",
        "224.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1",
        "fd00:ec2::254",
        "ff02::1",
        "::ffff:127.0.0.1",  # IPv4-mapped
        "2002:7f00:1::1",  # 6to4 of 127.0.0.1
        "64:ff9b::10.0.0.5",  # NAT64 of 10.0.0.5, written dotted
        "64:ff9b:1::808:808",  # RFC 8215 local-use NAT64, even of a public address
        "::127.0.0.1",  # IPv4-compatible
        "::169.254.169.254",
        "::ffff:0:127.0.0.1",  # the same, written dotted
        "::ffff:0:a9fe:a9fe",  # IPv4-translated 169.254.169.254
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
        "fe80::1%eth0",
        "fec0::1",  # site-local, which ipaddress counts as global
        "not-an-address",
    ],
)
def test_the_guard_refuses_every_address_that_is_not_public(address):
    assert not is_public_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "93.184.215.14",
        "2606:4700:4700::1111",
        "64:ff9b::808:808",
        # Embedded IPv4 is judged as the IPv4 address it is.
        "::8.8.8.8",
        "::ffff:0:808:808",
    ],
)
def test_the_guard_admits_public_addresses(address):
    assert is_public_address(address)


def test_the_guard_refuses_before_a_socket_exists(monkeypatch):
    import socket

    opened = []
    monkeypatch.setattr(socket, "socket", lambda *a, **k: opened.append(1))

    with pytest.raises(OSError) as caught:
        remote_media._public_socket((socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 80)))

    assert caught.value.errno == errno.EACCES
    assert opened == []


# ---------------------------------------------------------------------------
# What is left alone, and what is refused without any fetch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("start", ["data:image/png;base64,", " da\tta:image/png;base64,"])
def test_inline_media_is_not_kept_by_the_url_parser(start):
    """``urlsplit`` caches whole URLs: 128 inline images held for the life of the process."""
    urlsplit.cache_clear()

    assert not has_remote_media(_user(_image(start + "A" * 1000)))

    assert urlsplit.cache_info().currsize == 0


@pytest.mark.parametrize(
    "url",
    [
        "DaTa:image/png,x",
        "data:a//[x",
        "data:i\tm\nage/png,x",
        "data://[x",
        "data:/\t/[x",
        " data:image/png,x",
        "\x01data:image/png,x",
        "da\nta:image/png,x",
        "\u017fdata:x",
        "HTTP://example.com/a.png",
        "http://[x",
        "file:///etc/passwd",
        "",
    ],
)
def test_the_scheme_is_the_one_urlsplit_reads(url):
    try:
        expected = urlsplit(url).scheme.lower()
    except ValueError:
        expected = ""

    assert remote_media._scheme(url) == expected


@pytest.mark.asyncio
async def test_messages_without_remote_media_come_back_untouched():
    raw = base64.b64encode(PNG).decode()
    messages = [
        {"role": "system", "content": "be brief"},
        *_user(_image(f"data:image/png;base64,{raw}"), _image(raw)),
        {"role": "assistant", "content": "ok"},
    ]

    assert await inline_remote_media(messages) is messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("part", "field"),
    [
        (_image("file:///etc/passwd"), "image_url"),
        (_image("/home/dev/secret.png"), "image_url"),  # SGLang opens this as a file
        (_image("http://[::1"), "image_url"),  # malformed
        ({"image_url": "ftp://internal/x.png"}, "image_url"),  # vLLM's untyped form
        ({"type": "video_url", "video_url": {"url": "/srv/videos/a.mp4"}}, "video_url"),
        # Bare base64 is decoded only for images; for video SGLang takes it as a path.
        ({"type": "audio_url", "audio_url": {"url": "QUJD"}}, "audio_url"),
        # Base64-looking, but ending like a file name SGLang would open.
        (_image("tmp/ab/xpng"), "image_url"),
    ],
)
async def test_other_schemes_are_refused_before_any_fetch(part, field, monkeypatch):
    async def _no_fetch(*_a, **_k):
        raise AssertionError("nothing may be fetched")

    monkeypatch.setattr(remote_media, "_fetch", _no_fetch)

    with pytest.raises(RemoteMediaRefused) as caught:
        await inline_remote_media(_user(part))

    assert caught.value.status == 400
    assert caught.value.message == (
        f"messages[0].content[1].{field} must be an http(s) or data: URL."
    )


@pytest.mark.asyncio
async def test_too_many_distinct_urls_are_refused_before_any_fetch(monkeypatch):
    async def _no_fetch(*_a, **_k):
        raise AssertionError("nothing may be fetched")

    monkeypatch.setattr(remote_media, "_fetch", _no_fetch)
    parts = [
        _image(f"https://img.example/{i}.png") for i in range(remote_media.MAX_REMOTE_MEDIA + 1)
    ]

    with pytest.raises(RemoteMediaRefused, match="remote media URLs"):
        await inline_remote_media(_user(*parts))


# ---------------------------------------------------------------------------
# The fetch, against a local server the guard is told to admit
# ---------------------------------------------------------------------------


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


@pytest.mark.asyncio
async def test_a_remote_image_is_inlined_and_the_request_keeps_its_url(media):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    url = f"{media.base}/cat.png"
    messages = [
        *_user(_image(url, detail="high")),
        {"role": "assistant", "content": "a cat"},
        *_user({"image_url": url}),  # the same image again, in vLLM's untyped form
    ]
    original = copy.deepcopy(messages)
    paused = []

    out = await inline_remote_media(messages, before_fetch=lambda: paused.append(1))

    expected = f"data:image/png;base64,{base64.b64encode(PNG).decode()}"
    assert out[0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": expected, "detail": "high"},
    }
    assert out[2]["content"][1] == {"image_url": expected}
    assert out[1] is messages[1]  # unchanged messages are not copied
    assert messages == original  # the caller's request keeps its URLs
    assert media.hits == ["/cat.png"]  # fetched once
    assert paused == [1]


@pytest.mark.asyncio
async def test_a_redirect_is_followed_and_each_hop_is_guarded(media):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")

    async def to_cat(_request):
        raise web.HTTPFound(f"{media.base}/cat.png")

    async def to_private(_request):
        # 127.0.0.2 is loopback too, but the guard admits only 127.0.0.1.
        raise web.HTTPFound(f"http://127.0.0.2:{media.port}/cat.png")

    media.routes["/moved.png"] = to_cat
    media.routes["/sneaky.png"] = to_private

    out = await inline_remote_media(_user(_image(f"{media.base}/moved.png")))
    assert out[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")

    media.hits.clear()
    with pytest.raises(RemoteMediaRefused, match="not a public address"):
        await inline_remote_media(_user(_image(f"{media.base}/sneaky.png")))
    assert media.hits == ["/sneaky.png"]  # the private hop was never connected


@pytest.mark.asyncio
async def test_a_private_host_is_refused_without_a_connection(media, monkeypatch):
    monkeypatch.setattr(remote_media, "is_public_address", lambda _a: False)
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")

    with pytest.raises(RemoteMediaRefused) as caught:
        await inline_remote_media(_user(_image(f"{media.base}/cat.png")))

    assert caught.value.message == (
        "messages[0].content[1].image_url could not be fetched: its host is not a public address."
    )
    assert media.hits == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "message"),
    [
        (
            _serve_bytes(b"<html>login</html>", "text/html"),
            "is not an image (content type text/html)",
        ),
        (_serve_bytes(PNG, "video/mp4"), "is not an image (content type video/mp4)"),
        (_serve_bytes(PNG, "image/png", **{"Content-Encoding": "gzip"}), "Content-Encoding gzip"),
    ],
    ids=["html", "wrong-kind", "encoded"],
)
async def test_what_is_not_the_media_it_claims_is_refused(media, handler, message):
    media.routes["/x"] = handler

    with pytest.raises(RemoteMediaRefused, match=message.replace("(", r"\(").replace(")", r"\)")):
        await inline_remote_media(_user(_image(f"{media.base}/x")))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "media_type"),
    [
        (PNG, "image/png"),
        (b"\xff\xd8\xff\xe0" + b"\x00" * 32, "image/jpeg"),
        (b"GIF89a" + b"\x00" * 32, "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 32, "image/webp"),
    ],
)
async def test_an_image_under_a_generic_type_is_recognized_by_its_bytes(media, body, media_type):
    """A storage bucket's ``application/octet-stream`` image still works."""
    media.routes["/obj"] = _serve_bytes(body, "application/octet-stream")

    out = await inline_remote_media(_user(_image(f"{media.base}/obj")))

    assert out[0]["content"][1]["image_url"]["url"] == (
        f"data:{media_type};base64,{base64.b64encode(body).decode()}"
    )


@pytest.mark.asyncio
async def test_a_generic_type_that_is_not_an_image_is_refused(media):
    media.routes["/obj"] = _serve_bytes(b"#!/bin/sh\necho hi\n", "binary/octet-stream")

    with pytest.raises(RemoteMediaRefused, match="is not an image"):
        await inline_remote_media(_user(_image(f"{media.base}/obj")))


@pytest.mark.asyncio
async def test_a_failed_fetch_is_refused(media):
    with pytest.raises(RemoteMediaRefused) as caught:
        await inline_remote_media(_user(_image(f"{media.base}/missing.png")))

    assert (
        caught.value.message == "messages[0].content[1].image_url could not be fetched (HTTP 404)."
    )


@pytest.mark.asyncio
async def test_a_video_must_be_a_video(media):
    media.routes["/clip"] = _serve_bytes(b"\x00\x00\x00\x18ftypmp42", "video/mp4")
    part = {"type": "video_url", "video_url": {"url": f"{media.base}/clip"}}

    out = await inline_remote_media(_user(part))

    assert out[0]["content"][1]["video_url"]["url"].startswith("data:video/mp4;base64,")


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
async def test_a_file_over_the_limit_is_refused(media, monkeypatch, chunked):
    monkeypatch.setattr(remote_media, "MAX_MEDIA_BYTES", 1024)
    body = PNG + b"\x00" * 4096

    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "image/png"})
        if chunked:
            response.enable_chunked_encoding()
        else:
            response.content_length = len(body)
        await response.prepare(request)
        await response.write(body)
        await response.write_eof()
        return response

    media.routes["/big.png"] = handler

    with pytest.raises(RemoteMediaRefused, match="is larger than"):
        await inline_remote_media(_user(_image(f"{media.base}/big.png")))


@pytest.mark.asyncio
async def test_a_requests_media_together_are_bounded(media, monkeypatch):
    monkeypatch.setattr(remote_media, "MAX_TOTAL_MEDIA_BYTES", 1000)
    media.routes["/a.png"] = _serve_bytes(PNG + b"a" * 600, "image/png")
    media.routes["/b.png"] = _serve_bytes(PNG + b"b" * 600, "image/png")

    with pytest.raises(RemoteMediaRefused, match="together"):
        await inline_remote_media(
            _user(_image(f"{media.base}/a.png"), _image(f"{media.base}/b.png"))
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("anthropic", [False, True])
async def test_a_file_counts_each_time_the_request_names_it(media, monkeypatch, anthropic):
    """One small request repeating one URL must not become a body of gigabytes."""
    body = PNG + b"a" * (400 - len(PNG))
    monkeypatch.setattr(remote_media, "MAX_TOTAL_MEDIA_BYTES", 3 * len(body))
    media.routes["/a.png"] = _serve_bytes(body, "image/png")
    url = f"{media.base}/a.png"
    block = _url_image(url) if anthropic else _image(url)
    inline = remote_media.inline_remote_anthropic_media if anthropic else inline_remote_media

    sent = await inline([{"role": "user", "content": [block] * 3}])  # exactly the limit
    assert url not in str(sent)

    with pytest.raises(RemoteMediaRefused, match="each time the request names it"):
        await inline([{"role": "user", "content": [block]}] * 4)


@pytest.mark.asyncio
async def test_a_slow_fetch_is_refused_in_time(media, monkeypatch):
    monkeypatch.setattr(remote_media, "FETCH_TIMEOUT_S", 0.3)

    async def stall(_request):
        await asyncio.sleep(1.5)
        return web.Response(body=PNG, content_type="image/png")

    media.routes["/slow.png"] = stall

    with pytest.raises(RemoteMediaRefused, match="within"):
        await asyncio.wait_for(
            inline_remote_media(_user(_image(f"{media.base}/slow.png"))), timeout=3
        )


@pytest.fixture(autouse=True)
def _fresh_route_hosts():
    """Each test judges route hosts anew."""
    remote_media._ROUTE_HOSTS.clear()
    yield
    remote_media._ROUTE_HOSTS.clear()


class _Names(dict):
    """Host name -> addresses, and the names looked up."""

    def __init__(self) -> None:
        super().__init__()
        self.lookups: list[str] = []


@pytest.fixture
def dns(monkeypatch):
    """Route host names resolve to what the test puts here; any other name fails.

    The documentation range 203.0.113.0/24 stands for a public address.
    """
    names = _Names()
    real = remote_media.is_public_address

    async def resolve(host, port=0, family=0):
        names.lookups.append(host)
        if host not in names:
            raise OSError(errno.ENOENT, f"{host} does not resolve")
        return [{"hostname": host, "host": address, "port": port} for address in names[host]]

    # Route hosts are judged on a resolver of their own; the fetches' is
    # patched too, so no test here reaches a real DNS server.
    monkeypatch.setattr(remote_media._ROUTE_HOST_RESOLVER, "resolve", resolve)
    monkeypatch.setattr(remote_media._RESOLVER, "resolve", resolve)
    monkeypatch.setattr(
        remote_media, "is_public_address", lambda a: a.startswith("203.0.113.") or real(a)
    )
    return names


# ---------------------------------------------------------------------------
# The adapter: self-hosted routes inline, cloud routes forward
# ---------------------------------------------------------------------------


class _RecordingHTTP:
    """The adapter's HTTP client, recording what would have been sent upstream."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def json_post(self, url: str, *, json: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        self.sent.append(json)
        return {
            "choices": [
                {"message": {"role": "assistant", "content": "a cat"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }

    async def stream_post(self, url: str, *, json: dict[str, Any], **_kw: Any):
        self.sent.append(json)
        chunk = {"choices": [{"index": 0, "delta": {"content": "a cat"}, "finish_reason": "stop"}]}
        yield f"data: {json_mod.dumps(chunk)}"
        yield "data: [DONE]"


json_mod = json


def _adapter(
    base_url: str, deployment_type: str = "auto", provider: str = "vllm"
) -> tuple[OpenAICompatAdapter, _RecordingHTTP]:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="vision",
            name="Vision",
            provider=provider,
            base_url=base_url,
            deployment_type=deployment_type,
            provider_model_id="vision",
            input_modalities=["text", "image"],
            supported_params=["max_tokens"],
        )
    )
    http = _RecordingHTTP()
    adapter.http = http
    return adapter, http


async def _send(adapter: OpenAICompatAdapter, messages, stream: bool) -> None:
    if stream:
        async for _ in adapter.stream_chat_completion(messages):
            pass
    else:
        await adapter.chat_completion(messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize(
    ("base_url", "deployment_type"),
    [
        ("http://localhost:8000/v1", "auto"),
        ("http://host.docker.internal:8200/v1", "auto"),
        ("http://10.0.0.5:8000/v1", "self_hosted"),
        ("http://10.0.0.5:8000/v1", "auto"),
        ("http://[fd00::5]:8000/v1", "auto"),
    ],
    ids=["localhost", "docker-host", "declared", "lan", "lan-v6"],
)
async def test_a_self_hosted_route_sends_the_image_inline(media, base_url, deployment_type, stream):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    adapter, http = _adapter(base_url, deployment_type, provider="gpu-box")
    messages = _user(_image(f"{media.base}/cat.png"))

    await _send(adapter, messages, stream)

    (sent,) = http.sent
    url = sent["messages"][0]["content"][1]["image_url"]["url"]
    assert url == f"data:image/png;base64,{base64.b64encode(PNG).decode()}"
    assert messages[0]["content"][1]["image_url"]["url"] == f"{media.base}/cat.png"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])
@pytest.mark.parametrize(
    ("base_url", "deployment_type"),
    [
        ("https://api.provider.example/v1", "auto"),
        ("http://localhost:9000/v1", "provider_api"),  # a loopback proxy to a provider
    ],
    ids=["provider", "declared-provider"],
)
async def test_a_cloud_route_forwards_the_url_as_before(
    base_url, deployment_type, stream, monkeypatch, dns
):
    async def _no_fetch(*_a, **_k):
        raise AssertionError("a cloud route fetches nothing")

    monkeypatch.setattr(remote_media, "_fetch", _no_fetch)
    dns["api.provider.example"] = ["203.0.113.7"]
    adapter, http = _adapter(base_url, deployment_type, provider="deepseek")
    messages = _user(_image("http://10.0.0.1/internal.png"))

    await _send(adapter, messages, stream)

    (sent,) = http.sent
    assert sent["messages"][0]["content"][1]["image_url"]["url"] == "http://10.0.0.1/internal.png"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])
async def test_a_refused_url_never_reaches_the_engine(stream):
    adapter, http = _adapter("http://localhost:8000/v1")

    with pytest.raises(RemoteMediaRefused) as caught:
        await _send(adapter, _user(_image("http://169.254.169.254/latest/meta-data/")), stream)

    assert caught.value.status == 400
    assert http.sent == []


def test_a_refusal_reads_everywhere_as_the_callers_400():
    """The breaker exempts it, and both surfaces answer 400 with its message."""
    from routing.endpoint_health import _is_client_error
    from serving.exceptions import scrub_error_for_user
    from serving.servers.routers.anthropic_messages import _map_upstream_status
    from serving.servers.routers.routing_info import _status_code_from_exception

    refused = RemoteMediaRefused(
        "messages[0].content[1].image_url could not be fetched (HTTP 404)."
    )

    assert _is_client_error(refused)
    assert isinstance(refused, aiohttp.ClientResponseError)
    assert _status_code_from_exception(refused) == 400
    assert _map_upstream_status(refused.status) == (400, "invalid_request_error")
    assert scrub_error_for_user(refused, "rid", 400) == (
        "messages[0].content[1].image_url could not be fetched (HTTP 404). (request_id: rid)"
    )
    assert "image_url" in str(refused)  # str() needs no request to describe it


@pytest.mark.asyncio
async def test_the_fetch_is_gateway_time_not_engine_time(media):
    """A first-token watch pauses for the fetch; the slot that follows restarts it."""
    from serving.utils import context as req_ctx

    events: list[str] = []

    class _Watch:
        def on_queued(self) -> None:
            events.append("queued")

        def on_sent(self) -> None:
            events.append("sent")

        def on_first_token(self) -> None:
            events.append("first_token")

    async def serve(_request: web.Request) -> web.Response:
        events.append("fetched")
        return web.Response(body=PNG, content_type="image/png")

    media.routes["/cat.png"] = serve
    adapter, http = _adapter("http://localhost:8000/v1")

    with req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_WATCH: _Watch()}):
        async for _ in adapter.stream_chat_completion(_user(_image(f"{media.base}/cat.png"))):
            pass

    assert events[:3] == ["queued", "fetched", "sent"]
    assert len(http.sent) == 1


# ---------------------------------------------------------------------------
# Which routes the gateway fetches for
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "deployment_type", "provider", "resolves_to", "expected"),
    [
        ("https://gpu.example/v1", "self_hosted", "deepseek", ["203.0.113.7"], True),
        ("http://10.0.0.5:8000/v1", "provider_api", "gpu-box", None, False),
        ("http://localhost:8000/v1", "auto", "gpu-box", None, True),
        ("http://203.0.113.9:8000/v1", "auto", "vllm", None, True),
        ("http://203.0.113.9:8000/v1", "auto", "sglang", None, True),
        ("http://203.0.113.9:8000/v1", "auto", "gpu-box", None, False),
        ("http://192.168.1.20:8000/v1", "auto", "gpu-box", None, True),
        ("http://169.254.10.1/v1", "auto", "gpu-box", None, True),
        ("http://gpu-3:8000/v1", "auto", "gpu-box", ["10.0.0.3"], True),
        ("https://mixed.example/v1", "auto", "gpu-box", ["203.0.113.7", "10.0.0.3"], True),
        ("https://api.provider.example/v1", "auto", "deepseek", ["203.0.113.7"], False),
        ("https://unresolvable.example/v1", "auto", "deepseek", None, True),
        ("", "auto", "deepseek", None, True),
    ],
    ids=[
        "declared-self-hosted",
        "declared-provider",
        "loopback",
        "vllm-on-a-public-address",
        "sglang-on-a-public-address",
        "public-address",
        "lan-address",
        "link-local-address",
        "name-on-the-lan",
        "name-with-one-private-address",
        "provider-api",
        "unresolvable-name",
        "no-base-url",
    ],
)
async def test_which_routes_read_our_network(
    dns, base_url, deployment_type, provider, resolves_to, expected
):
    if resolves_to is not None:
        dns[urlsplit(base_url).hostname] = resolves_to

    reads = await remote_media.engine_reads_our_network(
        base_url, deployment_type=deployment_type, provider=provider
    )

    assert reads is expected


@pytest.mark.asyncio
async def test_a_route_host_that_failed_to_resolve_is_looked_up_again_soon(dns, monkeypatch):
    """A failed lookup counts as internal only briefly; an answer is kept its full time.

    A failure was kept for the full five minutes: one failed lookup -- from a
    passing fault, or a caller's own stuck lookups -- turned a provider's host
    internal, and the gateway fetched every caller's media for it.
    """
    monkeypatch.setattr(remote_media, "_ROUTE_HOST_FAILURE_TTL_S", 0.05, raising=False)
    base_url = "https://api.provider.example/v1"

    assert await remote_media.engine_reads_our_network(base_url, provider="deepseek")
    dns["api.provider.example"] = ["203.0.113.7"]
    await asyncio.sleep(0.1)
    for _ in range(3):
        assert not await remote_media.engine_reads_our_network(base_url, provider="deepseek")

    assert dns.lookups == ["api.provider.example"] * 2


@pytest.mark.asyncio
async def test_a_request_without_remote_media_resolves_nothing(dns):
    adapter, http = _adapter("https://api.provider.example/v1", provider="deepseek")

    await adapter.chat_completion(_user(_image("data:image/png;base64,iVBORw0KGgo=")))

    assert dns.lookups == []
    assert len(http.sent) == 1


# ---------------------------------------------------------------------------
# Content given as one bare part
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_content_given_as_one_bare_part_is_inlined(media):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    messages = [{"role": "user", "content": _image(f"{media.base}/cat.png")}]
    original = copy.deepcopy(messages)

    out = await inline_remote_media(messages)

    expected = f"data:image/png;base64,{base64.b64encode(PNG).decode()}"
    assert out[0]["content"] == {"type": "image_url", "image_url": {"url": expected}}
    assert messages == original


@pytest.mark.asyncio
async def test_a_bare_part_cannot_carry_an_internal_url_to_the_engine():
    adapter, http = _adapter("http://localhost:8000/v1")
    messages = [{"role": "user", "content": _image("http://169.254.169.254/latest/meta-data/")}]

    with pytest.raises(RemoteMediaRefused) as caught:
        await adapter.chat_completion(messages)

    assert caught.value.message.startswith("messages[0].content.image_url ")
    assert http.sent == []


# ---------------------------------------------------------------------------
# Anthropic Messages bodies
# ---------------------------------------------------------------------------


def _url_image(url: str) -> dict[str, Any]:
    return {"type": "image", "source": {"type": "url", "url": url}}


def _tool_turns(*blocks: dict[str, Any]) -> list[dict[str, Any]]:
    """A tool call, then its result carrying *blocks*."""
    return [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "shot", "input": {}}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": list(blocks)}],
        },
    ]


_PNG_SOURCE = {"type": "base64", "media_type": "image/png", "data": base64.b64encode(PNG).decode()}


@pytest.mark.asyncio
async def test_an_anthropic_url_image_is_sent_as_base64(media):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    url = f"{media.base}/cat.png"
    inline = {"type": "image", "source": {"type": "url", "url": "data:image/png;base64,AAAA"}}
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "look"}, _url_image(url), inline]},
        *_tool_turns(_url_image(url)),
    ]
    original = copy.deepcopy(messages)
    paused = []

    out = await remote_media.inline_remote_anthropic_media(
        messages, before_fetch=lambda: paused.append(1)
    )

    assert out[0]["content"][1] == {"type": "image", "source": _PNG_SOURCE}
    assert out[0]["content"][2] is inline  # inline already: left to the engine
    assert out[2]["content"][0]["content"][0] == {"type": "image", "source": _PNG_SOURCE}
    assert out[1] is messages[1]
    assert messages == original
    assert media.hits == ["/cat.png"]
    assert paused == [1]


@pytest.mark.asyncio
async def test_an_anthropic_url_image_at_an_internal_address_is_refused():
    messages = _tool_turns(_url_image("http://169.254.169.254/latest/meta-data/"))

    with pytest.raises(RemoteMediaRefused) as caught:
        await remote_media.inline_remote_anthropic_media(messages)

    assert caught.value.message == (
        "messages[1].content[0].content[0].source.url could not be fetched: "
        "its host is not a public address."
    )


@pytest.mark.asyncio
async def test_an_anthropic_document_url_is_refused_before_any_fetch(monkeypatch):
    async def _no_fetch(*_a, **_k):
        raise AssertionError("nothing is fetched")

    monkeypatch.setattr(remote_media, "_fetch", _no_fetch)
    document = {"type": "document", "source": {"type": "url", "url": "http://10.0.0.1/a.pdf"}}
    messages = [{"role": "user", "content": [document]}]

    assert remote_media.has_remote_anthropic_media(messages)
    with pytest.raises(RemoteMediaRefused) as caught:
        await remote_media.inline_remote_anthropic_media(messages)

    assert caught.value.message.startswith("messages[0].content[0].source must be base64")


def _anthropic_adapter(base_url: str, monkeypatch) -> tuple[AnthropicAdapter, list[dict]]:
    from serving.http import AsyncHTTPClient

    sent: list[dict[str, Any]] = []

    async def json_post(self, url, json=None, **_kw):
        sent.append(json)
        return {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "text", "text": "a cat"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 3, "output_tokens": 2},
        }

    monkeypatch.setattr(AsyncHTTPClient, "json_post", json_post)
    adapter = AnthropicAdapter(
        ModelConfig(
            id="vision",
            name="Vision",
            provider="anthropic",
            base_url=base_url,
            api_key="k",
            provider_model_id="vision",
            input_modalities=["text", "image"],
            supported_params=["max_tokens"],
        )
    )
    return adapter, sent


@pytest.mark.asyncio
async def test_a_messages_body_for_a_self_hosted_engine_carries_the_image_inline(
    media, monkeypatch
):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    adapter, sent = _anthropic_adapter("http://localhost:8000", monkeypatch)
    body = {
        "model": "vision",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": [_url_image(f"{media.base}/cat.png")]}],
    }
    original = copy.deepcopy(body)

    await adapter.messages(body, request_id="r1")

    (forwarded,) = sent
    assert forwarded["messages"][0]["content"][0] == {"type": "image", "source": _PNG_SOURCE}
    assert body == original


@pytest.mark.asyncio
async def test_chat_for_a_self_hosted_anthropic_engine_carries_the_image_inline(media, monkeypatch):
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    adapter, sent = _anthropic_adapter("http://localhost:8000", monkeypatch)

    await adapter.chat_completion(_user(_image(f"{media.base}/cat.png")), max_tokens=16)

    (forwarded,) = sent
    assert forwarded["messages"][0]["content"][1] == {"type": "image", "source": _PNG_SOURCE}


@pytest.mark.asyncio
async def test_a_system_messages_image_reaches_an_anthropic_engine_as_its_link(media, monkeypatch):
    """The system prompt is text, which an image's data would fill with base64."""
    media.routes["/cat.png"] = _serve_bytes(PNG, "image/png")
    url = f"{media.base}/cat.png"
    adapter, sent = _anthropic_adapter("http://localhost:8000", monkeypatch)
    [user] = _user(_image(url))

    await adapter.chat_completion([{**user, "role": "system"}, user], max_tokens=16)

    (forwarded,) = sent
    assert url in forwarded["system"]
    assert "base64" not in forwarded["system"]


@pytest.mark.asyncio
async def test_a_messages_body_for_anthropic_keeps_its_url(dns, monkeypatch):
    async def _no_fetch(*_a, **_k):
        raise AssertionError("a provider route fetches nothing")

    monkeypatch.setattr(remote_media, "_fetch", _no_fetch)
    dns["api.anthropic.com"] = ["203.0.113.8"]
    adapter, sent = _anthropic_adapter("https://api.anthropic.com", monkeypatch)
    image = _url_image("http://10.0.0.1/internal.png")
    body = {"model": "vision", "max_tokens": 16, "messages": [{"role": "user", "content": [image]}]}

    await adapter.messages(body, request_id="r1")

    (forwarded,) = sent
    assert forwarded["messages"][0]["content"][0] == image
