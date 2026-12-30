"""Request timeout middleware.

Enforces a per-request timeout, returning 504 Gateway Timeout when exceeded.
``REQUEST_TIMEOUT_SECONDS`` (default 120s) and ``STREAM_REQUEST_TIMEOUT_SECONDS``
(default 3600s; <=0 disables the stream cap) are read on every request, so a
changed setting applies to the next request without a restart.
"""

from __future__ import annotations

import json
import math
from typing import TYPE_CHECKING

import anyio

from serving.config.app_config import config_value
from serving.servers.streaming_state import (
    REQUEST_TIMEOUT_SCOPE_STATE_KEY,
    STREAMING_RESPONSE_MARKER_HEADER,
    STREAMING_RESPONSE_SCOPE_STATE_KEY,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from starlette.types import ASGIApp, Receive, Scope, Send

_DEFAULT_TIMEOUT_S = 120.0
_DEFAULT_STREAM_TIMEOUT_S = 3600.0


_UNSET_RAW = object()
_timeout_cache: tuple[object, float] = (_UNSET_RAW, _DEFAULT_TIMEOUT_S)
_stream_timeout_cache: tuple[object, float | None] = (_UNSET_RAW, _DEFAULT_STREAM_TIMEOUT_S)


def _parse_timeout_env() -> float:
    """Read ``REQUEST_TIMEOUT_SECONDS``, falling back to the default on bad input."""
    global _timeout_cache
    raw = config_value("REQUEST_TIMEOUT_SECONDS")
    if raw == _timeout_cache[0]:
        return _timeout_cache[1]
    if raw is None or raw.strip() == "":
        parsed = _DEFAULT_TIMEOUT_S
    else:
        try:
            value = float(raw)
        except ValueError:
            parsed = _DEFAULT_TIMEOUT_S
        else:
            parsed = value if value > 0 else _DEFAULT_TIMEOUT_S
    _timeout_cache = (raw, parsed)
    return parsed


def _parse_stream_timeout_env() -> float | None:
    """Read the stream cap; non-positive values intentionally disable the cap."""
    global _stream_timeout_cache
    raw = config_value("STREAM_REQUEST_TIMEOUT_SECONDS")
    if raw == _stream_timeout_cache[0]:
        return _stream_timeout_cache[1]
    if raw is None or raw.strip() == "":
        parsed: float | None = _DEFAULT_STREAM_TIMEOUT_S
    else:
        try:
            value = float(raw)
        except ValueError:
            parsed = _DEFAULT_STREAM_TIMEOUT_S
        else:
            parsed = value if value > 0 else None
    _stream_timeout_cache = (raw, parsed)
    return parsed


def longest_request_seconds() -> float | None:
    """How long a request may run under the current settings; None for no limit.

    Its response must start within ``REQUEST_TIMEOUT_SECONDS``, and a streamed
    one (SSE, or a completion kept alive with whitespace) may then run for
    ``STREAM_REQUEST_TIMEOUT_SECONDS``. None when that stream cap is removed.
    """
    stream_timeout_s = _parse_stream_timeout_env()
    if stream_timeout_s is None:
        return None
    return _parse_timeout_env() + stream_timeout_s


def _parse_positive_timeout_env(name: str, default: float) -> float:
    """Read a strictly-positive timeout value with a safe default."""
    raw = config_value(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


class TimeoutMiddleware:
    """Cancel requests that exceed ``REQUEST_TIMEOUT_SECONDS`` and return 504.

    Timeouts passed to the constructor are fixed; without them both limits are
    read from the configuration on every request.
    """

    def __init__(
        self,
        app: ASGIApp,
        timeout_s: float | None = None,
        stream_timeout_s: float | None = None,
    ) -> None:
        self.app = app
        self._fixed_timeout_s = timeout_s
        self._fixed_stream_timeout_s = stream_timeout_s

    @property
    def _timeout_s(self) -> float:
        if self._fixed_timeout_s is not None:
            return self._fixed_timeout_s
        return _parse_timeout_env()

    @property
    def _stream_timeout_s(self) -> float | None:
        if self._fixed_stream_timeout_s is not None:
            return self._fixed_stream_timeout_s if self._fixed_stream_timeout_s > 0 else None
        return _parse_stream_timeout_env()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Enforce per-request timeout and return 504 on expiry."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False
        # Read once per request: the stream cap must not change under a response
        # that is already running.
        stream_timeout_s = self._stream_timeout_s

        with anyio.move_on_after(self._timeout_s) as scope_deadline:
            # Expose the scope so response generators (StreamSession) can
            # classify a mid-stream cancellation: ``cancel_called`` is True
            # only when this deadline fired, i.e. not on client disconnects.
            scope.setdefault("state", {})[REQUEST_TIMEOUT_SCOPE_STATE_KEY] = scope_deadline

            def send_wrapper(message: dict) -> Awaitable[None]:
                nonlocal response_started
                if message["type"] == "http.response.start":
                    response_started = True
                    raw_headers = message.get("headers") or ()
                    headers_materialized = not isinstance(raw_headers, list | tuple)
                    if headers_materialized:
                        raw_headers = list(raw_headers)
                    state = scope.get("state") or {}
                    is_streaming = bool(state.get(STREAMING_RESPONSE_SCOPE_STATE_KEY))
                    strip_marker = False
                    for name, value in raw_headers:
                        lower_name = name.lower()
                        if lower_name == STREAMING_RESPONSE_MARKER_HEADER:
                            is_streaming = True
                            strip_marker = True
                        elif (
                            not is_streaming
                            and lower_name == b"content-type"
                            and value.lower().startswith(b"text/event-stream")
                        ):
                            is_streaming = True
                    if is_streaming:
                        # Streams are legitimately long-lived, but not immortal:
                        # give them a separate cap so stuck bodies can't occupy
                        # connection slots forever. Operators can set
                        # STREAM_REQUEST_TIMEOUT_SECONDS<=0 to preserve the old
                        # uncapped behavior.
                        scope_deadline.deadline = (
                            math.inf
                            if stream_timeout_s is None
                            else anyio.current_time() + stream_timeout_s
                        )
                    if strip_marker:
                        headers = [
                            (name, value)
                            for name, value in raw_headers
                            if name.lower() != STREAMING_RESPONSE_MARKER_HEADER
                        ]
                        message = {**message, "headers": headers}
                    elif headers_materialized:
                        message = {**message, "headers": raw_headers}
                return send(message)

            await self.app(scope, receive, send_wrapper)
            return

        if not response_started:
            body = json.dumps(
                {
                    "error": {
                        "type": "timeout",
                        "message": "Gateway Timeout",
                        "code": 504,
                    }
                }
            ).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 504,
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
