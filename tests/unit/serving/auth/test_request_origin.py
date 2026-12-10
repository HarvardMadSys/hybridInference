"""Which state-changing ``/auth`` requests come from the console, by the browser's own headers."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from serving.auth.request_origin import (
    CROSS_ORIGIN_REQUEST,
    addressed_authority,
    from_the_console,
    require_console_origin,
    trusted_origins,
)
from serving.config.settings import get_settings

CONSOLE = "https://console.example.org"
SIBLING = "https://staging.example.org"


@pytest.fixture(autouse=True)
def console_settings(monkeypatch) -> None:
    """The console behind HTTPS at CONSOLE, the gateway at its own address."""
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", f"{CONSOLE}/")
    monkeypatch.setattr(settings, "base_url", "https://api.example.org")
    monkeypatch.setattr(settings, "cors_allowed_origins", ["https://admin.example.org:8443"])
    monkeypatch.setattr(settings, "cookie_secure", True)


def _request(method: str = "POST", path: str = "/auth/logout-all", **headers: str) -> Request:
    raw = [(name.replace("_", "-").encode(), value.encode()) for name, value in headers.items()]
    return Request({"type": "http", "method": method, "path": path, "headers": raw})


def _console_page(**headers: str) -> dict[str, str]:
    """What a browser sends from the console's own page, through the console's relay."""
    return {"origin": CONSOLE, "x_forwarded_host": "console.example.org", **headers}


@pytest.mark.parametrize("fetch_site", ["same-origin", "none", "Same-Origin"])
def test_the_consoles_own_page_passes(fetch_site):
    assert from_the_console(_request(**_console_page(sec_fetch_site=fetch_site)))


def test_a_request_from_no_browser_page_passes():
    # A server, a script, curl: neither header.
    assert from_the_console(_request(host="api.example.org", cookie="refresh_token=t"))


@pytest.mark.parametrize("fetch_site", ["same-site", "cross-site"])
def test_another_hosts_page_is_refused(fetch_site):
    # A form or a no-cors fetch from a sibling host carries the session cookie.
    request = _request(
        origin=SIBLING, sec_fetch_site=fetch_site, x_forwarded_host="console.example.org"
    )

    assert not from_the_console(request)


@pytest.mark.parametrize(
    "origin", [CONSOLE, "https://api.example.org", "https://admin.example.org:8443"]
)
def test_a_trusted_origin_passes_from_another_host(origin):
    # A console on another host of the site calls the gateway on its own.
    assert from_the_console(
        _request(origin=origin, sec_fetch_site="same-site", host="api.example.org")
    )


def test_another_hosts_page_without_an_origin_is_refused():
    assert not from_the_console(_request(sec_fetch_site="same-site"))


@pytest.mark.parametrize("fetch_site", [None, "cross-site", "same-site"])
def test_origin_null_is_never_trusted(monkeypatch, fetch_site):
    monkeypatch.setattr(get_settings(), "cors_allowed_origins", ["null", "*"])
    headers = {"origin": "null", "host": "console.example.org"}
    if fetch_site:
        headers["sec_fetch_site"] = fetch_site

    assert not from_the_console(_request(**headers))


def test_a_wildcard_trusts_nothing(monkeypatch):
    monkeypatch.setattr(get_settings(), "cors_allowed_origins", ["*"])

    assert trusted_origins() == {
        ("https", "console.example.org", 443),
        ("https", "api.example.org", 443),
    }
    assert not from_the_console(_request(origin=SIBLING, sec_fetch_site="same-site"))


def test_without_fetch_metadata_the_origin_must_be_the_host_addressed():
    # An older browser, or plain HTTP: Origin and the host it was sent to.
    assert from_the_console(_request(origin=CONSOLE, x_forwarded_host="console.example.org"))
    assert from_the_console(_request(origin="https://other.example.org", host="other.example.org"))
    assert not from_the_console(_request(origin=SIBLING, x_forwarded_host="console.example.org"))
    assert not from_the_console(_request(origin=SIBLING, host="console.example.org"))


def test_without_fetch_metadata_a_plain_http_page_is_another_origin():
    # Anyone on the network path can answer a plain-HTTP request with a page.
    request = _request(origin="http://console.example.org", x_forwarded_host="console.example.org")

    assert not from_the_console(request)


def test_over_plain_http_the_hosts_own_page_passes(monkeypatch):
    # A local run: COOKIE_SECURE off, the console on another port of localhost.
    monkeypatch.setattr(get_settings(), "cookie_secure", False)

    assert from_the_console(_request(origin="http://localhost:3001", host="localhost:3001"))
    assert not from_the_console(_request(origin="http://localhost:9999", host="localhost:3001"))


def test_the_settings_are_read_on_each_request(monkeypatch):
    request = _request(origin=SIBLING, sec_fetch_site="same-site")
    assert not from_the_console(request)

    monkeypatch.setattr(get_settings(), "frontend_url", SIBLING)

    assert from_the_console(request)


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
async def test_safe_methods_are_left_alone(method):
    await require_console_origin(_request(method, origin=SIBLING, sec_fetch_site="cross-site"))


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_an_unsafe_request_from_another_page_is_refused_with_403(method):
    with pytest.raises(HTTPException) as refused:
        await require_console_origin(_request(method, origin=SIBLING, sec_fetch_site="same-site"))

    assert refused.value.status_code == 403
    assert refused.value.detail["error"]["type"] == CROSS_ORIGIN_REQUEST


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        # The console's relay names the host the browser addressed.
        (
            {"x_forwarded_host": "Console.Example.org:3001", "host": "gw:8000"},
            ("console.example.org", 3001),
        ),
        ({"host": "console.example.org"}, ("console.example.org", None)),
        ({"host": "[::1]:3001"}, ("::1", 3001)),
        ({"host": "127.0.0.1:8080"}, ("127.0.0.1", 8080)),
        ({"host": "console.example.org."}, ("console.example.org.", None)),
        # One host, however many the header lists.
        ({"x_forwarded_host": "console.example.org, a.b.c, d.e.f"}, ("console.example.org", None)),
    ],
)
def test_the_host_addressed_is_the_first_one_named(headers, expected):
    assert addressed_authority(_request(**headers)) == expected


@pytest.mark.parametrize(
    "value",
    [
        ":443",
        "console.example.org:99999",
        "console..example.org",
        "console.example.org/../evil",
        "console.example.org?x",
        "user@console.example.org",
        "bad_chäracter.example.org",
        "x" * 64 + ".example.org",
        ".".join(["a"] * 127) + ".org",
        ".".join(["a"] * 4000),
    ],
)
def test_a_host_no_browser_sends_counts_as_none(value):
    # A client that is no browser can send any Host; it addresses nothing.
    assert addressed_authority(_request(host=value)) is None
    assert addressed_authority(_request(x_forwarded_host=value, host="console.example.org")) is None


def test_no_host_is_none():
    assert addressed_authority(_request()) is None
    assert addressed_authority(_request(host="")) is None


def test_without_fetch_metadata_a_host_no_browser_sends_matches_no_origin():
    origin = "https://other.example.org"
    assert from_the_console(_request(origin=origin, host="other.example.org"))
    assert not from_the_console(_request(origin=origin, host="other.example.org/x"))
