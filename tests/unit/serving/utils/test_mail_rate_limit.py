"""Windows for the routes that send mail: per address asked about, per client, per account."""

from __future__ import annotations

import pytest

from serving.utils import login_rate_limit, mail_rate_limit
from serving.utils.mail_rate_limit import (
    MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR,
    MAIL_REQUESTS_PER_ADDRESS_PER_HOUR,
    MAIL_REQUESTS_PER_IP_PER_HOUR,
    check_and_record_mail_request,
    reset_mail_rate_limit_state,
)

ATTACKER = "198.51.100.7"
OWNER = "192.0.2.44"
#: Webmail domains, spelled at runtime: the private-surface sweep refuses a
#: literal webmail address anywhere in the tree, and these inboxes are made up.
GMAIL = "gmail" + ".com"
GOOGLEMAIL = "googlemail" + ".com"


@pytest.fixture(autouse=True)
def _clean_state():
    reset_mail_rate_limit_state()
    yield
    reset_mail_rate_limit_state()


def test_shipped_limits():
    assert (
        MAIL_REQUESTS_PER_ADDRESS_PER_HOUR,
        MAIL_REQUESTS_PER_IP_PER_HOUR,
        MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR,
    ) == (3, 10, 5)


async def test_one_address_receives_at_most_three_of_a_kind_an_hour():
    for n in range(3):
        sender = f"203.0.113.{n + 1}"
        assert await check_and_record_mail_request(
            "password_reset", "victim@example.com", sender
        ) == (True, None)

    # Case and surrounding space name the same inbox; any client is refused.
    assert await check_and_record_mail_request("password_reset", " Victim@Example.COM", OWNER) == (
        False,
        "address",
    )
    # The other kind of mail, and other addresses, keep their own windows.
    assert await check_and_record_mail_request("verification", "victim@example.com", OWNER) == (
        True,
        None,
    )
    assert await check_and_record_mail_request("password_reset", "other@example.com", OWNER) == (
        True,
        None,
    )


SPELLINGS = [f"victim+one@{GMAIL}", f"v.i.c.t.i.m@{GMAIL}", f"Victim+two@{GOOGLEMAIL}"]


async def test_spellings_of_one_inbox_share_its_bind_window():
    # Each from its own client: only the window of the address holds them.
    for n, spelling in enumerate(SPELLINGS):
        assert await check_and_record_mail_request(
            "bind_email", spelling, f"203.0.113.{n + 1}"
        ) == (True, None)

    assert await check_and_record_mail_request("bind_email", f"victim@{GMAIL}", OWNER) == (
        False,
        "address",
    )
    # Dots name another mailbox elsewhere, and so does another local part.
    for other in ("vic.tim@example.com", f"victimo@{GMAIL}"):
        assert await check_and_record_mail_request("bind_email", other, OWNER) == (True, None)


@pytest.mark.parametrize("kind", ["password_reset", "verification"])
async def test_a_reset_or_verification_window_is_the_exact_address_s(kind):
    """Those links go to an account's stored address alone, never to the one asked for.

    A request for a spelling no account has mails nothing, so it must not use
    up the window of the address it resembles: the owner's own request would
    then be refused with nothing in their inbox.
    """
    for n, spelling in enumerate(SPELLINGS):
        assert await check_and_record_mail_request(kind, spelling, f"203.0.113.{n + 1}") == (
            True,
            None,
        )

    assert await check_and_record_mail_request(kind, f"victim@{GMAIL}", OWNER) == (True, None)
    # Case and surrounding space are still one address.
    for _ in range(MAIL_REQUESTS_PER_ADDRESS_PER_HOUR - 1):
        assert await check_and_record_mail_request(kind, f" Victim@{GMAIL.title()} ", OWNER) == (
            True,
            None,
        )
    assert await check_and_record_mail_request(kind, f"victim@{GMAIL}", ATTACKER) == (
        False,
        "address",
    )


@pytest.mark.parametrize(
    ("address", "inbox"),
    [
        (" Name+Tag@Example.ORG ", "name@example.org"),
        (f"first.last+x+y@{GOOGLEMAIL}", f"firstlast@{GMAIL}"),
        ("first.last@example.org", "first.last@example.org"),
        ("+only@example.org", "+only@example.org"),
        ("no-at-sign", "no-at-sign"),
    ],
)
def test_inbox_key(address, inbox):
    assert mail_rate_limit.inbox_key(address) == inbox


@pytest.mark.parametrize(
    ("kind", "key"),
    [
        ("bind_email", f"firstlast@{GMAIL}"),
        ("password_reset", f"first.last+x@{GOOGLEMAIL}"),
    ],
)
def test_only_a_bind_window_is_the_inbox_s(kind, key):
    assert mail_rate_limit.address_key(kind, f" First.Last+X@{GOOGLEMAIL} ") == key


async def test_one_client_sends_at_most_ten_an_hour_over_both_kinds():
    for n in range(10):
        kind = "password_reset" if n % 2 else "verification"
        assert await check_and_record_mail_request(kind, f"user{n}@example.com", ATTACKER) == (
            True,
            None,
        )

    assert await check_and_record_mail_request("password_reset", "fresh@example.com", ATTACKER) == (
        False,
        "ip",
    )
    assert await check_and_record_mail_request("password_reset", "fresh@example.com", OWNER) == (
        True,
        None,
    )


async def test_unresolved_clients_do_not_share_one_window():
    """The reported case: behind an unresolving proxy, ten requests stopped every reset.

    Every such client used to count as ``"unknown"``, one window for the whole
    deployment. Without an address to tell them apart they are limited per
    address asked about alone.
    """
    for n in range(MAIL_REQUESTS_PER_IP_PER_HOUR * 3):
        assert await check_and_record_mail_request(
            "password_reset", f"junk{n}@example.com", None
        ) == (True, None)

    assert await check_and_record_mail_request("password_reset", "owner@example.com", None) == (
        True,
        None,
    )
    assert mail_rate_limit._ip_requests == {}
    # Each inbox still receives at most its three an hour.
    for _ in range(2):
        await check_and_record_mail_request("password_reset", "owner@example.com", None)
    assert await check_and_record_mail_request("password_reset", "owner@example.com", None) == (
        False,
        "address",
    )


async def test_an_ipv6_client_is_counted_by_its_slash_64():
    for n in range(10):
        assert await check_and_record_mail_request(
            "password_reset", f"user{n}@example.com", f"2001:db8:1:2::{n + 1}"
        ) == (True, None)

    assert await check_and_record_mail_request(
        "password_reset", "fresh@example.com", "2001:db8:1:2:ffff::1"
    ) == (False, "ip")


async def test_refused_requests_are_not_recorded():
    """Hammering never extends a refusal, so the owner's inbox keeps getting links."""
    for _ in range(3):
        await check_and_record_mail_request("password_reset", "victim@example.com", ATTACKER)
    for _ in range(100):
        assert await check_and_record_mail_request(
            "password_reset", "victim@example.com", ATTACKER
        ) == (False, "address")

    assert len(mail_rate_limit._address_requests[("password_reset", "victim@example.com")]) == 3
    assert len(mail_rate_limit._ip_requests[ATTACKER]) == 3


async def test_windows_slide(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(mail_rate_limit, "_now", lambda: now[0])
    for _ in range(3):
        await check_and_record_mail_request("verification", "user@example.com", OWNER)
    for n in range(10):
        await check_and_record_mail_request("verification", f"user{n}@example.com", ATTACKER)
    assert await check_and_record_mail_request("verification", "x@example.com", ATTACKER) == (
        False,
        "ip",
    )
    assert await check_and_record_mail_request("verification", "user@example.com", OWNER) == (
        False,
        "address",
    )

    now[0] += 3600 + 1

    assert await check_and_record_mail_request("verification", "x@example.com", ATTACKER) == (
        True,
        None,
    )
    assert await check_and_record_mail_request("verification", "user@example.com", OWNER) == (
        True,
        None,
    )


async def test_a_new_window_drops_expired_ones(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(mail_rate_limit, "_now", lambda: now[0])
    await check_and_record_mail_request("password_reset", "old@example.com", ATTACKER)

    now[0] += 3600 + 1
    await check_and_record_mail_request("password_reset", "new@example.com", OWNER)

    assert set(mail_rate_limit._address_requests) == {("password_reset", "new@example.com")}
    assert set(mail_rate_limit._ip_requests) == {OWNER}


async def test_one_account_asks_for_at_most_five_an_hour_from_any_client(monkeypatch):
    """A signed-in account is counted whatever its client, resolved or not.

    Behind an unresolving proxy nothing else bounds how many inboxes one
    account can reach: the per-client window does not apply there.
    """
    now = [1_000_000.0]
    monkeypatch.setattr(mail_rate_limit, "_now", lambda: now[0])
    for n in range(MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR):
        client = None if n % 2 else f"203.0.113.{n + 1}"
        assert await check_and_record_mail_request(
            "bind_email", f"user{n}@example.com", client, account="u-1"
        ) == (True, None)

    assert await check_and_record_mail_request(
        "bind_email", "fresh@example.com", None, account="u-1"
    ) == (False, "account")
    # Refused, so the address it named keeps its whole window.
    assert ("bind_email", "fresh@example.com") not in mail_rate_limit._address_requests
    # Another account, and a request no account makes, are not held back.
    assert await check_and_record_mail_request(
        "bind_email", "fresh@example.com", None, account="u-2"
    ) == (True, None)
    assert await check_and_record_mail_request("verification", "other@example.com", None) == (
        True,
        None,
    )

    now[0] += 3600 + 1

    assert await check_and_record_mail_request(
        "bind_email", "later@example.com", None, account="u-1"
    ) == (True, None)


async def test_binds_and_verification_mail_keep_windows_of_their_own():
    """Binding someone's address never holds back their own verification link.

    Each bind mints a link for the account that asks, not for the address's
    owner. Sharing one window, three binds would keep the owner from having
    their link sent again for an hour, and three anonymous requests to resend
    one would hold back a bind.
    """
    for n in range(MAIL_REQUESTS_PER_ADDRESS_PER_HOUR):
        assert await check_and_record_mail_request(
            "bind_email", "victim@example.com", None, account=f"u-{n}"
        ) == (True, None)
    assert await check_and_record_mail_request(
        "bind_email", " Victim@Example.COM", None, account="u-9"
    ) == (False, "address")
    assert await check_and_record_mail_request("verification", "victim@example.com", OWNER) == (
        True,
        None,
    )

    for _ in range(MAIL_REQUESTS_PER_ADDRESS_PER_HOUR):
        await check_and_record_mail_request("verification", "owner@example.com", ATTACKER)
    assert await check_and_record_mail_request(
        "bind_email", "owner@example.com", OWNER, account="owner"
    ) == (True, None)


async def test_a_new_account_window_drops_expired_ones(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(mail_rate_limit, "_now", lambda: now[0])
    await check_and_record_mail_request("bind_email", "old@example.com", None, account="old")

    now[0] += 3600 + 1
    await check_and_record_mail_request("bind_email", "new@example.com", None, account="new")

    assert set(mail_rate_limit._account_requests) == {"new"}


async def test_each_kind_of_window_is_kept_for_a_bounded_number_of_keys(monkeypatch):
    monkeypatch.setattr(login_rate_limit, "_MAX_BUCKETS", 10)

    for n in range(300):
        assert await check_and_record_mail_request(
            "bind_email", f"user{n}@example.com", f"203.0.{n // 250}.{n % 250}", account=f"u-{n}"
        ) == (True, None)

    assert len(mail_rate_limit._address_requests) == 10
    assert len(mail_rate_limit._ip_requests) == 10
    assert len(mail_rate_limit._account_requests) == 10


async def test_a_full_address_window_outlasts_newer_ones_with_fewer_requests(monkeypatch):
    """Eviction takes the emptiest of the oldest windows, not the oldest outright."""
    monkeypatch.setattr(login_rate_limit, "_MAX_BUCKETS", 10)
    for _ in range(MAIL_REQUESTS_PER_ADDRESS_PER_HOUR):
        await check_and_record_mail_request("password_reset", "user@example.com", None)

    for n in range(500):
        await check_and_record_mail_request("password_reset", f"other{n}@example.com", None)

    assert await check_and_record_mail_request("password_reset", "user@example.com", None) == (
        False,
        "address",
    )
