"""Email-domain blocklist for signup, email binding and single sign-on account creation.

A disposable mail service hands a working address to anyone who asks, with no
account behind it: an address there says nothing about who signed up, and one
person can sign up as often as they like. Their domains come from the community
list at https://github.com/disposable-email-domains/disposable-email-domains
(CC0 1.0). ``disposable_email_domains.txt`` beside this module is a copy of it
at the commit its header names, which ``ops/dev/update_disposable_email_domains.py``
refreshes. :data:`LOCAL_BLOCKED_DOMAINS` adds placeholder domains and services
that list leaves out, :data:`LOCAL_ALLOWED_DOMAINS` takes out a domain it names
in error, and the RFC 2606 reserved top-level domains are refused under any
name.
"""

from __future__ import annotations

from contextlib import suppress
from pathlib import Path

import idna

#: The copy of the community list: ``#`` header lines, then one domain per line.
DISPOSABLE_DOMAINS_FILE = Path(__file__).with_name("disposable_email_domains.txt")

#: Refused as well, though the community list does not name them.
LOCAL_BLOCKED_DOMAINS: frozenset[str] = frozenset(
    {
        # Placeholders of examples and tests, never a person's address.
        "example.com",
        "example.org",
        "example.net",
        "test.com",
        "test.org",
        # Disposable services the community list leaves out.
        "tempmail.com",
        "tempmail.net",
    }
)

#: Never refused, though a list names them: a domain the community list names
#: in error, until a refresh drops it. An address under a listed parent of an
#: allowed domain stays refused, so allow the domain the list names.
LOCAL_ALLOWED_DOMAINS: frozenset[str] = frozenset()


def read_domain_file(path: Path) -> frozenset[str]:
    """Return the domains of a domain list: one per line, ``#`` and blank lines skipped.

    Args:
        path: The list, UTF-8.

    Returns:
        Its domains, lowercased.
    """
    lines = (line.strip().lower() for line in path.read_text(encoding="utf-8").splitlines())
    return frozenset(line for line in lines if line and not line.startswith("#"))


def blocked_domains(
    listed: frozenset[str],
    *,
    added: frozenset[str] = LOCAL_BLOCKED_DOMAINS,
    allowed: frozenset[str] = LOCAL_ALLOWED_DOMAINS,
) -> frozenset[str]:
    """Return the domains to refuse: *listed* and *added*, less *allowed*.

    Args:
        listed: The community list's domains.
        added: Domains refused besides those.
        allowed: Domains never refused, whichever list names them.

    Returns:
        The domains to refuse.
    """
    return (listed | added) - allowed


BLOCKED_EMAIL_DOMAINS: frozenset[str] = blocked_domains(read_domain_file(DISPOSABLE_DOMAINS_FILE))

# RFC 2606 reserved TLDs that must never receive real mail.
_RESERVED_TLDS: tuple[str, ...] = (".test", ".example", ".invalid", ".localhost")


def is_email_domain_blocked(email: str) -> bool:
    """Return True if *email* uses a disposable or RFC-2606 reserved domain.

    A subdomain of a listed domain is blocked as the domain is, since a
    disposable service can take mail at any name under its own. Domains are
    compared label by label, so ``notyopmail.com`` is not taken for
    ``yopmail.com``. The list names an internationalized domain in its
    ``xn--`` form, and an address validated by pydantic carries the Unicode
    form, so the domain is compared in the ``xn--`` form.
    """
    if "@" not in email:
        return False
    domain = email.rsplit("@", 1)[1].strip().lower()
    if not domain:
        return False
    if not domain.isascii():
        # A name that cannot be encoded reaches nobody: compared as written.
        with suppress(idna.IDNAError):
            domain = idna.encode(domain, uts46=True).decode("ascii")
    labels = domain.split(".")
    # The domain itself, then each parent of it that keeps at least two labels.
    if any(".".join(labels[index:]) in BLOCKED_EMAIL_DOMAINS for index in range(len(labels) - 1)):
        return True
    return any(domain == tld[1:] or domain.endswith(tld) for tld in _RESERVED_TLDS)
