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

**Fails closed.** A list that does not parse refuses every token. So does a
configuration this process cannot confirm is current: the table is re-read
every 10 seconds, and when the last successful read is older than
:data:`MAX_CONFIG_AGE_SEC`, a revoked token might still look valid, so no token
is accepted until a read succeeds.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
from dataclasses import dataclass

from fastapi import Header, Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from serving.audit import AuditActor
from serving.config import app_config
from serving.servers.routers.internal_auth import error
from serving.utils.bearer import bearer_token
from serving.utils.request_ip import get_client_ip

SETTING = "RESEARCH_PLATFORM_CREDENTIALS"
#: Longest a credential decision may rest on an unconfirmed configuration.
MAX_CONFIG_AGE_SEC = 30.0
#: Shorter tokens are refused before hashing; issued tokens are far longer.
MIN_TOKEN_LENGTH = 32
#: Entries a list may hold: a few platforms, each mid-rotation at most.
MAX_CREDENTIALS = 16

_HEX = re.compile(r"^[0-9a-f]{64}$")


class ResearchCredential(BaseModel):
    """One token the research platform may present."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[A-Za-z0-9_.:@-]{1,64}$")
    sha256: str
    expires_at: dt.datetime

    @field_validator("sha256")
    @classmethod
    def _hex(cls, value: str) -> str:
        value = value.strip().lower()
        if not _HEX.fullmatch(value):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return value

    @field_validator("expires_at")
    @classmethod
    def _aware(cls, value: dt.datetime) -> dt.datetime:
        if value.tzinfo is None:
            raise ValueError("expires_at needs an explicit offset")
        return value


class CredentialsUnavailable(Exception):
    """The credential list cannot be trusted right now; refuse every token."""


_CACHE: dict[str, tuple[ResearchCredential, ...]] = {}


def parse_credentials(raw: str) -> tuple[ResearchCredential, ...]:
    """Parse the setting's value; an empty value is an empty list.

    Raises:
        ValueError: If it is not a JSON list of at most :data:`MAX_CREDENTIALS`
            valid entries with distinct ids and digests.
    """
    text = (raw or "").strip()
    if not text:
        return ()
    data = json.loads(text)
    if not isinstance(data, list) or len(data) > MAX_CREDENTIALS:
        raise ValueError(f"credentials must be a JSON list of at most {MAX_CREDENTIALS} entries")
    try:
        credentials = tuple(ResearchCredential.model_validate(item) for item in data)
    except ValidationError as exc:
        raise ValueError(f"invalid credential: {exc.errors()[0]['msg']}") from None
    if len({c.id for c in credentials}) != len(credentials):
        raise ValueError("credential ids must be distinct")
    if len({c.sha256 for c in credentials}) != len(credentials):
        raise ValueError("credential digests must be distinct")
    return credentials


def validate_setting(raw: str) -> None:
    """Refuse a value :func:`parse_credentials` cannot read, before it is stored."""
    try:
        parse_credentials(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{SETTING}: {exc}") from None


def load_credentials() -> tuple[ResearchCredential, ...]:
    """The configured credentials. Raises :class:`CredentialsUnavailable` to fail closed."""
    age = app_config.seconds_since_read()
    if age is not None and age > MAX_CONFIG_AGE_SEC:
        raise CredentialsUnavailable("configuration_stale")
    raw = app_config.config_value(SETTING) or ""
    cached = _CACHE.get(raw)
    if cached is not None:
        return cached
    try:
        credentials = parse_credentials(raw)
    except (ValueError, TypeError) as exc:
        raise CredentialsUnavailable("configuration_invalid") from exc
    _CACHE.clear()
    _CACHE[raw] = credentials
    return credentials


def token_digest(token: str) -> str:
    """SHA-256 hex of a presented token, as stored in the credential list."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _match(token: str, credentials: tuple[ResearchCredential, ...]) -> ResearchCredential | None:
    digest = token_digest(token)
    found = None
    # Compare against every entry, so timing does not reveal the position.
    for credential in credentials:
        if hmac.compare_digest(credential.sha256, digest):
            found = credential
    return found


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
    credential = _match(token, credentials)
    if credential is None:
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Invalid research token.")
    if credential.expires_at <= dt.datetime.now(dt.UTC):
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Token expired.")
    source_ip = get_client_ip(request)
    return ResearchCaller(credential.id, None if source_ip == "unknown" else source_ip)
