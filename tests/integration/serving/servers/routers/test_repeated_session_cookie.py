"""A session cookie the browser sends more than once, against a real database.

Another host of the site can set a cookie under the session cookie's name, for
the whole site (``Domain=<site>``) or on a longer path, and the browser then
sends that copy beside its own. Which one is the browser's cannot be told, so
no copy is used: a route that reads only the cookie answers 401 and expires
every copy, a sign-out expires them all, and a sign-in starts a browser session
of its own.

Run with: make test-db
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import jwt
import pytest
import pytest_asyncio

from serving.auth.browser_sessions import create_refresh_token
from serving.auth.cookies import MAX_COPIES, MAX_HOST_LABELS, MAX_PATHS
from serving.servers.routers import auth_routes, internal
from serving.servers.routers.auth_routes import hash_refresh_token
from serving.utils.jwt import get_jwt_secret
from tests.fixtures.auth_helpers import seed_test_user

if TYPE_CHECKING:
    from httpx import AsyncClient, Response

pytest_plugins = ["tests.fixtures.auth_backend"]

pytestmark = pytest.mark.dbtest

#: The host the browser addressed, as the console's relay names it to the gateway.
CONSOLE_HOST = "console.example.org"
#: Where a copy another host set can lie: the whole site, on ``/`` or ``/auth``.
PLANTED = {("example.org", "/"), ("example.org", "/auth"), (None, "/auth")}


def session_cookies(response: Response) -> list[dict[str, Any]]:
    """Each ``Set-Cookie`` for the session cookie in *response*, in order, parsed."""
    found = []
    for header in response.headers.get_list("set-cookie"):
        pair, *attributes = header.split(";")
        name, _, value = pair.partition("=")
        if name.strip() != "refresh_token":
            continue
        cookie: dict[str, Any] = {"value": value.strip().strip('"')}
        for attribute in attributes:
            key, _, setting = attribute.strip().partition("=")
            cookie[key.lower()] = setting
        found.append(cookie)
    return found


def expired_places(response: Response) -> set[tuple[str | None, str]]:
    """The (domain, path) of every session cookie *response* expires."""
    return {
        (cookie.get("domain"), cookie["path"])
        for cookie in session_cookies(response)
        if cookie.get("max-age") == "0"
    }


def subject(response: Response) -> str:
    """The account an access token in *response* was issued to."""
    token = response.json()["access_token"]
    return jwt.decode(token, get_jwt_secret(), algorithms=["HS256"])["sub"]


async def send(client: AsyncClient, method: str, url: str, *copies: str, **kwargs: Any) -> Response:
    """Send a request whose ``Cookie`` header carries each of *copies* as the session cookie."""
    client.cookies.clear()
    headers = {"X-Forwarded-Host": CONSOLE_HOST, **kwargs.pop("headers", {})}
    if copies:
        headers["Cookie"] = "; ".join(f"refresh_token={copy}" for copy in copies)
    return await client.request(method, url, headers=headers, **kwargs)


async def sign_in(client: AsyncClient, user: dict[str, Any], *copies: str) -> Response:
    response = await send(
        client,
        "POST",
        "/auth/login",
        *copies,
        json={"email": user["email"], "password": user["password"]},
    )
    assert response.status_code == 200, response.text
    return response


def cookie_set_by(response: Response) -> str:
    """The session cookie *response* leaves the browser holding."""
    cookies = session_cookies(response)
    assert cookies and cookies[-1].get("max-age") != "0", cookies
    return cookies[-1]["value"]


async def refreshed_subject(client: AsyncClient, cookie: str) -> str | None:
    response = await send(client, "POST", "/auth/refresh", cookie)
    return subject(response) if response.status_code == 200 else None


@pytest_asyncio.fixture
async def stranger(auth_backend, test_user) -> dict[str, Any]:
    """The account behind the copy another host set: its own, signed in elsewhere."""
    operational_store, _, _, _ = auth_backend
    return await seed_test_user(
        operational_store, email=f"stranger_{uuid4().hex[:12]}@signuptest.dev"
    )


@pytest_asyncio.fixture
async def own(auth_app_client, test_user) -> str:
    """The browser's own session cookie, for *test_user*."""
    return cookie_set_by(await sign_in(auth_app_client, test_user))


@pytest_asyncio.fixture
async def planted(auth_app_client, stranger) -> str:
    """The cookie another host sets in the browser: the stranger's session."""
    return cookie_set_by(await sign_in(auth_app_client, stranger))


def refused(response: Response) -> None:
    assert response.status_code == 401, response.text
    assert response.json()["error"]["type"] == "session_cookie_repeated"
    assert "access_token" not in response.json()
    assert expired_places(response) >= PLANTED
    # The browser's own copy, where the gateway keeps it.
    assert (None, "/") in expired_places(response)


@pytest.mark.asyncio
@pytest.mark.parametrize("planted_last", [True, False])
async def test_a_refresh_is_refused_and_every_copy_expired(
    auth_app_client, test_user, stranger, own, planted, planted_last
):
    copies = (own, planted) if planted_last else (planted, own)

    refused(await send(auth_app_client, "POST", "/auth/refresh", *copies))

    # Neither copy was used, so neither session moved: each still refreshes alone.
    assert await refreshed_subject(auth_app_client, own) == test_user["id"]
    assert await refreshed_subject(auth_app_client, planted) == stranger["id"]


@pytest.mark.asyncio
async def test_the_account_chooser_lists_neither_copy(auth_app_client, own, planted):
    refused(await send(auth_app_client, "GET", "/auth/accounts", own, planted))


@pytest.mark.asyncio
async def test_switching_is_refused(auth_app_client, test_user, stranger, own, planted):
    response = await send(
        auth_app_client, "POST", "/auth/switch", own, planted, json={"user_id": stranger["id"]}
    )

    refused(response)
    assert await refreshed_subject(auth_app_client, own) == test_user["id"]


@pytest.mark.asyncio
async def test_removing_an_account_is_refused(auth_app_client, test_user, own, planted):
    response = await send(
        auth_app_client, "DELETE", f"/auth/accounts/{test_user['id']}", planted, own
    )

    refused(response)
    assert await refreshed_subject(auth_app_client, own) == test_user["id"]


@pytest.mark.asyncio
async def test_logout_all_signs_out_every_session_a_copy_names(
    auth_app_client, auth_backend, own, planted
):
    operational_store, _, _, _ = auth_backend

    response = await send(auth_app_client, "POST", "/auth/logout-all", own, planted)

    assert response.status_code == 200, response.text
    assert expired_places(response) >= PLANTED | {(None, "/")}
    for cookie in (own, planted):
        row = await operational_store.get_browser_session(hash_refresh_token(cookie))
        assert row is not None and row["revoked"]
        assert await refreshed_subject(auth_app_client, cookie) is None


@pytest.mark.asyncio
async def test_logout_expires_every_copy(auth_app_client, test_user, stranger, planted):
    signed_in = await sign_in(auth_app_client, test_user)
    own = cookie_set_by(signed_in)
    bearer = {"Authorization": f"Bearer {signed_in.json()['access_token']}"}

    response = await send(auth_app_client, "POST", "/auth/logout", own, planted, headers=bearer)

    assert response.status_code == 200, response.text
    # A copy left behind would be the browser's session once its own was gone.
    assert expired_places(response) >= PLANTED | {(None, "/")}
    assert await refreshed_subject(auth_app_client, own) is None
    # Expiring a copy acts as nobody: the other host's session is its own business.
    assert await refreshed_subject(auth_app_client, planted) == stranger["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("planted_last", [True, False])
async def test_a_sign_in_starts_a_browser_session_of_its_own(
    auth_app_client, test_user, stranger, planted, planted_last
):
    earlier = cookie_set_by(await sign_in(auth_app_client, stranger))
    copies = (earlier, planted) if planted_last else (planted, earlier)

    response = await sign_in(auth_app_client, test_user, *copies)

    # Every copy is expired ahead of the new cookie, which a browser applies last.
    cookies = session_cookies(response)
    assert all(cookie.get("max-age") == "0" for cookie in cookies[:-1])
    assert expired_places(response) >= PLANTED | {(None, "/")}
    cookie = cookie_set_by(response)
    assert cookie not in copies
    listing = await send(auth_app_client, "GET", "/auth/accounts", cookie)
    assert [account["id"] for account in listing.json()["accounts"]] == [test_user["id"]]
    assert await refreshed_subject(auth_app_client, planted) == stranger["id"]


@pytest.mark.asyncio
async def test_pgadmin_admits_no_copy(auth_app_client, auth_test_app, auth_backend, own, stranger):
    operational_store, _, _, _ = auth_backend
    auth_test_app.include_router(internal.router)
    await operational_store.update_user_fields(stranger["id"], role="admin")
    admin = cookie_set_by(await sign_in(auth_app_client, stranger))
    assert (await send(auth_app_client, "GET", "/internal/verify-admin", admin)).status_code == 200

    response = await send(auth_app_client, "GET", "/internal/verify-admin", own, admin)

    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forwarded_host",
    [
        # 8 KB of labels once answered with 16,000 Set-Cookie headers (66 MB).
        ".".join(["a"] * 4000),
        # A list of hosts: only the first is the host the browser addressed.
        ", ".join(f"h{index}.a.b.c.d.e.f" for index in range(500)),
    ],
)
async def test_a_host_named_by_the_request_cannot_make_the_answer_grow(
    auth_app_client, forwarded_host
):
    # No account and no Origin: anyone can send this.
    response = await send(
        auth_app_client,
        "GET",
        "/auth/accounts",
        "x",
        "y",
        headers={"X-Forwarded-Host": forwarded_host},
    )

    assert response.status_code == 401, response.text
    assert response.json()["error"]["type"] == "session_cookie_repeated"
    assert len(response.headers.get_list("set-cookie")) <= (MAX_HOST_LABELS + 1) * MAX_PATHS


@pytest.mark.asyncio
async def test_logout_all_looks_up_only_so_many_copies(
    auth_app_client, auth_backend, test_user, own, monkeypatch
):
    operational_store, _, _, _ = auth_backend
    lookups: list[str] = []
    original = operational_store.get_browser_session

    async def counting(secret_hash: str):
        lookups.append(secret_hash)
        return await original(secret_hash)

    monkeypatch.setattr(operational_store, "get_browser_session", counting)
    # Copies on longer paths come first; the browser's own, on /, comes last.
    planted = [f"planted-{index:03d}" for index in range(500)]

    response = await send(auth_app_client, "POST", "/auth/logout-all", *planted, own)

    assert response.status_code == 200, response.text
    assert len(lookups) <= MAX_COPIES
    assert hash_refresh_token(own) in lookups
    monkeypatch.setattr(operational_store, "get_browser_session", original)
    assert await refreshed_subject(auth_app_client, own) is None


@pytest.mark.asyncio
async def test_a_sign_in_hands_nothing_to_whoever_rotated_the_cookie_meanwhile(
    auth_app_client, auth_backend, test_user, stranger, planted, monkeypatch
):
    """A single planted copy, and its owner's own refresh, between reading it and signing in.

    The browser holds only the copy another host set, so the sign-in joins
    the stranger's browser session. The stranger refreshes that value before
    the sign-in adds the account: the value the browser presented no longer
    names the session, and only the stranger holds the one that does. The
    account must not be added there, or the stranger's next refresh would act
    as it.
    """
    _, _, db_logger, _ = auth_backend
    rotated = create_refresh_token()
    original = auth_routes.complete_sign_in

    async def stranger_refreshes_first(op_store, response, browser, **kwargs):
        assert await op_store.rotate_browser_session(
            browser.id,
            current_secret_hash=hash_refresh_token(planted),
            new_secret_hash=hash_refresh_token(rotated),
        )
        return await original(op_store, response, browser, **kwargs)

    monkeypatch.setattr(auth_routes, "complete_sign_in", stranger_refreshes_first)
    response = await send(
        auth_app_client,
        "POST",
        "/auth/login",
        planted,
        json={"email": test_user["email"], "password": test_user["password"]},
    )
    monkeypatch.setattr(auth_routes, "complete_sign_in", original)

    assert response.status_code == 401, response.text
    assert "access_token" not in response.text
    assert session_cookies(response) == []
    # The stranger's value still acts as the stranger, in a browser that holds
    # the stranger alone.
    refreshed = await send(auth_app_client, "POST", "/auth/refresh", rotated)
    assert subject(refreshed) == stranger["id"]
    listing = await send(auth_app_client, "GET", "/auth/accounts", cookie_set_by(refreshed))
    assert [account["id"] for account in listing.json()["accounts"]] == [stranger["id"]]
    # The session the sign-in opened is revoked: nothing can reach it.
    async with db_logger.pool.acquire() as conn:
        revoked = await conn.fetch(
            "SELECT revoked FROM auth_sessions WHERE user_id = $1", test_user["id"]
        )
    assert [row["revoked"] for row in revoked] == [True]
    # Refused, and recorded as refused with what refused it; not signed in, so
    # no last sign-in either.
    async with db_logger.pool.acquire() as conn:
        events = await conn.fetch(
            "SELECT outcome, failure_reason FROM login_events WHERE user_id = $1 ORDER BY id",
            test_user["id"],
        )
        last_login_at = await conn.fetchval(
            "SELECT last_login_at FROM users WHERE id = $1", test_user["id"]
        )
    assert [tuple(event) for event in events] == [("failure", "browser_session_changed")]
    assert last_login_at is None

    # The browser still holds the value it presented, which names nothing now:
    # signing in again starts a browser session of its own.
    again = await sign_in(auth_app_client, test_user, planted)
    mine = await send(auth_app_client, "GET", "/auth/accounts", cookie_set_by(again))
    assert [account["id"] for account in mine.json()["accounts"]] == [test_user["id"]]
