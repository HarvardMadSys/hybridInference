"""Opening a sign-up verification link verifies nothing; its owner's request does (Postgres).

Whoever signs up types the address, and the link goes to whoever reads that
mailbox, and to whatever scans it: a scanner that opens the link, even one that
runs the page's script, must not verify an address for someone else. The
console's page describes the link when it loads
(``POST /auth/verify-email/preview``, which writes nothing) and verifies it only
when its reader presses the button (``POST /auth/verify-email``).
``GET /auth/verify-email`` keeps verifying, for the clients that call it. A
link that adds an address to an existing account is only described by every
route: that account confirms it signed in (``POST /auth/email/bind/confirm``).

Run with: make test-db-local ARGS="tests/integration/serving/servers/routers/test_verify_email_link_postgres.py"
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from serving.auth.mail_links import hash_link_token
from serving.config.settings import get_settings
from serving.servers.routers import auth_routes
from tests.fixtures.auth_factories import create_signup_request
from tests.fixtures.auth_helpers import seed_test_user

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

ADDRESS = "new-member@example.edu"
PASSWORD = "Owner-Pass-12345"
_LINK = re.compile(r"/verify-email\?token=([A-Za-z0-9_\-]+)")


def _settings_alone():
    """No runtime settings: the gateway reads the verification switch from ``Settings``."""
    raise RuntimeError("RuntimeSettings not initialized")


@pytest.fixture
def deployment(auth_env, monkeypatch):
    """Open sign-up that requires verification, as a deployment runs."""
    settings = get_settings()
    monkeypatch.setattr(
        "serving.config.runtime_settings.get_runtime_settings_instance", _settings_alone
    )
    monkeypatch.setattr(settings, "signup_require_email_verification", True)
    monkeypatch.setattr(settings, "admin_emails", "")
    return settings


@pytest.fixture
def mailbox(monkeypatch):
    """Every mail the gateway sends, as ``send_email`` was called."""
    sent = MagicMock(return_value=True)
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: True)
    monkeypatch.setattr("serving.utils.email.send_email", sent)
    return sent


def _link_token(mailbox: MagicMock, address: str) -> str:
    [text] = [call.args[3] for call in mailbox.call_args_list if call.args[0] == address]
    return _LINK.search(text).group(1)


async def _signed_up(client, mailbox) -> tuple[str, str]:
    """Sign *ADDRESS* up; return the account and the token its mail carried."""
    signup = await client.post(
        "/auth/signup", json=create_signup_request(email=ADDRESS, password=PASSWORD)
    )
    assert signup.status_code == 201, signup.text
    return signup.json()["user_id"], _link_token(mailbox, ADDRESS)


async def _verified(op_store, user_id: str) -> bool:
    return (await op_store.get_user_by_id(user_id))["email_verified"]


async def _sign_in(client):
    return await client.post("/auth/login", json={"email": ADDRESS, "password": PASSWORD})


async def test_opening_a_sign_up_link_verifies_nothing_until_its_owner_asks(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    op_store = auth_backend[0]
    user_id, token = await _signed_up(auth_app_client, mailbox)

    # The page loads, as often as a scanner likes: it learns the address, and
    # nothing is written.
    for _ in range(2):
        opened = await auth_app_client.post("/auth/verify-email/preview", json={"token": token})
        assert opened.status_code == 200, opened.text
        assert (opened.json()["email_verified"], opened.json()["email"]) == (False, ADDRESS)
        assert opened.json()["bind"] is None
    assert await _verified(op_store, user_id) is False
    refused = await _sign_in(auth_app_client)
    assert refused.status_code == 403, refused.text

    # Its owner presses the button.
    verified = await auth_app_client.post("/auth/verify-email", json={"token": token})

    assert (verified.status_code, verified.json()["email_verified"]) == (200, True)
    assert await _verified(op_store, user_id) is True
    signed_in = await _sign_in(auth_app_client)
    assert signed_in.status_code == 200, signed_in.text
    # The link now only reports what happened, whichever route reads it.
    again = await auth_app_client.post("/auth/verify-email/preview", json={"token": token})
    assert (again.status_code, again.json()["email_verified"]) == (200, True)
    assert again.json()["email"] is None


async def test_the_get_route_still_verifies_for_the_clients_that_call_it(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    op_store = auth_backend[0]
    user_id, token = await _signed_up(auth_app_client, mailbox)

    opened = await auth_app_client.get("/auth/verify-email", params={"token": token})

    assert (opened.status_code, opened.json()["email_verified"]) == (200, True)
    assert await _verified(op_store, user_id) is True


async def test_a_used_link_of_an_unverified_account_is_verified_only_on_request(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    """A link marked used whose account is not verified is repaired, but not by a look."""
    op_store, _, db_logger, _ = auth_backend
    user_id, token = await _signed_up(auth_app_client, mailbox)
    async with db_logger.pool.acquire() as conn:
        await conn.execute(
            "UPDATE email_verification_tokens SET used_at = NOW() WHERE token = $1",
            hash_link_token(token),
        )

    opened = await auth_app_client.post("/auth/verify-email/preview", json={"token": token})

    assert (opened.status_code, opened.json()["email_verified"]) == (200, False)
    assert opened.json()["email"] == ADDRESS
    assert await _verified(op_store, user_id) is False

    verified = await auth_app_client.post("/auth/verify-email", json={"token": token})

    assert (verified.status_code, verified.json()["email_verified"]) == (200, True)
    assert await _verified(op_store, user_id) is True


async def test_a_dead_link_is_refused_by_the_page_as_by_the_link(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    _, _, db_logger, _ = auth_backend
    _, token = await _signed_up(auth_app_client, mailbox)
    unknown = await auth_app_client.post(
        "/auth/verify-email/preview", json={"token": "not-a-link-anyone-was-sent"}
    )
    async with db_logger.pool.acquire() as conn:
        await conn.execute(
            "UPDATE email_verification_tokens SET expires_at = $2 WHERE token = $1",
            hash_link_token(token),
            datetime.now(UTC) - timedelta(minutes=1),
        )
    expired = await auth_app_client.post("/auth/verify-email/preview", json={"token": token})
    by_get = await auth_app_client.get("/auth/verify-email", params={"token": token})

    assert (unknown.status_code, unknown.json()["detail"]) == (400, "Invalid verification token.")
    assert expired.status_code == by_get.status_code == 400
    assert expired.json()["detail"] == by_get.json()["detail"]
    assert "expired" in expired.json()["detail"]


async def test_a_bind_link_is_only_described_by_every_route(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    """Asking to verify a link that adds an address binds nothing: the account confirms it."""
    op_store = auth_backend[0]
    owner = await seed_test_user(op_store, email="owner@example.edu")
    signed_in = await auth_app_client.post(
        "/auth/login", json={"email": "owner@example.edu", "password": "SecurePass123!"}
    )
    assert signed_in.status_code == 200, signed_in.text
    headers = {"Authorization": f"Bearer {signed_in.json()['access_token']}"}
    asked = await auth_app_client.post(
        "/auth/email/bind",
        json={"email": ADDRESS, "password": "SecurePass123!"},
        headers=headers,
    )
    assert asked.status_code == 200, asked.text
    token = _link_token(mailbox, ADDRESS)

    described = await auth_app_client.post("/auth/verify-email/preview", json={"token": token})
    pressed = await auth_app_client.post("/auth/verify-email", json={"token": token})

    for answer in (described, pressed):
        assert answer.status_code == 200, answer.text
        assert answer.json()["email_verified"] is False
        assert answer.json()["bind"]["email"] == ADDRESS
    row = await op_store.get_user_by_id(owner["id"])
    assert row["email"] == "owner@example.edu"
    assert await op_store.get_user_by_email(ADDRESS) is None
