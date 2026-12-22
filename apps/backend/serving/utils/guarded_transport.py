"""An httpx transport that checks the address of every connection it opens.

aiohttp hands each address it is about to connect to a ``socket_factory``,
which may refuse it (:func:`serving.utils.admin_upstreams.admin_upstream_socket`,
:func:`serving.utils.metadata_addresses.refuse_metadata_socket`). httpx has no
such hook, but the httpcore pool under it takes a network backend, and
:class:`GuardedNetworkBackend` does the same job there: it resolves the host
itself, puts every address the name resolves to to a policy, and connects only
to an address the policy allows, by that address. httpcore still hands the name
from the URL to the TLS handshake, so the certificate is checked against the
name, not the address.

A check on the URL before the request would not hold: a name is resolved again
for every connection, so one that pointed at a public host when it was checked
can point at loopback when the request connects. Nor does a client given
:class:`GuardedTransport` use the proxies the environment names
(``HTTP_PROXY``, ``HTTPS_PROXY``; httpx mounts those only for a transport it
builds itself): through a proxy, the only address the check would see is the
proxy's.
"""

from __future__ import annotations

import socket
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

import anyio
import httpcore
import httpx

from serving.utils.ip_classification import IPAddress, parse_ip

if TYPE_CHECKING:
    import ssl

#: Why a connection to an address is refused, or None when it is allowed.
Policy = Callable[[IPAddress], str | None]
#: The addresses a host name resolves to, in the order to try them.
Resolver = Callable[[str, int], Awaitable[list[IPAddress]]]

#: How long an attempt may go unanswered before the next address is tried
#: beside it (Happy Eyeballs, RFC 8305): anyio's delay, which this client had
#: while anyio resolved names for it, so an address that drops every packet
#: costs a quarter of a second rather than the whole connect timeout.
HAPPY_EYEBALLS_DELAY = 0.25


class AddressRefused(httpcore.ConnectError):
    """Every address the host resolves to is one the policy refuses.

    A ``ConnectError``, so httpx reports it as the ``httpx.ConnectError`` of an
    unreachable host, with this exception as that error's ``__cause__``.
    """


async def resolve(host: str, port: int) -> list[IPAddress]:
    """Return the addresses the name *host* resolves to, in the resolver's order."""
    addresses: list[IPAddress] = []
    for *_, sockaddr in await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        try:
            address = parse_ip(str(sockaddr[0]))
        except ValueError:
            continue
        if address not in addresses:
            addresses.append(address)
    return addresses


class GuardedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Opens a TCP connection only to an address *policy* allows.

    A host name is resolved here (an IP literal is its own address) and every
    address it resolves to is put to the policy. The allowed ones are tried in
    order, each by its literal, the next one once the attempt before it has
    failed or gone unanswered for :data:`HAPPY_EYEBALLS_DELAY`, and the first
    to answer is used. ``connected`` lists the addresses connections were
    opened to. *network* and *resolver* stand in for the real ones in tests.
    """

    def __init__(
        self,
        policy: Policy,
        *,
        network: httpcore.AsyncNetworkBackend | None = None,
        resolver: Resolver | None = None,
    ) -> None:
        self._policy = policy
        self._network = network if network is not None else httpcore.AnyIOBackend()
        self._resolve = resolver if resolver is not None else resolve
        self.connected: list[IPAddress] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        """Connect to the first address of *host* the policy allows that answers.

        *timeout* bounds the lookup and every attempt together.

        Raises:
            AddressRefused: The policy refuses every address *host* resolves to.
            httpcore.ConnectError: The name does not resolve, or no allowed
                address answers.
            httpcore.ConnectTimeout: *timeout* passed.
        """
        try:
            with anyio.fail_after(timeout):
                return await self._connect(host, port, timeout, local_address, socket_options)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"connecting to {host} timed out") from exc

    async def _connect(
        self,
        host: str,
        port: int,
        timeout: float | None,
        local_address: str | None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            addresses = [parse_ip(host)]
        except ValueError:
            try:
                addresses = await self._resolve(host, port)
            except OSError as exc:
                raise httpcore.ConnectError(f"{host} does not resolve") from exc
        allowed: list[IPAddress] = []
        refused: list[str] = []
        for address in addresses:
            reason = self._policy(address)
            if reason is None:
                allowed.append(address)
            else:
                refused.append(f"{address} is {reason}")
        if not allowed:
            if refused:
                raise AddressRefused(f"connection to {host} refused: {'; '.join(refused)}")
            raise httpcore.ConnectError(f"{host} resolves to no address")
        address, stream = await self._first_to_answer(
            allowed, port, timeout, local_address, socket_options
        )
        self.connected.append(address)
        return stream

    async def _first_to_answer(
        self,
        addresses: list[IPAddress],
        port: int,
        timeout: float | None,
        local_address: str | None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None,
    ) -> tuple[IPAddress, httpcore.AsyncNetworkStream]:
        """Connect to whichever of *addresses* answers first, as anyio does for a name."""
        answered: list[tuple[IPAddress, httpcore.AsyncNetworkStream]] = []
        failures: list[httpcore.ConnectError | httpcore.ConnectTimeout] = []

        async def attempt(address: IPAddress, finished: anyio.Event) -> None:
            try:
                stream = await self._network.connect_tcp(
                    str(address),
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failures.append(exc)
            else:
                if answered:
                    # Another address answered first.
                    await stream.aclose()
                else:
                    answered.append((address, stream))
                    attempts.cancel_scope.cancel()
            finally:
                finished.set()

        async with anyio.create_task_group() as attempts:
            for address in addresses:
                finished = anyio.Event()
                attempts.start_soon(attempt, address, finished)
                with anyio.move_on_after(HAPPY_EYEBALLS_DELAY):
                    await finished.wait()
        if not answered:
            raise failures[-1]
        return answered[0]

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        """Refuse: a Unix socket has no address to check."""
        raise httpcore.ConnectError("a Unix socket is not connected through the address guard")

    async def sleep(self, seconds: float) -> None:
        """Wait, as the network underneath does."""
        await self._network.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """An httpx transport whose every connection goes through *backend*.

    TLS trusts what *verify* trusts; by default what httpx itself trusts: the
    bundle ``SSL_CERT_FILE`` or the directory ``SSL_CERT_DIR`` names (how a
    server whose certificate a private authority issued is trusted), otherwise
    certifi's public authorities.
    """

    def __init__(
        self, backend: GuardedNetworkBackend, *, verify: ssl.SSLContext | None = None
    ) -> None:
        ssl_context = httpx.create_ssl_context() if verify is None else verify
        super().__init__(verify=ssl_context)
        # httpx takes no network backend, but the httpcore pool it sends through
        # does. A later httpx that keeps its pool elsewhere would leave this
        # transport unguarded, so it is refused instead.
        if not isinstance(getattr(self, "_pool", None), httpcore.AsyncConnectionPool):
            raise TypeError("httpx.AsyncHTTPTransport keeps no httpcore pool to guard")
        self._pool = httpcore.AsyncConnectionPool(ssl_context=ssl_context, network_backend=backend)
