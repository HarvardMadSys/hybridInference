"""Binding an email address to a signed-in account, over HTTP against the real store.

``POST /auth/email/bind`` asks for an address on an account the caller already
holds; the address's owner only follows the link mailed to it. An
``ADMIN_EMAILS`` address promotes the account that holds it on its next token,
so a listed address must never reach an account that is not an administrator
already: neither at the request nor when the link is followed, which may be
after the list changed. The mail must say that an existing account asked, and
name it, so the owner of an address can tell someone else's request from their
own. Any account may name any address, so how often one address is mailed is
limited whoever asks, and so is how many addresses one account mails.

Run with: make test-db-local ARGS="tests/integration/serving/servers/routers/test_email_bind_postgres.py"
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from serving.config.settings import get_settings
from serving.servers.routers import auth_routes
from serving.utils.mail_rate_limit import (
    MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR,
    MAIL_REQUESTS_PER_ADDRESS_PER_HOUR,
)
from tests.fixtures.auth_factories import create_signup_request
from tests.fixtures.auth_helpers import seed_test_user

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

#: Listed in ADMIN_EMAILS when a test says so; nobody has an account with it.
LISTED = "ops-lead@example.edu"
REQUESTER = "requester@requester-mail.edu"
#: Someone else's inbox, which binds name.
VICTIM = "victim@third-party-mail.org"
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


@asynccontextmanager
async def _client_at(app, address: str):
    """A client the gateway resolves to *address*; the default one it never resolves."""
    transport = ASGITransport(app=app, client=(address, 40000))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def _bind(client, headers, email: str = VICTIM, password: str = PASSWORD) -> int:
    response = await client.post(
        "/auth/email/bind", json={"email": email, "password": password}, headers=headers
    )
    return response.status_code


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


# -- how often a bind mails ---------------------------------------------------


async def test_one_session_mails_an_address_at_most_three_bind_links_an_hour(
    auth_test_app, auth_backend, clean_auth_tables, deployment, mailbox
):
    await seed_test_user(auth_backend[0], email=REQUESTER)
    async with _client_at(auth_test_app, "8.8.4.4") as client:
        headers = await _signed_in(client)
        codes = [await _bind(client, headers) for _ in range(5)]

    assert codes == [200] * MAIL_REQUESTS_PER_ADDRESS_PER_HOUR + [429] * (
        5 - MAIL_REQUESTS_PER_ADDRESS_PER_HOUR
    )
    assert len(_mails_to(mailbox, VICTIM)) == MAIL_REQUESTS_PER_ADDRESS_PER_HOUR


async def test_accounts_on_several_clients_mail_an_address_at_most_three_bind_links_an_hour(
    auth_test_app, auth_backend, clean_auth_tables, deployment, mailbox
):
    senders = [f"sender{n}@requester-mail.edu" for n in range(3)]
    for email in senders:
        await seed_test_user(auth_backend[0], email=email)
    codes: list[int] = []
    for n, email in enumerate(senders):
        async with _client_at(auth_test_app, f"8.8.{n}.4") as client:
            headers = await _signed_in(client, email)
            codes += [await _bind(client, headers) for _ in range(5)]

    assert codes.count(200) == MAIL_REQUESTS_PER_ADDRESS_PER_HOUR, codes
    assert len(_mails_to(mailbox, VICTIM)) == MAIL_REQUESTS_PER_ADDRESS_PER_HOUR


async def test_one_account_mails_at_most_five_addresses_an_hour(
    auth_test_app, auth_backend, clean_auth_tables, deployment, mailbox
):
    # From two sessions on clients whose address is never resolved, as a
    # browser's behind the console's proxy is not: no window per client
    # applies, and the owner's confirmation counts each session apart.
    await seed_test_user(auth_backend[0], email=REQUESTER)
    inboxes = [
        f"inbox{n}@third-party-mail.org" for n in range(MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR + 1)
    ]
    half = len(inboxes) // 2
    codes: list[int] = []
    for share in (inboxes[:half], inboxes[half:]):
        async with _client_at(auth_test_app, "127.0.0.1") as client:
            headers = await _signed_in(client)
            codes += [await _bind(client, headers, email) for email in share]

    assert codes == [200] * MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR + [429]
    assert [len(_mails_to(mailbox, email)) for email in inboxes] == [1] * (
        MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR
    ) + [0]


async def test_a_bind_without_the_password_spends_no_window(
    auth_test_app, auth_backend, clean_auth_tables, deployment, mailbox
):
    await seed_test_user(auth_backend[0], email=REQUESTER)
    async with _client_at(auth_test_app, "8.8.4.4") as client:
        headers = await _signed_in(client)
        wrong = await _bind(client, headers, password="Wrong-Horse-1")
        right = [await _bind(client, headers) for _ in range(MAIL_REQUESTS_PER_ADDRESS_PER_HOUR)]

    assert (wrong, right) == (400, [200] * MAIL_REQUESTS_PER_ADDRESS_PER_HOUR)
    assert len(_mails_to(mailbox, VICTIM)) == MAIL_REQUESTS_PER_ADDRESS_PER_HOUR


async def test_the_account_s_own_address_costs_no_mail(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    await seed_test_user(auth_backend[0], email=REQUESTER)
    headers = await _signed_in(auth_app_client)

    codes = [await _bind(auth_app_client, headers, REQUESTER) for _ in range(6)]

    assert codes == [200] * 6
    assert _mails_to(mailbox, REQUESTER) == []


async def test_binds_naming_an_address_never_hold_back_its_owner_s_verification_link(
    auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    # Each bind's link is for the account that asks. Were it counted as a
    # verification mail, three binds would keep the address's owner from
    # having their own link sent again.
    op_store = auth_backend[0]
    await seed_test_user(op_store, email=VICTIM, email_verified=False)
    await seed_test_user(op_store, email=REQUESTER)
    headers = await _signed_in(auth_app_client)
    assert [await _bind(auth_app_client, headers) for _ in range(3)] == [409] * 3

    resend = await auth_app_client.post("/auth/resend-verification", json={"email": VICTIM})

    assert resend.status_code == 200, resend.text
    [(subject, _html, _text)] = _mails_to(mailbox, VICTIM)
    assert "existing" not in subject
