"""State-changing ``/auth`` requests that a page of another origin sends, against a real database.

Every other host of the site is the same site as the console, so the browser
sends the session cookie with the forms and ``no-cors`` fetches their pages
make, and those need no CORS permission. Such a request is refused before it
changes anything. The console's own pages, a console on an origin the
deployment trusts, and callers that are no browser page pass, and the
provider's redirect back to the single sign-on callback, a navigation, is a
``GET`` and is left alone.

Run with: make test-db
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import jwt
import pytest
import pytest_asyncio

from serving.config.settings import get_settings
from serving.servers.routers import setup, two_factor_routes
from serving.utils.jwt import get_jwt_secret
from tests.fixtures.auth_helpers import seed_test_user
from tests.fixtures.oidc_provider import id_token_claims, sign_id_token
from tests.fixtures.sso_app import CALLBACK, EMAIL, location, new_browser

if TYPE_CHECKING:
    from httpx import AsyncClient, Response

pytest_plugins = ["tests.fixtures.auth_backend", "tests.fixtures.sso_app"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

CONSOLE = "https://console.example.org"
CONSOLE_HOST = "console.example.org"
#: A deployment the console trusts to call the gateway, on another host of the site.
TRUSTED = "https://chat.example.org"
#: Other hosts of the site: a staging deployment, a documentation host, and the
#: console's own name over plain HTTP, whose pages anyone on the path can write.
OTHER_PAGES = [
    "https://staging.example.org",
    "https://docs.example.org",
    "http://console.example.org",
]

#: What a browser sends with a fetch from the console's own page, through its relay.
OWN_PAGE = {"Origin": CONSOLE, "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}


def no_cors_fetch(origin: str) -> dict[str, str]:
    """What a browser sends with a ``no-cors`` fetch from a page on *origin*."""
    return {
        "Origin": origin,
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "no-cors",
        "Content-Type": "text/plain;charset=UTF-8",
    }


def form_post(origin: str) -> dict[str, str]:
    """What a browser sends when a page on *origin* submits a form."""
    return {
        "Origin": origin,
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
        "Content-Type": "application/x-www-form-urlencoded",
    }


@pytest.fixture(autouse=True)
def console_settings(monkeypatch, sso) -> None:
    """The console's address and the origins it trusts (after ``sso`` sets its own)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", CONSOLE)
    monkeypatch.setattr(settings, "cors_allowed_origins", [TRUSTED, "*", "null"])


@pytest_asyncio.fixture
async def browser(app) -> AsyncClient:
    """One browser at the console, reached through the console's relay."""
    async with new_browser(app) as client:
        client.headers["X-Forwarded-Host"] = CONSOLE_HOST
        yield client


async def sign_in(browser: AsyncClient, user: dict[str, Any]) -> Response:
    response = await browser.post(
        "/auth/login", json={"email": user["email"], "password": user["password"]}, headers=OWN_PAGE
    )
    assert response.status_code == 200, response.text
    return response


def subject(response: Response) -> str:
    token = response.json()["access_token"]
    return jwt.decode(token, get_jwt_secret(), algorithms=["HS256"])["sub"]


async def signed_in_accounts(browser: AsyncClient) -> list[str]:
    response = await browser.get("/auth/accounts")
    assert response.status_code == 200, response.text
    return [account["id"] for account in response.json()["accounts"]]


def refused(response: Response) -> None:
    assert response.status_code == 403, response.text
    assert "cross_origin_request" in response.text
    assert "set-cookie" not in response.headers


@pytest_asyncio.fixture
async def alice(store) -> dict[str, Any]:
    return await seed_test_user(store, email=f"alice_{uuid4().hex[:12]}@signuptest.dev")


@pytest_asyncio.fixture
async def mallory(store) -> dict[str, Any]:
    return await seed_test_user(store, email=f"mallory_{uuid4().hex[:12]}@signuptest.dev")


@pytest.mark.parametrize("origin", OTHER_PAGES)
async def test_a_no_cors_fetch_from_another_host_signs_nobody_out(browser, alice, origin):
    await sign_in(browser, alice)

    refused(await browser.post("/auth/logout-all", headers=no_cors_fetch(origin)))

    assert await signed_in_accounts(browser) == [alice["id"]]
    assert subject(await browser.post("/auth/refresh", headers=OWN_PAGE)) == alice["id"]


@pytest.mark.parametrize("origin", OTHER_PAGES)
async def test_a_form_from_another_host_switches_no_account(browser, alice, mallory, origin):
    await sign_in(browser, mallory)
    await sign_in(browser, alice)

    response = await browser.post(
        "/auth/switch", content=f"user_id={mallory['id']}", headers=form_post(origin)
    )

    refused(response)
    assert subject(await browser.post("/auth/refresh", headers=OWN_PAGE)) == alice["id"]


async def test_another_host_signs_no_account_in_to_the_browser(browser, alice, mallory):
    await sign_in(browser, alice)
    body = f'{{"email": "{mallory["email"]}", "password": "{mallory["password"]}"}}'

    refused(
        await browser.post(
            "/auth/login", content=body, headers=no_cors_fetch("https://staging.example.org")
        )
    )

    assert await signed_in_accounts(browser) == [alice["id"]]


@pytest.mark.parametrize("fetch_site", [None, "cross-site"])
async def test_origin_null_is_refused(browser, alice, fetch_site):
    """A sandboxed frame, a ``file:`` page or a redirect from another site: never trusted."""
    await sign_in(browser, alice)
    headers = {"Origin": "null", "Content-Type": "text/plain;charset=UTF-8"}
    if fetch_site:
        headers["Sec-Fetch-Site"] = fetch_site

    refused(await browser.post("/auth/logout-all", headers=headers))

    assert await signed_in_accounts(browser) == [alice["id"]]


async def test_without_fetch_metadata_another_hosts_page_is_refused(browser, alice):
    """An older browser sends no ``Sec-Fetch-Site``: its ``Origin`` is not the console's host."""
    await sign_in(browser, alice)

    refused(
        await browser.post("/auth/logout-all", headers={"Origin": "https://staging.example.org"})
    )

    assert await signed_in_accounts(browser) == [alice["id"]]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/auth/phone/code"),
        ("POST", "/auth/sso/discover"),
        ("POST", "/auth/sso/link/cancel"),
        ("POST", "/auth/two-factor/setup"),
        ("DELETE", "/auth/two-factor"),
        ("POST", "/auth/setup/admin"),
    ],
)
async def test_every_family_of_auth_routes_is_guarded(app, browser, method, path):
    app.include_router(two_factor_routes.router)
    app.include_router(setup.router)
    another_page = {"Origin": "https://staging.example.org", "Sec-Fetch-Site": "same-site"}

    refused(await browser.request(method, path, headers=another_page))


async def test_the_consoles_own_page_passes(browser, alice, mallory):
    await sign_in(browser, mallory)
    await sign_in(browser, alice)

    switched = await browser.post("/auth/switch", json={"user_id": mallory["id"]}, headers=OWN_PAGE)

    assert switched.status_code == 200, switched.text
    assert subject(switched) == mallory["id"]


@pytest.mark.parametrize("origin", [CONSOLE, TRUSTED])
async def test_a_console_on_a_trusted_origin_passes(browser, alice, origin):
    """A console that calls the gateway on another host of the site sends ``same-site``."""
    await sign_in(browser, alice)
    browser.headers["X-Forwarded-Host"] = "api.example.org"

    response = await browser.post(
        "/auth/refresh", headers={"Origin": origin, "Sec-Fetch-Site": "same-site"}
    )

    assert response.status_code == 200, response.text
    assert subject(response) == alice["id"]


async def test_a_caller_that_is_no_browser_page_passes(browser, alice):
    """A server, a script or ``curl`` sends neither header."""
    await sign_in(browser, alice)

    response = await browser.post("/auth/refresh")

    assert response.status_code == 200, response.text
    assert subject(response) == alice["id"]


async def test_the_single_sign_on_callback_is_a_navigation_and_passes(browser, sso, idp, store):
    sso.configure(auto_create=True, require_approval=False)
    started = await browser.post("/auth/sso/discover", json={"email": EMAIL}, headers=OWN_PAGE)
    assert started.status_code == 200, started.text
    params = parse_qs(urlsplit(started.json()["authorization_url"]).query)
    idp.id_token = sign_id_token(id_token_claims(params["nonce"][0], email=EMAIL))

    # The provider sends the browser back: a top-level GET from another site.
    response = await browser.get(
        CALLBACK,
        params={"code": "code-1", "state": params["state"][0]},
        headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"},
    )

    assert location(response)[1].get("sso") == ["complete"], response.headers["location"]
    assert await store.get_user_by_email(EMAIL) is not None
