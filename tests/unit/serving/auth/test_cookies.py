"""Reading the gateway's cookies back, and expiring every copy another host set."""

from __future__ import annotations

import pytest
from starlette.requests import Request
from starlette.responses import Response

from serving.auth.cookies import (
    HOST_PREFIX,
    MAX_COPIES,
    MAX_HOST_LABELS,
    MAX_PATH_LENGTH,
    MAX_PATHS,
    SECURE_PREFIX,
    CookieScope,
    cookie_stem,
    cookie_values,
    copies_to_act_on,
    expire_every_copy,
    gateway_cookie_scope,
    legacy_session_cookie_names,
    only_cookie,
    prefix_of,
    session_cookie_name,
    unprefixed,
)
from serving.config.settings import get_settings


def _request(*cookie_headers: str, path: str = "/auth/refresh", **headers: str) -> Request:
    raw = [(b"cookie", header.encode()) for header in cookie_headers]
    raw += [(name.replace("_", "-").encode(), value.encode()) for name, value in headers.items()]
    return Request({"type": "http", "method": "POST", "path": path, "headers": raw})


def _expired(response: Response) -> list[dict[str, str]]:
    """Each Set-Cookie of *response*, its attributes keyed in lower case."""
    found = []
    for header in response.headers.getlist("set-cookie"):
        pair, *attributes = header.split(";")
        cookie = {"name": pair.split("=", 1)[0]}
        for attribute in attributes:
            key, _, value = attribute.strip().partition("=")
            cookie[key.lower()] = value
        assert cookie["max-age"] == "0", header
        found.append(cookie)
    return found


@pytest.mark.parametrize(
    "name,prefix",
    [
        ("__Host-refresh_token", HOST_PREFIX),
        ("__host-refresh_token", HOST_PREFIX),
        ("__SECURE-refresh_token", SECURE_PREFIX),
        ("refresh_token", ""),
        ("_Host-refresh_token", ""),
    ],
)
def test_prefixes_are_read_as_a_browser_reads_them(name, prefix):
    assert prefix_of(name) == prefix
    assert unprefixed(name) == (name[len(prefix) :] if prefix else name)


def test_every_copy_is_read_in_the_order_sent():
    request = _request("a=1; session=one", 'session="two"; b=2')

    assert cookie_values(request, "session") == ["one", "two"]
    # The copy request.cookies would have chosen: the last.
    assert request.cookies["session"] == "two"
    assert cookie_values(request, "missing") == []


def test_a_repeated_cookie_is_not_chosen_between():
    assert only_cookie(_request("session=one"), "session") == "one"
    assert only_cookie(_request("other=one"), "session") is None
    assert only_cookie(_request("session=one; session=two"), "session") is None
    # Equal values too: one of them is still a copy the gateway did not set.
    assert only_cookie(_request("session=one", "session=one"), "session") is None


def _raw_request(cookie_header: bytes) -> Request:
    """A request whose ``Cookie`` header is *cookie_header*, byte for byte."""
    return Request(
        {"type": "http", "method": "POST", "path": "/", "headers": [(b"cookie", cookie_header)]}
    )


@pytest.mark.parametrize(
    "cookie_header",
    [
        b"\xa0__Host-refresh_token=planted",
        b"\x85__Host-refresh_token=planted",
        b"own=1;\xa0__Host-refresh_token=planted",
        b"__Host-refresh_token\xa0=planted",
        b"\x0b__Host-refresh_token=planted",
        b"\x1f__Host-refresh_token=planted",
    ],
)
def test_a_name_is_trimmed_only_as_a_browser_trims_it(cookie_header):
    """A browser trims spaces and tabs from a name, and reads the prefix after them.

    To a browser ``\\xa0__Host-refresh_token`` has no prefix, so any host of the
    site can set it. Starlette trims what Python counts as whitespace and reads
    it as the session cookie; the gateway must not.
    """
    request = _raw_request(cookie_header)

    assert request.cookies.get("__Host-refresh_token") == "planted"
    assert cookie_values(request, "__Host-refresh_token") == []
    assert only_cookie(request, "__Host-refresh_token") is None


def test_spaces_and_tabs_around_a_name_are_trimmed():
    request = _raw_request(b"a=1; \t__Host-refresh_token=own\t ;b=2")

    assert cookie_values(request, "__Host-refresh_token") == ["own"]
    assert cookie_values(request, "b") == ["2"]


def test_every_place_a_copy_can_lie_is_expired():
    request = _request(
        "session=one; session=two",
        path="/auth/sso/campus/callback",
        host="gateway:8000",
        x_forwarded_host="console.example.org:3001",
    )
    response = Response()

    expire_every_copy(
        request, response, "session", domain="example.org", secure=True, samesite="lax"
    )

    cookies = _expired(response)
    places = {(cookie.get("domain"), cookie["path"]) for cookie in cookies}
    domains = [None, "example.org", "console.example.org"]
    paths = [
        "/",
        "/auth",
        "/auth/",
        "/auth/sso",
        "/auth/sso/",
        "/auth/sso/campus",
        "/auth/sso/campus/",
        "/auth/sso/campus/callback",
    ]
    assert places == {(domain, path) for domain in domains for path in paths}
    assert len(cookies) == len(places)
    for cookie in cookies:
        assert cookie["name"] == "session"
        assert {"httponly", "secure"} <= cookie.keys()
        assert cookie["samesite"] == "lax"


def _places(
    request: Request, *, domain: str | None = "example.org"
) -> list[tuple[str | None, str]]:
    response = Response()
    expire_every_copy(request, response, "session", domain=domain, secure=True, samesite="lax")
    return [(cookie.get("domain"), cookie["path"]) for cookie in _expired(response)]


def test_only_the_first_forwarded_host_is_read():
    request = _request(
        "session=one; session=two",
        path="/auth",
        host="gateway:8000",
        x_forwarded_host="console.example.org, a.attacker.example, b.attacker.example",
    )

    assert {domain for domain, _ in _places(request)} == {
        None,
        "example.org",
        "console.example.org",
    }


@pytest.mark.parametrize(
    "host",
    [
        # Thousands of labels: the shape that once made 16 MB of Set-Cookie.
        ".".join(["a"] * 4000),
        # A name DNS allows, but deeper than any console's.
        ".".join(["a"] * (MAX_HOST_LABELS + 1)),
        # Nothing a browser would send.
        "console.example.org/x",
    ],
)
def test_a_host_no_console_has_adds_no_domain(host):
    request = _request("session=one; session=two", path="/auth/accounts", x_forwarded_host=host)

    assert _places(request) == [
        (domain, path)
        for path in ("/", "/auth", "/auth/", "/auth/accounts")
        for domain in (None, "example.org")
    ]


def test_only_the_shortest_paths_of_a_long_path_are_read():
    path = "/auth/accounts/" + "a/" * 5000
    request = _request("session=one; session=two", path=path, host="console.example.org")

    paths = list(dict.fromkeys(path for _, path in _places(request)))
    assert (
        paths
        == [
            "/",
            "/auth",
            "/auth/",
            "/auth/accounts",
            "/auth/accounts/",
            "/auth/accounts/a",
            "/auth/accounts/a/",
            "/auth/accounts/a/a",
        ][:MAX_PATHS]
    )
    assert all(len(found) <= MAX_PATH_LENGTH for found in paths)


#: The paths above ``/auth/sso/<segment>/callback`` that stand before the segment.
_ABOVE_THE_SEGMENT = ("/", "/auth", "/auth/", "/auth/sso", "/auth/sso/")


@pytest.mark.parametrize(
    "segment",
    [
        # A ";" ends the Path attribute; what follows would be the client's attributes.
        "campus;Domain=attacker.example;Max-Age=31536000",
        "campus;Partitioned",
        # A comma, and whitespace, which a browser's own path never holds as it is.
        "campus,x",
        "campus x",
        # A control character, and one beyond Latin-1: the header cannot be built.
        "campus\x01",
        "campus\x7f",
        "\u4e2d",
        # Beyond ASCII within Latin-1: written into the header as a raw byte.
        "caf\xe9",
    ],
)
def test_a_path_that_cannot_stand_in_a_header_is_not_expired(segment):
    """The client chooses the request's path, and each path expired is written into a header.

    A route reads the path as Starlette decodes it, and the single sign-on
    callback takes any segment for its provider. The paths up to the first
    character that cannot stand in a ``Path`` attribute are still expired;
    nothing of the segment reaches a ``Set-Cookie`` header.
    """
    request = _request(
        "session=one; session=two",
        path=f"/auth/sso/{segment}/callback",
        host="console.example.org",
    )
    response = Response()

    expire_every_copy(
        request, response, "session", domain="example.org", secure=True, samesite="lax"
    )

    for header in response.headers.getlist("set-cookie"):
        assert header.isascii() and header.isprintable(), header
        names = [part.strip().partition("=")[0].lower() for part in header.split(";")[1:]]
        # The attributes the gateway writes, each once: none of the client's.
        assert len(names) == len(set(names)), header
    assert {(cookie.get("domain"), cookie["path"]) for cookie in _expired(response)} == {
        (domain, path)
        for domain in (None, "example.org", "console.example.org")
        for path in _ABOVE_THE_SEGMENT
    }


def test_a_path_of_printable_ascii_is_expired_whole():
    """Only ``;`` and ``,`` keep a printable character out of a ``Path`` attribute."""
    # "/" would make more paths, and "?" and "#" end the path a request has.
    segment = "".join(chr(code) for code in range(0x21, 0x7F) if chr(code) not in ";,/?#")
    path = f"/auth/sso/{segment}/callback"
    request = _request("session=one; session=two", path=path, host="console.example.org")

    paths = list(dict.fromkeys(found for _, found in _places(request)))

    assert paths == [*_ABOVE_THE_SEGMENT, f"/auth/sso/{segment}", f"/auth/sso/{segment}/", path]


def test_whatever_a_request_names_the_deletions_are_bounded():
    host = ".".join(f"label{index}" for index in range(MAX_HOST_LABELS))
    path = "/" + "/".join(["segment"] * 1000)
    request = _request(";".join(["session=x"] * 1000), path=path, x_forwarded_host=host)

    places = _places(request, domain="cookie-domain.example")

    assert len(places) == len(set(places)) == (MAX_HOST_LABELS + 1) * MAX_PATHS


def test_the_copies_acted_on_are_the_last_distinct_ones():
    values = [f"v{index}" for index in range(3 * MAX_COPIES)]
    request = _request("; ".join(f"session={value}" for value in values + values[:2]))

    assert copies_to_act_on(request, "session") == values[-MAX_COPIES:]
    assert copies_to_act_on(_request("session=a; session=b; session=a"), "session") == ["a", "b"]
    assert copies_to_act_on(_request("other=a"), "session") == []


def test_an_address_has_no_domain_above_it():
    request = _request("session=one; session=two", path="/auth", host="127.0.0.1:8080")
    response = Response()

    expire_every_copy(request, response, "session", domain=None, secure=False, samesite="lax")

    cookies = _expired(response)
    assert {(cookie.get("domain"), cookie["path"]) for cookie in cookies} == {
        (None, "/"),
        (None, "/auth"),
    }
    assert not any("secure" in cookie for cookie in cookies)


def test_a_host_prefixed_cookie_has_one_place():
    request = _request("__Host-session=one; __Host-session=two", host="console.example.org")
    response = Response()

    expire_every_copy(
        request, response, "__Host-session", domain="example.org", secure=False, samesite="lax"
    )

    [cookie] = _expired(response)
    assert cookie["path"] == "/"
    assert "domain" not in cookie
    # A browser takes a prefixed cookie, even an expired one, only when Secure.
    assert "secure" in cookie


@pytest.mark.parametrize(
    ("secure", "domain", "expected"),
    [
        # Only the host itself can set a __Host- cookie, and only on /.
        (True, None, CookieScope(HOST_PREFIX, "/", None, True)),
        (True, "", CookieScope(HOST_PREFIX, "/", None, True)),
        # Every host under the domain can set a __Secure- one.
        (True, "example.org", CookieScope(SECURE_PREFIX, "/auth/sso", "example.org", True)),
        # Over plain HTTP a browser would accept neither prefix.
        (False, None, CookieScope("", "/auth/sso", None, False)),
        (False, "example.org", CookieScope("", "/auth/sso", "example.org", False)),
    ],
)
def test_a_gateway_cookie_takes_the_strongest_prefix_the_settings_allow(
    monkeypatch, secure, domain, expected
):
    monkeypatch.setattr(get_settings(), "cookie_secure", secure)
    monkeypatch.setattr(get_settings(), "cookie_domain", domain)

    assert gateway_cookie_scope("/auth/sso") == expected


@pytest.mark.parametrize(
    ("configured", "secure", "domain", "name", "legacy"),
    [
        # The default, behind HTTPS: a name no other host can set, whatever the
        # setting says; the browser's cookie under the old one is never read.
        ("refresh_token", True, None, "__Host-refresh_token", ["refresh_token"]),
        (
            "__Secure-refresh_token",
            True,
            None,
            "__Host-refresh_token",
            [
                "__Secure-refresh_token",
                "refresh_token",
            ],
        ),
        ("__Host-refresh_token", True, None, "__Host-refresh_token", ["refresh_token"]),
        (
            "__host-campus_session",
            True,
            None,
            "__Host-campus_session",
            [
                "__host-campus_session",
                "campus_session",
            ],
        ),
        # Shared with the hosts under COOKIE_DOMAIN, which can all set it.
        ("refresh_token", True, "example.org", "__Secure-refresh_token", ["refresh_token"]),
        (
            "__Secure-refresh_token",
            True,
            "example.org",
            "__Secure-refresh_token",
            [
                "refresh_token",
            ],
        ),
        # Over plain HTTP a browser accepts no prefix: the name is the setting's.
        ("refresh_token", False, None, "refresh_token", []),
        ("hybridinference_example_refresh", False, None, "hybridinference_example_refresh", []),
    ],
)
def test_the_session_cookie_takes_the_strongest_prefix_the_settings_allow(
    monkeypatch, configured, secure, domain, name, legacy
):
    monkeypatch.setattr(get_settings(), "refresh_token_cookie_name", configured)
    monkeypatch.setattr(get_settings(), "cookie_secure", secure)
    monkeypatch.setattr(get_settings(), "cookie_domain", domain)

    assert session_cookie_name() == name
    assert cookie_stem() == unprefixed(configured)
    assert legacy_session_cookie_names() == legacy
