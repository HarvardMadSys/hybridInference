"""Where an administrator may point the gateway: anywhere but cloud metadata, by default.

Admins are trusted to name any upstream: a self-hosted engine (vLLM, SGLang)
on the LAN or on loopback is the ordinary case. What no setting allows is a
cloud instance metadata endpoint (:mod:`serving.utils.metadata_addresses`): no
inference upstream lives there, and it hands out the host's own credentials.

A deployment that keeps its gateway apart from its own network can also take
private and loopback addresses away from the admin console with
``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0``. Then a Base URL an admin saves or
probes, and the model queue status address, must reach a public unicast
address (:func:`serving.utils.ip_classification.is_public_unicast`), checked
when the URL is validated and again for every socket the probe opens, which is
the check that holds when the name later resolves elsewhere.

The switch governs what the console accepts and probes, and every connection
single sign-on opens to an identity provider (:mod:`serving.auth.oidc`), which
also keeps the endpoints of an issuer on a public address off private ones
whatever the switch says. Inference traffic to a saved route keeps the
metadata-only connect-time guard (``serving.http``), and a saved route is built
from its row at start and in the routing refresh without the switch's check
(``rebuilt`` in ``provider_routes._validate_base_url``): routes that were saved
before the switch was turned off, and the gateway's own local engines, keep
working. An administrator who brings a route back is checked as for a new
route: restoring a deleted route, or a configuration backup that adds,
brings back or moves a route off its saved row, is refused for a private
address. Re-enabling a disabled route builds nothing and is not checked.
Contain the gateway's egress at the network layer as well when that matters.
"""

from __future__ import annotations

import errno
import socket
from typing import Any, Literal
from urllib.parse import urlsplit

import aiohttp

from serving.config.app_config import config_value
from serving.http import read_at_most
from serving.utils.ip_classification import IPAddress, is_public_unicast
from serving.utils.metadata_addresses import is_metadata_address

#: The switch: on (the default) admins may name private and loopback upstreams.
ALLOW_PRIVATE_KEY = "ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS"

_OFF_VALUES = frozenset({"0", "false", "no", "off"})
_DEFAULT_PORTS = {"http": 80, "https": 443}

Refusal = Literal["invalid", "metadata", "private"]
#: Scheme, normalized host and explicit port of an http(s) address.
HttpOrigin = tuple[str, str, int]


class AdminUpstreamRequestError(Exception):
    """A guarded HTTP request to an admin-configured upstream did not complete."""


class AdminUpstreamAddressError(AdminUpstreamRequestError):
    """The configured upstream address is not a valid http or https URL."""


class AdminUpstreamTimeoutError(AdminUpstreamRequestError):
    """The admin-configured upstream did not answer before the timeout."""


class AdminUpstreamConnectError(AdminUpstreamRequestError):
    """The admin-configured upstream could not be reached."""


def http_origin(url: str | None) -> HttpOrigin | None:
    """Return ``(scheme, host, port)`` for an http(s) *url*, or None for anything else.

    Trailing dots on the hostname are stripped and the scheme/host are
    lowercased; default ports (80 for ``http``, 443 for ``https``) are filled
    in so two spellings of the same origin compare equal.
    """
    if not url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    return scheme, parts.hostname.rstrip(".").lower(), port or _DEFAULT_PORTS[scheme]


def private_upstreams_allowed() -> bool:
    """Whether an admin-configured upstream may be a private or loopback address.

    Anything but an explicit off value (``0``, ``false``, ``no``, ``off``) keeps
    the default: a typo must not silently change which upstreams work.
    """
    raw = (config_value(ALLOW_PRIVATE_KEY, "1") or "").strip().lower()
    return raw not in _OFF_VALUES


def upstream_refusal(address: str | IPAddress) -> Refusal | None:
    """Why an admin-configured upstream may not connect to *address*, or None."""
    try:
        if is_metadata_address(address):
            return "metadata"
    except ValueError:
        return "invalid"
    if not private_upstreams_allowed() and not is_public_unicast(address):
        return "private"
    return None


def admin_upstream_socket(addr_info: tuple[Any, ...]) -> socket.socket:
    """An aiohttp ``socket_factory`` for requests to an admin-configured upstream.

    Refuses a metadata address always, and a private or loopback one while
    :func:`private_upstreams_allowed` is off. The refusal is an ``OSError``, so
    aiohttp reports it as the ``ClientConnectorError`` of an unreachable host.
    """
    family, type_, proto, _, sockaddr = addr_info
    refusal = upstream_refusal(str(sockaddr[0]))
    if refusal is not None:
        what = "cloud metadata" if refusal == "metadata" else "non-public"
        raise OSError(errno.EACCES, f"connection to {what} address {sockaddr[0]} refused")
    return socket.socket(family=family, type=type_, proto=proto)


async def request_admin_upstream(
    method: str,
    url: str,
    *,
    api_key: str = "",
    json_body: dict[str, Any] | None = None,
    timeout_seconds: float,
    max_bytes: int,
) -> tuple[int, bytes]:
    """Send one bounded, non-redirecting JSON request to an admin-configured upstream.

    Validates *url* as an http(s) address with a host, binds sockets through
    :func:`admin_upstream_socket`, disables redirects so bearer keys are never
    forwarded elsewhere, and reads at most ``max_bytes + 1`` bytes via
    :func:`serving.http.read_at_most`.

    Raises:
        AdminUpstreamAddressError: *url* is not a valid http(s) address.
        AdminUpstreamTimeoutError: The request timed out.
        AdminUpstreamConnectError: The upstream could not be reached.
    """
    if http_origin(url) is None:
        raise AdminUpstreamAddressError(url)
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
                connector=aiohttp.TCPConnector(socket_factory=admin_upstream_socket),
            ) as session,
            # A redirect would carry the key to wherever it points.
            session.request(
                method, url, headers=headers, json=json_body, allow_redirects=False
            ) as response,
        ):
            payload = await read_at_most(response, max_bytes)
            return response.status, payload
    except TimeoutError:
        raise AdminUpstreamTimeoutError from None
    except aiohttp.ClientError as exc:
        raise AdminUpstreamConnectError(str(exc)) from None
