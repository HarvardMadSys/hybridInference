"""The tokens of the links the gateway mails: password reset and email verification.

Each link carries a random token, and the database keeps only the token's
SHA-256, as it keeps session cookies
(:func:`serving.auth.browser_sessions.hash_refresh_token`) and authorization
codes. Someone who can only read ``password_reset_tokens`` or
``email_verification_tokens`` (a replica, a dump, a reporting role) finds no
link that works there. A route hashes the token a link presents and looks up
that hash; the operational store also finds a link stored before tokens were
hashed, until it expires (``_LINK_TOKEN_MATCHES`` in
:mod:`serving.storage.postgres_operational`).
"""

from __future__ import annotations

import hashlib
import secrets


def new_link_token() -> tuple[str, str]:
    """Mint the token of a reset or verification link.

    Returns:
        The token to mail, and the hash to store.
    """
    token = secrets.token_urlsafe(32)
    return token, hash_link_token(token)


def hash_link_token(token: str) -> str:
    """Return the stored form of a link token: its SHA-256, in lowercase hex."""
    return hashlib.sha256(token.encode()).hexdigest()


def hash_opening_token(token: str) -> str:
    """The stored form of the token that opens an account an application made.

    Kept beside the reset links' and never equal to one's: no text encodes to a
    byte 0xff, so ``POST /auth/reset-password``, which takes a new password for
    any account, finds nothing under a token an application was given.
    """
    return hashlib.sha256(b"\xffopen-account\xff" + token.encode()).hexdigest()
