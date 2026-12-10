"""The httpx transport that checks every address it connects to.

Requests run through the real httpx client, httpcore pool and guard; only name
resolution and the TCP connection underneath are a stand-in
(``tests.fixtures.stub_network``), so the tests see exactly which addresses a
request was let through to, and nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import ssl
from datetime import UTC, datetime, timedelta

import httpcore
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from serving.utils.guarded_transport import (
    AddressRefused,
    GuardedNetworkBackend,
    GuardedTransport,
)
from serving.utils.ip_classification import IPAddress, is_public_unicast
from tests.fixtures.stub_network import StubNetwork

PUBLIC = "93.184.216.34"
OTHER_PUBLIC = "93.184.216.35"


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"path": request.url.path, "host": request.headers["host"]})


def _public_only(address: IPAddress) -> str | None:
    return None if is_public_unicast(address) else "not public"


@pytest.fixture
def network(monkeypatch) -> StubNetwork:
    stub = StubNetwork()
    stub.install(monkeypatch)
    return stub


async def _get(url: str, backend: GuardedNetworkBackend, **kwargs) -> httpx.Response:
    async with httpx.AsyncClient(transport=GuardedTransport(backend), **kwargs) as client:
        return await client.get(url)


async def test_an_allowed_address_is_connected_to_by_its_literal(network):
    network.name("api.example.com", PUBLIC)
    network.serve(PUBLIC, 443, _ok)
    backend = GuardedNetworkBackend(_public_only)

    response = await _get("https://api.example.com/v1/x", backend)

    assert response.json() == {"path": "/v1/x", "host": "api.example.com"}
    assert network.connections == [(PUBLIC, 443)]
    assert [str(address) for address in backend.connected] == [PUBLIC]
    # The certificate is checked against the name in the URL, not the address.
    assert network.tls_names == ["api.example.com"]


@pytest.mark.parametrize(
    "url",
    [
        "https://intranet.example.com/x",  # a name that resolves to loopback
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "https://[::ffff:127.0.0.1]/x",  # IPv4-mapped loopback
    ],
)
async def test_a_refused_address_is_never_connected_to(network, url):
    network.name("intranet.example.com", "127.0.0.1")
    for address in ("127.0.0.1", "::1"):
        network.serve(address, 443, _ok)

    with pytest.raises(httpx.ConnectError) as excinfo:
        await _get(url, GuardedNetworkBackend(_public_only))

    assert isinstance(excinfo.value.__cause__, AddressRefused)
    assert "not public" in str(excinfo.value)
    assert network.connections == []


async def test_refused_addresses_are_passed_over_for_an_allowed_one(network):
    network.name("api.example.com", "10.0.0.5", PUBLIC)
    network.serve("10.0.0.5", 443, _ok)
    network.serve(PUBLIC, 443, _ok)

    response = await _get("https://api.example.com/x", GuardedNetworkBackend(_public_only))

    assert response.status_code == 200
    assert network.connections == [(PUBLIC, 443)]


async def test_an_allowed_address_that_does_not_answer_falls_through_to_the_next(network):
    network.name("api.example.com", PUBLIC, OTHER_PUBLIC)
    network.serve(OTHER_PUBLIC, 443, _ok)

    response = await _get("https://api.example.com/x", GuardedNetworkBackend(_public_only))

    assert response.status_code == 200
    assert network.connections == [(PUBLIC, 443), (OTHER_PUBLIC, 443)]


async def test_an_address_that_never_answers_does_not_hold_up_the_next(network):
    network.name("api.example.com", PUBLIC, OTHER_PUBLIC)
    network.serve(OTHER_PUBLIC, 443, _ok)
    backend = GuardedNetworkBackend(_public_only, network=_Unanswered(network, PUBLIC))

    # Tried one after the other, the first address would use up the whole
    # timeout; the next one is tried a quarter of a second in instead.
    response = await _get("https://api.example.com/x", backend, timeout=5.0)

    assert response.status_code == 200
    assert [str(address) for address in backend.connected] == [OTHER_PUBLIC]


async def test_the_refusal_names_every_address_it_refused(network):
    network.name("intranet.example.com", "10.0.0.5", "fd00::5")

    with pytest.raises(httpx.ConnectError) as excinfo:
        await _get("https://intranet.example.com/x", GuardedNetworkBackend(_public_only))

    message = str(excinfo.value.__cause__)
    assert message.startswith("connection to intranet.example.com refused: ")
    assert "10.0.0.5 is not public" in message
    assert "fd00::5 is not public" in message


async def test_a_name_that_does_not_resolve_cannot_be_connected_to(network):
    with pytest.raises(httpx.ConnectError):
        await _get("https://nowhere.example.com/x", GuardedNetworkBackend(_public_only))

    assert network.connections == []


async def test_an_ip_literal_is_not_looked_up():
    async def resolver(host: str, port: int) -> list[IPAddress]:
        raise AssertionError("an IP literal must not be resolved")

    network = StubNetwork()
    network.serve(PUBLIC, 8443, _ok)
    backend = GuardedNetworkBackend(_public_only, resolver=resolver, network=_Direct(network))

    response = await _get(f"https://{PUBLIC}:8443/x", backend)

    assert response.status_code == 200
    assert network.connections == [(PUBLIC, 8443)]


async def test_a_slow_lookup_is_a_connect_timeout():
    async def resolver(host: str, port: int) -> list[IPAddress]:
        await asyncio.sleep(5)
        return []

    backend = GuardedNetworkBackend(_public_only, resolver=resolver)

    with pytest.raises(httpx.ConnectTimeout):
        await _get("https://slow.example.com/x", backend, timeout=0.05)


async def test_a_proxy_from_the_environment_is_not_used(network, monkeypatch):
    network.name("api.example.com", PUBLIC)
    network.name("proxy.example.com", OTHER_PUBLIC)
    network.serve(PUBLIC, 443, _ok)
    network.serve(OTHER_PUBLIC, 3128, _ok)
    for variable in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(variable, "http://proxy.example.com:3128")

    # Even a client that would honour the environment does not reach the proxy.
    response = await _get(
        "https://api.example.com/x", GuardedNetworkBackend(_public_only), trust_env=True
    )

    assert response.status_code == 200
    assert network.connections == [(PUBLIC, 443)]


async def test_a_unix_socket_is_refused():
    backend = GuardedNetworkBackend(_public_only)

    with pytest.raises(httpcore.ConnectError):
        await backend.connect_unix_socket("/run/docker.sock")


async def test_tls_trusts_what_httpx_trusts_the_bundle_ssl_cert_file_names(
    network, monkeypatch, tmp_path
):
    # How a server whose certificate a private authority issued is trusted.
    bundle = tmp_path / "private-authority.pem"
    bundle.write_bytes(_authority_certificate("Private Test Authority"))
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    network.name("api.example.com", PUBLIC)
    network.serve(PUBLIC, 443, _ok)

    await _get("https://api.example.com/x", GuardedNetworkBackend(_public_only))

    [context] = network.tls_contexts
    trusted = [dict(field[0] for field in ca["subject"]) for ca in context.get_ca_certs()]
    assert trusted == [{"commonName": "Private Test Authority"}]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname


def test_the_transport_is_refused_rather_than_built_unguarded(monkeypatch):
    # A later httpx that keeps its connection pool elsewhere would bypass the guard.
    def without_pool(self, **kwargs):
        self._transport = object()

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "__init__", without_pool)

    with pytest.raises(TypeError):
        GuardedTransport(GuardedNetworkBackend(_public_only))


class _Direct(httpcore.AsyncNetworkBackend):
    """The stub network, connected to without patching httpcore."""

    def __init__(self, network: StubNetwork) -> None:
        self._network = network

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return self._network.connect(host, port)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _Unanswered(_Direct):
    """The stub network, where a connection to *silent* is never answered."""

    def __init__(self, network: StubNetwork, silent: str) -> None:
        super().__init__(network)
        self._silent = silent

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if host == self._silent:
            # A host that drops every packet: only cancellation ends the wait.
            await asyncio.Event().wait()
        return self._network.connect(host, port)


def _authority_certificate(common_name: str) -> bytes:
    """A self-signed certificate authority, in PEM."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)
