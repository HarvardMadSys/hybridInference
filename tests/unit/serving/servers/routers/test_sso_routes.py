"""The small decisions of the single sign-on routes that need no store."""

from __future__ import annotations

import pytest

from serving.config.settings import get_settings
from serving.config.sso import SsoProvider
from serving.servers.routers import sso_routes


def _provider() -> SsoProvider:
    return SsoProvider.model_validate(
        {
            "id": "example-univ",
            "type": "oidc",
            "display_name": "Example University",
            "issuer": "https://idp.example.edu",
            "client_id": "hybridinference",
            "client_secret": "${SSO_SECRET}",
            "domains": ["example.edu"],
        }
    )


@pytest.mark.parametrize(
    "path",
    ["/dashboard", "/dashboard/keys?tab=1", "/dashboard/settings#sso", "/a/b/c", "/"],
)
def test_a_path_inside_the_console_is_kept(path):
    assert sso_routes.internal_path(path) == path


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "dashboard",
        "https://evil.test/",
        "//evil.test/path",
        "/\\evil.test",
        "/\\/evil.test",
        "/dash board",
        "/\tevil",
        "/\n/evil.test",
        "javascript:alert(1)",
    ],
)
def test_anything_that_could_leave_the_console_falls_back(raw):
    assert sso_routes.internal_path(raw) == "/dashboard"
    assert sso_routes.internal_path(raw, "/login") == "/login"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/login", "/login?sso_error=email_untrusted"),
        (
            "/dashboard/settings?tab=account",
            "/dashboard/settings?tab=account&sso_error=email_untrusted",
        ),
        ("/dashboard/settings#sso", "/dashboard/settings?sso_error=email_untrusted#sso"),
    ],
)
def test_a_parameter_is_added_whatever_the_path_already_carries(path, expected):
    assert sso_routes._with_param(path, "sso_error", "email_untrusted") == expected


def test_a_parameter_value_is_encoded():
    assert sso_routes._with_param("/login", "next", "/dashboard/keys?a=1&b=2") == (
        "/login?next=%2Fdashboard%2Fkeys%3Fa%3D1%26b%3D2"
    )


def test_the_callback_address_comes_from_the_consoles_public_address(monkeypatch):
    monkeypatch.setattr(get_settings(), "frontend_url", "https://console.example.org/")

    assert sso_routes._redirect_uri(_provider()) == (
        "https://console.example.org/auth/sso/example-univ/callback"
    )


@pytest.mark.parametrize("frontend_url", ["", "console.example.org", "/relative", "ftp://x.test"])
def test_without_an_absolute_public_address_there_is_no_callback_address(monkeypatch, frontend_url):
    monkeypatch.setattr(get_settings(), "frontend_url", frontend_url)

    assert sso_routes._redirect_uri(_provider()) is None


# Behind HTTPS without COOKIE_DOMAIN only the host itself can set a __Host-
# cookie; with COOKIE_DOMAIN every host under it can set the __Secure- one; over
# plain HTTP a browser would accept neither prefix.
_SCOPES = [(True, None, "__Host-"), (True, "example.org", "__Secure-"), (False, None, "")]


@pytest.mark.parametrize(("secure", "domain", "prefix"), _SCOPES)
def test_the_cookies_are_named_after_the_deployments_session_cookie(
    monkeypatch, secure, domain, prefix
):
    monkeypatch.setattr(get_settings(), "refresh_token_cookie_name", "campus_session")
    monkeypatch.setattr(get_settings(), "cookie_secure", secure)
    monkeypatch.setattr(get_settings(), "cookie_domain", domain)

    # One flow cookie for each purpose: starting one never replaces another's.
    assert [sso_routes._flow_cookie(purpose) for purpose in sso_routes._PURPOSES] == [
        f"{prefix}campus_session_sso_flow_login",
        f"{prefix}campus_session_sso_flow_reauth",
        f"{prefix}campus_session_sso_flow_link",
    ]
    assert sso_routes._link_cookie() == f"{prefix}campus_session_sso_link"


@pytest.mark.parametrize("session_cookie", ["__Host-campus_session", "__Secure-campus_session"])
def test_the_session_cookies_own_prefix_is_not_kept(monkeypatch, session_cookie):
    """The session cookie's prefix asks for a path or domain these cookies may not have."""
    monkeypatch.setattr(get_settings(), "refresh_token_cookie_name", session_cookie)
    monkeypatch.setattr(get_settings(), "cookie_secure", True)
    monkeypatch.setattr(get_settings(), "cookie_domain", "example.org")

    assert sso_routes._link_cookie() == "__Secure-campus_session_sso_link"
