"""HTTP request logging middleware."""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from starlette.requests import Request

from serving.servers.middleware.proxy_trust import proxy_discovery_ms
from serving.utils import context as req_ctx
from serving.utils.logging import _QUIET_PATHS, _QUIET_WHEN_OK_PATHS, get_logger
from serving.utils.request_ip import get_client_ip_info

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from starlette.types import ASGIApp, Receive, Scope, Send

logger = get_logger(__name__)

#: Longest request value -- a header, the path -- a request log line keeps. The
#: client chooses these, up to the server's 16 KiB header limit, and the line is
#: written for every request, an anonymous 404 included; the formatter's JSON
#: escaping turns each byte over 0x7f into six characters. Real values (a user
#: agent, an address chain, a URL) are a few hundred characters at most.
MAX_LOGGED_VALUE_CHARS = 256

#: The path gets more room: an admin path can carry a model and route id.
MAX_LOGGED_PATH_CHARS = 512

_TRUNCATED = "…"

#: Request headers the DEBUG header dump shows only as ``***``: credentials, and
#: whom a request acts for. A name that merely looks like one of these is masked
#: too (:data:`_CREDENTIAL_NAME`), so a header added later is not printed until
#: someone notices.
MASKED_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "cookie",
        "x-on-behalf-of",
        "x-on-behalf-of-assertion",
    }
)
_CREDENTIAL_NAME = re.compile(r"auth|cookie|key|token|secret|passw|session|signature", re.I)


def loggable(value: str | None, max_chars: int = MAX_LOGGED_VALUE_CHARS) -> str | None:
    r"""*value* as a log line keeps it: cut to *max_chars*, control characters escaped.

    Escaped as ``repr`` writes them (``\n``, ``\x85``, ``\u202e``), so a value
    cannot break a line, reorder what a terminal shows (bidirectional
    overrides), or pass for another field.
    """
    if value is None:
        return None
    if len(value) <= max_chars and value.isprintable():
        return value
    clipped = value[:max_chars]
    if not clipped.isprintable():
        clipped = "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in clipped)
    return clipped + _TRUNCATED if len(value) > max_chars else clipped


def _is_masked(name: str) -> bool:
    lowered = name.lower()
    return lowered in MASKED_HEADERS or _CREDENTIAL_NAME.search(lowered) is not None


def loggable_url(value: str | None) -> str | None:
    """A ``Referer`` or ``Origin`` as a log line keeps it: scheme, host and path.

    The query and fragment are dropped, and so is any user name or password in
    the address: a browser sends the full address of the page a request came
    from, and the page that resets a password carries its live token in the
    query (``/reset-password?token=...``). What is left is cut and escaped by
    :func:`loggable`.
    """
    if value is None:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        # Not a URL Python can split (an unbalanced IPv6 bracket): keep only
        # what follows a login and precedes a query or a fragment.
        return loggable(re.split(r"[?#]", value, maxsplit=1)[0].rpartition("@")[2])
    host = parts.netloc.rpartition("@")[2]
    prefix = f"{parts.scheme}://{host}" if parts.scheme and host else ""
    return loggable(prefix + parts.path)


class RequestLogMiddleware:
    """Emit a concise structured log per HTTP request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Emit a structured log after each HTTP request completes."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        status_code = 500
        exc_to_raise: Exception | None = None

        def send_wrapper(message: dict) -> Awaitable[None]:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message.get("status", 500)
            return send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as e:
            exc_to_raise = e
            if hasattr(e, "status_code"):
                status_code = e.status_code
            elif "timeout" in str(type(e).__name__).lower():
                status_code = 504
            else:
                status_code = 500

        ctx = req_ctx.get()
        path = scope.get("path", "")
        # A path whose callers post every second (OpenInfra's reporters) logs a
        # successful request at DEBUG, as uvicorn's access log leaves it out
        # (``_QuietPathFilter``); a refusal or a failure keeps its level.
        is_quiet_path = path in _QUIET_PATHS or (
            path in _QUIET_WHEN_OK_PATHS and isinstance(status_code, int) and status_code < 400
        )
        # The handler publishes its trusted-probe verdict into req_ctx
        # (completions and embeddings both do). Reading the header here
        # instead would demote the request line for *any* caller who sends
        # ``X-Probe: synthetic`` — a free way to keep scanning traffic out of
        # the INFO log. A request that never reached a publishing handler
        # (rejected early, or a non-inference path) logs at its normal level.
        is_synthetic_probe = bool(ctx.get("synthetic_probe"))

        # A 401 the gateway issued itself is routine SPA token-refresh churn and
        # stays at DEBUG. A 401 relayed from an upstream is the opposite: the
        # gateway's own credential was refused, so every caller of that model is
        # broken. Those carry a provider label (the error path publishes the
        # upstream attribution into req_ctx), which is what separates them here —
        # the middleware sees only a status code otherwise, and demoting both is
        # what kept an hour-long all-users outage below the INFO threshold.
        is_auth_challenge = status_code == 401 and not ctx.get(req_ctx.PROVIDER)

        if exc_to_raise:
            log_level = logging.ERROR
        elif is_quiet_path or is_synthetic_probe or is_auth_challenge:
            log_level = logging.DEBUG
        else:
            log_level = logging.INFO

        debug_enabled = logger.isEnabledFor(logging.DEBUG)
        request: Request | None = None
        if logger.isEnabledFor(log_level):
            duration_ms = int((time.perf_counter() - start) * 1000)
            request = Request(scope)
            ip_info = get_client_ip_info(request)
            user_agent: str | None = None
            host: str | None = None
            origin: str | None = None
            referer: str | None = None
            canonical_session_id: str | None = None
            for raw_name, raw_value in scope.get("headers") or ():
                if raw_name == b"user-agent" and user_agent is None:
                    user_agent = raw_value.decode("latin-1")
                elif raw_name == b"host" and host is None:
                    host = raw_value.decode("latin-1")
                elif raw_name == b"origin" and origin is None:
                    origin = raw_value.decode("latin-1")
                elif raw_name == b"referer" and referer is None:
                    referer = raw_value.decode("latin-1")
                elif raw_name == b"x-session-id" and canonical_session_id is None:
                    canonical_session_id = raw_value.decode("latin-1")
            request_id = ctx.get("request_id")

            # Every value a client chooses is cut and escaped (``loggable``).
            log_extra = {
                "method": loggable(scope.get("method")),
                "path": loggable(path, MAX_LOGGED_PATH_CHARS),
                "status_code": status_code,
                "duration_ms": duration_ms,
                # Proxy discovery runs outside this middleware, so it is not part
                # of duration_ms; reported separately, None when it did not run.
                "proxy_discovery_ms": proxy_discovery_ms(request),
                "model": loggable(ctx.get("model")),
                "provider": ctx.get(req_ctx.PROVIDER),
                "remote_ip": ip_info.client_ip,
                "peer_ip": ip_info.peer_ip,
                "ip_source": ip_info.source,
                "ip_resolved": ip_info.resolved,
                "trusted_forwarded_headers": ip_info.trusted_forwarded_headers,
                "trusted_cloudflare_headers": ip_info.trusted_cloudflare_headers,
                "x_forwarded_for": loggable(ip_info.x_forwarded_for),
                "x_real_ip": loggable(ip_info.x_real_ip),
                "cf_connecting_ip": loggable(ip_info.cf_connecting_ip),
                "cf_connecting_ipv6": loggable(ip_info.cf_connecting_ipv6),
                "user_agent": loggable(user_agent),
                "host": loggable(host),
                "origin": loggable_url(origin),
                "referer": loggable_url(referer),
                "request_id": loggable(request_id),
                "session_id": loggable(canonical_session_id),
                # Gateway-generated client-error tag (e.g. model-not-found), set by the
                # handler via req_ctx so failure-rate alerts can exclude user-driven 404s.
                "client_error_kind": ctx.get(req_ctx.CLIENT_ERROR_KIND),
            }
            if exc_to_raise:
                log_extra["error"] = loggable(str(exc_to_raise), MAX_LOGGED_PATH_CHARS)
                log_extra["error_type"] = type(exc_to_raise).__name__
            logger.log(log_level, "http_request", extra=log_extra)

        if debug_enabled:
            if request is None:
                request = Request(scope)
            masked_headers: dict[str, str] = {}
            for k, v in request.headers.items():
                if _is_masked(k):
                    masked_headers[loggable(k) or ""] = "***"
                elif k.lower() in ("referer", "origin"):
                    masked_headers[loggable(k) or ""] = loggable_url(v) or ""
                else:
                    masked_headers[loggable(k) or ""] = loggable(v or "") or ""
            logger.debug("http_request_headers", extra={"headers": masked_headers})

        if exc_to_raise:
            raise exc_to_raise
