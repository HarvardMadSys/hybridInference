"""The browser cookies the gateway sets, and how it reads them back.

A browser keeps one cookie per name, domain and path, and sends every copy
whose domain and path match a request. Others can add copies under the
console's names: another host of the same site (a staging deployment, a
documentation host) can set a cookie for the whole site (``Domain=<site>``),
and an on-path attacker answering a plain-http request can set a host-only
one. The browser then sends those with the console's own requests, beside the
console's own copy or in its place, and Starlette's ``request.cookies`` keeps
whichever copy came last.

Two defences, used together:

* **Prefixes.** A browser accepts a ``__Host-`` cookie only from a secure
  origin, marked ``Secure``, with ``Path=/`` and no ``Domain``: no other host
  and no plain-http answer can set one. ``__Secure-`` asks only for a secure
  origin and ``Secure``, so every host under the cookie's domain can still set
  it. Browsers match both prefixes without regard to case. The gateway gives
  the session cookie and single sign-on's the strongest prefix the deployment
  allows (:func:`gateway_cookie_scope`, :func:`session_cookie_name`), whatever
  ``REFRESH_TOKEN_COOKIE_NAME`` says, and reads a name as a browser does
  (:func:`cookie_values`), so that a name with no prefix to the browser
  cannot pass for one.
* **Never choose between copies.** :func:`only_cookie` returns a cookie the
  request carries exactly once, and nothing when it carries more, and
  :func:`expire_every_copy` expires each copy the gateway can name.

The second defence is what is left where the first cannot apply: a cookie
shared through ``COOKIE_DOMAIN``, a deployment served over plain http, and the
device cookie, which lives on ``/auth``. It notices a copy beside the browser's
own, never one in its place: a browser that holds no copy of its own sends the
other host's alone, and nothing tells it apart.

Whatever a request carries, and whoever sends it, what its copies make the
gateway do is bounded: at most :data:`MAX_COPIES` of them are acted on, and at
most ``(MAX_HOST_LABELS + 1) * MAX_PATHS`` deletions are sent for one cookie.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from starlette.requests import cookie_parser

from serving.auth.request_origin import addressed_authority
from serving.config.settings import get_settings

if TYPE_CHECKING:
    from fastapi import Request, Response

HOST_PREFIX = "__Host-"
SECURE_PREFIX = "__Secure-"

#: The most copies of one cookie the gateway acts on, each costing a lookup or
#: a deletion. A browser sends one copy per domain and path that match, a few
#: at most; a request can carry hundreds.
MAX_COPIES = 8

#: The most labels a host name can have for the domains above it to be
#: expired. No console is served on a deeper name, and a client that is no
#: browser can name any host it likes: a deeper one adds no domain.
MAX_HOST_LABELS = 8

#: The most paths above a request's path that are expired, shortest first. The
#: deepest route that expires copies, ``/auth/sso/<provider>/callback``, has
#: eight.
MAX_PATHS = 8

#: The longest cookie path that is expired. The console's own requests have
#: short paths, and a copy only a longer one would carry reaches none of them.
MAX_PATH_LENGTH = 200

#: What a browser trims from either end of a cookie's name before it reads the
#: prefix (RFC 6265bis, section 5.6): spaces and tabs, nothing else.
_NAME_PADDING = " \t"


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
    r"""Return every value the request carries for cookie *name*, in the order sent.

    Unquoted as ``request.cookies`` unquotes them (Starlette's
    ``cookie_parser``), from every ``Cookie`` header the request has.
    ``request.cookies`` reads only the first, and a browser sends one, but a
    copy in a second header is a copy all the same.

    A cookie's name is read as a browser reads it, with spaces and tabs
    trimmed from either end and nothing else (:data:`_NAME_PADDING`).
    ``cookie_parser`` trims whatever Python counts as whitespace, such as a
    no-break space (``\xa0``) or a next-line character (``\x85``). It
    reads the cookie a browser calls ``\xa0__Host-refresh_token`` as
    ``__Host-refresh_token``, yet that name has no prefix to the browser, so
    any host of the site can set it.
    """
    values: list[str] = []
    for header in request.headers.getlist("cookie"):
        for chunk in header.split(";"):
            key, separator, _ = chunk.partition("=")
            if separator and key.strip(_NAME_PADDING) == name:
                values.extend(cookie_parser(chunk).values())
    return values


def copies_to_act_on(request: Request, name: str) -> list[str]:
    """The distinct values of cookie *name* that the gateway acts on: the last :data:`MAX_COPIES`.

    The last, because a browser lists a copy on a longer path before one on a
    shorter path: however many copies another host adds on longer paths than
    the gateway's own, they come before it. Only a few can come after it, on
    the same path or a shorter one, one for each domain its host lies in.
    """
    return list(dict.fromkeys(cookie_values(request, name)))[-MAX_COPIES:]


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
    """The scope of one of the gateway's own cookies: the session cookie, single sign-on's.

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


def cookie_stem() -> str:
    """``REFRESH_TOKEN_COOKIE_NAME`` without a prefix, the stem of each of the gateway's names."""
    return unprefixed(get_settings().refresh_token_cookie_name)


def session_cookie_name() -> str:
    """The session cookie's name: :func:`cookie_stem` with the prefix the deployment allows.

    ``__Host-refresh_token`` by default, behind HTTPS without ``COOKIE_DOMAIN``,
    which no other host can set; ``__Secure-refresh_token`` with
    ``COOKIE_DOMAIN``; ``refresh_token`` over plain http. The prefix is the
    gateway's to choose, not the setting's: Compose passes ``refresh_token`` to
    the console and the gateway alike, and that must not keep in force a name
    any host can set.
    """
    return gateway_cookie_scope("/").prefix + cookie_stem()


def legacy_session_cookie_names() -> list[str]:
    """Names the session cookie may have had before the gateway chose its prefix.

    ``REFRESH_TOKEN_COOKIE_NAME`` as written and its stem, without the name in
    use now. A browser can still hold the cookie under one of them from an
    earlier release. The gateway never reads it there: another host can set a
    cookie of that name.
    """
    current = session_cookie_name()
    written = get_settings().refresh_token_cookie_name
    return [name for name in dict.fromkeys((written, cookie_stem())) if name != current]


def _domains_above(host: str) -> list[str]:
    """*host* and every domain it lies in that has a dot.

    None for an address, which lies in no domain, and none for a name of more
    than :data:`MAX_HOST_LABELS` labels.
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return []
    labels = host.split(".")
    if len(labels) > MAX_HOST_LABELS:
        return []
    return [".".join(labels[i:]) for i in range(len(labels) - 1)]


def _is_cookie_path(path: str) -> bool:
    """Whether *path* can stand as it is in the ``Path`` attribute of a ``Set-Cookie`` header.

    Printable ASCII without ``;`` or ``,``. The path comes from the request,
    as Starlette decodes it, so the client chooses it: a ``;`` would end the
    attribute and add others of the client's choosing to the gateway's own
    header, a comma can split a header that something folded with another,
    and a control character or one beyond Latin-1 makes the response fail.
    A browser sends whitespace, control characters and anything beyond ASCII
    in a path percent-encoded, so none of its copies lies on a path that
    holds one of them decoded.
    """
    return all("!" <= char <= "~" and char not in ";," for char in path)


def _paths_above(path: str) -> list[str]:
    """The cookie paths a cookie sent with a request for *path* can have (RFC 6265 5.1.4).

    Shortest first, at most :data:`MAX_PATHS` of them and none longer than
    :data:`MAX_PATH_LENGTH`: no more of *path* is read, however long it is.
    Only those a ``Path`` attribute can carry as they are
    (:func:`_is_cookie_path`): ``/``, and each one above the first character
    of *path* that cannot stand there. The console's own requests have no
    such character, and a copy that only a path holding one would carry
    reaches none of them.
    """
    paths = ["/"]
    for index, char in enumerate(path[:MAX_PATH_LENGTH]):
        if char == "/" and index > 0:
            paths += [path[:index], path[: index + 1]]
    if len(path) <= MAX_PATH_LENGTH:
        paths.append(path)
    return [found for found in dict.fromkeys(paths) if _is_cookie_path(found)][:MAX_PATHS]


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
    one the gateway sets the cookie for. The host is the one the browser
    addressed (:func:`~serving.auth.request_origin.addressed_authority`),
    which a client that is no browser can name as it likes, so how many
    places that adds is bounded: a name of more than :data:`MAX_HOST_LABELS`
    labels, or none a browser would send, adds only the host-only copy, and
    only :data:`MAX_PATHS` paths are expired. The client chooses the path as
    well, and each path expired is written into a ``Set-Cookie`` header, so
    only paths that can stand there as they are are expired
    (:func:`_paths_above`). A ``__Host-`` cookie has only one place to be.

    What this cannot reach: a copy set ``Partitioned``, which only a
    ``Partitioned`` cookie replaces, and a nameless cookie whose value is
    *name*, ``=`` and a value, which a browser sends as though it had that
    name. A browser lets no other host set either under a ``__Host-`` name.
    """
    if prefix_of(name) == HOST_PREFIX:
        places: list[tuple[str | None, str]] = [(None, "/")]
    else:
        authority = addressed_authority(request)
        above = _domains_above(authority[0].rstrip(".")) if authority else []
        domains = list(dict.fromkeys([None, domain or None, *above]))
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
