"""The browser cookies the gateway sets, and how it reads them back.

A browser keeps one cookie per name, domain and path, and sends every copy
whose domain and path match a request. Others can add copies under the
console's names: another host of the same site (a staging deployment, a
documentation host) can set a cookie for the whole site (``Domain=<site>``),
and an on-path attacker answering a plain-http request can set a host-only
one. The browser then sends those with the console's own requests, and
Starlette's ``request.cookies`` keeps whichever copy came last.

Two defences, used together:

* **Prefixes.** A browser accepts a ``__Host-`` cookie only from a secure
  origin, marked ``Secure``, with ``Path=/`` and no ``Domain``: no other host
  and no plain-http answer can set one. ``__Secure-`` asks only for a secure
  origin and ``Secure``, so every host under the cookie's domain can still set
  it. Browsers match both prefixes without regard to case.
* **Never choose between copies.** :func:`only_cookie` returns a cookie the
  request carries exactly once, and nothing when it carries more.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from starlette.requests import cookie_parser

from serving.config.settings import get_settings

if TYPE_CHECKING:
    from fastapi import Request, Response

HOST_PREFIX = "__Host-"
SECURE_PREFIX = "__Secure-"


def prefix_of(name: str) -> str:
    """Return the prefix *name* carries, as a browser reads it, or ``""``."""
    lowered = name.lower()
    for prefix in (HOST_PREFIX, SECURE_PREFIX):
        if lowered.startswith(prefix.lower()):
            return prefix
    return ""


def unprefixed(name: str) -> str:
    """Return *name* without its ``__Host-`` or ``__Secure-`` prefix."""
    return name[len(prefix_of(name)) :]


def cookie_values(request: Request, name: str) -> list[str]:
    """Return every value the request carries for cookie *name*, in the order sent.

    Split and unquoted as ``request.cookies`` splits them (Starlette's
    ``cookie_parser``, over every ``Cookie`` header), so these are exactly the
    values it chose one of.
    """
    return [
        value
        for header in request.headers.getlist("cookie")
        for chunk in header.split(";")
        for key, value in cookie_parser(chunk).items()
        if key == name
    ]


def only_cookie(request: Request, name: str) -> str | None:
    """Return cookie *name* when the request carries it once; None when absent or repeated.

    A repeated name means a copy the gateway did not set, and which copy is
    the browser's own cannot be told, so neither is used.
    """
    values = cookie_values(request, name)
    return values[0] if len(values) == 1 else None


@dataclass(frozen=True)
class CookieScope:
    """Where one of the gateway's own cookies is kept, and the prefix of its name."""

    prefix: str
    path: str
    domain: str | None
    secure: bool


def gateway_cookie_scope(path: str) -> CookieScope:
    """The scope of a cookie the gateway sets for its own routes, such as single sign-on's.

    ``__Host-`` wherever the deployment allows it, that is with Secure cookies
    (``COOKIE_SECURE``) and no ``COOKIE_DOMAIN``. That prefix needs ``Path=/``,
    so *path* applies only otherwise. With ``COOKIE_DOMAIN``, ``__Secure-``:
    every host under that domain can then set the cookie. Over plain http
    (``COOKIE_SECURE`` off, a local run) a browser would accept neither
    prefix, so the name has none.
    """
    settings = get_settings()
    if not settings.cookie_secure:
        return CookieScope("", path, settings.cookie_domain or None, False)
    if settings.cookie_domain:
        return CookieScope(SECURE_PREFIX, path, settings.cookie_domain, True)
    return CookieScope(HOST_PREFIX, "/", None, True)


def _addressed_hosts(request: Request) -> set[str]:
    """The host names the browser may have addressed, without ports, lower-cased.

    ``X-Forwarded-Host`` as the console's relay sets it, and ``Host``. Neither
    needs trusting: a browser refuses a cookie for a domain its request's host
    is not in, so a wrong name only adds a ``Set-Cookie`` it drops.
    """
    hosts: set[str] = set()
    for header in ("x-forwarded-host", "host"):
        for value in (request.headers.get(header) or "").split(","):
            try:
                hostname = urlsplit(f"//{value.strip()}").hostname
            except ValueError:
                continue
            if hostname:
                hosts.add(hostname.rstrip("."))
    return hosts


def _domains_above(host: str) -> list[str]:
    """*host* and every domain it lies in that has a dot; none for an address."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return []
    labels = host.split(".")
    return [".".join(labels[i:]) for i in range(len(labels) - 1)]


def _paths_above(path: str) -> list[str]:
    """Every cookie path a cookie sent with a request for *path* can have (RFC 6265 5.1.4)."""
    paths = ["/"]
    for index, char in enumerate(path):
        if char == "/" and index > 0:
            paths += [path[:index], path[: index + 1]]
    paths.append(path)
    return list(dict.fromkeys(paths))


def expire_every_copy(
    request: Request,
    response: Response,
    name: str,
    *,
    domain: str | None,
    secure: bool,
    samesite: str,
) -> None:
    """Expire each copy of cookie *name* that can have reached this request.

    A copy that reached it was set for the request's host alone or for a
    domain that host lies in, with a path the request's path lies under, and
    a browser replaces a copy only with a cookie of the same name, domain and
    path. So each such domain and path is expired, along with *domain*, the
    one the gateway sets the cookie for, and no copy is left to stand in for
    the browser's own. A ``__Host-`` cookie has only one place to be.
    """
    if prefix_of(name) == HOST_PREFIX:
        places: list[tuple[str | None, str]] = [(None, "/")]
    else:
        above = (found for host in _addressed_hosts(request) for found in _domains_above(host))
        domains = list(dict.fromkeys([None, domain or None, *sorted(above)]))
        places = [(where, path) for path in _paths_above(request.url.path) for where in domains]
    for where, path in places:
        response.delete_cookie(
            key=name,
            path=path,
            domain=where,
            secure=secure or bool(prefix_of(name)),
            httponly=True,
            samesite=samesite,
        )
