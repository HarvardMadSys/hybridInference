"""Bearer tokens known only by their SHA-256: what the research and alert-history APIs accept.

``app_config`` holds a JSON list per setting. Each entry names a token by id,
digest and expiry, never the token itself, and may carry what it is good for.

**Fails closed.** A list that does not parse refuses every token. So does a
configuration this process cannot confirm is current: the table is re-read
every 10 seconds, and when the last successful read is older than
:data:`MAX_CONFIG_AGE_SEC` a revoked token might still look valid, so no token
is accepted until a read succeeds.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
from typing import TYPE_CHECKING, Annotated, TypeVar

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)

from serving.config import app_config

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

#: Longest a credential decision may rest on an unconfirmed configuration.
MAX_CONFIG_AGE_SEC = 30.0
#: Shorter tokens are refused before hashing; issued tokens are far longer.
MIN_TOKEN_LENGTH = 32


class DigestCredential(BaseModel):
    """One token, known by its digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[A-Za-z0-9_.:@-]{1,64}$")
    sha256: Annotated[
        str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^[0-9a-fA-F]{64}$")
    ]
    expires_at: AwareDatetime

    @property
    def expired(self) -> bool:
        """Whether the token is past its expiry."""
        return self.expires_at <= dt.datetime.now(dt.UTC)


class CredentialsUnavailable(Exception):
    """The credentials cannot be trusted right now; refuse every token."""


CredentialT = TypeVar("CredentialT", bound=DigestCredential)
ParsedT = TypeVar("ParsedT")


def require_distinct(credentials: Sequence[DigestCredential]) -> None:
    """Raise ``ValueError`` when two entries share an id or a digest."""
    if len({c.id for c in credentials}) != len(credentials):
        raise ValueError("credential ids must be distinct")
    if len({c.sha256 for c in credentials}) != len(credentials):
        raise ValueError("credential digests must be distinct")


def parse_list(raw: str, model: type[CredentialT], *, limit: int) -> tuple[CredentialT, ...]:
    """Parse one setting's value; an empty value is an empty list.

    Raises:
        ValueError: If it is not a JSON list of at most *limit* valid entries
            with distinct ids and digests.
    """
    text = raw.strip()
    if not text:
        return ()
    data = json.loads(text)
    if not isinstance(data, list) or len(data) > limit:
        raise ValueError(f"credentials must be a JSON list of at most {limit} entries")
    try:
        credentials = tuple(model.model_validate(item) for item in data)
    except ValidationError as exc:
        # Its own text prints the input, so only the field and the reason are passed on.
        problem = exc.errors()[0]
        field = "".join(f"{part}: " for part in problem["loc"])
        raise ValueError(f"invalid credential: {field}{problem['msg']}") from None
    require_distinct(credentials)
    return credentials


def load(parse: Callable[..., ParsedT], *settings: str) -> ParsedT:
    """*parse* of the *settings* in force. Raises :class:`CredentialsUnavailable` to fail closed."""
    age = app_config.seconds_since_read()
    if age is not None and age > MAX_CONFIG_AGE_SEC:
        raise CredentialsUnavailable("configuration_stale")
    # A stored list its validator refuses counts as not stored, so an older one
    # left in the environment would apply, and its revoked tokens with it.
    if any(app_config.validation_problem(name) for name in settings):
        raise CredentialsUnavailable("configuration_invalid")
    try:
        return parse(*(app_config.config_value(name) or "" for name in settings))
    except (ValueError, TypeError) as exc:
        raise CredentialsUnavailable("configuration_invalid") from exc


def match(token: str, credentials: tuple[CredentialT, ...]) -> CredentialT | None:
    """The entry that names *token*, or None."""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    found = None
    # Compare against every entry, so timing does not reveal the position.
    for credential in credentials:
        if hmac.compare_digest(credential.sha256, digest):
            found = credential
    return found
