"""Reading the gateway's cookies back, and expiring every copy another host set."""

from __future__ import annotations

import pytest
from starlette.requests import Request
from starlette.responses import Response

from serving.auth.cookies import (
    HOST_PREFIX,
    SECURE_PREFIX,
    CookieScope,
    cookie_values,
    expire_every_copy,
    gateway_cookie_scope,
    only_cookie,
    prefix_of,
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
