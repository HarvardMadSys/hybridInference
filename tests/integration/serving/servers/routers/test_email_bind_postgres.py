"""Binding an email address to a signed-in account, over HTTP against the real store.

``POST /auth/email/bind`` asks for an address on an account the caller already
holds; the address's owner only follows the link mailed to it. An
``ADMIN_EMAILS`` address promotes the account that holds it on its next token,
so a listed address must never reach an account that is not an administrator
already: neither at the request nor when the link is followed, which may be
after the list changed. The mail must say that an existing account asked, and
name it, so the owner of an address can tell someone else's request from their
own.

Run with: make test-db-local ARGS="tests/integration/serving/servers/routers/test_email_bind_postgres.py"
"""

from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

from serving.config.settings import get_settings
from serving.servers.routers import auth_routes
from tests.fixtures.auth_factories import create_signup_request
from tests.fixtures.auth_helpers import seed_test_user

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

#: Listed in ADMIN_EMAILS when a test says so; nobody has an account with it.
LISTED = "ops-lead@example.edu"
REQUESTER = "requester@requester-mail.edu"
PASSWORD = "SecurePass123!"  # seed_test_user's default
REFUSED = "Email address cannot be bound to this account."

_LINK = re.compile(r"/verify-email\?token=([A-Za-z0-9_\-]+)")


@pytest.fixture
def deployment(auth_env, monkeypatch):
    """Verification required, as a deployment runs; no address listed yet."""
    settings = get_settings()
    monkeypatch.setattr(settings, "signup_require_email_verification", True)
    monkeypatch.setattr(settings, "admin_emails", "")
    return settings


@pytest.fixture
def mailbox(monkeypatch):
    """Mail is configured; what would be sent is captured instead."""
    sent = MagicMock(return_value=True)
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: True)
    monkeypatch.setattr("serving.utils.email.send_email", sent)
    return sent


def _mails_to(mailbox: MagicMock, address: str) -> list[tuple[str, str, str]]:
    """The (subject, html, text) of every mail sent to *address*."""
    return [call.args[1:4] for call in mailbox.call_args_list if call.args[0] == address]


def _bearer(response) -> dict[str, str]:
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _signed_in(client, email: str = REQUESTER) -> dict[str, str]:
    return _bearer(await client.post("/auth/login", json={"email": email, "password": PASSWORD}))


async def _role(op_store, user_id: str) -> str:
    return (await op_store.get_user_by_id(user_id))["role"]


async def test_a_listed_address_is_refused_and_promotes_nobody(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    op_store = auth_backend[0]
    deployment.admin_emails = LISTED
    requester = await seed_test_user(op_store, email=REQUESTER)
    headers = await _signed_in(auth_app_client)

    bind = await auth_app_client.post(
        "/auth/email/bind", json={"email": LISTED, "password": PASSWORD}, headers=headers
    )

    # The answer an address another account holds gets.
    assert (bind.status_code, bind.json()["detail"]) == (409, REFUSED)
    assert _mails_to(mailbox, LISTED) == []
    row = await op_store.get_user_by_id(requester["id"])
    assert (row["email"], row["role"]) == (REQUESTER, "free")

    refreshed = await auth_app_client.post("/auth/refresh")
    me = await auth_app_client.get("/user/me", headers=_bearer(refreshed))
    assert (me.json()["role"], me.json()["is_admin"]) == ("free", False)
    assert await _role(op_store, requester["id"]) == "free"

    # The address stays free for its owner to sign up with.
    signup = await auth_app_client.post(
        "/auth/signup", json=create_signup_request(email=LISTED, password="Owner-Pass-12345")
    )
    assert signup.status_code == 201, signup.text


async def test_a_link_for_an_address_listed_after_it_was_sent_binds_nothing(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    op_store = auth_backend[0]
    requester = await seed_test_user(op_store, email=REQUESTER)
    headers = await _signed_in(auth_app_client)

    bind = await auth_app_client.post(
        "/auth/email/bind", json={"email": LISTED, "password": PASSWORD}, headers=headers
    )
    assert bind.status_code == 200, bind.text
    [(subject, html, text)] = _mails_to(mailbox, LISTED)
    # Not the sign-up mail: an existing account asked, and it is named.
    assert "existing" in subject
    assert REQUESTER in text and REQUESTER in html
    assert "signing up" not in text
    token = _LINK.search(text).group(1)

    # The address is listed before its owner follows the link.
    deployment.admin_emails = LISTED
    opened = await auth_app_client.get("/auth/verify-email", params={"token": token})

    assert (opened.status_code, opened.json()["detail"]) == (409, REFUSED)
    row = await op_store.get_user_by_id(requester["id"])
    assert (row["email"], row["email_verified"], row["role"]) == (REQUESTER, True, "free")
    refreshed = await auth_app_client.post("/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    assert await _role(op_store, requester["id"]) == "free"
    taken = await auth_app_client.post("/auth/login", json={"email": LISTED, "password": PASSWORD})
    assert taken.status_code == 401


async def test_an_administrator_binds_its_listed_address(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    op_store = auth_backend[0]
    deployment.admin_emails = LISTED
    admin = await seed_test_user(op_store, email=REQUESTER)
    await op_store.update_user_fields(admin["id"], role="admin")
    headers = await _signed_in(auth_app_client)

    bind = await auth_app_client.post(
        "/auth/email/bind", json={"email": LISTED, "password": PASSWORD}, headers=headers
    )
    assert bind.status_code == 200, bind.text
    [(_subject, _html, text)] = _mails_to(mailbox, LISTED)
    opened = await auth_app_client.get(
        "/auth/verify-email", params={"token": _LINK.search(text).group(1)}
    )

    assert opened.status_code == 200, opened.text
    row = await op_store.get_user_by_id(admin["id"])
    assert (row["email"], row["email_verified"], row["role"]) == (LISTED, True, "admin")
