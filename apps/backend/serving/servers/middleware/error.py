"""Global exception handlers that produce OpenRouter-style error bodies."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from serving.exceptions import safe_detail_text, scrub_error_for_user
from serving.schemas import ErrorDetail, ErrorResponse
from serving.utils import context as req_ctx
from serving.utils.errors import categorize_exception
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from starlette.exceptions import HTTPException as StarletteHTTPException
    from starlette.types import ASGIApp, Receive, Scope, Send

logger = get_logger(__name__)

#: The ``http_error`` line's logger. Not the handler's module: the live handler
#: is in the Anthropic router (``anthropic_aware_http_exception_handler``) but
#: answers every path, so its name sent anyone filtering by module to the wrong
#: surface.
_http_error_logger = get_logger("serving.servers.errors")

#: Refusals the gateway issues in the normal run of things: a sign-in or token
#: refresh challenged, a role refused, an unknown path or model, a rate limit or
#: an auth-failure lockout. Logged at DEBUG when the gateway issued one itself,
#: as ``RequestLogMiddleware`` does a 401; its ``http_request`` line still
#: records each.
_ROUTINE_REFUSALS = frozenset({401, 403, 404, 429})


def log_http_error(request: Request, exc: StarletteHTTPException, err_type: str) -> None:
    """Log the ``http_error`` line for an ``HTTPException`` a handler answers.

    A 5xx is an ERROR, with its traceback. A 401, 403, 404 or 429 the gateway
    issued itself is DEBUG: no upstream provider was published for the request
    (``req_ctx.PROVIDER``), the same test ``RequestLogMiddleware`` applies to a
    401. One relayed from an upstream, and any other 4xx, is a WARNING.
    """
    status = exc.status_code
    if status >= 500:
        level = logging.ERROR
    elif status in _ROUTINE_REFUSALS and not req_ctx.get().get(req_ctx.PROVIDER):
        level = logging.DEBUG
    else:
        level = logging.WARNING
    _http_error_logger.log(
        level,
        "http_error",
        extra={
            "error_type": err_type,
            "status_code": status,
            "path": request.url.path,
            "method": request.method,
            # Logged unconditionally, because the response may not carry it:
            # redaction is about the response only, and a detail the client
            # never sees still has to be reconstructible from the log line that
            # shares its X-Request-ID.
            "detail": str(exc.detail)[:2000],
        },
        exc_info=exc if status >= 500 else None,
    )


def _build_error_response(
    message: str,
    *,
    code: int | None = None,
    typ: str = "server_error",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a standardized error response payload."""
    detail = ErrorDetail(type=typ, message=message, code=code, **(extra or {}))
    return ErrorResponse(error=detail).model_dump()


class FallbackErrorMiddleware:
    """Catch unhandled exceptions and return structured JSON 500 responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Catch unhandled exceptions and return structured JSON 500 responses."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        def send_wrapper(message: dict) -> Awaitable[None]:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            return send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except HTTPException:
            raise
        except Exception as exc:
            if response_started:
                logger.error(
                    "unhandled_exception_after_response_start",
                    extra={
                        "error_type": categorize_exception(exc),
                        "path": scope.get("path", ""),
                        "method": scope.get("method", ""),
                    },
                    exc_info=exc,
                )
                raise

            err_type = categorize_exception(exc)
            request_id = scope.get("state", {}).get("request_id")
            logger.error(
                "unhandled_exception",
                extra={
                    "error_type": err_type,
                    "path": scope.get("path", ""),
                    "method": scope.get("method", ""),
                },
                exc_info=exc,
            )
            user_msg = scrub_error_for_user(exc, request_id, 500)
            content = _build_error_response(user_msg, code=500, typ=err_type)
            body = json.dumps(content).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": body,
                }
            )


def install_error_handlers(app: FastAPI) -> None:
    """Install global exception handlers that return OpenRouter-like errors.

    Note on ``http_exc_handler`` below: on the real application it is
    **shadowed and never invoked**. ``create_app`` re-registers
    ``anthropic_messages.anthropic_aware_http_exception_handler`` for both
    ``starlette.exceptions.HTTPException`` and ``fastapi.HTTPException`` after
    calling this function, and Starlette's ``add_exception_handler`` is a plain
    dict assignment, so the last registration wins (see
    ``tests/unit/serving/servers/middleware/test_error_redaction.py`` for the assertion that
    pins this). It is kept -- and kept redacted in step with the live handler --
    because several test apps install only these handlers, and because a
    divergence here is exactly how a fixed leak comes back the day someone
    drops the re-registration.
    """

    @app.exception_handler(HTTPException)
    async def http_exc_handler(request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and "error" in exc.detail:
            return JSONResponse(
                status_code=exc.status_code, content=exc.detail, headers=exc.headers
            )
        err_type = categorize_exception(exc)
        log_http_error(request, exc, err_type)
        content = _build_error_response(
            safe_detail_text(exc.detail, exc.status_code), code=exc.status_code, typ=err_type
        )
        return JSONResponse(status_code=exc.status_code, content=content, headers=exc.headers)

    @app.exception_handler(Exception)
    async def any_exc_handler(request: Request, exc: Exception) -> JSONResponse:
        err_type = categorize_exception(exc)
        request_id = getattr(request.state, "request_id", None)
        logger.error(
            "unhandled_exception",
            extra={
                "error_type": err_type,
                "path": request.url.path,
                "method": request.method,
            },
            exc_info=exc,
        )
        user_msg = scrub_error_for_user(exc, request_id, 500)
        content = _build_error_response(user_msg, code=500, typ=err_type)
        return JSONResponse(status_code=500, content=content)
