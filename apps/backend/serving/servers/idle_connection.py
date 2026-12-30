"""Close accepted HTTP connections that stop moving bytes.

Uvicorn arms its keep-alive timer only while it is waiting for a request, and
cancels that timer on the first byte of the next one. The timer is armed again
only after the response completes. A client that sends part of a request and
then stops — the console proxy does this when a browser goes away before the
upstream request is torn down — otherwise holds the accepted socket until the
process restarts. The request timeout does not cover it either: that middleware
runs only once the headers are complete and the application is called.

Bytes in either direction reset the clock, so a stream that keeps sending is
unaffected. ``HTTP_IDLE_TIMEOUT_SECONDS`` of 0 or less disables it.

While the process drains for a release handoff (:mod:`serving.servers.handoff`)
a connection with no request in progress gets uvicorn's own keep-alive limit
instead, :data:`DRAIN_IDLE_SECONDS`, whatever the setting says. Uvicorn closes a
connection that served a request after that long anyway; this extends the rule
to one that was opened and never used, which it leaves alone. A connection
with a request in progress keeps the normal limit: a quiet stream is not idle.
The short limit applies only to a connection that was idle when its timer was
armed; if a request begins before it runs out, the connection gets the normal
limit instead, counted from its last byte, as it would have had without the
drain. The normal limit running out still closes a connection, draining or not,
and a disabled one stays disabled. The open connections, and how many of them have a request in progress, are
what the handoff's seal reads (:func:`connection_counts`).
"""

from __future__ import annotations

import asyncio
import importlib
from typing import TYPE_CHECKING

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

logger = get_logger(__name__)

#: Above the default request timeout (120s) and the inter-chunk stream idle
#: (180s), and above the 300s request timeout production sets, so a slow
#: prefill still gets the gateway's 504 instead of a dropped connection.
#: The sockets this exists for sit idle for hours.
_DEFAULT_IDLE_TIMEOUT_S = 600.0

_PROTOCOLS = (
    ("uvicorn.protocols.http.httptools_impl", "HttpToolsProtocol"),
    ("uvicorn.protocols.http.h11_impl", "H11Protocol"),
)
_INSTALLED = "_idle_connection_timeout_installed"

#: The idle limit of a connection with no request in progress while the
#: process drains: uvicorn's default keep-alive timeout, which is what it
#: already applies to a connection between two requests.
DRAIN_IDLE_SECONDS = 5.0

_draining = False

#: The setting as last read, or ``None`` when it is to be read again. Every
#: frame a stream sends rearms the clock, which asks for the setting; resolving
#: it through the configuration each time cost about a tenth of a stream's CPU.
#: Forgotten on every configuration change (:func:`_forget_idle_timeout`).
_idle_timeout_s: float | None = None
_listening = False


def idle_timeout_seconds() -> float:
    """Return the accepted-connection idle timeout, or 0 when it is disabled.

    A missing or unreadable setting keeps the default. Zero and negative
    values disable the clock. Read once, and again after each configuration
    change.
    """
    global _idle_timeout_s, _listening
    if _idle_timeout_s is not None:
        return _idle_timeout_s
    try:
        from serving.config.app_config import config_value, on_change

        if not _listening:
            on_change(_forget_idle_timeout)
            _listening = True
        raw = config_value("HTTP_IDLE_TIMEOUT_SECONDS", str(_DEFAULT_IDLE_TIMEOUT_S))
    except Exception:
        return _DEFAULT_IDLE_TIMEOUT_S
    _idle_timeout_s = parse_idle_timeout_seconds(raw)
    return _idle_timeout_s


def _forget_idle_timeout() -> None:
    """Read the setting again on the next ask: the configuration changed."""
    global _idle_timeout_s
    _idle_timeout_s = None


def parse_idle_timeout_seconds(raw: object) -> float:
    """Parse a configured idle timeout. Invalid input keeps the default."""
    if raw is None:
        return _DEFAULT_IDLE_TIMEOUT_S
    text = str(raw).strip()
    if text == "":
        return _DEFAULT_IDLE_TIMEOUT_S
    try:
        value = float(text)
    except (TypeError, ValueError):
        return _DEFAULT_IDLE_TIMEOUT_S
    if value <= 0:
        return 0.0
    return value


class IdleWatch:
    """One timer for one accepted connection."""

    __slots__ = (
        "_armed_for",
        "_busy",
        "_closed",
        "_handle",
        "_handle_when",
        "_loop",
        "_path",
        "_peer",
        "_short",
        "_timeout_s",
        "_touched_at",
        "_transport",
    )

    def __init__(
        self,
        transport: object,
        timeout_s: Callable[[], float],
        peer: Callable[[], str],
        busy: Callable[[], bool] | None = None,
        path: Callable[[], str | None] | None = None,
    ) -> None:
        self._transport = transport
        self._timeout_s = timeout_s
        self._peer = peer
        self._busy = busy or (lambda: False)
        self._path = path or (lambda: None)
        self._loop = asyncio.get_running_loop()
        self._handle: asyncio.Handle | None = None
        self._handle_when = 0.0
        self._closed = False
        self._armed_for = 0.0
        #: Whether the timer armed now is the drain's short limit for an idle
        #: connection, rather than the normal one.
        self._short = False
        self._touched_at = self._loop.time()

    def touch(self) -> None:
        """Push the deadline out because a byte just moved."""
        if self._closed:
            return
        now = self._loop.time()
        self._touched_at = now
        timeout_s = self._timeout_s()
        short = _draining and not self._busy()
        if short:
            timeout_s = min(timeout_s, DRAIN_IDLE_SECONDS) if timeout_s > 0 else DRAIN_IDLE_SECONDS
        if timeout_s <= 0:
            self._short = False
            self._armed_for = 0.0
            self._handle_when = 0.0
            self._cancel_handle()
            return
        # Leave the existing TimerHandle in place when the deadline only moves
        # forward; _fire() checks ``_touched_at + _armed_for`` and reschedules
        # once for the remaining budget. Only re-arm eagerly when unarmed,
        # switching drain mode, or shortening the deadline.
        deadline = now + timeout_s
        if self._handle is None or short != self._short or deadline < self._handle_when:
            self._short = short
            self._cancel_handle()
            self._arm(timeout_s, now=now)
        else:
            self._armed_for = timeout_s

    def rearm(self) -> None:
        """Arm the limit that applies now, counted from the last byte."""
        if self._closed:
            return
        self._cancel_handle()
        timeout_s = self._timeout_s()
        self._short = _draining and not self._busy()
        if self._short:
            timeout_s = min(timeout_s, DRAIN_IDLE_SECONDS) if timeout_s > 0 else DRAIN_IDLE_SECONDS
        self._arm(timeout_s)

    def _arm(self, timeout_s: float, *, now: float | None = None) -> None:
        if timeout_s <= 0:
            self._armed_for = 0.0
            self._handle_when = 0.0
            return
        self._armed_for = timeout_s
        cur = self._loop.time() if now is None else now
        deadline = self._touched_at + timeout_s
        if deadline <= cur:
            self._handle_when = cur
            self._handle = self._loop.call_soon(self._fire)
        else:
            self._handle_when = deadline
            self._handle = self._loop.call_at(deadline, self._fire)

    def busy(self) -> bool:
        """Whether a request is in progress on this connection."""
        return self._busy()

    def path(self) -> str | None:
        """The path of the request in progress on this connection, if any."""
        return self._path() if self._busy() else None

    def closing(self) -> bool:
        """Whether this connection is closed or being closed."""
        if self._closed:
            return True
        is_closing = getattr(self._transport, "is_closing", None)
        return bool(callable(is_closing) and is_closing())

    def cancel(self) -> None:
        """Drop the timer. The connection is already going away."""
        self._closed = True
        self._cancel_handle()

    def _cancel_handle(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _fire(self) -> None:
        self._handle = None
        if self._closed:
            return
        is_closing = getattr(self._transport, "is_closing", None)
        if callable(is_closing) and is_closing():
            return
        if self._short and self._busy():
            # The drain's short limit, armed while the connection was idle, and
            # a request has begun since: that limit was never this request's.
            # It gets the normal one from its last byte, as without the drain;
            # none if the normal one is disabled. When that runs out, this
            # fires again and the connection is closed like any other.
            self._short = False
            self._arm(self._timeout_s())
            return
        now = self._loop.time()
        deadline = self._touched_at + self._armed_for
        if deadline > self._handle_when and now < deadline:
            self._arm(self._armed_for, now=now)
            return
        logger.warning(
            "http_idle_timeout timeout_s=%s peer=%s",
            self._armed_for,
            self._peer(),
        )
        # Mark closed before closing so connection_lost's cancel is a no-op
        # if the transport drops the connection from inside close().
        self._closed = True
        close = getattr(self._transport, "close", None)
        if callable(close):
            close()


def install_idle_connection_timeout() -> None:
    """Arm the idle clock on uvicorn's HTTP protocol classes.

    Safe to call more than once. A protocol implementation that is not
    importable is skipped; httptools is what the image serves with.
    """
    for module_name, class_name in _PROTOCOLS:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        protocol = getattr(module, class_name, None)
        if protocol is not None and not getattr(protocol, _INSTALLED, False):
            _wrap(protocol)
            setattr(protocol, _INSTALLED, True)
        cycle = getattr(module, "RequestResponseCycle", None)
        if cycle is not None and not getattr(cycle, _INSTALLED, False):
            _wrap_cycle(cycle)
            setattr(cycle, _INSTALLED, True)


def _wrap(protocol: type) -> None:
    orig_made = protocol.connection_made
    orig_data = protocol.data_received
    orig_lost = protocol.connection_lost

    def connection_made(self: object, transport: object) -> None:
        orig_made(self, transport)
        _attach(self, transport)

    def data_received(self: object, data: object) -> None:
        watch = getattr(self, "_idle_watch", None)
        if watch is not None:
            watch.touch()
        orig_data(self, data)

    def connection_lost(self: object, exc: object) -> None:
        watch = getattr(self, "_idle_watch", None)
        if watch is not None:
            watch.cancel()
        _forget_transport(getattr(self, "transport", None))
        orig_lost(self, exc)

    protocol.connection_made = connection_made  # type: ignore[method-assign]
    protocol.data_received = data_received  # type: ignore[method-assign]
    protocol.connection_lost = connection_lost  # type: ignore[method-assign]


# uvloop's transport.write is read-only, so outbound bytes are observed from
# the response cycle instead of by replacing the method. Keyed by id because
# a uvloop transport is not weak-referenceable. connection_lost drops the entry.
_BY_TRANSPORT: dict[int, IdleWatch] = {}


def _attach(protocol: object, transport: object) -> None:
    watch = IdleWatch(
        transport,
        idle_timeout_seconds,
        lambda: _peer(protocol),
        lambda: _busy(protocol),
        lambda: _path(protocol),
    )
    protocol._idle_watch = watch  # type: ignore[attr-defined]
    _BY_TRANSPORT[id(transport)] = watch
    watch.touch()


def _touch_transport(transport: object) -> None:
    watch = _BY_TRANSPORT.get(id(transport))
    if watch is not None:
        watch.touch()


def _forget_transport(transport: object | None) -> None:
    if transport is not None:
        _BY_TRANSPORT.pop(id(transport), None)


def _wrap_cycle(cycle: type) -> None:
    orig_send = cycle.send

    def send(self: object, message: object) -> Any:
        _touch_transport(getattr(self, "transport", None))
        return orig_send(self, message)

    cycle.send = send  # type: ignore[method-assign]


def _busy(protocol: object) -> bool:
    """Whether *protocol* has a request in progress: headers read, response not finished."""
    cycle = getattr(protocol, "cycle", None)
    return cycle is not None and not getattr(cycle, "response_complete", True)


def _path(protocol: object) -> str | None:
    """The path of *protocol*'s current request, as the application sees it."""
    cycle = getattr(protocol, "cycle", None)
    scope = getattr(cycle, "scope", None) or {}
    path = scope.get("path")
    return path if isinstance(path, str) else None


def set_draining(draining: bool) -> None:
    """Apply, or lift, the drain's idle limit to every connection open now and later."""
    global _draining
    if draining == _draining:
        return
    _draining = draining
    for watch in list(_BY_TRANSPORT.values()):
        watch.rearm()


def connection_counts(is_control: Callable[[str], bool] | None = None) -> dict[str, int]:
    """The accepted connections still open, by what they carry now.

    ``busy`` have a request in progress; ``control`` carry one whose path
    *is_control* accepts (a probe, a release call); ``other`` is every other
    open connection -- idle, carrying a request, or with a request arriving --
    on which a request could still come. A connection already closing is not
    counted at all: no request can arrive on it. Each connection is judged by
    its own request, so a probe whose client has gone counts nowhere.
    """
    open_ = busy = control = 0
    for watch in list(_BY_TRANSPORT.values()):
        if watch.closing():
            continue
        open_ += 1
        if watch.busy():
            busy += 1
            path = watch.path()
            if is_control is not None and path is not None and is_control(path):
                control += 1
    return {"open": open_, "busy": busy, "control": control, "other": open_ - control}


def _peer(protocol: object) -> str:
    client = getattr(protocol, "client", None)
    return "" if client is None else str(client)
