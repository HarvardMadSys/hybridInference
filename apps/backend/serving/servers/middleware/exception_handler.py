"""Global exception handlers for domain exceptions.

This module provides centralized exception handling that converts domain
exceptions into consistent HTTP responses with error codes.

**Response detail is redacted; the log is not.** ``str(exc)`` is the one piece
of a domain exception that carries whatever the raiser happened to interpolate
-- the internal user id on the 404
(``UserNotFoundError(current_user["user_id"])`` in user_routes.py), or anything
a distribution's extension chose to raise with. Each handler emits its own
developer-authored static message instead,
and :func:`_log_domain_exception` writes the full exception text to the server
log keyed by the request path, so support can still see what actually happened.

What deliberately survives the redaction, because removing it would break a
legitimate client rather than protect anyone:

* the **HTTP status code** of every handler, unchanged (404 stays 404, 403
  stays 403). Clients back off on the status, not on the prose;
* the machine-readable ``error_code``, which is the contract the console's
  error mapper (``apps/frontend/src/lib/utils/errors.ts``) keys off;
* the admin-authored ``suspension_message``, which exists precisely to be shown
  to the suspended user.
"""

import json
import time
from datetime import UTC, datetime

from asyncpg.exceptions import CharacterNotInRepertoireError, UntranslatableCharacterError
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse

from serving.exceptions import (
    WRONG_CREDENTIALS_DETAIL,
    AccountSuspendedError,
    AdminConfirmationRequiredError,
    HybridInferenceError,
    SsoSignInRequiredError,
    TwoFactorRequiredError,
    UserNotFoundError,
)
from serving.storage.pools import (
    DATABASE_BUSY_DETAIL,
    DATABASE_BUSY_RETRY_AFTER_SEC,
    DatabaseBusyError,
)
from serving.utils.logging import get_logger
from serving.utils.password import PASSWORD_BUSY_RETRY_AFTER_SEC, PasswordWorkBusyError

logger = get_logger(__name__)

#: What a request is told when PostgreSQL cannot store a character of its text.
UNSTORABLE_TEXT_DETAIL = (
    "The request holds text with a character that cannot be stored, such as NUL "
    "(U+0000). Remove it and try again."
)


def _log_domain_exception(
    request: Request, exc: HybridInferenceError, error_code: str, status_code: int
) -> None:
    """Record the full exception text server-side.

    The response body no longer carries ``str(exc)``, so this is the only place
    the raiser's own message survives. Keyed by path and status so a support
    request quoting the ``X-Request-ID`` header (attached to every response by
    ``RequestIdMiddleware``) can be matched to the line that explains it.

    ``detail`` and ``error_code`` must stay in
    ``serving.utils.logging._STRUCTURED_LOG_KEYS``: both formatters emit only
    the keys listed there, so dropping either would delete this line's payload
    at format time -- ``detail`` is the text the response stopped carrying, and
    ``error_code`` is the only machine-readable field here -- and the redaction
    would become a net loss of evidence rather than a relocation of it.
    """
    logger.warning(
        "domain_error",
        extra={
            "error_code": error_code,
            "status_code": status_code,
            "path": request.url.path,
            "method": request.method,
            "detail": str(exc),
        },
    )


_PASSWORD_BUSY_LOG_EVERY_SEC = 60.0


class _PasswordBusyLog:
    """Refusals of password work since the last log line, and when that was."""

    refused = 0
    logged_at = float("-inf")


_password_busy_log = _PasswordBusyLog()


def install_exception_handlers(app: FastAPI) -> None:
    """Install all exception handlers on the FastAPI app.

    Args:
        app: FastAPI application instance.
    """

    @app.exception_handler(SsoSignInRequiredError)
    async def sso_sign_in_required_handler(request: Request, exc: SsoSignInRequiredError):
        # The refusal of a wrong name or password, written by the handler this
        # application answers every other one with, and one more field beside
        # it: the connection that the accounts of this address's organization
        # sign in through. The two refusals then differ in that field alone,
        # whatever shape the application gives an ``HTTPException``.
        plain = HTTPException(status_code=401, detail=WRONG_CREDENTIALS_DETAIL)
        response = await _http_exception_handler(request.app)(request, plain)
        try:
            body = json.loads(response.body)
        except ValueError:
            return response
        if not isinstance(body, dict):
            return response
        body["sso_sign_in"] = {"provider_name": exc.provider_name}
        # What the plain refusal carries beside its body stays; the two that
        # describe the body are written again for the longer one.
        kept = {
            name: value
            for name, value in response.headers.items()
            if name.lower() not in ("content-length", "content-type")
        }
        return JSONResponse(status_code=response.status_code, content=body, headers=kept)

    @app.exception_handler(AccountSuspendedError)
    async def account_suspended_handler(request: Request, exc: AccountSuspendedError):
        _log_domain_exception(request, exc, "ACCOUNT_SUSPENDED", 403)
        return JSONResponse(
            status_code=403,
            content={
                "error_code": "ACCOUNT_SUSPENDED",
                # Rendered here from the typed field rather than taken from
                # str(exc): same text, but the shape is ours and cannot pick up
                # whatever a future raiser appends to the message.
                "message": f"Account is {exc.status}",
                "status": exc.status,
                # Optional admin-authored message shown to the user; null when
                # unset. Kept: it is written by an operator *for* this user, not
                # internal detail that leaked into an exception.
                "suspension_message": exc.suspension_message,
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    @app.exception_handler(TwoFactorRequiredError)
    async def two_factor_required_handler(request: Request, exc: TwoFactorRequiredError):
        # Two codes, because the console answers them differently: one opens
        # the enrollment page, the other asks for six digits and retries.
        enrollment = exc.reason == "enrollment"
        error_code = "TWO_FACTOR_ENROLLMENT_REQUIRED" if enrollment else "TWO_FACTOR_REQUIRED"
        _log_domain_exception(request, exc, error_code, 403)
        subject = f"{exc.action} needs" if exc.action else "This needs"
        message = (
            f"{subject} two-factor authentication, and this account has not set it up. "
            "Add an authenticator app in Settings first."
            if enrollment
            else f"{subject} a code from your authenticator app."
        )
        return JSONResponse(
            status_code=403,
            content={
                "error_code": error_code,
                "message": message,
                # The same text where a plain HTTP error carries it, for a
                # client that reads only that.
                "detail": message,
                # Which of the reasons a code answers; fixed words, never
                # anything about the session that gave the earlier code.
                "reason": exc.reason,
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    @app.exception_handler(AdminConfirmationRequiredError)
    async def admin_confirmation_required_handler(
        request: Request, exc: AdminConfirmationRequiredError
    ):
        # The console answers this code by asking the administrator to confirm
        # and sending the request again with the answer.
        _log_domain_exception(request, exc, "ADMIN_CONFIRMATION_REQUIRED", 403)
        message = (
            f"{exc.action} needs your confirmation: your password, or the code or single "
            "sign-on your account confirms with."
        )
        return JSONResponse(
            status_code=403,
            content={
                "error_code": "ADMIN_CONFIRMATION_REQUIRED",
                "message": message,
                "detail": message,
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    @app.exception_handler(UserNotFoundError)
    async def user_not_found_handler(request: Request, exc: UserNotFoundError):
        # str(exc) here was the internal user id: user_routes.py raises
        # UserNotFoundError(current_user["user_id"]).
        _log_domain_exception(request, exc, "USER_NOT_FOUND", 404)
        return JSONResponse(
            status_code=404,
            content={
                "error_code": "USER_NOT_FOUND",
                "message": "User not found",
                "timestamp": datetime.now(UTC).isoformat(),
            },
        )

    @app.exception_handler(DatabaseBusyError)
    async def database_busy_handler(request: Request, exc: DatabaseBusyError):
        # A request-path lookup got no connection in time (serving.storage.pools):
        # a 503 the client may retry, shaped like every other HTTP error on its
        # path -- the Anthropic surfaces get their envelope -- by handing it to
        # whichever HTTPException handler the app has installed.
        logger.warning(
            "database_busy",
            extra={
                "error_code": "DATABASE_BUSY",
                "status_code": 503,
                "path": request.url.path,
                "method": request.method,
                "detail": str(exc),
            },
        )
        busy = HTTPException(
            status_code=503,
            detail=DATABASE_BUSY_DETAIL,
            headers={"Retry-After": str(DATABASE_BUSY_RETRY_AFTER_SEC)},
        )
        return await _http_exception_handler(request.app)(request, busy)

    async def unstorable_text_handler(request: Request, exc: Exception):
        # Text the request carried holds a character PostgreSQL cannot store:
        # a NUL (U+0000) in a text column (CharacterNotInRepertoireError), or
        # the \u0000 escape a NUL becomes in a jsonb value
        # (UntranslatableCharacterError). The request is what is wrong, on
        # whichever route passed the text on: a 400 that says so instead of a
        # 500, shaped like every other HTTP error on its path. The log names
        # the error only; its message can quote the text that was sent.
        logger.warning(
            "unstorable_text",
            extra={
                "error_code": "UNSTORABLE_TEXT",
                "status_code": 400,
                "path": request.url.path,
                "method": request.method,
                "detail": f"{type(exc).__name__} (SQLSTATE {getattr(exc, 'sqlstate', None)})",
            },
        )
        refused = HTTPException(status_code=400, detail=UNSTORABLE_TEXT_DETAIL)
        return await _http_exception_handler(request.app)(request, refused)

    for unstorable in (CharacterNotInRepertoireError, UntranslatableCharacterError):
        app.add_exception_handler(unstorable, unstorable_text_handler)

    @app.exception_handler(PasswordWorkBusyError)
    async def password_work_busy_handler(request: Request, exc: PasswordWorkBusyError):
        # Too many password checks were already waiting (serving.utils.password):
        # refused at once rather than queued behind them, the same for every
        # account name. This happens many times a second during a flood, so it
        # is logged once a minute with a count, not once a request.
        _password_busy_log.refused += 1
        now = time.monotonic()
        if now - _password_busy_log.logged_at >= _PASSWORD_BUSY_LOG_EVERY_SEC:
            logger.warning(
                "password_work_busy",
                extra={
                    "error_code": "PASSWORD_WORK_BUSY",
                    "status_code": 503,
                    "path": request.url.path,
                    "method": request.method,
                    "detail": f"{exc}; {_password_busy_log.refused} refused since last logged",
                },
            )
            _password_busy_log.logged_at = now
            _password_busy_log.refused = 0
        busy = HTTPException(
            status_code=503,
            detail="Sign-in is busy. Please try again in a few seconds.",
            headers={"Retry-After": str(PASSWORD_BUSY_RETRY_AFTER_SEC)},
        )
        return await _http_exception_handler(request.app)(request, busy)

    logger.info("Exception handlers installed")


def _http_exception_handler(app: FastAPI):
    """The handler *app* answers an ``HTTPException`` with, found as Starlette finds it."""
    for cls in HTTPException.__mro__:
        if cls is Exception:
            break
        handler = app.exception_handlers.get(cls)
        if handler is not None:
            return handler
    return http_exception_handler
