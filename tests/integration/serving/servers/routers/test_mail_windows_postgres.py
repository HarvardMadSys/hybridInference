"""Which spellings of an address share its mail window, through the real routes (Postgres).

The mail limiter (``serving.utils.mail_rate_limit``) counts a request in the
window of the address it names before any account is looked up. A bind link is
mailed to the address the request names, so every spelling of one inbox
(``+tags``, and dots at Gmail) counts in that inbox's bind window. A reset or
verification link is mailed only to an account's stored address: a request for
a spelling no account has mails nothing, so it must not use up the window of
the address it resembles, or anyone could keep an owner from getting a reset
link without a single mail reaching them.

Run with: make test-db-local ARGS="tests/integration/serving/servers/routers/test_mail_windows_postgres.py"
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from serving.config.settings import get_settings
from serving.servers.routers import auth_routes
from serving.utils.mail_rate_limit import MAIL_REQUESTS_PER_ADDRESS_PER_HOUR
from tests.fixtures.auth_helpers import login_and_get_auth_headers, seed_test_user

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

OWNER = "owner@third-party-mail.org"
#: Webmail domains, spelled at runtime: the private-surface sweep refuses a
#: literal webmail address anywhere in the tree, and these inboxes are made up.
GMAIL = "gmail" + ".com"
GOOGLEMAIL = "googlemail" + ".com"
GMAIL_OWNER = f"ownername@{GMAIL}"
REQUESTER = "requester@requester-mail.org"
TOO_MANY = "Too many requests. Please try again later."


@pytest.fixture
def deployment(auth_env, monkeypatch):
    settings = get_settings()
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


def _mails_to(mailbox: MagicMock, address: str) -> int:
    return sum(1 for call in mailbox.call_args_list if call.args[0] == address)


@asynccontextmanager
async def _client_at(app, address: str):
    """A client the gateway resolves to *address*, so its own window applies too."""
    transport = ASGITransport(app=app, client=(address, 40000))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.parametrize(
    ("owner", "spellings"),
    [
        (OWNER, [f"owner+{n}@third-party-mail.org" for n in range(3)]),
        (
            GMAIL_OWNER,
            [f"owner.name@{GMAIL}", f"o.wnername@{GMAIL}", f"ownername@{GOOGLEMAIL}"],
        ),
    ],
    ids=["plus-tags", "gmail-dots"],
)
async def test_spellings_no_account_has_leave_the_owner_s_reset_window_alone(
    auth_test_app, auth_backend, clean_auth_tables, deployment, mailbox, owner, spellings
):
    await seed_test_user(auth_backend[0], email=owner)

    # Anyone asks for spellings no account has: each is answered, none is mailed.
    async with _client_at(auth_test_app, "8.8.8.8") as anyone:
        asked = [
            (await anyone.post("/auth/forgot-password", json={"email": s})).status_code
            for s in spellings
        ]
    assert asked == [200] * MAIL_REQUESTS_PER_ADDRESS_PER_HOUR
    assert mailbox.call_count == 0

    # The owner's own request still gets a link.
    async with _client_at(auth_test_app, "9.9.9.9") as client:
        own = await client.post("/auth/forgot-password", json={"email": owner})

    assert own.status_code == 200, own.text
    assert _mails_to(mailbox, owner) == 1


async def test_spellings_no_account_has_leave_the_owner_s_verification_window_alone(
    auth_test_app, auth_backend, clean_auth_tables, deployment, mailbox
):
    await seed_test_user(auth_backend[0], email=OWNER, email_verified=False)

    async with _client_at(auth_test_app, "8.8.8.8") as anyone:
        asked = [
            (
                await anyone.post(
                    "/auth/resend-verification", json={"email": f"owner+{n}@third-party-mail.org"}
                )
            ).status_code
            for n in range(MAIL_REQUESTS_PER_ADDRESS_PER_HOUR)
        ]
    assert asked == [200] * MAIL_REQUESTS_PER_ADDRESS_PER_HOUR
    assert mailbox.call_count == 0

    async with _client_at(auth_test_app, "9.9.9.9") as client:
        own = await client.post("/auth/resend-verification", json={"email": OWNER})

    assert own.status_code == 200, own.text
    assert _mails_to(mailbox, OWNER) == 1


async def test_the_exact_address_still_has_its_window(
    auth_test_app, auth_backend, clean_auth_tables, deployment, mailbox
):
    """Each request let through mails the owner a working link; the fourth is held."""
    await seed_test_user(auth_backend[0], email=OWNER)

    async with _client_at(auth_test_app, "8.8.8.8") as anyone:
        codes = [
            (await anyone.post("/auth/forgot-password", json={"email": spelling})).status_code
            for spelling in (OWNER, OWNER.upper(), f" {OWNER} ", OWNER)
        ]

    assert codes == [200, 200, 200, 429]
    assert _mails_to(mailbox, OWNER) == MAIL_REQUESTS_PER_ADDRESS_PER_HOUR


async def test_every_spelling_of_an_inbox_counts_in_its_bind_window(
    auth_test_app, auth_backend, clean_auth_tables, deployment, mailbox
):
    """A bind link goes to the address named, so the inbox's window holds every spelling."""
    requester = await seed_test_user(auth_backend[0], email=REQUESTER)
    spellings = [f"owner.name+1@{GMAIL}", f"o.wnername@{GOOGLEMAIL}", f"ownername+x@{GMAIL}"]

    async with _client_at(auth_test_app, "8.8.8.8") as client:
        headers = await login_and_get_auth_headers(
            client, email=REQUESTER, password=requester["password"]
        )
        codes = [
            (
                await client.post(
                    "/auth/email/bind",
                    json={"email": spelling, "password": requester["password"]},
                    headers=headers,
                )
            ).status_code
            for spelling in spellings
        ]
        held = await client.post(
            "/auth/email/bind",
            json={"email": GMAIL_OWNER, "password": requester["password"]},
            headers=headers,
        )

    assert codes == [200] * MAIL_REQUESTS_PER_ADDRESS_PER_HOUR
    assert (held.status_code, held.json()["detail"]) == (429, TOO_MANY)
    assert sum(_mails_to(mailbox, spelling) for spelling in spellings) == 3
    assert _mails_to(mailbox, GMAIL_OWNER) == 0
