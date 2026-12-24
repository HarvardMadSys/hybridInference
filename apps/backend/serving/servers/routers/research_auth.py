"""The research platform's credential for the research API.

The research platform (openEval) calls ``/internal/research/*`` with a bearer
token of its own. ``app_config`` stores only the SHA-256 of each token, never
the token::

    RESEARCH_PLATFORM_CREDENTIALS = [{"id": "openeval-1",
        "sha256": "<64 hex>", "expires_at": "2027-06-30T00:00:00Z"}]

A list, so a token can be replaced without downtime: add the new entry, switch
the platform to it, then remove the old one. The token is not an admin
credential and not the internal dispatch token, so every other route refuses
it, and the research API accepts nothing else.
It fails closed as :mod:`serving.servers.routers.digest_credentials` says.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from fastapi import Header, Request, status

from serving.audit import AuditActor
from serving.servers.routers.digest_credentials import (
    MIN_TOKEN_LENGTH,
    CredentialsUnavailable,
    DigestCredential,
    load,
    match,
    parse_list,
)
from serving.servers.routers.internal_auth import error
from serving.utils.bearer import bearer_token
from serving.utils.request_ip import get_client_ip

SETTING = "RESEARCH_PLATFORM_CREDENTIALS"
#: Entries a list may hold: a few platforms, each mid-rotation at most.
MAX_CREDENTIALS = 16


@lru_cache(maxsize=1)
def parse_credentials(raw: str) -> tuple[DigestCredential, ...]:
    """Parse the setting's value; ``ValueError`` when it is not a list of credentials."""
    return parse_list(raw, DigestCredential, limit=MAX_CREDENTIALS)


def load_credentials() -> tuple[DigestCredential, ...]:
    """The configured credentials. Raises :class:`CredentialsUnavailable` to fail closed."""
    return load(parse_credentials, SETTING)


@dataclass(frozen=True)
class ResearchCaller:
    """The research platform, admitted by one of its credentials."""

    credential_id: str
    source_ip: str | None

    @property
    def actor(self) -> AuditActor:
        """The audit actor of what this caller does; the row's details name the credential."""
        return AuditActor.service(self.source_ip)

    @property
    def name(self) -> str:
        """What an experiment's ``updated_by`` records for this caller."""
        return f"research:{self.credential_id}"


def _not_configured():
    return error(
        status.HTTP_404_NOT_FOUND,
        "research_api_not_configured",
        "This deployment does not offer the research API.",
    )


def require_research_platform(
    request: Request, authorization: str | None = Header(None)
) -> ResearchCaller:
    """Admit only a configured, unexpired research platform token.

    Raises:
        HTTPException: 404 when no credential is configured, 401 for a missing,
            wrong or expired token, 503 when the configuration cannot be
            trusted right now.
    """
    try:
        credentials = load_credentials()
    except CredentialsUnavailable:
        raise error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "research_auth_unavailable",
            "Research credentials cannot be verified right now; retry later.",
        ) from None
    if not credentials:
        raise _not_configured()
    authorization = authorization or ""
    token = (bearer_token(authorization) or "").strip()
    if len(token) < MIN_TOKEN_LENGTH:
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Invalid research token.")
    credential = match(token, credentials)
    if credential is None:
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Invalid research token.")
    if credential.expired:
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Token expired.")
    source_ip = get_client_ip(request)
    return ResearchCaller(credential.id, None if source_ip == "unknown" else source_ip)
