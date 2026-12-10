"""Refuse a state-changing ``/auth`` request that a page of another origin sent.

The routes under ``/auth`` act on the browser's session cookie: they sign in
and out, refresh, switch and remove accounts, and start and finish single
sign-on and two-factor setup. The cookie is ``SameSite=Lax``, which keeps it off
a cross-site ``POST``, but a site is a registrable domain: every other host of
it (a staging deployment, a documentation host) is the same site, and so, to
most browsers, is a page served over plain HTTP on the console's own name. The
browser sends the cookie with the requests their pages make, and a form or a
``no-cors`` fetch needs no CORS permission. Such a page could sign the browser
out of every account, switch it to another, or sign it in to an account of the
page's choosing.

So an unsafe request under ``/auth`` (any method but ``GET``, ``HEAD`` and
``OPTIONS``) must come from the console. The browser says where a request came
from in two headers that no page can set, and the console's relay passes both
on unchanged (``apps/frontend/src/lib/server/gatewayProxy.ts``):

* ``Sec-Fetch-Site``, which every current browser sends over HTTPS and to
  ``localhost``. ``same-origin`` (the console's own page) and ``none`` (the
  user, typing an address) pass. Any other value passes only with an
  ``Origin`` the deployment trusts: a console that calls the gateway on
  another host of the site sends ``same-site``.
* ``Origin``, which a browser sends with every cross-origin request and with
  a same-origin ``POST``. Without ``Sec-Fetch-Site`` (an older browser, or
  plain HTTP), the request passes with a trusted origin, or one on the host
  it was sent to (``X-Forwarded-Host``, else ``Host``), over HTTPS when
  ``COOKIE_SECURE`` says the console is served so. ``Origin: null``, which a
  sandboxed frame, a ``file:`` page or a redirect from another site sends, is
  never trusted.

A request that carries neither header came from no browser page (a server, a
script, ``curl``) and passes. The trusted origins are those of
``FRONTEND_URL``, ``BASE_URL`` and ``CORS_ALLOWED_ORIGINS``, read on each
request; ``*`` trusts nothing here.

What the guard cannot tell apart is a page of the console's own origin. The
apps the console relays there (``/agents``, ``/pgadmin``) serve such pages, so
a request one of them makes to ``/auth`` is ``same-origin`` and passes: a page
they serve is trusted as the console's own. And the guard covers ``/auth``
alone; those apps rely on their own protection against requests from other
pages.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from serving.config.settings import get_settings
from serving.utils.logging import get_logger

logger = get_logger(__name__)

#: One label of a host name as a browser sends it in ``Host``: ASCII letters,
#: digits, hyphens and underscores, at most 63 of them (an international name
#: arrives in punycode). ``urlsplit`` has already lower-cased it.
_HOST_LABEL = re.compile(r"[a-z0-9_-]{1,63}")

#: The longest host name DNS allows, without its trailing dot.
_MAX_HOST_NAME = 253

#: Methods for which no route under ``/auth`` changes anything; the guard leaves
#: them alone, the single sign-on callback, a navigation from the provider, included.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: ``Sec-Fetch-Site`` values that no other origin's page can cause.
_OWN_INITIATORS = frozenset({"same-origin", "none"})

_DEFAULT_PORTS = {"http": 80, "https": 443}

#: The ``error.type`` of the refusal.
CROSS_ORIGIN_REQUEST = "cross_origin_request"


def _origin(url: str) -> tuple[str, str, int] | None:
    """The scheme, host and port of *url*, as a browser serializes an origin; None if none."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    return scheme, parts.hostname, port or _DEFAULT_PORTS[scheme]


def trusted_origins() -> set[tuple[str, str, int]]:
    """The origins of the console and the gateway, as the settings name them now."""
    settings = get_settings()
    configured = [settings.frontend_url, settings.base_url, *settings.cors_allowed_origins]
    return {origin for url in configured if url and (origin := _origin(url)) is not None}


def _is_host_name(hostname: str) -> bool:
    """Whether *hostname* is an address, or a name a browser could have put in ``Host``."""
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        return True
    name = hostname.removesuffix(".")
    return 0 < len(name) <= _MAX_HOST_NAME and all(
        _HOST_LABEL.fullmatch(label) for label in name.split(".")
    )


def addressed_authority(request: Request) -> tuple[str, int | None] | None:
    """The host name, lower-cased, and the port the browser sent *request* to; None if unknown.

    The first ``X-Forwarded-Host``, as the console's relay sets it, else
    ``Host``: one host, however many the headers list. A page cannot choose
    either: ``Host`` is the browser's, and a cross-origin page cannot add
    ``X-Forwarded-Host`` without the CORS permission it lacks. Any other
    client can send what it likes, so a value no browser sends, a name longer
    than DNS allows or with a character no host name has, counts as none.
    """
    forwarded = request.headers.get("x-forwarded-host")
    value = (forwarded.split(",")[0] if forwarded else request.headers.get("host") or "").strip()
    try:
        parts = urlsplit(f"//{value}")
        port = parts.port
    except ValueError:
        return None
    # Nothing but host and port: no user, path, query or fragment.
    if parts.netloc != value or "@" in value:
        return None
    if not parts.hostname or not _is_host_name(parts.hostname):
        return None
    return parts.hostname, port


def _addressed_origin(request: Request, scheme: str) -> tuple[str, str, int] | None:
    """The origin the browser sent the request to, its scheme *scheme* unless known.

    The host is :func:`addressed_authority`'s. The scheme is HTTPS where
    ``COOKIE_SECURE`` says the console is served over it: a page on the same
    name over plain HTTP is another origin, and anyone on the network path can
    write one.
    """
    if get_settings().cookie_secure:
        scheme = "https"
    authority = addressed_authority(request)
    if authority is None:
        return None
    hostname, port = authority
    return scheme, hostname, port or _DEFAULT_PORTS[scheme]


def from_the_console(request: Request) -> bool:
    """Whether an unsafe request came from the console, or from no browser page.

    See the module docstring for the rule.
    """
    fetch_site = request.headers.get("sec-fetch-site")
    origin_header = request.headers.get("origin")
    if fetch_site is not None and fetch_site.strip().lower() in _OWN_INITIATORS:
        return True
    if origin_header is None:
        # Sec-Fetch-Site says another origin's page sent it, and nothing says
        # which; without either header, no browser page did.
        return fetch_site is None
    origin = _origin(origin_header)
    if origin is None:
        # "null", or nothing a browser would send.
        return False
    if origin in trusted_origins():
        return True
    if fetch_site is not None:
        return False
    return _addressed_origin(request, origin[0]) == origin


async def require_console_origin(request: Request) -> None:
    """Refuse an unsafe request a page of another origin sent, before it changes anything.

    A router dependency of every router under ``/auth``.

    Raises:
        HTTPException: 403 when the request is unsafe and did not come from the
            console.
    """
    if request.method in SAFE_METHODS or from_the_console(request):
        return
    logger.warning(
        "Refused a %s %s sent by a page of another origin (Origin %r, Sec-Fetch-Site %r)",
        request.method,
        request.url.path,
        (request.headers.get("origin") or "")[:200],
        (request.headers.get("sec-fetch-site") or "")[:40],
    )
    raise HTTPException(
        status_code=403,
        detail={
            "error": {
                "type": CROSS_ORIGIN_REQUEST,
                "message": "This request did not come from the console. "
                "Sign in, and change your session, from the console itself.",
                "code": 403,
            }
        },
    )
