"""Join codes: the secret itself, and whose address it takes.

An administrator makes a code for a class or a workshop
(``serving.servers.routers.admin.join_codes``); whoever signs up with it needs
no approval and gets the code's user tag, whose limits hold them to the
group's budget. The rows, and how a use is taken, are in
:mod:`serving.storage.join_codes`.

A code is random, never chosen: twelve letters and digits, 60 bits, so guessing
finds none within any code's life, whatever the sign-up limits let through. It
is stored only as a hash and shown once, when it is made.
"""

from __future__ import annotations

import hashlib
import secrets

from fastapi import HTTPException

from serving.config import app_config
from serving.config.distribution import DistributionConfigError, get_active_distribution_config
from serving.utils.domain_names import ascii_domain

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
_GROUPS = 3
_GROUP_CHARS = 4

# A stale worker must not keep admitting accounts through a disabled code.
_MAX_POLICY_AGE_SECONDS = 60.0


def join_codes_enabled() -> bool:
    """Preserve existing sites unless disabled. Fail closed on an unreadable policy."""
    age = app_config.seconds_since_read()
    if age is not None and age > _MAX_POLICY_AGE_SECONDS:
        return False
    try:
        site = get_active_distribution_config()
    except DistributionConfigError:
        return False
    return site is None or site.features.join_codes is not False


def check_join_code_submission(raw: str | None) -> None:
    """Refuse a supplied code before either sign-up path can create an account."""
    if raw and raw.strip() and not join_codes_enabled():
        raise HTTPException(status_code=400, detail="Join codes are disabled on this deployment.")


def generate_join_code() -> str:
    """Return a new code as it is shown: ``ABCD-EFGH-JKLM``."""
    return "-".join(
        "".join(secrets.choice(_ALPHABET) for _ in range(_GROUP_CHARS)) for _ in range(_GROUPS)
    )


def normalize_join_code(raw: str | None) -> str:
    """The code as typed, without case, spaces or dashes; empty for none."""
    return "".join(ch for ch in raw or "" if ch.isalnum()).upper()


def hash_join_code(code: str) -> str:
    """Hash a code for storage and lookup; only the hash is ever kept."""
    return hashlib.sha256(b"join-code-v1\x00" + normalize_join_code(code).encode()).hexdigest()


def join_code_takes_email(email_domain: str | None, email: str) -> bool:
    """Whether a code limited to *email_domain* takes *email*.

    None takes every address. ``example.edu`` takes that domain alone and
    ``*.example.edu`` the ones below it, as on the sign-up allowlist.
    """
    if email_domain is None:
        return True
    domain = ascii_domain(email.rsplit("@", 1)[-1].strip().lower())
    if email_domain.startswith("*."):
        return domain.endswith(email_domain[1:])
    return domain == email_domain
