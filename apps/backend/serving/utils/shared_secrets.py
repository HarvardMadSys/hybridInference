"""Rules for the gateway's shared secrets: fixed strings with no account behind them.

``ADMIN_TOKEN``, ``GATEWAY_GRANT_DISPATCH_TOKEN``, ``OPENINFRA_INGEST_TOKEN`` and
``OPENINFRA_HISTORY_PASSWORD`` are each one string that any caller may present,
and nothing locks an account out after wrong guesses at one. These rules stand
in for that lockout:

- :func:`validate_shared_secret` is the three tokens' registry validator: at
  least :data:`MIN_SHARED_SECRET_LENGTH` printable ASCII characters without
  spaces. Blank still turns the feature off. A stored value that breaks it does
  not apply, and one from the environment stops the gateway from starting. The
  history password may be any length: it is there to keep the costly reads to
  the readers given it, not to protect data.
- :func:`blocked_source` says whether the auth-failure blocklist
  (:mod:`serving.utils.auth_failure_blocklist`) holds the caller's source. A
  route asks before it compares, so a blocked guesser learns nothing even from
  a right guess.
- :func:`record_wrong_secret` logs a wrong secret, never its value, and counts
  it against the source, as a wrong API key is counted.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from serving.utils.auth_failure_blocklist import is_ip_blocked, record_auth_failure
from serving.utils.logging import get_logger
from serving.utils.request_ip import get_client_ip_info

if TYPE_CHECKING:
    from fastapi import Request

logger = get_logger(__name__)

#: Shortest value a shared token may have: 32 random characters are out of
#: reach of online guessing whatever the throttle allows.
MIN_SHARED_SECRET_LENGTH = 32


@dataclass(frozen=True)
class BlockedSource:
    """Why a caller's source may not present a shared secret now."""

    #: Seconds until it may try again, for a ``Retry-After`` header.
    retry_after: int
    #: The refusal, worded as the API-key check words it.
    message: str


def shared_secret_problem(value: str) -> str | None:
    """Return why *value* cannot be a shared secret, or ``None`` when it can.

    The message never quotes the value: Admin shows it, and logs keep it.
    """
    if len(value) < MIN_SHARED_SECRET_LENGTH:
        return f"must be at least {MIN_SHARED_SECRET_LENGTH} characters"
    if any(not 0x21 <= ord(char) <= 0x7E for char in value):
        return "must be printable ASCII characters without spaces"
    return None


def validate_shared_secret(raw: str) -> None:
    """Registry validator for a shared secret; blank (the feature off) passes.

    Judged without surrounding whitespace, which the checks strip too.

    Raises:
        ValueError: The value is too short or holds a character a header
            cannot carry.
    """
    value = raw.strip()
    if not value:
        return
    problem = shared_secret_problem(value)
    if problem is not None:
        raise ValueError(problem)


async def blocked_source(request: Request) -> BlockedSource | None:
    """Return why the caller's source is refused, while the blocklist holds it."""
    ip_info = get_client_ip_info(request)
    blocked, retry_after = await is_ip_blocked(ip_info)
    if not blocked:
        return None
    message = (
        "Too many authentication failures from this IP. Temporarily blocked."
        if ip_info.resolved
        else "Too many unresolved authentication failures. Temporarily blocked."
    )
    return BlockedSource(retry_after=retry_after, message=message)


async def record_wrong_secret(request: Request, setting: str) -> None:
    """Log a wrong secret for *setting* (its name) and count it against the caller's source."""
    ip_info = get_client_ip_info(request)
    logger.warning(
        "shared_secret_refused",
        extra={
            "event": "shared_secret_refused",
            "setting": setting,
            "remote_ip": ip_info.client_ip,
            "peer_ip": ip_info.peer_ip,
            "ip_source": ip_info.source,
            "path": request.url.path,
        },
    )
    await record_auth_failure(ip_info)
