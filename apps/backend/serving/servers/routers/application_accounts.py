"""Application accounts: an application's server gets an API key for one of its users.

``POST /v1/auth/application-accounts`` — server to server. An application this
deployment allows sends its name, its secret and a handle for one of its
users; the gateway answers an API key on the account bound to that handle,
making the account the first time. The rules it applies, and what such an
account is, live in :mod:`serving.utils.application_accounts`.

``POST /v1/auth/application-accounts/link`` binds the handle to an account its
owner already has, once they allowed it on the sign-in page (``/authorize``).
``POST /v1/auth/application-accounts/open`` answers a one-time address where the
user of an account the application made gives it an email and a password.

It answers in OAuth's error shape (``{"error": ..., "error_description":
...}``), as the key exchange does, for the same kind of caller. Every message
is static. A request that names an application not allowed here, or the wrong
secret, gets one answer, counted against the client address
(:mod:`serving.utils.key_exchange_rate_limit`).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from serving import organizations
from serving.audit import AuditActor, AuditTarget
from serving.auth.mail_links import hash_opening_token, new_link_token
from serving.config.settings import get_settings
from serving.exceptions import (
    AccountKeysExpiredError,
    APIKeyLimitReachedError,
    ApplicationAccountLimitReachedError,
    KeyOwnerSuspendedError,
    ProjectNotFoundError,
)
from serving.reserved_models import SECRET_HEADER, application_secret_matches
from serving.schemas_auth import API_KEY_NAME_MAX_LENGTH
from serving.servers.auth import log_admin_action
from serving.servers.deps import get_operational_store
from serving.servers.routers import user_routes
from serving.servers.routers.key_authorization import (
    NO_STORE_HEADERS as _NO_STORE,
    oauth_token_error as _error,
)
from serving.setup_state import refresh_setup_state
from serving.utils.application_accounts import (
    account_applications,
    accounts_per_hour,
    handle_hash,
    key_notes,
    new_login_name,
    valid_handle,
)
from serving.utils.identity_keys import IdentityKeyMisconfigured, IdentityKeyUnavailable
from serving.utils.identity_tokens import (
    IdentityNotConfigured,
    account_allowing_keys,
    client_of,
    mint_identity_token,
)
from serving.utils.jwt import generate_ulid
from serving.utils.key_authorization import account_refusal, application_key_metadata
from serving.utils.key_exchange_rate_limit import exchange_refused, record_exchange_failure
from serving.utils.logging import get_logger
from serving.utils.request_ip import get_client_ip, get_client_ip_info

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/auth/application-accounts", tags=["API key authorization"])

_NOT_SET_UP = "This deployment has not been set up yet."
_NOT_CONFIGURED = "Application accounts are not offered on this deployment."
_INVALID_CLIENT = "The application is not allowed here, or its secret is wrong."
_INVALID_GRANT = "The identity token does not allow a key for this application, or it expired."
_INVALID_REQUEST = "Send a handle of 32 to 128 URL-safe characters."
_ALREADY_OPEN = "The user of this account signs in to it already."
_NO_ACCOUNT = "This handle has no account yet. Ask for a key first."
_UNAVAILABLE = "This account may not create API keys."
_CHANGED = "The handle's account changed while the key was made. Ask again."
_RATE_LIMITED = "Too many failed requests from this address. Try again later."
_ACCOUNT_LIMIT = "This application made as many accounts this hour as it may. Try again later."


#: The browser goes to the address at once; the form behind it takes a few minutes.
_OPEN_LIFETIME = timedelta(minutes=30)


class ApplicationAccountRequest(BaseModel):
    """An application asking for a key on its user's account.

    The fields are optional here so that a missing one is answered in OAuth's
    shape rather than as a validation error.
    """

    application: str | None = Field(default=None, max_length=256)
    handle: str | None = Field(default=None, max_length=256)


class ApplicationAccountKeyRequest(ApplicationAccountRequest):
    """An application asking for the key of one of its users."""

    #: The user has unlinked their own account there: answer for the one made for them.
    unlink: bool = False


class ApplicationAccountLinkRequest(ApplicationAccountRequest):
    """An application binding its handle to an account its user already has here."""

    #: What the user's sign-in for the application answered, moments ago.
    identity_token: str | None = Field(default=None, max_length=8192)


async def _authenticated(
    body: ApplicationAccountRequest, request: Request, store: Any
) -> tuple[str, str]:
    """The application whose secret *request* carries, and its handle's hash.

    Raises:
        HTTPException: As :func:`application_account_key` lists for the
            application, its secret, the handle and the client address.
    """
    # As every route that can make an account: the first account must be the
    # administrator that first-run setup makes, not one an application asked for.
    if await refresh_setup_state():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_SET_UP)

    allowed = account_applications()
    if store is None or not allowed:
        raise _error(status.HTTP_404_NOT_FOUND, "not_configured", _NOT_CONFIGURED)

    client = get_client_ip_info(request)
    if await exchange_refused(client, "account"):
        raise _error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "rate_limited",
            _RATE_LIMITED,
            headers={"Retry-After": "3600"},
        )
    # The application and its secret first, with one answer for both: which
    # applications are allowed is not told to a caller that holds no secret.
    application = (body.application or "").strip().lower()
    if application not in allowed or not application_secret_matches(
        application, request.headers.get(SECRET_HEADER)
    ):
        await record_exchange_failure(client, "account")
        raise _error(status.HTTP_401_UNAUTHORIZED, "invalid_client", _INVALID_CLIENT)
    if not valid_handle(body.handle):
        raise _error(status.HTTP_400_BAD_REQUEST, "invalid_request", _INVALID_REQUEST)
    return application, handle_hash(str(body.handle))


async def _usable_account(store: Any, user_id: str) -> dict[str, Any]:
    """The account, refused with 403 unless it may have API keys.

    Checked as the key exchange checks it, the organization without the cache:
    a suspension of either takes effect before a key exists.
    """
    user = await store.get_user_by_id(user_id)
    if (
        user is None
        or account_refusal(user) is not None
        or not await organizations.account_available(store, user, fresh=True)
    ):
        raise _error(status.HTTP_403_FORBIDDEN, "access_denied", _UNAVAILABLE)
    return user


def _identity_token(application: str, user_id: str) -> dict[str, str]:
    """``identity_token`` naming the account to the application, where it signs people in here.

    The token its own sign-in would answer, without an email or a scope, so that
    the application can record which account its user has.
    """
    client_id = client_of(application)
    if client_id is None:
        return {}
    try:
        return {"identity_token": mint_identity_token(user_id=user_id, client_id=client_id)}
    except (IdentityNotConfigured, IdentityKeyUnavailable, IdentityKeyMisconfigured) as exc:
        logger.warning("application_account_unnamed", extra={"error_type": type(exc).__name__})
        return {}


@router.post("")
async def application_account_key(
    body: ApplicationAccountKeyRequest,
    request: Request,
    response: Response,
    store=Depends(get_operational_store),
) -> dict[str, str]:
    """Answer an API key on the account an application's handle stands for.

    The account is made the first time the handle is asked for, and is the
    same account every time after. The key is an ordinary key on it, created
    the way an account's owner creates one, and tagged with the application,
    so it reaches the models reserved for that application. The account's
    earlier keys for the application are revoked once it exists: the
    application holds one key per account, the newest.

    Args:
        body: The application's name, the handle, and whether to forget an
            account linked to it.
        request: The incoming request, for the secret and the client address.
        response: The outgoing response, for its cache headers.
        store: Operational store.

    Returns:
        ``key``, the full API key, and ``identity_token``, which names the
        account, where the application also signs people in with this gateway.

    Raises:
        HTTPException: 400 ``invalid_request`` for a malformed handle; 401
            ``invalid_client`` for an application not allowed here or a wrong
            secret; 403 ``access_denied`` for an account that may not create
            keys; 404 ``not_configured``; 409 ``key_limit_reached`` or
            ``account_changed``; 429
            ``rate_limited`` or ``account_limit_reached``; 503 while first-run
            setup is pending, as sign-up answers.
    """
    application, digest = await _authenticated(body, request, store)
    if body.unlink:
        await store.unlink_application_account(application=application, handle_hash=digest)
    user_id = await store.application_account_user(application=application, handle_hash=digest)
    made = False
    if user_id is None:
        try:
            user_id, made = await store.create_application_account(
                application=application,
                handle_hash=digest,
                user_id=generate_ulid(),
                login_name=new_login_name(),
                user_name=application,
                per_hour=accounts_per_hour(),
            )
        except ApplicationAccountLimitReachedError as exc:
            logger.warning("application_account_limit_reached", extra={"application": application})
            raise _error(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "account_limit_reached",
                _ACCOUNT_LIMIT,
                headers={"Retry-After": "3600"},
            ) from exc
    user = await _usable_account(store, user_id)

    try:
        issued = await user_routes.issue_account_key(
            store,
            user_id=user["id"],
            role=user.get("role") or "free",
            name=application[:API_KEY_NAME_MAX_LENGTH],
            notes=key_notes(application),
            metadata=application_key_metadata(application),
        )
    except APIKeyLimitReachedError as exc:
        raise _error(
            status.HTTP_409_CONFLICT,
            "key_limit_reached",
            "This account already holds the most active API keys it may.",
        ) from exc
    except (ProjectNotFoundError, KeyOwnerSuspendedError, AccountKeysExpiredError) as exc:
        # Also while an administrator has the account's keys suspended
        # (AccountKeysSuspendedError): a new key must not undo that. Nor once
        # the expiry set on them has passed (AccountKeysExpiredError): the new
        # key would be expired from the start, and the older ones it replaces
        # stay as they are.
        raise _error(status.HTTP_403_FORBIDDEN, "access_denied", _UNAVAILABLE) from exc
    revoked = 0
    # The owner may have disconnected the application, or linked the account to
    # another handle, since the handle was looked up. A key made before a
    # disconnect is revoked with it; one made after it must not stay either.
    kept = user["id"] == await store.application_account_user(
        application=application, handle_hash=digest
    )
    if issued.key_id is not None:
        revoked = await store.revoke_older_application_keys(
            user_id=user["id"],
            application=application,
            newer_than=issued.key_id if kept else issued.key_id + 1,
            # On a changed binding this request's own key alone: another may be
            # the new handle's.
            oldest=0 if kept else issued.key_id,
        )

    logger.info(
        f"API key created for an account {application} made",
        extra={"user_id": user["id"], "key_prefix": issued.key_prefix, "made": made},
    )
    await log_admin_action(
        store,
        action="create_key",
        details={
            "actor": "application_account",
            "key_prefix": issued.key_prefix,
            "callback_host": application,
            "account_made": made,
            "keys_revoked": revoked,
            **({} if kept else {"account_changed": True}),
        },
        # The application's server asked, with the application's secret.
        actor=AuditActor.user(user["id"], get_client_ip(request)),
        target=AuditTarget.user(user["id"]),
    )
    if not kept:
        raise _error(status.HTTP_409_CONFLICT, "account_changed", _CHANGED)
    response.headers.update(_NO_STORE)
    return {"key": issued.api_key, **_identity_token(application, user["id"])}


@router.post("/link")
async def link_application_account(
    body: ApplicationAccountLinkRequest,
    request: Request,
    response: Response,
    store=Depends(get_operational_store),
) -> dict[str, bool]:
    """Bind an application's handle to the account its user signed in with.

    Later requests for the handle's key answer one on this account. The proof
    is the identity token of a sign-in whose page told the owner that the
    application may have a key; the application's secret alone binds nothing to
    an account someone signed up for. The account the handle stood for before
    keeps its keys and its history.

    Args:
        body: The application's name, the handle and the identity token.
        request: The incoming request, for the secret and the client address.
        response: The outgoing response, for its cache headers.
        store: Operational store.

    Returns:
        ``linked``.

    Raises:
        HTTPException: As :func:`application_account_key`, and 400
            ``invalid_grant`` for a token that allows no key.
    """
    application, digest = await _authenticated(body, request, store)
    client_id = client_of(application)
    try:
        user_id = (
            account_allowing_keys(body.identity_token, client_id=client_id, application=application)
            if client_id is not None and body.identity_token
            else None
        )
    except (IdentityNotConfigured, IdentityKeyUnavailable, IdentityKeyMisconfigured) as exc:
        raise _error(status.HTTP_404_NOT_FOUND, "not_configured", _NOT_CONFIGURED) from exc
    if user_id is None:
        raise _error(status.HTTP_400_BAD_REQUEST, "invalid_grant", _INVALID_GRANT)
    user = await _usable_account(store, user_id)
    replaced = await store.link_application_account(
        application=application, handle_hash=digest, user_id=user["id"]
    )
    await log_admin_action(
        store,
        action="link_application_account",
        details={
            "actor": "application_account",
            "callback_host": application,
            "replaced_account": replaced if replaced != user["id"] else None,
        },
        actor=AuditActor.user(user["id"], get_client_ip(request)),
        target=AuditTarget.user(user["id"]),
    )
    response.headers.update(_NO_STORE)
    return {"linked": True}


@router.post("/open")
async def open_application_account(
    body: ApplicationAccountRequest,
    request: Request,
    response: Response,
    store=Depends(get_operational_store),
) -> dict[str, str]:
    """Answer the address where a user takes over the account made for them.

    The address carries a one-time token, for :data:`_OPEN_LIFETIME`, and its
    page has the user accept the terms and give the account a password and an
    email. The application can ask again until an email is confirmed, so a page
    closed half-way loses nothing. From then on it can set no password there.
    It keeps getting keys until the owner revokes the one it has.

    Args:
        body: The application's name and the handle.
        request: The incoming request, for the secret and the client address.
        response: The outgoing response, for its cache headers.
        store: Operational store.

    Returns:
        ``url``, to send the user's browser to at once.

    Raises:
        HTTPException: As :func:`application_account_key`, and 409
            ``already_open`` where the user signs in to the account, or
            ``no_account``.
    """
    application, digest = await _authenticated(body, request, store)
    console = (get_settings().frontend_url or "").strip().rstrip("/")
    if urlsplit(console).scheme not in ("http", "https"):
        raise _error(status.HTTP_404_NOT_FOUND, "not_configured", _NOT_CONFIGURED)
    user_id = await store.unopened_application_account(application=application, handle_hash=digest)
    if user_id is None:
        if await store.application_account_user(application=application, handle_hash=digest):
            raise _error(status.HTTP_409_CONFLICT, "already_open", _ALREADY_OPEN)
        raise _error(status.HTTP_409_CONFLICT, "no_account", _NO_ACCOUNT)
    await _usable_account(store, user_id)
    token, _ = new_link_token()
    await store.create_reset_token(
        token_hash=hash_opening_token(token),
        user_id=user_id,
        expires_at=datetime.now(UTC) + _OPEN_LIFETIME,
    )
    await log_admin_action(
        store,
        action="offer_application_account",
        details={"actor": "application_account", "callback_host": application},
        actor=AuditActor.user(user_id, get_client_ip(request)),
        target=AuditTarget.user(user_id),
    )
    response.headers.update(_NO_STORE)
    return {"url": f"{console}/open-account?token={token}"}
