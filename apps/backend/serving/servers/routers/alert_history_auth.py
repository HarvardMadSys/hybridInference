"""Credentials for the alert-history API: scoped readers and scoped writers.

Both kinds live in ``app_config`` as JSON lists, and both store only the
SHA-256 of each token, never the token::

    ALERT_HISTORY_READ_CREDENTIALS = [{"id": "agent-readonly-1",
        "sha256": "<64 hex>", "deployment_ids": ["example-deployment"],
        "target_environments": ["production"], "expires_at": "2027-01-31T00:00:00Z"}]

    ALERT_HISTORY_WRITER_CREDENTIALS = [{"id": "monitor-writer-1",
        "sha256": "<64 hex>", "source": "status_monitor",
        "source_namespace": "example-monitor", "deployment_id": "example-deployment",
        "target_environments": ["production", "staging"],
        "expires_at": "2027-01-31T00:00:00Z"}]

Everything a request may write or read is decided by the matching entry, not
by the request. A writer token is accepted only by the ingestion endpoint and a
reader token only by the history reads; neither is an admin credential, and
neither is the internal dispatch token, so the other routes refuse them.

A list that cannot be read, or a configuration that may be out of date, refuses
every token of both kinds (:mod:`serving.servers.routers.digest_credentials`);
the admin path is unaffected.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from pydantic import Field, field_validator

from serving.observability.alert_history.runtime import get_runtime
from serving.servers.deps import get_operational_store, verify_admin_access
from serving.servers.routers.digest_credentials import (
    MIN_TOKEN_LENGTH,
    CredentialsUnavailable,
    DigestCredential,
    load,
    match,
    parse_list,
    require_distinct,
)
from serving.servers.routers.internal_auth import error
from serving.storage.alert_history_store import Scope
from serving.utils.bearer import bearer_token

READ_SETTING = "ALERT_HISTORY_READ_CREDENTIALS"
WRITE_SETTING = "ALERT_HISTORY_WRITER_CREDENTIALS"
#: Entries each list may hold.
MAX_CREDENTIALS = 64
RESERVED_SOURCES = frozenset({"backend"})
#: Silence after which a source is shown stale, unless its credential says
#: otherwise. Also the backend's own, whose heartbeat is every 30 seconds.
DEFAULT_STALE_AFTER_SEC = 180
MAX_STALE_AFTER_SEC = 86_400

_LABEL = r"^[a-z0-9_.-]{1,64}$"


class ReaderCredential(DigestCredential):
    """A read-only token's scope."""

    deployment_ids: tuple[Annotated[str, Field(pattern=_LABEL)], ...] = Field(
        min_length=1, max_length=16
    )
    target_environments: tuple[Annotated[str, Field(pattern=_LABEL)], ...] = Field(
        min_length=1, max_length=16
    )
    sources: tuple[Annotated[str, Field(pattern=r"^[a-z0-9_]{1,40}$")], ...] | None = Field(
        default=None, min_length=1, max_length=16
    )

    def scope(self) -> Scope:
        """The rows this token may read."""
        return Scope(
            deployment_ids=self.deployment_ids,
            target_environments=self.target_environments,
            sources=self.sources,
        )


class WriterCredential(DigestCredential):
    """A source token's binding."""

    source: str = Field(pattern=r"^[a-z0-9_]{1,40}$")
    source_namespace: str = Field(pattern=_LABEL)
    deployment_id: str = Field(pattern=_LABEL)
    target_environments: tuple[Annotated[str, Field(pattern=_LABEL)], ...] = Field(
        min_length=1, max_length=16
    )
    #: How long this source may be silent, per target environment, before the
    #: status endpoint calls it stale: its reporting cadence plus a margin
    #: (a 20-minute cron needs well over 1200). Bounded so a typo cannot hide
    #: a dead source for a week; the default suits a continuously running one.
    stale_after_sec: int = Field(default=DEFAULT_STALE_AFTER_SEC, ge=60, le=MAX_STALE_AFTER_SEC)

    @field_validator("source")
    @classmethod
    def _not_reserved(cls, value: str) -> str:
        if value in RESERVED_SOURCES:
            raise ValueError(f"source {value!r} is reserved for the gateway itself")
        return value


@dataclass(frozen=True)
class Credentials:
    """Both parsed lists."""

    readers: tuple[ReaderCredential, ...]
    writers: tuple[WriterCredential, ...]


@lru_cache(maxsize=1)
def parse_readers(raw: str) -> tuple[ReaderCredential, ...]:
    """Parse :data:`READ_SETTING`; ``ValueError`` when it is not a list of reader credentials."""
    return parse_list(raw, ReaderCredential, limit=MAX_CREDENTIALS)


@lru_cache(maxsize=1)
def parse_writers(raw: str) -> tuple[WriterCredential, ...]:
    """Parse :data:`WRITE_SETTING`; ``ValueError`` when it is not a list of writer credentials."""
    writers = parse_list(raw, WriterCredential, limit=MAX_CREDENTIALS)
    owners: dict[tuple[str, str], str] = {}
    for writer in writers:
        source = (writer.source, writer.source_namespace)
        if owners.setdefault(source, writer.deployment_id) != writer.deployment_id:
            raise ValueError("credentials of one source and namespace must share a deployment_id")
    return writers


@lru_cache(maxsize=1)
def _parse(raw_read: str, raw_write: str) -> Credentials:
    credentials = Credentials(readers=parse_readers(raw_read), writers=parse_writers(raw_write))
    require_distinct((*credentials.readers, *credentials.writers))
    return credentials


def load_credentials() -> Credentials:
    """Both lists. Raises :class:`CredentialsUnavailable` to fail closed."""
    return load(_parse, READ_SETTING, WRITE_SETTING)


def _bearer(authorization: str | None) -> str:
    return (bearer_token(authorization) or "").strip()


@dataclass(frozen=True)
class ReaderIdentity:
    """Who is reading, and what they may see."""

    kind: str  # "admin" | "reader"
    principal: str
    scope: Scope


async def require_history_reader(
    request: Request,
    authorization: str | None = Header(None),
    op_store=Depends(get_operational_store),
) -> ReaderIdentity:
    """Admit an admin (full scope) or a scoped reader token. Writers are refused."""
    token = _bearer(authorization)
    if len(token) >= MIN_TOKEN_LENGTH:
        try:
            credentials = load_credentials()
        except CredentialsUnavailable:
            credentials = None
        if credentials is not None:
            reader = match(token, credentials.readers)
            if reader is not None:
                if reader.expired:
                    raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Token expired.")
                return ReaderIdentity("reader", reader.id, reader.scope())
            if match(token, credentials.writers) is not None:
                raise error(
                    status.HTTP_403_FORBIDDEN,
                    "wrong_credential_kind",
                    "A history writer credential cannot read history.",
                )
        else:
            # Cannot tell a history token from anything else: only an admin
            # credential, checked on its own terms below, may proceed.
            try:
                admin = await verify_admin_access(request, authorization, op_store)
            except HTTPException:
                raise error(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "history_auth_unavailable",
                    "History credentials cannot be verified right now; retry later.",
                ) from None
            return ReaderIdentity("admin", admin, Scope())
    admin = await verify_admin_access(request, authorization, op_store)
    return ReaderIdentity("admin", admin, Scope())


def require_history_writer(authorization: str | None = Header(None)) -> WriterCredential:
    """Admit only a configured, unexpired writer token."""
    runtime = get_runtime()
    if runtime is None or not runtime.enabled:
        raise error(
            status.HTTP_404_NOT_FOUND,
            "alert_history_not_configured",
            "This deployment does not accept alert history.",
        )
    try:
        credentials = load_credentials()
    except CredentialsUnavailable:
        raise error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "history_auth_unavailable",
            "History credentials cannot be verified right now; retry later.",
        ) from None
    if not credentials.writers:
        raise error(
            status.HTTP_404_NOT_FOUND,
            "alert_history_not_configured",
            "This deployment does not accept alert history.",
        )
    token = _bearer(authorization)
    if len(token) < MIN_TOKEN_LENGTH:
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Invalid history token.")
    writer = match(token, credentials.writers)
    if writer is None:
        if match(token, credentials.readers) is not None:
            raise error(
                status.HTTP_403_FORBIDDEN,
                "wrong_credential_kind",
                "A history reader credential cannot write history.",
            )
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Invalid history token.")
    if writer.expired:
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Token expired.")
    return writer
