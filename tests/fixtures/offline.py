"""A test run stays on this machine.

``install()``, which ``tests/conftest.py`` calls before any test module is
imported, makes a connection to another host, or a lookup of its name, fail at
once with an error that names the host. Loopback, UNIX sockets and the test
database (``TEST_DB_HOST``) stay in reach, a test marked ``external`` may reach
anything, and tiktoken may download its file, which it does on first use if the
machine has none. A program that a test starts is not held back.
"""

from __future__ import annotations

import contextlib
import errno
import ipaddress
import os
import socket
import threading
from typing import TYPE_CHECKING, Any

from tiktoken import load as tiktoken_load

from tests.fixtures import postgres

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

#: How many have lifted the rule at the moment. Before ``install()`` it counts as lifted once.
_lifts = 1
_lifts_lock = threading.Lock()
_in_reach = {"", "localhost"}
_proxies: dict[str, str] = {}
_getaddrinfo = socket.getaddrinfo


def install() -> None:
    """Block what would leave this machine, for the rest of the process."""
    global _lifts
    # A setting that cannot be used ends the run in ``pytest_sessionstart``.
    if postgres.database_configured():
        with contextlib.suppress(postgres.TestDatabaseConfigError, OSError):
            database = postgres.target().host
            _in_reach.add(database)
            _in_reach.update(info[4][0] for info in socket.getaddrinfo(database, None))
    # A proxy may listen on loopback, and would carry a request out from there.
    for name in [n for n in os.environ if n.lower() in ("http_proxy", "https_proxy", "all_proxy")]:
        _proxies[name] = os.environ.pop(name)
    for name in ("connect", "connect_ex", "sendto"):
        setattr(socket.socket, name, _guarded_connection(getattr(socket.socket, name)))
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        setattr(socket, name, _guarded_lookup(getattr(socket, name)))
    tiktoken_load.read_file = lifted()(tiktoken_load.read_file)
    _lifts = 0


@contextlib.contextmanager
def lifted() -> Iterator[None]:
    """Let this process reach the network, through its proxy if it has one."""
    global _lifts
    # Counted: tiktoken may load in a thread, beside a test marked external.
    with _lifts_lock:
        _lifts += 1
        os.environ.update(_proxies)
    try:
        yield
    finally:
        with _lifts_lock:
            _lifts -= 1
            if not _lifts:
                for name in _proxies:
                    os.environ.pop(name, None)


def stays_here(host: str | bytes | None) -> bool:
    """Whether *host*, a name or an address, is this machine or the test database."""
    if _text(host) in _in_reach:
        return True
    address = _address(host)
    return address is not None and ipaddress.ip_address(address).is_loopback


def _address(host: str | bytes | None) -> str | None:
    """*host* as an address, however it is spelled, or ``None`` for a name. Asks nobody."""
    try:
        return _getaddrinfo(host, None, flags=socket.AI_NUMERICHOST)[0][4][0]
    except socket.gaierror:
        return None


def _text(host: str | bytes | None) -> str:
    return host.decode() if isinstance(host, bytes) else host or ""


def _guarded_connection(real: Callable[..., Any]) -> Callable[..., Any]:
    def connection(sock: socket.socket, *args: Any) -> Any:
        if not _lifts and sock.family in (socket.AF_INET, socket.AF_INET6):
            host, port = args[-1][:2]
            if not stays_here(host):
                raise OSError(errno.ENETUNREACH, _blocked(f"connection to {host}:{port}"))
        return real(sock, *args)

    return connection


def _guarded_lookup(real: Callable[..., Any]) -> Callable[..., Any]:
    # The others answer for an address without asking anybody.
    asks_for_a_name = real is socket.gethostbyaddr

    def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not _lifts and not stays_here(host) and (asks_for_a_name or _address(host) is None):
            raise socket.gaierror(socket.EAI_AGAIN, _blocked(f"lookup of {_text(host)}"))
        return real(host, *args, **kwargs)

    return lookup


def _blocked(what: str) -> str:
    return (
        f"{what} blocked: tests stay on this machine (tests/fixtures/offline.py). "
        "Stand in for the upstream, or mark the test external"
    )
