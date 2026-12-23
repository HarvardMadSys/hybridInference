"""One spelling for a domain name, so that two can be compared."""

from __future__ import annotations

from contextlib import suppress

import idna


def ascii_domain(domain: str) -> str:
    """Return *domain* with internationalized labels in their ``xn--`` form.

    Administrators and lists may write such a domain either way, and an
    address validated by pydantic carries the Unicode form, so domains are
    compared in this one. A name that cannot be encoded reaches nobody and is
    returned as written.
    """
    if not domain.isascii():
        with suppress(idna.IDNAError):
            return idna.encode(domain, uts46=True).decode("ascii")
    return domain
