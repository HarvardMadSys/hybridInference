"""An admin-supplied provider Base URL may point anywhere except cloud metadata.

``_validate_base_url`` checks every Base URL an admin types (a provider route,
a custom provider definition); the gateway then sends real requests, with real
keys, to whatever it accepts. Admins are trusted to reach plain-http and
private upstreams -- self-hosted engines and on-prem gateways live there -- but
never a cloud instance metadata endpoint, in any spelling.

Numeric hosts resolve without the network; names are resolved by a stand-in.
"""

from __future__ import annotations

import socket
import time

import pytest
from fastapi import HTTPException

from serving.servers.routers.admin import provider_routes

pytestmark = pytest.mark.asyncio


def _resolves_to(*addresses: str):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port or 443)) for a in addresses]

    return fake_getaddrinfo


async def _refused(url: str) -> str:
    with pytest.raises(HTTPException) as caught:
        await provider_routes._validate_base_url(url)
    assert caught.value.status_code == 422
    return caught.value.detail


@pytest.mark.parametrize(
    "url",
    [
        "https://169.254.169.254/latest/meta-data",  # AWS, GCP, Azure
        "http://169.254.0.23/meta-data",  # Tencent Cloud
        "http://100.100.100.200/latest/meta-data",  # Alibaba Cloud
        "http://[fd00:ec2::254]/latest/meta-data",  # AWS IPv6
        "http://[fd00:ec2::23]/v1/credentials",  # AWS EKS Pod Identity, IPv6
        "http://[fd00:ec2::254%0]/latest",  # a zone does not change the address
        "http://[fd00:ec2::254%25eth0]/latest",
        "http://[fe80::1]/v1",
        "http://[::ffff:169.254.169.254]/latest",  # IPv4-mapped
        "http://2852039166/latest",  # 169.254.169.254 as one integer
        # IPv4 carried in IPv6 that Python calls global and does not "map".
        "http://[::169.254.169.254]/latest",  # IPv4-compatible
        "http://[::a9fe:a9fe]/latest",
        "http://[::ffff:0:169.254.169.254]/latest",  # IPv4-translated
        "http://[64:ff9b::169.254.169.254]/latest",  # NAT64 well-known prefix
        "http://[64:ff9b::169.254.0.23]/meta-data",  # NAT64 to Tencent Cloud
        "http://[64:ff9b:1::a9fe:a9fe]/latest",  # RFC 8215 local-use NAT64, /96
        "http://[64:ff9b:1:a9fe:a9:fe00::]/latest",  # local-use NAT64, /48 layout
        "http://[2002:a9fe:a9fe::1]/latest",  # 6to4
        "http://[64:ff9b::6464:64c8]/latest",  # NAT64 to Alibaba's 100.100.100.200
        "http://[::169.254.169.254%25eth0]/latest",  # with a zone
    ],
)
async def test_a_metadata_address_is_refused_in_every_spelling(url):
    assert await _refused(url) == "base_url host is not allowed"


async def test_a_metadata_host_name_is_refused_before_any_lookup(monkeypatch):
    def no_lookup(*args, **kwargs):
        raise AssertionError("a reserved name must not be resolved")

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", no_lookup)

    assert (
        await _refused("http://METADATA.google.internal./computeMetadata/v1")
        == "base_url host is not allowed"
    )


async def test_a_name_with_any_metadata_address_is_refused(monkeypatch):
    """Every address it resolves to is checked, not just the first."""
    monkeypatch.setattr(
        provider_routes.socket, "getaddrinfo", _resolves_to("10.1.2.3", "169.254.169.254")
    )

    assert await _refused("http://mixed.internal.example/v1") == "base_url host is not allowed"


@pytest.mark.parametrize(
    "url",
    [
        "http://10.0.0.5:8000/v1",
        "http://172.16.3.4/v1",
        "http://192.168.1.10/v1",
        "http://100.64.0.1/v1",  # carrier-grade NAT
        "http://127.0.0.1:8001/v1",
        "http://[::1]:8001/v1",
        "http://[fd00::1]/v1",
    ],
)
async def test_a_private_or_loopback_address_is_accepted_over_http(url):
    assert await provider_routes._validate_base_url(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8001/v1",
        "http://host.docker.internal:8001/v1",
        "http://gateway.internal.example/llmproxy",
    ],
)
async def test_an_internal_name_is_accepted(url, monkeypatch):
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolves_to("10.20.30.40"))

    assert await provider_routes._validate_base_url(url) == url


async def test_a_public_name_or_address_is_accepted(monkeypatch):
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolves_to("93.184.216.34"))

    assert (
        await provider_routes._validate_base_url("  api.example.com/v1 ")
        == "https://api.example.com/v1"
    )
    assert (
        await provider_routes._validate_base_url("http://api.example.com/v1")
        == "http://api.example.com/v1"
    )
    assert await provider_routes._validate_base_url("https://8.8.8.8/v1") == "https://8.8.8.8/v1"


@pytest.mark.parametrize(
    ("url", "detail"),
    [
        ("   ", "base_url must not be blank"),
        ("ftp://api.example.com/v1", "base_url must use http or https"),
        ("file:///etc/passwd", "base_url must include a host"),
        ("https:///v1", "base_url must include a host"),
        ("https://user:pass@api.example.com/v1", "base_url must not include credentials"),
        ("https://api.example.com/v1?key=x", "base_url must not include a query or fragment"),
        ("https://api.example.com/v1#frag", "base_url must not include a query or fragment"),
    ],
)
async def test_a_malformed_base_url_is_refused(url, detail):
    assert await _refused(url) == detail


async def test_a_name_that_does_not_resolve_is_refused(monkeypatch):
    def unknown(*args, **kwargs):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", unknown)

    assert await _refused("https://nowhere.invalid/v1") == "base_url host could not be resolved"


async def test_a_lookup_that_hangs_is_refused(monkeypatch):
    def slow(*args, **kwargs):
        time.sleep(0.5)
        return []

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", slow)
    monkeypatch.setattr(provider_routes, "BASE_URL_DNS_TIMEOUT_SEC", 0.05)

    assert await _refused("https://slow.example.com/v1") == "base_url host resolution timed out"


class _Clock:
    """``provider_routes``'s clock, which a test moves on; asyncio keeps the real one."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name: str):
        return getattr(time, name)


class _Resolver:
    """A stand-in ``getaddrinfo`` that records the names it is asked for."""

    def __init__(self) -> None:
        self.lookups: list[str] = []
        self.resolves = False
        self.hangs = False

    def __call__(self, host, port, *args, **kwargs):
        self.lookups.append(host)
        if self.hangs:
            time.sleep(0.5)
            return []
        if not self.resolves:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]


async def _rebuild_refused(url: str) -> str:
    with pytest.raises(provider_routes._BaseUrlNotResolved) as caught:
        await provider_routes._validate_base_url(url, rebuilt=True)
    assert caught.value.status_code == 422
    return caught.value.detail


class TestAHostARebuildCouldNotResolve:
    """Is not looked up again by a rebuild for ``UNRESOLVED_HOST_RETRY_SEC``.

    The routing refresh rebuilds a route its host holds back every few
    seconds; an Admin request looks the host up every time.
    """

    URL = "https://gpu-box.example/v1"
    HOST = "gpu-box.example"

    @pytest.fixture
    def clock(self, monkeypatch):
        clock = _Clock()
        monkeypatch.setattr(provider_routes, "time", clock)
        return clock

    @pytest.fixture
    def resolver(self, monkeypatch):
        resolver = _Resolver()
        monkeypatch.setattr(provider_routes.socket, "getaddrinfo", resolver)
        return resolver

    async def test_a_rebuild_within_the_minute_is_refused_without_a_lookup(self, clock, resolver):
        assert await _rebuild_refused(self.URL) == "base_url host could not be resolved"
        clock.now += 59
        assert await _rebuild_refused(self.URL) == "base_url host could not be resolved"
        assert resolver.lookups == [self.HOST]

        # Another host is its own.
        await _rebuild_refused("https://other-box.example/v1")
        assert resolver.lookups == [self.HOST, "other-box.example"]

    async def test_a_lookup_that_timed_out_is_held_with_its_answer(
        self, clock, resolver, monkeypatch
    ):
        resolver.hangs = True
        monkeypatch.setattr(provider_routes, "BASE_URL_DNS_TIMEOUT_SEC", 0.05)

        assert await _rebuild_refused(self.URL) == "base_url host resolution timed out"
        assert await _rebuild_refused(self.URL) == "base_url host resolution timed out"
        assert resolver.lookups == [self.HOST]

    async def test_a_rebuild_a_minute_on_looks_it_up_again(self, clock, resolver):
        await _rebuild_refused(self.URL)
        clock.now += provider_routes.UNRESOLVED_HOST_RETRY_SEC
        resolver.resolves = True

        assert await provider_routes._validate_base_url(self.URL, rebuilt=True) == self.URL
        assert resolver.lookups == [self.HOST, self.HOST]

    async def test_an_admin_request_still_looks_it_up(self, clock, resolver):
        await _rebuild_refused(self.URL)

        assert await _refused(self.URL) == "base_url host could not be resolved"
        resolver.resolves = True
        assert await provider_routes._validate_base_url(self.URL) == self.URL
        assert resolver.lookups == [self.HOST] * 3

    async def test_a_lookup_that_succeeds_clears_it(self, clock, resolver):
        await _rebuild_refused(self.URL)
        resolver.resolves = True
        assert await provider_routes._validate_base_url(self.URL) == self.URL

        # The next rebuild, within the minute, looks it up.
        assert await provider_routes._validate_base_url(self.URL, rebuilt=True) == self.URL
        assert resolver.lookups == [self.HOST] * 3


async def test_a_resolver_answer_that_is_not_an_address_is_refused(monkeypatch):
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolves_to("not-an-ip"))

    assert (
        await _refused("https://odd.example.com/v1")
        == "base_url host resolved to an invalid address"
    )


@pytest.mark.parametrize(
    "address",
    [
        "fd00:ec2::254",  # AWS's own IPv6 metadata address
        "::169.254.169.254",
        "64:ff9b::169.254.169.254",
        "2002:a9fe:a9fe::",
        "64:ff9b::a9fe:17",
    ],
)
async def test_a_name_resolving_to_ipv6_metadata_is_refused(monkeypatch, address):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port or 443, 0, 0))]

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", fake_getaddrinfo)

    assert await _refused("https://rebind.example/v1") == "base_url host is not allowed"


@pytest.mark.parametrize(
    "url",
    [
        "https://[2606:4700::6810:84e5]/v1",  # public IPv6
        "https://[64:ff9b::808:808]/v1",  # NAT64 to a public IPv4
        "https://[2002:808:808::1]/v1",  # 6to4 of a public IPv4
    ],
)
async def test_a_public_ipv6_upstream_is_accepted(url):
    assert await provider_routes._validate_base_url(url) == url


class TestPrivateUpstreamsSwitchedOff:
    """``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0``: only public upstreams are accepted."""

    @pytest.fixture(autouse=True)
    def _switched_off(self, monkeypatch):
        monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8001/v1",
            "http://10.0.0.5:8000/v1",
            "http://192.168.1.10/v1",
            "http://100.64.0.1/v1",
            "http://[::1]:8001/v1",
            "http://[fd00::1]/v1",
            "http://[::ffff:10.0.0.5]/v1",
            "http://[64:ff9b::10.0.0.5]/v1",  # NAT64 to a private IPv4
            "http://[2002:a00:5::1]/v1",  # 6to4 of 10.0.0.5
            "http://[2001:0:4136:e378:8000:63bf:3fff:fdd2]/v1",  # Teredo
            "http://[fec0::5]/v1",  # site-local, which ipaddress counts as global
            "http://[fec0::10.0.0.5]/v1",  # the same, its last 32 bits written as IPv4
        ],
    )
    async def test_a_private_or_loopback_address_is_refused(self, url):
        assert "ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS" in await _refused(url)

    async def test_a_name_resolving_privately_is_refused(self, monkeypatch):
        monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolves_to("10.20.30.40"))

        assert "ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS" in await _refused("http://localhost:8001/v1")

    async def test_a_public_upstream_is_still_accepted(self, monkeypatch):
        monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolves_to("93.184.216.34"))

        assert (
            await provider_routes._validate_base_url("https://api.example.com/v1")
            == "https://api.example.com/v1"
        )
        assert (
            await provider_routes._validate_base_url("https://[2606:4700::6810:84e5]/v1")
            == "https://[2606:4700::6810:84e5]/v1"
        )

    async def test_metadata_keeps_its_own_answer(self):
        assert await _refused("http://169.254.169.254/latest") == "base_url host is not allowed"

    @pytest.mark.parametrize("url", ["http://10.0.0.5:8000/v1", "http://[::1]:8001/v1"])
    async def test_a_stored_route_keeps_its_private_address(self, url):
        """The switch governs what Admin accepts; a route saved before it keeps serving,
        rebuilt from its row at start and in the routing refresh."""
        assert await provider_routes._validate_base_url(url, rebuilt=True) == url

    async def test_a_stored_route_keeps_a_name_resolving_privately(self, monkeypatch):
        monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolves_to("10.20.30.40"))

        url = "http://gpu-box.lab.example:8000/v1"
        assert await provider_routes._validate_base_url(url, rebuilt=True) == url

    async def test_metadata_is_refused_for_a_stored_route_too(self, monkeypatch):
        monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolves_to("169.254.169.254"))

        for url in ("http://169.254.169.254/latest", "http://rebound.example/v1"):
            with pytest.raises(HTTPException) as caught:
                await provider_routes._validate_base_url(url, rebuilt=True)
            assert caught.value.detail == "base_url host is not allowed"


@pytest.mark.parametrize("value", ["1", "true", "", "yes", "anything"])
async def test_private_upstreams_stay_allowed_unless_explicitly_off(monkeypatch, value):
    from serving.utils.admin_upstreams import private_upstreams_allowed

    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", value)
    assert private_upstreams_allowed()


@pytest.mark.parametrize("value", ["0", "false", "FALSE", " off ", "no"])
async def test_private_upstreams_can_be_switched_off(monkeypatch, value):
    from serving.utils.admin_upstreams import private_upstreams_allowed

    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", value)
    assert not private_upstreams_allowed()
