"""Application accounts: an application's server gets an API key for one of its users.

``POST /v1/auth/application-accounts`` — server to server. An application this
deployment allows sends its name, its secret and a handle for one of its
users; the gateway answers an API key on the account bound to that handle,
making the account the first time. The rules it applies, and what such an
account is, live in :mod:`serving.utils.application_accounts`.

It answers in OAuth's error shape (``{"error": ..., "error_description":
...}``), as the key exchange does, for the same kind of caller. Every message
is static. A request that names an application not allowed here, or the wrong
secret, gets one answer, counted against the client address as a failed key
exchange (:mod:`serving.utils.key_exchange_rate_limit`).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from serving import organizations
from serving.audit import AuditActor, AuditTarget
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
from serving.servers.deps import get_db_logger, get_operational_store
from serving.servers.routers import user_routes
from serving.setup_state import refresh_setup_state
from serving.utils.application_accounts import (
    account_applications,
    accounts_per_hour,
    handle_hash,
    key_notes,
    new_login_name,
    valid_handle,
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
_INVALID_REQUEST = "Send a handle of 32 to 128 URL-safe characters."
_UNAVAILABLE = "This account may not create API keys."
_RATE_LIMITED = "Too many failed requests from this address. Try again later."
_ACCOUNT_LIMIT = "This application made as many accounts this hour as it may. Try again later."

#: A response that carries a key must never be stored on the way.
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _error(
    status_code: int, error: str, description: str, headers: dict[str, str] | None = None
) -> HTTPException:
    """An error in OAuth's token-endpoint shape (RFC 6749 section 5.2)."""
    return HTTPException(
        status_code=status_code,
        detail={"error": error, "error_description": description},
        headers={**_NO_STORE, **(headers or {})},
    )


class ApplicationAccountRequest(BaseModel):
    """An application asking for a key on its user's account.

    The fields are optional here so that a missing one is answered in OAuth's
    shape rather than as a validation error.
    """

    application: str | None = Field(default=None, max_length=256)
    handle: str | None = Field(default=None, max_length=256)


@router.post("")
async def application_account_key(
    body: ApplicationAccountRequest,
    request: Request,
    response: Response,
    store=Depends(get_operational_store),
    db_logger=Depends(get_db_logger),
) -> dict[str, str]:
    """Answer an API key on the account an application's handle stands for.

    The account is made the first time the handle is asked for, and is the
    same account every time after. The key is an ordinary key on it, created
    the way an account's owner creates one, and tagged with the application,
    so it reaches the models reserved for that application. The account's
    earlier keys for the application are revoked once it exists: the
    application holds one key per account, the newest.

    Args:
        body: The application's name and the handle.
        request: The incoming request, for the secret and the client address.
        response: The outgoing response, for its cache headers.
        store: Operational store.
        db_logger: Audit log writer.

    Returns:
        ``key``, the full API key.

    Raises:
        HTTPException: 400 ``invalid_request`` for a malformed handle; 401
            ``invalid_client`` for an application not allowed here or a wrong
            secret; 403 ``access_denied`` for an account that may not create
            keys; 404 ``not_configured``; 409 ``key_limit_reached``; 429
            ``rate_limited`` or ``account_limit_reached``; 503 while first-run
            setup is pending, as sign-up answers.
    """
    # As every route that can make an account: the first account must be the
    # administrator that first-run setup makes, not one an application asked for.
    if await refresh_setup_state():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NOT_SET_UP)

    allowed = account_applications()
    if store is None or not allowed:
        raise _error(status.HTTP_404_NOT_FOUND, "not_configured", _NOT_CONFIGURED)

    client = get_client_ip_info(request)
    if await exchange_refused(client):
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
        await record_exchange_failure(client)
        raise _error(status.HTTP_401_UNAUTHORIZED, "invalid_client", _INVALID_CLIENT)
    if not valid_handle(body.handle):
        raise _error(status.HTTP_400_BAD_REQUEST, "invalid_request", _INVALID_REQUEST)

    digest = handle_hash(str(body.handle))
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
    # Checked as the key exchange checks it, the organization without the
    # cache: a suspension of either takes effect before a key exists.
    user = await store.get_user_by_id(user_id)
    if (
        user is None
        or account_refusal(user) is not None
        or not await organizations.account_available(store, user, fresh=True)
    ):
        raise _error(status.HTTP_403_FORBIDDEN, "access_denied", _UNAVAILABLE)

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
    if issued.key_id is not None:
        revoked = await store.revoke_older_application_keys(
            user_id=user["id"], application=application, newer_than=issued.key_id
        )

    logger.info(
        f"API key created for an account {application} made",
        extra={"user_id": user["id"], "key_prefix": issued.key_prefix, "made": made},
    )
    await log_admin_action(
        db_logger,
        action="create_key",
        details={
            "actor": "application_account",
            "key_prefix": issued.key_prefix,
            "callback_host": application,
            "account_made": made,
            "keys_revoked": revoked,
        },
        # The application's server asked, with the application's secret.
        actor=AuditActor.user(user["id"], get_client_ip(request)),
        target=AuditTarget.user(user["id"]),
    )
    response.headers.update(_NO_STORE)
    return {"key": issued.api_key}
