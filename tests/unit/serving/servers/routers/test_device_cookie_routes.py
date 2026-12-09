"""Device cookies through the routes: earned by signing in, honoured at the next sign-in.

The test client connects from loopback, which the backend resolves to
``"unknown"`` -- what it sees for every browser behind the console's proxy
without trusted-proxy settings. So unless a test says otherwise, every request
here shares one address: the attacker's and the administrator's alike.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from starlette.requests import Request

from serving.config.settings import get_settings, settings
from serving.servers.deps import get_db_logger, get_operational_store
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import auth_routes, setup as setup_routes
from serving.setup_state import init_setup_state
from serving.utils import device_cookie, password as password_utils
from serving.utils.device_cookie import LIFETIME_SECONDS, device_cookie_name, recognized_device
from tests.fixtures import browser_sessions

ADMIN_ID = "u-admin"
PASSWORD = "Str0ngPassword"
SETUP_CODE = "ABCDEFGHJKLM"


def _account(user_id: str, login_name: str) -> dict[str, Any]:
    return {
        "id": user_id,
        "email": None,
        "login_name": login_name,
        "user_name": login_name,
        "role": "admin",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2026, 10, 10, tzinfo=UTC),
        "last_login_at": None,
        "password_hash": "unused",
        "preferences": {},
    }


@pytest.fixture
def op_store() -> MagicMock:
    store = MagicMock()
    users: dict[str, dict[str, Any]] = {}

    async def _create_first_admin(**kwargs: Any) -> bool:
        users[kwargs["user_id"]] = _account(kwargs["user_id"], kwargs["login_name"])
        return True

    async def _by_id(user_id: str) -> dict[str, Any] | None:
        return users.get(user_id)

    async def _by_login_name(login_name: str) -> dict[str, Any] | None:
        return next((row for row in users.values() if row["login_name"] == login_name), None)

    store.users = users
    store.get_or_create_setup_code = AsyncMock(return_value=SETUP_CODE)
    store.create_first_admin = AsyncMock(side_effect=_create_first_admin)
    store.get_user_by_id = AsyncMock(side_effect=_by_id)
    store.get_user_by_login_name = AsyncMock(side_effect=_by_login_name)
    store.get_user_by_email = AsyncMock(return_value=None)
    store.record_login_event = AsyncMock()
    store.update_user_last_login = AsyncMock()
    store.update_user_fields = AsyncMock()
    store.create_session = AsyncMock(return_value=True)
    browser_sessions.install(store)
    return store


@pytest.fixture
def app(op_store: MagicMock, monkeypatch) -> FastAPI:
    app = FastAPI()
    app.include_router(auth_routes.router)
    app.include_router(setup_routes.router)
    install_exception_handlers(app)
    app.dependency_overrides[get_operational_store] = lambda: op_store
    app.dependency_overrides[get_db_logger] = lambda: None
    monkeypatch.setattr(password_utils, "verify_password", lambda plain, _hash: plain == PASSWORD)
    for name, value in (
        ("login_rate_limit_per_15min", 5),
        ("login_account_rate_limit_per_15min", 50),
        ("login_rate_limit_per_hour_per_ip", 20),
        ("signup_require_email_verification", False),
        ("refresh_token_cookie_name", "refresh_token"),
        ("cookie_secure", True),
        ("cookie_samesite", "lax"),
    ):
        monkeypatch.setattr(settings, name, value)
    return app


async def _send(
    app: FastAPI,
    method: str,
    url: str,
    *,
    client_ip: str = "127.0.0.1",
    cookies: dict[str, str] | None = None,
    **kwargs: Any,
) -> Response:
    transport = ASGITransport(app=app, raise_app_exceptions=False, client=(client_ip, 123))
    async with AsyncClient(transport=transport, base_url="http://test", cookies=cookies) as client:
        return await client.request(method, url, **kwargs)


async def _login(
    app: FastAPI,
    password: str = PASSWORD,
    *,
    login_name: str = "admin",
    device: str | None = None,
    client_ip: str = "127.0.0.1",
) -> Response:
    return await _send(
        app,
        "POST",
        "/auth/login",
        client_ip=client_ip,
        cookies={device_cookie_name(): device} if device else None,
        json={"email": login_name, "password": password},
    )


def _set_cookie(resp: Response, name: str) -> str | None:
    return next((h for h in resp.headers.get_list("set-cookie") if h.startswith(f"{name}=")), None)


def _value(header: str | None) -> str | None:
    return header.split(";", 1)[0].split("=", 1)[1] if header else None


def _device(resp: Response) -> str | None:
    return _value(_set_cookie(resp, device_cookie_name()))


def _recognized(value: str | None, identifier: str) -> bool:
    cookie = f"{device_cookie_name()}={value}".encode()
    request = Request({"type": "http", "headers": [(b"cookie", cookie)]})
    return recognized_device(request, identifier) is not None


def _tampered(value: str) -> str:
    raw = bytearray(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    raw[-1] ^= 1
    return base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode()


async def test_sign_in_sets_a_device_cookie_for_the_account(app, op_store):
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")

    resp = await _login(app)

    assert resp.status_code == 200, resp.text
    header = _set_cookie(resp, "refresh_token_device")
    assert header is not None
    attributes = {part.strip().lower() for part in header.split(";")[1:]}
    assert {"httponly", "secure", "path=/auth", "samesite=lax"} <= attributes
    assert f"max-age={LIFETIME_SECONDS}" in attributes
    assert _recognized(_value(header), "admin")


async def test_setup_sign_in_sets_a_device_cookie(app, op_store):
    await init_setup_state(op_store)

    resp = await _send(
        app,
        "POST",
        "/auth/setup/admin",
        json={"setup_code": SETUP_CODE, "login_name": "admin", "password": PASSWORD},
    )

    assert resp.status_code == 200, resp.text
    assert _recognized(_device(resp), "admin")


async def test_a_recognized_browser_signs_in_while_its_shared_address_is_locked_out(app, op_store):
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    device = _device(await _login(app))  # the administrator, earlier, on this browser
    assert device

    # A stranger behind the same proxy guesses until the account's window for
    # unresolved clients is spent, and from ten addresses of their own, the
    # account-wide one.
    for _ in range(25):
        assert (await _login(app, "guess")).status_code in (401, 429)
    for n in range(10):
        for _ in range(5):
            await _login(app, "guess", client_ip=f"1.2.3.{n + 1}")

    # Without the cookie the right password is refused here and anywhere else.
    shared = await _login(app)
    assert (shared.status_code, shared.headers["Retry-After"]) == (429, "900")
    elsewhere = await _login(app, client_ip="5.6.7.8")
    assert (elsewhere.status_code, elsewhere.headers["Retry-After"]) == (429, "900")

    # With it, the administrator's browser signs in, and its entry is rotated.
    resp = await _login(app, device=device)
    assert resp.status_code == 200, resp.text
    rotated = _device(resp)
    assert rotated and rotated != device

    # The browser's own window still applies: five wrong passwords, then even
    # the right one waits.
    for _ in range(5):
        assert (await _login(app, "guess", device=rotated)).status_code == 401
    blocked = await _login(app, device=rotated)
    assert (blocked.status_code, blocked.headers["Retry-After"]) == (429, "900")


async def test_presenting_each_new_entry_in_turn_is_still_limited(app, op_store):
    """Every sign-in rotates the entry, which must not hand out a fresh allowance.

    Replaying the newest entry each time used to sign the account in without
    limit, each sign-in running Argon2id on the only worker and writing a
    session. The account's recognized browsers share its account-wide budget;
    past it they are limited like any other browser, here by the address's
    own window.
    """
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    device = _device(await _login(app, client_ip="5.6.7.8"))

    for _ in range(50 + 5):
        resp = await _login(app, device=device)
        assert resp.status_code == 200, resp.text
        device = _device(resp)

    blocked = await _login(app, device=device)
    assert (blocked.status_code, blocked.headers["Retry-After"]) == (429, "900")
    # Nobody without an entry spent any of it: a fresh browser elsewhere is
    # limited by the windows it shares, not refused for the account's browsers.
    assert (await _login(app, client_ip="9.9.9.9")).status_code == 200


async def test_no_exemption_without_a_valid_entry_for_the_account(app, op_store, monkeypatch):
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    op_store.users["u-ops"] = _account("u-ops", "ops")
    admin_device = _device(await _login(app))
    ops_device = _device(await _login(app, login_name="ops"))
    assert admin_device and ops_device
    for _ in range(25):
        await _login(app, "guess")

    for value in (_tampered(admin_device), ops_device, "not-an-entry"):
        resp = await _login(app, device=value)
        assert (resp.status_code, resp.headers["Retry-After"]) == (429, "900")

    issued_at = device_cookie._now()
    monkeypatch.setattr(device_cookie, "_now", lambda: issued_at + LIFETIME_SECONDS + 1)
    expired = await _login(app, device=admin_device)
    assert expired.status_code == 429

    monkeypatch.setattr(device_cookie, "_now", lambda: issued_at)
    assert (await _login(app, device=admin_device)).status_code == 200


async def test_a_failed_sign_in_on_a_recognized_browser_is_answered_like_any_other(app, op_store):
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    device = _device(await _login(app))

    plain = await _login(app, "guess", client_ip="5.6.7.8")
    recognized = await _login(app, "guess", device=device)
    nobody = await _login(app, login_name="nobody", device=device)

    assert plain.status_code == recognized.status_code == nobody.status_code == 401
    assert recognized.json() == plain.json() == nobody.json()
    # Nothing is issued, rotated or cleared on a failure.
    assert _set_cookie(recognized, device_cookie_name()) is None
    assert _set_cookie(nobody, device_cookie_name()) is None


async def test_signing_out_keeps_the_device_cookie(app, op_store):
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    signed_in = await _login(app)
    device = _device(signed_in)
    refresh = _value(_set_cookie(signed_in, "refresh_token"))
    assert device and refresh

    resp = await _send(
        app,
        "POST",
        "/auth/logout",
        cookies={"refresh_token": refresh, device_cookie_name(): device},
        headers={"Authorization": f"Bearer {signed_in.json()['access_token']}"},
    )

    assert resp.status_code == 200, resp.text
    assert _set_cookie(resp, "refresh_token") is not None  # the session cookie goes
    assert _set_cookie(resp, device_cookie_name()) is None  # the device cookie stays
    assert _recognized(device, "admin")


async def test_entries_kept_from_before_a_password_reset_cannot_lock_out_the_owner(app, op_store):
    """The reported case: a former holder of the password keeps ten browsers' entries.

    Entries outlive a reset by up to 180 days, and their failed guesses used
    to fill the account's one window for recognized browsers, so the owner's
    own browser was refused. Entries now carry the password they were issued
    under; the owner's browser, recognized under the new one, shares nothing
    with them.
    """
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    stale = [_device(await _login(app, client_ip=f"1.2.3.{n + 1}")) for n in range(10)]
    # The owner's other browser, also signed in before the reset.
    kept = _device(await _login(app, client_ip="9.9.9.9"))
    assert all(stale) and kept

    # The owner resets the password, then signs in on their own browser.
    op_store.users[ADMIN_ID]["password_hash"] = "a-new-hash"
    mine = _device(await _login(app, client_ip="5.6.7.8"))
    assert mine

    # Every kept entry guesses until its own window is spent.
    for entry in stale:
        for _ in range(5):
            assert (await _login(app, "guess", device=entry)).status_code == 401
        assert (await _login(app, "guess", device=entry)).status_code == 429

    resp = await _login(app, device=mine)
    assert resp.status_code == 200, resp.text
    # A browser still holding an entry from before the reset shares the full
    # window, so it is limited like any browser, by its own address's
    # windows: signed in, not refused.
    resp = await _login(app, device=kept, client_ip="9.9.9.9")
    assert resp.status_code == 200, resp.text


# -- clients whose address cannot be resolved ---------------------------------------
#
# Loopback is unresolved here, as every browser behind an untrusted proxy is.
# One such client must not lock the rest out; each account stays guarded.


async def test_one_unresolved_client_cannot_lock_out_the_others(app, op_store, monkeypatch):
    """The reported case, and the review's: invented names from "unknown", then the owner.

    Behind an untrusted proxy every browser reads "unknown". The owner signs
    in; a stranger with no device cookie tries one wrong password at each of
    fifty invented names; the owner, from a fresh browser, still signs in --
    and the password is actually checked.
    """
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    checked: list[str] = []
    monkeypatch.setattr(
        password_utils,
        "verify_password",
        lambda plain, _hash: checked.append(plain) or plain == PASSWORD,
    )
    assert (await _login(app)).status_code == 200

    for n in range(50):
        assert (await _login(app, "guess", login_name=f"invented-{n}")).status_code == 401

    checked.clear()
    resp = await _login(app)
    assert resp.status_code == 200, resp.text
    assert checked == [PASSWORD]


async def test_guesses_at_one_name_are_still_bounded_for_that_name(app, op_store):
    """Per account, from every unresolved browser together: five a window."""
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    op_store.users["u-ops"] = _account("u-ops", "ops")
    for _ in range(5):
        assert (await _login(app, "guess")).status_code == 401

    limited = await _login(app)
    assert (limited.status_code, limited.headers["Retry-After"]) == (429, "900")
    # Another account, and the same one from a resolved address, are untouched.
    assert (await _login(app, login_name="ops")).status_code == 200
    assert (await _login(app, client_ip="5.6.7.8")).status_code == 200


async def test_a_resolved_public_client_keeps_its_hourly_window(app, op_store):
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    for n in range(20):
        resp = await _login(app, "guess", login_name=f"nobody-{n}", client_ip="8.8.8.8")
        assert resp.status_code == 401
    blocked = await _login(app, client_ip="8.8.8.8")
    assert (blocked.status_code, blocked.headers["Retry-After"]) == (429, "3600")
    assert (await _login(app, client_ip="8.8.4.4")).status_code == 200


async def test_a_resolved_ipv6_client_is_counted_by_its_64(app, op_store):
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    for n in range(20):
        resp = await _login(
            app, "guess", login_name=f"nobody-{n}", client_ip=f"2606:4700:10:20::{n + 1:x}"
        )
        assert resp.status_code == 401
    rotated = await _login(app, client_ip="2606:4700:10:20:ffff::1")
    assert (rotated.status_code, rotated.headers["Retry-After"]) == (429, "3600")
    assert (await _login(app, client_ip="2606:4700:10:21::1")).status_code == 200


async def test_a_trusted_proxys_forwarded_client_is_counted_by_its_own_address(
    app, op_store, monkeypatch
):
    """Behind a trusted proxy each browser has its own windows again."""
    from unittest.mock import patch as mock_patch

    from serving.config.settings import Settings

    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")
    trusted = Settings(trust_proxy_headers=True, trusted_proxies="127.0.0.1/32")

    async def _via_proxy(password: str, forwarded_for: str, login_name: str = "admin"):
        with mock_patch("serving.utils.request_ip.get_settings", return_value=trusted):
            return await _send(
                app,
                "POST",
                "/auth/login",
                headers={"X-Forwarded-For": forwarded_for},
                json={"email": login_name, "password": password},
            )

    for n in range(20):
        assert (await _via_proxy("guess", "93.184.216.34", f"nobody-{n}")).status_code == 401
    blocked = await _via_proxy(PASSWORD, "93.184.216.34")
    assert (blocked.status_code, blocked.headers["Retry-After"]) == (429, "3600")
    # The owner, forwarded by the same proxy from another address, signs in.
    assert (await _via_proxy(PASSWORD, "1.1.1.1")).status_code == 200


async def test_a_host_prefixed_session_cookie_keeps_what_its_prefix_needs(
    app, op_store, monkeypatch
):
    """``REFRESH_TOKEN_COOKIE_NAME=__Host-refresh_token``, which no other host can set."""
    # The session cookie's helpers read get_settings(), the device cookie the
    # module's ``settings``; an earlier test may have left them two objects.
    for configured in (settings, get_settings()):
        monkeypatch.setattr(configured, "refresh_token_cookie_name", "__Host-refresh_token")
        monkeypatch.setattr(configured, "cookie_secure", True)
        monkeypatch.setattr(configured, "cookie_domain", None)
    op_store.users[ADMIN_ID] = _account(ADMIN_ID, "admin")

    resp = await _login(app)

    assert resp.status_code == 200, resp.text
    session = _set_cookie(resp, "__Host-refresh_token")
    assert session is not None
    attributes = {part.strip().lower() for part in session.split(";")[1:]}
    assert {"httponly", "secure", "path=/"} <= attributes
    assert not any(attribute.startswith("domain=") for attribute in attributes)
    # A browser drops a __Host- cookie on any path but `/`: the device cookie
    # keeps /auth under a name without the prefix.
    device = _set_cookie(resp, "refresh_token_device")
    assert device is not None and "path=/auth" in device.lower()
    assert _recognized(_value(device), "admin")
    refreshed = await _send(
        app, "POST", "/auth/refresh", cookies={"__Host-refresh_token": _value(session)}
    )
    assert refreshed.status_code == 200, refreshed.text
