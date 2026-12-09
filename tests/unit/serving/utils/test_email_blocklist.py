"""The email domains signup, email binding and single sign-on refuse.

A listed disposable domain is refused with every subdomain of it, as a
disposable service can take mail at any name under its own. Domains are
compared label by label, so a name that merely ends in the same letters is
another domain.
"""

import pytest

from serving.utils.email_blocklist import BLOCKED_EMAIL_DOMAINS, is_email_domain_blocked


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


@pytest.mark.parametrize(
    "email", ["a@bar.test", "a@bar.example", "a@bar.invalid", "a@bar.localhost", "a@localhost"]
)
def test_reserved_names_are_blocked(email):
    assert is_email_domain_blocked(email)


@pytest.mark.parametrize(
    "email",
    [
        # Whole labels are compared: none of these is under a listed domain.
        "a@notmailinator.com",
        "a@xmailinator.com",
        "a@mailinator.com.evil.org",
        "a@mailinator.co",
        "a@gmail.com",
        "a@cs.university.edu",
        # No domain to judge.
        "not-an-address",
        "a@",
    ],
)
def test_other_domains_and_non_addresses_are_not_blocked(email):
    assert not is_email_domain_blocked(email)
