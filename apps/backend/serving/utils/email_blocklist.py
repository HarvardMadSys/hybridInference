"""Email-domain blocklist for signup, email binding and single sign-on account creation."""

from __future__ import annotations

BLOCKED_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "test.com",
        "test.org",
        "mailinator.com",
        "guerrillamail.com",
        "guerrillamail.net",
        "tempmail.com",
        "tempmail.net",
        "10minutemail.com",
        "yopmail.com",
        "trashmail.com",
        "throwawaymail.com",
        "fakeinbox.com",
        "getairmail.com",
        "dispostable.com",
        "maildrop.cc",
    }
)

# RFC 2606 reserved TLDs that must never receive real mail.
_RESERVED_TLDS: tuple[str, ...] = (".test", ".example", ".invalid", ".localhost")


def is_email_domain_blocked(email: str) -> bool:
    """Return True if *email* uses a disposable or RFC-2606 reserved domain.

    A subdomain of a listed domain is blocked as the domain is, since a
    disposable service can take mail at any name under its own. Domains are
    compared label by label, so ``notmailinator.com`` is not taken for
    ``mailinator.com``.
    """
    if "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1].strip().lower()
    if not domain:
        return False
    labels = domain.split(".")
    # The domain itself, then each parent of it that keeps at least two labels.
    if any(".".join(labels[index:]) in BLOCKED_EMAIL_DOMAINS for index in range(len(labels) - 1)):
        return True
    return any(domain == tld[1:] or domain.endswith(tld) for tld in _RESERVED_TLDS)
