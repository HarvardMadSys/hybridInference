"""The small decisions of the single sign-on routes, with the store mocked where one is read."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException, Request

from serving.auth import oidc, sso_accounts
from serving.auth.browser_sessions import SESSION_CHANGED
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


def _callback() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "path": "/auth/sso/example-univ/callback",
            "query_string": b"",
            "headers": [],
            "client": ("203.0.113.7", 1),
            "server": ("test", 443),
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cookie_changed", [False, True], ids=["signed-in", "cookie-changed"])
async def test_a_sign_in_is_recorded_once_the_account_is_signed_in(monkeypatch, cookie_changed):
    """The success, the last sign-in and the identity's are written after the session.

    When another request rotated the browser's cookie meanwhile, the account
    was added nowhere: the sign-in is recorded as a failure that names the
    cause, nothing is stamped, and the page asks to start again. A success
    here would also make the address a known one to the administrator-activity
    alerts.
    """
    written: list[str] = []
    store = MagicMock()
    store.update_user_last_login = AsyncMock(side_effect=lambda *_: written.append("last_login"))
    store.touch_user_identity = AsyncMock(side_effect=lambda *_: written.append("identity"))
    store.record_login_event = AsyncMock(side_effect=lambda **kw: written.append(kw["outcome"]))
    account = {"id": "u-1", "email": "alice@example.edu", "role": "free"}
    resolution = sso_accounts.Resolution(user=account, identity_id="identity-1")
    monkeypatch.setattr(sso_accounts, "resolve_sign_in", AsyncMock(return_value=resolution))
    monkeypatch.setattr(sso_routes, "prepare_sign_in", AsyncMock(return_value=None))

    async def start_user_session(*_args, **_kwargs):
        written.append("session")
        if cookie_changed:
            raise HTTPException(status_code=401, detail=SESSION_CHANGED)

    monkeypatch.setattr(sso_routes, "start_user_session", start_user_session)

    response = await sso_routes._finish_login(
        request=_callback(),
        background_tasks=BackgroundTasks(),
        op_store=store,
        db_logger=None,
        provider=_provider(),
        flow={"return_to": "/dashboard"},
        identity=oidc.ExternalIdentity(
            issuer="https://idp.example.edu", subject="subject-1", email="alice@example.edu"
        ),
    )

    recorded = store.record_login_event.await_args.kwargs
    if cookie_changed:
        assert response.headers["location"] == "/login?sso_error=expired"
        assert written == ["session", "failure"]
        assert (recorded["failure_reason"], recorded["user_id"]) == (
            "browser_session_changed",
            "u-1",
        )
    else:
        assert response.headers["location"].startswith("/login?sso=complete")
        assert written == ["session", "last_login", "identity", "success"]
        store.touch_user_identity.assert_awaited_once_with("identity-1")
    assert recorded["email"] == "alice@example.edu"
