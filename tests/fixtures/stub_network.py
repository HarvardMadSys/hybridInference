"""A network for httpx that never leaves the test process.

``StubNetwork.install(monkeypatch)`` stands in for the two things under every
httpx request: name resolution (``socket.getaddrinfo``) and the TCP connection
(``httpcore.AnyIOBackend.connect_tcp``, which httpx's own transport and
:mod:`serving.utils.guarded_transport` both connect through). It also clears
the proxy variables, so a client that honours them connects directly. Everything
above the connection is the code under test, any address guard included, so a
test sees which addresses a request was let through to.

A connection to an address the stub serves is answered by an ``httpx`` handler,
the kind ``httpx.MockTransport`` takes; a connection to any other address fails
as an unreachable host would. TLS is not spoken: a handshake only records the
name it was for and the context it was given.
"""

from __future__ import annotations

import inspect
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpcore
import httpx

if TYPE_CHECKING:
    import ssl

Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]

_PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


class StubNetwork:
    """Names, the addresses they resolve to, and what answers at each address."""

    def __init__(self) -> None:
        self.names: dict[str, list[str]] = {}
        self.servers: dict[tuple[str, int], Handler] = {}
        #: Every connection opened, as (address, port), in order.
        self.connections: list[tuple[str, int]] = []
        #: The name each TLS handshake was for, in order.
        self.tls_names: list[str | None] = []
        #: The TLS context each handshake was given, which says whom it trusts.
        self.tls_contexts: list[ssl.SSLContext] = []

    def name(self, host: str, *addresses: str) -> None:
        """Make *host* resolve to *addresses*, in that order."""
        self.names[host.rstrip(".").lower()] = [str(ipaddress.ip_address(a)) for a in addresses]

    def serve(self, address: str, port: int, handler: Handler) -> None:
        """Answer connections to *address*:*port* with *handler*."""
        self.servers[(str(ipaddress.ip_address(address)), port)] = handler

    def install(self, monkeypatch: Any) -> None:
        """Route resolution and connections through this network until the test ends."""
        network = self

        async def connect_tcp(
            backend, host, port, timeout=None, local_address=None, socket_options=None
        ):
            return network.connect(host, port)

        monkeypatch.setattr(socket, "getaddrinfo", self.getaddrinfo)
        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)
        for variable in _PROXY_VARIABLES:
            monkeypatch.delenv(variable, raising=False)

    def addresses(self, host: str) -> list[str]:
        """What *host* resolves to: an IP literal is itself, an unknown name nothing."""
        try:
            return [str(ipaddress.ip_address(host))]
        except ValueError:
            return list(self.names.get(host.rstrip(".").lower(), []))

    def getaddrinfo(self, host, port, family=0, type=0, proto=0, flags=0):
        """``socket.getaddrinfo`` over this network's names."""
        name = host.decode() if isinstance(host, bytes) else str(host)
        addresses = self.addresses(name)
        if not addresses:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        port = int(port or 0)
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
            for address in addresses
        ]

    def connect(self, host: str, port: int) -> httpcore.AsyncNetworkStream:
        """Open a connection to *host* (its first address, for a name) on *port*."""
        addresses = self.addresses(host)
        if not addresses:
            raise httpcore.ConnectError(f"{host} does not resolve")
        address = addresses[0]
        self.connections.append((address, port))
        handler = self.servers.get((address, port))
        if handler is None:
            raise httpcore.ConnectError(f"nothing answers at {address}:{port}")
        return _Connection(self, handler)


class _Connection(httpcore.AsyncNetworkStream):
    """One connection, which answers the request written to it with its server's handler."""

    def __init__(self, network: StubNetwork, handler: Handler) -> None:
        self._network = network
        self._handler = handler
        self._scheme = "http"
        self._written = b""
        self._unread: bytes | None = None

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._written += buffer

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._unread is None:
            self._unread = await self._answer()
        chunk, self._unread = self._unread[:max_bytes], self._unread[max_bytes:]
        return chunk

    async def aclose(self) -> None:
        return None

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self._network.tls_names.append(server_hostname)
        self._network.tls_contexts.append(ssl_context)
        self._scheme = "https"
        return self

    def get_extra_info(self, info: str) -> Any:
        return False if info == "is_readable" else None

    async def _answer(self) -> bytes:
        # httpcore writes the whole request before it reads the response.
        head, _, body = self._written.partition(b"\r\n\r\n")
        request_line, *lines = head.decode("latin-1").split("\r\n")
        method, target, _version = request_line.split(" ", 2)
        headers = [tuple(part.strip() for part in line.split(":", 1)) for line in lines]
        if target.startswith("/"):
            host = next(value for name, value in headers if name.lower() == "host")
            url = f"{self._scheme}://{host}{target}"
        else:
            # What a client sends a proxy: an absolute URL, or CONNECT host:port.
            url = target if "://" in target else f"{self._scheme}://{target}"
        request = httpx.Request(method, url, headers=headers, content=body)
        response = self._handler(request)
        if inspect.isawaitable(response):
            response = await response
        content = response.content
        status = [f"HTTP/1.1 {response.status_code} {response.reason_phrase}"]
        fields = [
            f"{name}: {value}"
            for name, value in response.headers.multi_items()
            if name.lower() not in ("content-length", "transfer-encoding", "connection")
        ]
        fields += [f"Content-Length: {len(content)}", "Connection: close"]
        return ("\r\n".join(status + fields) + "\r\n\r\n").encode("latin-1") + content
