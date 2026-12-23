"""The email domains signup, email binding and single sign-on refuse.

A listed disposable domain is refused with every subdomain of it, as a
disposable service can take mail at any name under its own. Domains are
compared label by label, so a name that merely ends in the same letters is
another domain. The disposable domains are a copy of a community list, which
``ops/dev/update_disposable_email_domains.py`` writes and checks.
"""

import re

import idna
import pytest
from pydantic import validate_email

from ops.dev import update_disposable_email_domains as update
from serving.utils.email_blocklist import (
    BLOCKED_EMAIL_DOMAINS,
    DISPOSABLE_DOMAINS_FILE,
    LOCAL_ALLOWED_DOMAINS,
    LOCAL_BLOCKED_DOMAINS,
    blocked_domains,
    is_email_domain_blocked,
    read_domain_file,
)


@pytest.mark.parametrize(
    "email",
    [
        "a@mailinator.com",
        "A@MAILINATOR.COM",
        "a@sub.mailinator.com",
        "A@Sub.Mailinator.COM",
        "a@x.y.yopmail.com",
        "a@inbox.guerrillamail.com",
        "a@sub.maildrop.cc",
        "a@sub.example.com",
    ],
)
def test_a_listed_domain_and_its_subdomains_are_blocked(email):
    assert is_email_domain_blocked(email)


def test_every_listed_domain_blocks_its_subdomains():
    for domain in BLOCKED_EMAIL_DOMAINS:
        assert is_email_domain_blocked(f"a@{domain}"), domain
        assert is_email_domain_blocked(f"a@mail.{domain}"), domain


def test_an_internationalized_listed_domain_is_blocked_as_validation_writes_it():
    """``EmailStr`` turns ``xn--`` labels into Unicode before the check sees them."""
    written = [f"a@{idna.decode('xn--5nx')}.cc", f"a@mail.{idna.decode('xn--5nx')}.cc"]

    assert "xn--5nx.cc" in BLOCKED_EMAIL_DOMAINS
    assert validate_email("a@xn--5nx.cc")[1] == written[0]
    assert all(is_email_domain_blocked(email) for email in written)


@pytest.mark.parametrize(
    "email", ["a@bar.test", "a@bar.example", "a@bar.invalid", "a@bar.localhost", "a@localhost"]
)
def test_reserved_names_are_blocked(email):
    assert is_email_domain_blocked(email)


@pytest.mark.parametrize(
    "email",
    [
        # Whole labels are compared: none of these is under a listed domain.
        "a@notyopmail.com",
        "a@xmailinator.com",
        "a@mailinator.com.evil.org",
        "a@mailinator.co",
        "a@x.com",
        "a@cs.university.edu",
        # No domain to judge.
        "not-an-address",
        "a@",
    ],
)
def test_other_domains_and_non_addresses_are_not_blocked(email):
    assert not is_email_domain_blocked(email)


@pytest.mark.parametrize(
    "email",
    [
        # Other domains of services the old hand-picked list named by one domain.
        "a@guerrillamailblock.com",
        "a@sharklasers.com",
        "a@grr.la",
        "a@inbox.sharklasers.com",
        "a@notmailinator.com",
    ],
)
def test_the_community_lists_domains_are_blocked(email):
    assert is_email_domain_blocked(email)


@pytest.mark.parametrize("domain", sorted(update.COMMON_MAIL_PROVIDERS))
def test_common_mail_providers_are_not_blocked(domain):
    assert not is_email_domain_blocked(f"a@{domain}")


def test_the_blocked_domains_are_both_lists_less_the_allowed_ones():
    listed = read_domain_file(DISPOSABLE_DOMAINS_FILE)
    assert (listed | LOCAL_BLOCKED_DOMAINS) - LOCAL_ALLOWED_DOMAINS == BLOCKED_EMAIL_DOMAINS
    assert not LOCAL_ALLOWED_DOMAINS & BLOCKED_EMAIL_DOMAINS


def test_an_allowed_domain_is_refused_by_neither_list():
    listed = frozenset({"listed.example", "listed-in-error.example"})
    added = frozenset({"added.example", "added-in-error.example"})
    allowed = frozenset({"listed-in-error.example", "added-in-error.example"})

    blocked = blocked_domains(listed, added=added, allowed=allowed)

    assert blocked == {"listed.example", "added.example"}


def test_the_copy_is_what_the_update_script_writes():
    """Its header names a commit, and its domains are checked, sorted and lowercase."""
    text = DISPOSABLE_DOMAINS_FILE.read_text(encoding="utf-8")
    source = re.search(r"at commit ([0-9a-f]{40}) \((\d{4}-\d{2}-\d{2})\)", text)
    assert source, "the header names no source commit"
    domains = [line for line in text.splitlines() if not line.startswith("#")]
    assert text == update.render(
        update.check_domains(domains), commit=source[1], committed_at=source[2]
    )
    assert update.read_domains(DISPOSABLE_DOMAINS_FILE) == read_domain_file(DISPOSABLE_DOMAINS_FILE)


def test_the_update_script_writes_the_file_this_module_reads():
    assert update.TARGET == DISPOSABLE_DOMAINS_FILE
