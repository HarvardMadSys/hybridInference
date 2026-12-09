"""Binding an email address to a signed-in account, over HTTP against the real store.

``POST /auth/email/bind`` asks for an address on an account the caller already
holds and mails the address a link. Opening the link adds nothing: a mail
scanner opens it, and so does the address's owner when someone else's account
asked. Only the account that asked adds the address, signed in
(``POST /auth/email/bind/confirm``), so one person proves both the account and
the address; otherwise the address, once added, would sign that account in, and
a single sign-on with ``auto_link`` would be linked to it. An ``ADMIN_EMAILS``
address promotes the account that holds it on its next token, so a listed
address must never reach an account that is not an administrator already:
neither at the request nor at the confirmation, which may be after the list
changed. The mail must say that an existing account asked, and name it, so the
owner of an address can tell someone else's request from their own. Any account
may name any address, so how often one address is mailed is limited whoever
asks, and so is how many addresses one account mails.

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
from tests.fixtures.oidc_provider import ISSUER
from tests.fixtures.sso_app import EMAIL as SSO_EMAIL, location, new_browser, sign_in

pytest_plugins = ["tests.fixtures.auth_backend", "tests.fixtures.sso_app"]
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


def _link(mailbox: MagicMock, address: str) -> str:
    """The token of the one bind link mailed to *address*."""
    [(_subject, _html, text)] = _mails_to(mailbox, address)
    return _LINK.search(text).group(1)


async def _confirm(client, token: str, headers: dict[str, str] | None = None):
    return await client.post("/auth/email/bind/confirm", json={"token": token}, headers=headers)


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

    # The address is listed before the account confirms the link.
    deployment.admin_emails = LISTED
    opened = await auth_app_client.get("/auth/verify-email", params={"token": token})
    confirmed = await _confirm(auth_app_client, token, headers)

    assert (opened.status_code, opened.json()["email_verified"]) == (200, False)
    assert (confirmed.status_code, confirmed.json()["detail"]) == (409, REFUSED)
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
    confirmed = await _confirm(auth_app_client, _link(mailbox, LISTED), headers)

    assert confirmed.status_code == 200, confirmed.text
    row = await op_store.get_user_by_id(admin["id"])
    assert (row["email"], row["email_verified"], row["role"]) == (LISTED, True, "admin")


# -- who adds the address ----------------------------------------------------


async def test_opening_the_link_adds_nothing_and_the_address_stays_its_owner_s(
    auth_test_app, auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    # Someone else's account asked for the address. Its owner, or a scanner of
    # their mail, opens the link without signing in, as the console's page
    # does when it loads.
    op_store = auth_backend[0]
    requester = await seed_test_user(op_store, email=REQUESTER)
    headers = await _signed_in(auth_app_client)
    assert await _bind(auth_app_client, headers) == 200
    token = _link(mailbox, VICTIM)

    async with _client_at(auth_test_app, "127.0.0.1") as anyone:
        opened = [await anyone.get("/auth/verify-email", params={"token": token}) for _ in "ab"]

    assert [response.status_code for response in opened] == [200, 200]
    # It says which account asked, as the mail did, and adds nothing.
    assert opened[0].json()["email_verified"] is False
    assert opened[0].json()["bind"] == {
        "email": VICTIM,
        "account": {"kind": "email", "value": REQUESTER},
    }
    assert await op_store.get_user_by_email(VICTIM) is None
    row = await op_store.get_user_by_id(requester["id"])
    assert (row["email"], row["email_verified"]) == (REQUESTER, True)

    # The address's owner signs up with it; the link then adds it to nobody.
    signup = await auth_app_client.post(
        "/auth/signup", json=create_signup_request(email=VICTIM, password="Owner-Pass-12345")
    )
    assert signup.status_code == 201, signup.text
    assert (await _confirm(auth_app_client, token, headers)).status_code == 409


async def test_only_the_account_that_asked_adds_the_address_signed_in(
    auth_test_app, auth_app_client, auth_backend, clean_auth_tables, deployment, mailbox
):
    op_store = auth_backend[0]
    requester = await seed_test_user(op_store, email=REQUESTER)
    theirs = "victim-work@victim-mail.edu"
    owner = await seed_test_user(op_store, email=theirs)
    headers = await _signed_in(auth_app_client)
    assert await _bind(auth_app_client, headers) == 200
    token = _link(mailbox, VICTIM)

    # The address's owner confirms it signed in to an account of their own,
    # or signed in to none.
    async with _client_at(auth_test_app, "127.0.0.1") as browser:
        elsewhere = await _confirm(browser, token, await _signed_in(browser, theirs))
        anonymous = await _confirm(browser, token)

    assert elsewhere.status_code == 409
    assert elsewhere.json()["detail"].startswith("This link adds the address to another account.")
    assert anonymous.status_code == 401
    assert (await op_store.get_user_by_id(requester["id"]))["email"] == REQUESTER
    assert (await op_store.get_user_by_id(owner["id"]))["email"] == theirs
    assert await op_store.get_user_by_email(VICTIM) is None

    # The account that asked adds it with the same link, once.
    confirmed = await _confirm(auth_app_client, token, headers)
    assert confirmed.status_code == 200, confirmed.text
    row = await op_store.get_user_by_id(requester["id"])
    assert (row["email"], row["email_verified"]) == (VICTIM, True)
    login = await auth_app_client.post("/auth/login", json={"email": VICTIM, "password": PASSWORD})
    assert login.status_code == 200, login.text
    [(_subject, _html, text)] = _mails_to(mailbox, REQUESTER)
    assert VICTIM in text  # the replaced address is told


async def test_opening_the_link_hands_no_single_sign_on_of_the_address_to_the_account_that_asked(
    app, store, sso, idp, deployment, mailbox
):
    # With auto_link, the first sign-in through single sign-on is linked to
    # the account that holds its email, without asking. Had opening the link
    # added the address, that would be the account that asked.
    sso.configure(auto_create=True, require_approval=False, auto_link=True)
    requester = await seed_test_user(store, email=REQUESTER)
    async with new_browser(app) as browser:
        assert await _bind(browser, await _signed_in(browser), SSO_EMAIL) == 200
    async with new_browser(app) as anyone:
        opened = await anyone.get("/auth/verify-email", params={"token": _link(mailbox, SSO_EMAIL)})
        assert opened.status_code == 200, opened.text

    async with new_browser(app) as owner:
        signed_in = await sign_in(owner, idp)

    assert location(signed_in)[1].get("sso") == ["complete"]
    identity = await store.get_user_identity(ISSUER, "subject-1")
    assert identity["user_id"] != requester["id"]
    assert (await store.get_user_by_email(SSO_EMAIL))["id"] == identity["user_id"]
    assert (await store.get_user_by_id(requester["id"]))["email"] == REQUESTER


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
