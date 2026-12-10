"""Single sign-on's cookies, which no other host of the site may set.

A flow's cookie binds the flow to the browser that started it, and the pending
link's names the identity waiting in that browser. A host that could set either
in someone else's browser could finish its own sign-in there, as that browser,
or leave its own identity waiting there. Other hosts of the site can set a
cookie for the whole site, and anyone answering a plain-HTTP request can set
one for the host. So behind HTTPS, with no ``COOKIE_DOMAIN``, these cookies
take the ``__Host-`` prefix, which a browser accepts only from the host itself;
with ``COOKIE_DOMAIN``, ``__Secure-``; and a callback that carries one of them
more than once claims nothing.

Run with: make test-db
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient, Response

from serving.auth import oidc
from serving.auth.cookies import MAX_COPIES
from serving.config.settings import get_settings
from tests.fixtures.oidc_provider import id_token_claims, sign_id_token
from tests.fixtures.sso_app import (
    CALLBACK,
    EMAIL,
    existing_user as _existing_user,
    location as _location,
)

pytest_plugins = ["tests.fixtures.auth_backend", "tests.fixtures.sso_app"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

CONSOLE = "https://console.example.edu"
MALLORY = "mallory@example.edu"


@pytest.fixture
def https(monkeypatch, sso) -> None:
    """The console behind HTTPS: Secure cookies, and no ``COOKIE_DOMAIN``."""
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", CONSOLE)
    monkeypatch.setattr(settings, "cookie_secure", True)
    monkeypatch.setattr(settings, "cookie_domain", None)
    sso.configure(auto_create=True, require_approval=False)


def browser_at(app: Any, origin: str = CONSOLE) -> AsyncClient:
    """One browser on *origin*: its own cookie jar, and it does not follow redirects."""
    return AsyncClient(transport=ASGITransport(app=app), base_url=origin)


def cookies_named(response: Response, part: str) -> list[tuple[str, str, dict[str, str]]]:
    """Each cookie *response* sets whose name contains *part*: name, value, attributes."""
    found = []
    for header in response.headers.get_list("set-cookie"):
        pair, *attributes = header.split(";")
        name, _, value = pair.partition("=")
        if part not in name:
            continue
        parsed = {}
        for attribute in attributes:
            key, _, setting = attribute.strip().partition("=")
            parsed[key.lower()] = setting
        found.append((name.strip(), value.strip().strip('"'), parsed))
    return found


async def start(browser: AsyncClient, email: str = EMAIL) -> tuple[Response, dict[str, list[str]]]:
    response = await browser.post("/auth/sso/discover", json={"email": email})
    assert response.status_code == 200, response.text
    return response, parse_qs(urlsplit(response.json()["authorization_url"]).query)


async def come_back(
    browser: AsyncClient,
    idp: Any,
    params: dict[str, list[str]],
    *,
    email: str = EMAIL,
    origin: str = "",
    **kwargs: Any,
) -> Response:
    """The provider signs *email* in and sends *browser* back with the flow's state."""
    idp.id_token = sign_id_token(
        id_token_claims(params["nonce"][0], email=email, sub=f"subject-{email}")
    )
    return await browser.get(
        f"{origin}{CALLBACK}", params={"code": "code-1", "state": params["state"][0]}, **kwargs
    )


async def test_behind_https_the_flow_cookie_takes_the_host_prefix(app, https, idp, store):
    async with browser_at(app) as browser:
        started, params = await start(browser)
        [(name, _, attributes)] = cookies_named(started, "_sso_flow_")

        assert name == "__Host-refresh_token_sso_flow_login"
        assert attributes["path"] == "/"
        assert "domain" not in attributes
        assert {"secure", "httponly"} <= attributes.keys()
        assert attributes["samesite"] == "lax"

        # The browser brings it back, and the sign-in completes.
        done = await come_back(browser, idp, params)

    assert _location(done)[1]["sso"] == ["complete"]
    [(_, _, cleared)] = cookies_named(done, "_sso_flow_")
    assert cleared["max-age"] == "0" and cleared["path"] == "/"
    assert await store.get_user_by_email(EMAIL) is not None


async def test_a_binding_set_without_the_prefix_claims_nothing(app, https, idp, store):
    async with browser_at(app) as mallory, browser_at(app) as victim:
        # Mallory starts a sign-in of her own, and takes its binding from her cookie.
        started, params = await start(mallory, MALLORY)
        [(_, binding, _)] = cookies_named(started, "_sso_flow_")

        # Another host of the site sets it in the victim's browser, under the
        # name it can set, and sends the victim to the callback with her state.
        response = await come_back(
            victim,
            idp,
            params,
            email=MALLORY,
            headers={"Cookie": f"refresh_token_sso_flow_login={binding}"},
        )

    assert _location(response) == ("/login", {"sso_error": ["expired"]})
    assert "refresh_token=" not in response.headers.get("set-cookie", "")
    assert await store.get_user_by_email(MALLORY) is None


@pytest.mark.parametrize("planted_last", [True, False])
async def test_a_repeated_flow_cookie_claims_nothing_and_every_copy_is_expired(
    app, sso, idp, store, planted_last
):
    """Where another host can set the cookie (plain names, here), it is not chosen between."""
    sso.configure(auto_create=True, require_approval=False)
    async with browser_at(app, "http://test") as mallory, browser_at(app, "http://test") as victim:
        started, params = await start(mallory, MALLORY)
        [(name, planted, _)] = cookies_named(started, "_sso_flow_")
        own, _ = await start(victim)
        [(_, binding, _)] = cookies_named(own, "_sso_flow_")
        copies = (binding, planted) if planted_last else (planted, binding)
        victim.cookies.clear()

        response = await come_back(
            victim,
            idp,
            params,
            email=MALLORY,
            headers={
                "Cookie": "; ".join(f"{name}={copy}" for copy in copies),
                "X-Forwarded-Host": "console.example.edu",
            },
        )

    assert _location(response) == ("/login", {"sso_error": ["expired"]})
    assert await store.get_user_by_email(MALLORY) is None
    expired = {
        (attributes.get("domain"), attributes["path"])
        for _, _, attributes in cookies_named(response, name)
        if attributes.get("max-age") == "0"
    }
    assert {(None, "/"), (None, "/auth/sso"), ("example.edu", "/")} <= expired


@pytest.mark.parametrize(
    "provider",
    [
        # What follows a ";" would be attributes of the page's choosing.
        "example-univ%3BDomain%3Dattacker.example%3BMax-Age%3D31536000",
        # A control character, and one beyond Latin-1: no header could hold them.
        "example-univ%01",
        "%E4%B8%AD",
    ],
)
async def test_a_callback_path_no_cookie_can_lie_on_adds_nothing_to_the_deletions(
    app, sso, idp, provider
):
    """A page chooses the callback path it sends a browser to, and copies are expired on its paths.

    The callback takes any segment for its provider, decoded. The paths above
    that segment are expired, and none of it reaches a ``Set-Cookie`` header:
    the answer is the redirect any other provider's callback gets.
    """
    sso.configure(auto_create=True, require_approval=False)
    async with browser_at(app, "http://test") as browser:
        started, _ = await start(browser)
        [(name, binding, _)] = cookies_named(started, "_sso_flow_")
        browser.cookies.clear()

        response = await browser.get(
            f"/auth/sso/{provider}/callback",
            headers={
                "Cookie": f"{name}={binding}; {name}=planted",
                "X-Forwarded-Host": "console.example.edu",
            },
        )

    assert _location(response) == ("/login", {"sso_error": ["expired"]})
    for header in response.headers.get_list("set-cookie"):
        assert "attacker" not in header, header
        names = [part.strip().partition("=")[0].lower() for part in header.split(";")[1:]]
        assert len(names) == len(set(names)), header
    expired = {
        (attributes.get("domain"), attributes["path"])
        for _, _, attributes in cookies_named(response, name)
        if attributes.get("max-age") == "0"
    }
    assert expired == {
        (domain, path)
        for domain in (None, "example.edu", "console.example.edu")
        for path in ("/", "/auth", "/auth/", "/auth/sso", "/auth/sso/")
    }


async def test_with_a_cookie_domain_the_flow_cookie_takes_the_secure_prefix(
    app, https, idp, monkeypatch
):
    """Every host under ``COOKIE_DOMAIN`` can set a ``__Secure-`` cookie: they are trusted."""
    monkeypatch.setattr(get_settings(), "cookie_domain", "example.edu")

    async with browser_at(app, "https://api.example.edu") as browser:
        started, params = await start(browser)
        [(name, _, attributes)] = cookies_named(started, "_sso_flow_")
        done = await come_back(browser, idp, params, origin=CONSOLE)

    assert name == "__Secure-refresh_token_sso_flow_login"
    assert attributes["domain"] == "example.edu"
    assert attributes["path"] == "/auth/sso"
    assert "secure" in attributes
    assert _location(done)[1]["sso"] == ["complete"]


async def test_behind_https_the_pending_link_cookie_takes_the_host_prefix(app, https, idp, store):
    await _existing_user(store)

    async with browser_at(app) as browser:
        _, params = await start(browser)
        response = await come_back(browser, idp, params)
        [(name, token, attributes)] = cookies_named(response, "_sso_link")
        assert name == "__Host-refresh_token_sso_link"
        assert attributes["path"] == "/" and "domain" not in attributes
        assert (await browser.get("/auth/sso/link")).status_code == 200

        # A second copy, from another host, leaves nothing to read.
        browser.cookies.clear()
        repeated = {"Cookie": f"{name}={token}; {name}=planted"}
        assert (await browser.get("/auth/sso/link", headers=repeated)).status_code == 404


async def test_cancelling_a_link_looks_up_only_so_many_copies(app, https, idp, store, monkeypatch):
    await _existing_user(store)
    async with browser_at(app) as browser:
        _, params = await start(browser)
        [(name, token, _)] = cookies_named(await come_back(browser, idp, params), "_sso_link")
        deleted: list[str] = []
        original = store.delete_sso_pending_link

        async def counting(token_hash: str) -> None:
            deleted.append(token_hash)
            await original(token_hash)

        monkeypatch.setattr(store, "delete_sso_pending_link", counting)
        browser.cookies.clear()
        # Copies on longer paths come first; the browser's own comes last.
        copies = [f"planted-{index:03d}" for index in range(500)] + [token]
        cancelled = await browser.post(
            "/auth/sso/link/cancel", headers={"Cookie": "; ".join(f"{name}={c}" for c in copies)}
        )

    assert cancelled.status_code == 200, cancelled.text
    assert len(deleted) <= MAX_COPIES
    assert oidc.hash_value(token) in deleted
    assert await store.get_sso_pending_link(oidc.hash_value(token)) is None
