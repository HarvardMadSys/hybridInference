"""The token of an ``Authorization: Bearer`` header."""

from __future__ import annotations

_SCHEME = "bearer "


def bearer_token(authorization: str | None) -> str | None:
    """Return what follows ``Bearer`` in *authorization*, or None for any other header.

    The scheme's name is matched in any case (RFC 9110, section 11.1). The
    token is returned as sent, so it is empty for a header that names only the
    scheme.
    """
    if authorization and authorization[: len(_SCHEME)].lower() == _SCHEME:
        return authorization[len(_SCHEME) :]
    return None
