"""Request timeout middleware.

Enforces a per-request timeout, returning 504 Gateway Timeout when exceeded.
``REQUEST_TIMEOUT_SECONDS`` (default 120s) and ``STREAM_REQUEST_TIMEOUT_SECONDS``
(default 3600s; <=0 disables the stream cap) are read on every request, so a
changed setting applies to the next request without a restart.
"""

from __future__ import annotations

import asyncio
import json
import math
from typing import TYPE_CHECKING

import anyio

from serving.config.app_config import config_value
from serving.servers.streaming_state import (
    REQUEST_TIMEOUT_SCOPE_STATE_KEY,
    STREAMING_RESPONSE_SCOPE_STATE_KEY,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from starlette.types import ASGIApp, Receive, Scope, Send

try:
    from anyio._backends._asyncio import CancelScope as _AnyioAsyncioCancelScope
except ImportError:  # pragma: no cover - non-asyncio anyio packaging
    _AnyioAsyncioCancelScope = None

if _AnyioAsyncioCancelScope is not None and not (
    hasattr(_AnyioAsyncioCancelScope, "_deadline") and hasattr(_AnyioAsyncioCancelScope, "_timeout")
):  # pragma: no cover - defensive guard for future anyio versions
    _AnyioAsyncioCancelScope = None

_DEFAULT_TIMEOUT_S = 120.0
_DEFAULT_STREAM_TIMEOUT_S = 3600.0
_CONTENT_TYPE_HEADER = b"content-type"
_CONTENT_TYPE_LEN = len(_CONTENT_TYPE_HEADER)
_EVENT_STREAM_PREFIX = b"text/event-stream"
_EVENT_STREAM_PREFIX_LEN = len(_EVENT_STREAM_PREFIX)
_TIMEOUT_504_BODY = json.dumps(
    {
        "error": {
            "type": "timeout",
            "message": "Gateway Timeout",
            "code": 504,
        }
    }
).encode()
_TIMEOUT_504_CONTENT_LENGTH = str(len(_TIMEOUT_504_BODY)).encode()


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
        timeout_s = self._timeout_s

        loop: asyncio.AbstractEventLoop | None
        if _AnyioAsyncioCancelScope is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        else:
            loop = None

        use_direct_asyncio = loop is not None and _AnyioAsyncioCancelScope is not None
        cancel_scope = (
            _AnyioAsyncioCancelScope(deadline=loop.time() + timeout_s)  # type: ignore[union-attr]
            if use_direct_asyncio
            else anyio.move_on_after(timeout_s)
        )

        with cancel_scope as scope_deadline:
            # Expose the scope so response generators (StreamSession) can
            # classify a mid-stream cancellation: ``cancel_called`` is True
            # only when this deadline fired, i.e. not on client disconnects.
            state = scope.get("state")
            if state is None:
                state = {}
                scope["state"] = state
            state[REQUEST_TIMEOUT_SCOPE_STATE_KEY] = scope_deadline

            def send_wrapper(message: dict) -> Awaitable[None]:
                nonlocal response_started
                if message["type"] == "http.response.start":
                    response_started = True
                    cur_state = scope.get("state")
                    is_streaming = bool(
                        cur_state is not None and cur_state.get(STREAMING_RESPONSE_SCOPE_STATE_KEY)
                    )
                    raw_headers = message.get("headers")
                    if raw_headers:
                        if not isinstance(raw_headers, list | tuple):
                            raw_headers = list(raw_headers)
                            message = {**message, "headers": raw_headers}
                        if not is_streaming:
                            for name, value in raw_headers:
                                if (
                                    len(name) == _CONTENT_TYPE_LEN
                                    and (
                                        name == _CONTENT_TYPE_HEADER
                                        or name.lower() == _CONTENT_TYPE_HEADER
                                    )
                                    and (
                                        value.startswith(_EVENT_STREAM_PREFIX)
                                        or value[:_EVENT_STREAM_PREFIX_LEN].lower()
                                        == _EVENT_STREAM_PREFIX
                                    )
                                ):
                                    is_streaming = True
                                    break
                    if is_streaming:
                        # Streams are legitimately long-lived, but not immortal:
                        # give them a separate cap so stuck bodies can't occupy
                        # connection slots forever. Operators can set
                        # STREAM_REQUEST_TIMEOUT_SECONDS<=0 to preserve the old
                        # uncapped behavior.
                        if stream_timeout_s is None:
                            new_deadline = math.inf
                        elif use_direct_asyncio:
                            new_deadline = loop.time() + stream_timeout_s  # type: ignore[union-attr]
                        else:
                            new_deadline = anyio.current_time() + stream_timeout_s
                        # When extending an active asyncio CancelScope deadline,
                        # leave the earlier TimerHandle in place: its _timeout()
                        # callback checks ``loop.time() >= self._deadline`` and
                        # reschedules lazily if the stream ever outlives the
                        # initial cap, avoiding a cancel+insert pair on every
                        # short streaming request.
                        if (
                            use_direct_asyncio
                            and type(scope_deadline) is _AnyioAsyncioCancelScope
                            and new_deadline > scope_deadline._deadline
                            and not scope_deadline.cancel_called
                            and (
                                new_deadline == math.inf
                                or getattr(scope_deadline, "_timeout_handle", None) is not None
                            )
                        ):
                            scope_deadline._deadline = new_deadline
                        else:
                            scope_deadline.deadline = new_deadline
                return send(message)

            await self.app(scope, receive, send_wrapper)
            return

        if not response_started:
            await send(
                {
                    "type": "http.response.start",
                    "status": 504,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", _TIMEOUT_504_CONTENT_LENGTH),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": _TIMEOUT_504_BODY,
                }
            )
