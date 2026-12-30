"""Authorization codes and identity tokens for cross-service SSO.

The flow this implements is OAuth 2.0 authorization code with PKCE, trimmed to
the one thing the gateway actually needs: letting a detached service — the cloud
agent, or the research platform — learn who the user is without holding a
credential of ours.

    browser ──▶ /authorize (our frontend, user already signed in)
             ──▶ POST /v1/identity/code      ── one-time code ──▶ redirect
    service ──▶ POST /v1/identity/token      ── identity JWT

What is deliberately absent:

- **No refresh token.** The consuming service exchanges the identity token for
  its own session immediately and never comes back. Issuing a long-lived
  credential to a service that does not need one only creates something to
  steal.
- **No client secret.** The web client is a public client; a secret shipped to a
  browser is not a secret. PKCE is what binds the code to the caller instead.
- **No ``plain`` challenge method.** ``S256`` only. ``plain`` offers no
  protection against an attacker who already intercepted the authorization
  request, which is the attack PKCE exists for.

**Each client is its own audience.** :data:`IDENTITY_CLIENTS` names the
clients and the setting that lists each one's callbacks. A code is delivered
only to one of its own client's callbacks, exchanged only by that client, and
redeemed for a token whose ``aud`` is that client's id, so a token minted for
one service is refused by the other. A token names the account (``sub``);
only the clients in :data:`EMAIL_CLIENTS` also get its verified email.

The code is random and stored **hashed**, so a read of the table does not yield
usable codes. It is claimed with a single atomic statement rather than
read-then-mark, because "was it used?" and "mark it used" as two statements is a
race that lets one code be exchanged twice.

**One judgement call, recorded as one.** The code is consumed before the PKCE
verifier is checked, so a failed exchange burns it. That is the common
implementation choice and it makes an intercepted code good for at most one
attempt — but it is a trade, not a theorem. Someone who can read a code without
being able to use it (from a referrer header, browser history, or a proxy log)
can deny the legitimate exchange by racing it. The alternative — verify first,
then claim — removes that at the cost of letting a stolen code be probed
repeatedly inside its lifetime. Both are defensible; the DoS is bounded by a
60-second window and a retry, which is why it reads as the lesser cost here. If
that reasoning stops holding, this is the line to change.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import jwt

from serving.config.app_config import config_value
from serving.config.app_config_registry import ConfigEntry, register_config_entries
from serving.config.settings import settings
from serving.utils.identity_keys import (
    ALGORITHM,
    public_jwks,
    signing_key,
    signing_kid,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

#: The cloud agent's client id, and the ``aud`` of its tokens.
CLOUD_AGENT_CLIENT_ID = "cloud-agent"

#: The scope by which an account's owner lets the application they sign in to have
#: an API key on the account (:mod:`serving.utils.application_accounts`).
KEY_SCOPE = "api_key"

#: The claim naming the application a :data:`KEY_SCOPE` was allowed to, by the
#: host of its callback, with and without the port.
KEY_APPLICATION_CLAIM = "key_application"

#: Long enough to survive a redirect, short enough that a leaked code from a
#: proxy log or browser history is almost certainly already dead.
CODE_TTL_SECONDS = 60

#: The consuming service swaps this for its own session on receipt. Ten minutes
#: covers a slow exchange without leaving a usable credential lying around.
TOKEN_TTL_SECONDS = 600

CHALLENGE_METHOD = "S256"

ENV_ISSUER = "IDENTITY_ISSUER"
ENV_ALLOWED_REDIRECTS = "IDENTITY_ALLOWED_REDIRECTS"
# Only trusted backend extensions may add a client. Configuration supplies
# exact callbacks for registered clients, never a client or an email grant.
_clients = {CLOUD_AGENT_CLIENT_ID: ENV_ALLOWED_REDIRECTS}
IDENTITY_CLIENTS: Mapping[str, str] = MappingProxyType(_clients)
_labels: dict[str, str] = {}
#: The clients whose tokens carry the account's verified email: none until a trusted
#: extension grants it (:func:`register_identity_client`, :func:`grant_email`).
EMAIL_CLIENTS: frozenset[str] = frozenset()


def register_identity_client(
    *, client_id: str, label: str, redirects_key: str, include_email: bool = False
) -> None:
    """Register an additional audience and its own guarded callback setting."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", client_id) or client_id in _clients:
        raise ValueError("Invalid or duplicate identity client")
    if not label.strip() or not re.fullmatch(r"IDENTITY_[A-Z0-9_]+_REDIRECTS", redirects_key):
        raise ValueError("Invalid identity client label or callback key")
    if type(include_email) is not bool:
        raise TypeError("include_email must be a boolean")
    register_config_entries(
        [
            ConfigEntry(
                redirects_key,
                "integrations",
                f"Comma-separated exact callback URLs for {label} (identity client {client_id}). "
                "Empty disables sign-in for this client.",
                type="list",
            )
        ]
    )
    _clients[client_id] = redirects_key
    _labels[client_id] = label.strip()
    if include_email:
        grant_email(client_id)


def grant_email(client_id: str) -> None:
    """Let a registered client's tokens carry the account's verified email.

    For a trusted extension, once at startup, and for a client it did not register
    itself: the cloud agent, whose administrators may approve each account and need
    to know whose it is. The console then tells the user before they sign in.
    """
    global EMAIL_CLIENTS
    if client_id not in _clients:
        raise ValueError(f"unknown identity client {client_id!r}")
    EMAIL_CLIENTS = EMAIL_CLIENTS | {client_id}


def public_identity_clients() -> dict[str, str]:
    """Additional application labels for the console, never their callbacks."""
    return {key: label for key, label in _labels.items() if _configured_redirects(_clients[key])}


def public_email_clients() -> list[str]:
    """The configured clients whose tokens carry an email, so the console can say so."""
    return sorted(key for key in EMAIL_CLIENTS if _configured_redirects(_clients[key]))


class IdentityNotConfigured(Exception):
    """Raised when issuance is not configured on this deployment.

    Distinct from :class:`~serving.utils.identity_keys.IdentityKeyUnavailable`
    because publishing a verification key and issuing tokens are separately
    switchable: JWKS needs only the key, issuance also needs an issuer identity
    and a redirect allowlist.
    """


class InvalidAuthorizationRequest(Exception):
    """Raised when an authorization or exchange request is not acceptable."""


def issuer() -> str:
    """Return the ``iss`` value for identity tokens.

    Returns:
        The configured issuer URL, without a trailing slash.

    Raises:
        IdentityNotConfigured: If no issuer is configured.
    """
    value = (config_value(ENV_ISSUER) or settings.base_url or "").strip()
    if not value:
        # Minting with an empty issuer would produce tokens that every correct
        # consumer rejects, and it would look like a verification bug rather
        # than the missing configuration it is.
        raise IdentityNotConfigured(
            f"{ENV_ISSUER} (or base_url) must be set to issue identity tokens"
        )
    return value.rstrip("/")


def _configured_redirects(setting: str) -> tuple[str, ...]:
    raw = config_value(setting) or ""
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def allowed_redirects(client_id: str = CLOUD_AGENT_CLIENT_ID) -> tuple[str, ...]:
    """Return the exact redirect URIs this gateway will hand *client_id*'s codes to.

    Args:
        client_id: One of :data:`IDENTITY_CLIENTS`; the cloud agent by default.

    Returns:
        The client's configured redirect URIs.

    Raises:
        InvalidAuthorizationRequest: If *client_id* is not a known client.
        IdentityNotConfigured: If the client has none configured.
    """
    setting = IDENTITY_CLIENTS.get(client_id)
    if setting is None:
        raise InvalidAuthorizationRequest(f"unknown client_id {client_id!r}")
    values = _configured_redirects(setting)
    if not values:
        raise IdentityNotConfigured(f"{setting} must list at least one redirect URI")
    return values


def assert_issuance_configured(client_id: str = CLOUD_AGENT_CLIENT_ID) -> None:
    """Check that every part of issuance for *client_id* is configured, not just some.

    Called **before** a code is created and before one is consumed. A deployment
    with a redirect allowlist but no usable key would otherwise hand out a code
    that ``/token`` consumes and then fails to redeem — and since a failed
    exchange burns the code, the caller retries into the same wall with no
    indication of why. Partial configuration must refuse at the first step.

    The key check is :func:`~serving.utils.identity_keys.public_jwks`, not
    ``signing_kid``: a token is only worth minting if a consumer can verify it,
    and verification needs the whole *published* set. A broken retiring key
    leaves the signing key perfectly usable, so the narrower check would mint
    tokens happily while ``/jwks`` answered 500 — every consumer failing to
    fetch anything to verify them against, and nothing in the issuance path
    saying so.

    A client id :data:`IDENTITY_CLIENTS` does not name is the caller's mistake,
    not this deployment's: for one, issuance counts as configured when any
    client's is, and the request itself is then refused as invalid, as it
    always was.

    Args:
        client_id: The client the code is for; the cloud agent by default.

    Raises:
        IdentityNotConfigured: If the issuer or the client's redirect allowlist
            is missing.
        IdentityKeyUnavailable: If no signing key is configured.
        IdentityKeyMisconfigured: If any configured key — signing or retiring —
            cannot be used.
    """
    issuer()
    if client_id in IDENTITY_CLIENTS:
        allowed_redirects(client_id)
    elif not any(_configured_redirects(setting) for setting in IDENTITY_CLIENTS.values()):
        raise IdentityNotConfigured("no identity client has a redirect URI configured")
    public_jwks()


def validate_authorization_request(*, client_id: str, redirect_uri: str, method: str) -> None:
    """Check a code request against the configured client and redirects.

    Args:
        client_id: The client identifier presented by the caller.
        redirect_uri: Where the caller wants the code delivered.
        method: The PKCE challenge method.

    Raises:
        InvalidAuthorizationRequest: If any of them is unacceptable.
        IdentityNotConfigured: If issuance is not configured.
    """
    if client_id not in IDENTITY_CLIENTS:
        raise InvalidAuthorizationRequest(f"unknown client_id {client_id!r}")
    if method != CHALLENGE_METHOD:
        raise InvalidAuthorizationRequest(f"code_challenge_method must be {CHALLENGE_METHOD}")
    # Exact match, never a prefix or suffix test: "startswith(allowed)" lets
    # https://agents.example.com.attacker.test through, and that is precisely
    # the redirect an attacker would register. Only the client's own list: one
    # client's callback is never a place to deliver another's code.
    if redirect_uri not in allowed_redirects(client_id):
        raise InvalidAuthorizationRequest("redirect_uri is not allowed")


def new_code() -> tuple[str, str]:
    """Mint an authorization code.

    Returns:
        The code to hand to the caller, and the hash to store.
    """
    code = secrets.token_urlsafe(32)
    return code, hash_code(code)


def hash_code(code: str) -> str:
    """Return the stored form of an authorization code."""
    return hashlib.sha256(code.encode()).hexdigest()


def verify_pkce(*, verifier: str, challenge: str) -> bool:
    """Check a PKCE verifier against the stored S256 challenge.

    Args:
        verifier: The ``code_verifier`` presented at exchange.
        challenge: The ``code_challenge`` recorded when the code was issued.

    Returns:
        Whether they match.
    """
    digest = hashlib.sha256(verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    # As bytes: a challenge with non-ASCII characters would make compare_digest
    # raise (a 500) instead of answering no.
    return hmac.compare_digest(computed.encode(), challenge.encode())


def expires_at(*, seconds: int) -> datetime:
    """Return an absolute expiry ``seconds`` from now, in UTC."""
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _applications_at(redirect: str) -> tuple[str, ...]:
    """The names of the application a callback belongs to: its host, with and without the port."""
    parts = urlsplit(redirect)
    return tuple(dict.fromkeys(name for name in (parts.netloc.lower(), parts.hostname) if name))


def client_of(application: str) -> str | None:
    """The identity client whose configured callback is on *application*'s host, if any.

    An application is named by the host of its callbacks, with or without a port.
    """
    for client_id, setting in IDENTITY_CLIENTS.items():
        for redirect in _configured_redirects(setting):
            if application in _applications_at(redirect):
                return client_id
    return None


def account_allowing_keys(token: str, *, client_id: str, application: str) -> str | None:
    """The account whose owner let *application* have a key on it, as *token* proves.

    The token is one this gateway signed for that client moments ago, at a
    sign-in whose page asked for :data:`KEY_SCOPE` and that went back to a
    callback of *application*: several applications can share one client, and a
    permission given to one is not another's. ``None`` for any other token.
    """
    try:
        claims = jwt.decode(
            token,
            signing_key().public_key(),
            algorithms=[ALGORITHM],
            audience=client_id,
            issuer=issuer(),
            options={"require": ["iss", "aud", "sub", "iat", "exp"]},
        )
    except jwt.InvalidTokenError:
        return None
    if claims.get("scope") != KEY_SCOPE:
        return None
    return claims["sub"] if application in claims.get(KEY_APPLICATION_CLAIM, ()) else None


def mint_identity_token(
    *,
    user_id: str,
    client_id: str = CLOUD_AGENT_CLIENT_ID,
    email: str | None = None,
    scope: str | None = None,
    redirect_uri: str | None = None,
) -> str:
    """Mint the identity token handed to the consuming service.

    Args:
        user_id: The gateway's user identifier, carried as ``sub``.
        client_id: The client the token is for, carried as ``aud``; the cloud
            agent by default.
        email: The account's email, if it is verified. Carried as ``email``
            only for a client in :data:`EMAIL_CLIENTS`; any other client's token
            never carries it.
        scope: What the account's owner allowed beside the sign-in, if anything.
        redirect_uri: The callback the sign-in went back to, whose application
            is the one *scope* was allowed to.

    Returns:
        A signed RS256 JWT.

    Raises:
        ValueError: If *client_id* is not one of :data:`IDENTITY_CLIENTS`.
        IdentityNotConfigured: If no issuer is configured.
        IdentityKeyUnavailable: If no signing key is configured.
    """
    if client_id not in IDENTITY_CLIENTS:
        raise ValueError(f"unknown identity client {client_id!r}")
    now = datetime.now(UTC)
    claims: dict[str, Any] = {
        "iss": issuer(),
        "aud": client_id,
        "sub": user_id,
        "iat": now,
        "exp": now + timedelta(seconds=TOKEN_TTL_SECONDS),
    }
    if email and client_id in EMAIL_CLIENTS:
        # As an OpenID Connect ID token says it: a consumer may require the second claim.
        claims["email"] = email
        claims["email_verified"] = True
    if scope:
        claims["scope"] = scope
        claims[KEY_APPLICATION_CLAIM] = list(_applications_at(redirect_uri or ""))
    return jwt.encode(
        claims,
        signing_key(),
        algorithm=ALGORITHM,
        headers={"kid": signing_kid()},
    )
