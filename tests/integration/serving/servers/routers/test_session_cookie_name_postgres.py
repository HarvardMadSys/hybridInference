"""The session cookie's name, which the gateway chooses, against a real database.

Behind HTTPS without ``COOKIE_DOMAIN``, the default, the session cookie is
``__Host-refresh_token``, which no other host of the site can set, whatever
``REFRESH_TOKEN_COOKIE_NAME`` says. Any of them can set a cookie under the name
it had before, ``refresh_token``, so the gateway never reads one: such a copy
signs in no browser, not even one that holds no session cookie of its own.

Run with: make test-db
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import jwt
import pytest
import pytest_asyncio

from serving.config.settings import get_settings
from serving.utils.jwt import get_jwt_secret
from tests.fixtures.auth_helpers import seed_test_user

if TYPE_CHECKING:
    from httpx import AsyncClient, Response

pytest_plugins = ["tests.fixtures.auth_backend"]

pytestmark = pytest.mark.dbtest

#: The name the gateway gives the session cookie behind HTTPS.
SESSION = "__Host-refresh_token"
#: The name it had before, which every host of the site can set.
OLD = "refresh_token"


@pytest.fixture(autouse=True)
def behind_https(auth_env, monkeypatch):
    """A deployment behind HTTPS without ``COOKIE_DOMAIN``, with the setting Compose passes.

    After ``auth_env``, which builds the settings anew.
    """
    monkeypatch.setattr(get_settings(), "cookie_secure", True)
    monkeypatch.setattr(get_settings(), "cookie_domain", None)
    monkeypatch.setattr(get_settings(), "refresh_token_cookie_name", OLD)


def set_cookies(response: Response, name: str) -> list[dict[str, str]]:
    """Each ``Set-Cookie`` for cookie *name* in *response*, in order, its attributes lower-cased."""
    found = []
    for header in response.headers.get_list("set-cookie"):
        pair, *attributes = header.split(";")
        key, _, value = pair.partition("=")
        if key.strip() != name:
            continue
        cookie = {"value": value.strip().strip('"')}
        for attribute in attributes:
            attribute_name, _, setting = attribute.strip().partition("=")
            cookie[attribute_name.lower()] = setting
        found.append(cookie)
    return found


def subject(response: Response) -> str:
    """The account an access token in *response* was issued to."""
    token = response.json()["access_token"]
    return jwt.decode(token, get_jwt_secret(), algorithms=["HS256"])["sub"]


async def send(
    client: AsyncClient, method: str, url: str, cookie: str | bytes | None = None, **kwargs: Any
) -> Response:
    """Send a request whose ``Cookie`` header is *cookie*, as written (bytes: byte for byte)."""
    client.cookies.clear()
    headers = dict(kwargs.pop("headers", {}))
    if cookie:
        headers["Cookie"] = cookie
    return await client.request(method, url, headers=headers, **kwargs)


async def sign_in(client: AsyncClient, user: dict[str, Any], cookie: str | None = None) -> str:
    """Sign *user* in from a browser sending *cookie*; return the session cookie it is left with."""
    response = await send(
        client,
        "POST",
        "/auth/login",
        cookie,
        json={"email": user["email"], "password": user["password"]},
    )
    assert response.status_code == 200, response.text
    [issued] = [c for c in set_cookies(response, SESSION) if c.get("max-age") != "0"]
    return issued["value"]


async def accounts_behind(client: AsyncClient, value: str) -> list[str]:
    """The accounts signed in on the browser session the cookie *value* names."""
    response = await send(client, "GET", "/auth/accounts", f"{SESSION}={value}")
    assert response.status_code == 200, response.text
    return [account["id"] for account in response.json()["accounts"]]


@pytest_asyncio.fixture
async def stranger(auth_backend, test_user) -> dict[str, Any]:
    """The account of whoever runs another host of the site, signed in on their own browser."""
    operational_store, _, _, _ = auth_backend
    return await seed_test_user(
        operational_store, email=f"stranger_{uuid4().hex[:12]}@signuptest.dev"
    )


async def test_a_sign_in_sets_a_cookie_no_other_host_can_set(auth_app_client, test_user):
    response = await send(
        auth_app_client,
        "POST",
        "/auth/login",
        json={"email": test_user["email"], "password": test_user["password"]},
    )

    assert response.status_code == 200, response.text
    assert set_cookies(response, OLD) == []
    [cookie] = set_cookies(response, SESSION)
    # What a browser asks of a __Host- cookie, or it drops the cookie.
    assert {"secure", "httponly"} <= cookie.keys()
    assert cookie["path"] == "/"
    assert "domain" not in cookie
    refreshed = await send(auth_app_client, "POST", "/auth/refresh", f"{SESSION}={cookie['value']}")
    assert refreshed.status_code == 200, refreshed.text
    assert subject(refreshed) == test_user["id"]


async def test_a_copy_another_host_set_under_the_old_name_signs_no_browser_in(
    auth_app_client, test_user, stranger
):
    """The browser holds no session cookie: the other host's copy is all it sends.

    Under the name the gateway read before, that copy alone signed the browser
    in to the other host's account, and what the user did next happened there.
    """
    theirs = await sign_in(auth_app_client, stranger)
    planted = f"{OLD}={theirs}"

    refused = await send(auth_app_client, "POST", "/auth/refresh", planted)
    assert refused.status_code == 401, refused.text
    listed = await send(auth_app_client, "GET", "/auth/accounts", planted)
    assert listed.status_code == 200, listed.text
    assert listed.json()["accounts"] == []

    # Signing in starts a browser session of the user's own, and expires the copy.
    response = await send(
        auth_app_client,
        "POST",
        "/auth/login",
        planted,
        json={"email": test_user["email"], "password": test_user["password"]},
    )
    assert response.status_code == 200, response.text
    assert [(c.get("max-age"), c["path"]) for c in set_cookies(response, OLD)] == [("0", "/")]
    [own] = set_cookies(response, SESSION)
    assert own["value"] != theirs
    assert await accounts_behind(auth_app_client, own["value"]) == [test_user["id"]]
    assert await accounts_behind(auth_app_client, theirs) == [stranger["id"]]


@pytest.mark.parametrize("padding", [b"\xa0", b"\x85"], ids=["no-break-space", "next-line"])
async def test_a_name_with_no_prefix_to_the_browser_signs_no_browser_in(
    auth_app_client, test_user, stranger, padding
):
    """``\\xa0__Host-refresh_token`` is not a ``__Host-`` name to a browser.

    A browser trims only spaces and tabs from a cookie's name before it reads
    the prefix, so another host can set this one for the whole site. Python's
    ``str.strip``, which Starlette's cookie parser applies, also trims a
    no-break space and a next-line character, so the gateway read the copy as
    the session cookie: alone, it signed the browser in to the other host's
    account; beside the browser's own, it made the browser's own a repeat,
    refused and expired, and left the other host's copy alone.
    """
    theirs = await sign_in(auth_app_client, stranger)
    planted = padding + f"{SESSION}={theirs}".encode()

    refused = await send(auth_app_client, "POST", "/auth/refresh", planted)
    assert refused.status_code == 401, refused.text
    listed = await send(auth_app_client, "GET", "/auth/accounts", planted)
    assert listed.status_code == 200, listed.text
    assert listed.json()["accounts"] == []

    # Beside it, the browser's own copy is the only session cookie.
    own = await sign_in(auth_app_client, test_user)
    refreshed = await send(
        auth_app_client, "POST", "/auth/refresh", f"{SESSION}={own}; ".encode() + planted
    )
    assert refreshed.status_code == 200, refreshed.text
    assert subject(refreshed) == test_user["id"]


async def test_signing_out_expires_the_cookie_under_its_old_name(auth_app_client, test_user):
    own = await sign_in(auth_app_client, test_user)

    response = await send(
        auth_app_client, "POST", "/auth/logout-all", f"{SESSION}={own}; {OLD}=from-before"
    )

    assert response.status_code == 200, response.text
    assert [c.get("max-age") for c in set_cookies(response, SESSION)] == ["0"]
    assert [c.get("max-age") for c in set_cookies(response, OLD)] == ["0"]
    refused = await send(auth_app_client, "POST", "/auth/refresh", f"{SESSION}={own}")
    assert refused.status_code == 401, refused.text


async def test_with_a_cookie_domain_every_host_under_it_shares_the_cookie(
    auth_app_client, test_user, monkeypatch
):
    """``COOKIE_DOMAIN`` rules ``__Host-`` out; ``__Secure-`` still keeps plain HTTP away."""
    monkeypatch.setattr(get_settings(), "cookie_domain", "example.org")

    response = await send(
        auth_app_client,
        "POST",
        "/auth/login",
        json={"email": test_user["email"], "password": test_user["password"]},
    )

    assert response.status_code == 200, response.text
    assert set_cookies(response, SESSION) == []
    [cookie] = set_cookies(response, "__Secure-refresh_token")
    assert "secure" in cookie
    assert cookie["domain"] == "example.org"
    refreshed = await send(
        auth_app_client, "POST", "/auth/refresh", f"__Secure-refresh_token={cookie['value']}"
    )
    assert refreshed.status_code == 200, refreshed.text
