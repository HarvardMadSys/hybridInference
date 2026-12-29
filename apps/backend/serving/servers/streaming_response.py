"""A streaming response whose body is finished before the response is over.

Starlette's ``StreamingResponse`` iterates its body and never closes it. When
the client goes away, Starlette cancels the task sending the body; if the body
generator was suspended at a ``yield`` at that moment (the send was waiting for
a slow client to read), nothing closes it. Python closes an abandoned async
generator only once it is garbage-collected -- later, in a task of its own, or,
when a traceback keeps it alive, much later. A gateway stream bills what the
upstream did and writes its request-log row in that close, so until then the
request has ended for the server and its client but not for the books: the
release handoff (:mod:`serving.servers.handoff`) would see the process idle
while a charge and a row were still to come, and a process stopped then loses
them.

:class:`ClosingStreamingResponse` closes the body as the response ends, however
it ends, inside the request: its accounting is done before the request is.

Given a ``send_timeout``, it also ends a response whose client reads nothing of
it for that long. Such a client suspends the body at a ``yield`` with whatever
it holds until the stream cap; a download holding one of the process's few
slots (:mod:`serving.batch.delivery`) would keep it from everyone else. Given a
``min_send_rate``, it also ends one whose client does read, but more slowly
than that on average (:class:`_Pace`): taking a part now and then keeps clear
of the send timeout, and would keep such a slot as long.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
import types
from typing import TYPE_CHECKING, Any, TypeVar

import anyio
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from starlette.types import Message, Receive, Scope, Send

_T = TypeVar("_T")
_LEGACY_ASGI_VERSIONS = frozenset({"2.0", "2.1", "2.2", "2.3"})

logger = get_logger(__name__)

#: The longest closing a body may take. A gateway body's close is synchronous
#: bookkeeping plus closing its upstream reader; this only bounds a close that
#: hangs, so that it cannot hold the request for good.
CLOSE_TIMEOUT_SECONDS = 10.0

#: Bodies whose close took longer than :data:`CLOSE_TIMEOUT_SECONDS` and was
#: abandoned, since the process started. Whatever their close had still to
#: bill or log is not known to be done, so a process with any is never sealed
#: (:mod:`serving.servers.handoff`).
_ABANDONED_CLOSES = 0


def abandoned_closes() -> int:
    """How many body closes were abandoned unfinished since the process started."""
    return _ABANDONED_CLOSES


#: Under a send timeout, a body is passed on in parts of at most this size, so
#: that the timeout measures a client reading nothing, not a slow one reading a
#: large chunk: each part waits only for the client to take about this much.
SEND_PART_BYTES = 64 * 1024


class SendTimedOut(Exception):
    """The client read nothing of the response within its send timeout."""


class SendTooSlow(Exception):
    """The client read the response more slowly than its minimum send rate allows."""

    def __init__(self, sent: int, waited: float, elapsed: float) -> None:
        """Note what the client took, how long it was waited on, and how long the response ran."""
        super().__init__(sent, waited, elapsed)
        self.sent = sent
        self.waited = waited
        self.elapsed = elapsed

    @property
    def rate(self) -> float:
        """The bytes a second the client took, over the time it was waited on."""
        return self.sent / self.waited if self.waited > 0 else 0.0


class _Pace:
    """How far a client may fall behind a minimum rate of *rate* bytes a second.

    A response may wait on its client for as long as taking what it has sent
    at *rate* would take, plus *grace* seconds; a send that would wait longer
    ends it. Only the time a send waits counts: the time the body takes to
    produce its next chunk is the server's, not the client's. A client faster
    than *rate* gains time it may spend later (a pause, a slow stretch); one
    slower falls behind by the difference, and is ended once that has used up
    its grace and whatever it had gained. A client that keeps up with *rate*
    on average is never ended by it, however large the response.

    The time a send waits includes the event loop's own delay in resuming the
    response once the client has drained the transport. That is small next to
    the seconds a part is allowed at a floor like the downloads', but a loop
    overloaded for long enough is charged to the client too, so the warning
    that ends a response gives the time charged beside the time elapsed.
    """

    def __init__(self, rate: float, grace: float) -> None:
        """Start with nothing sent and nothing waited."""
        self.rate = rate
        self.grace = grace
        self.sent = 0
        self.waited = 0.0
        self.started = time.monotonic()

    def allowance(self, size: int) -> float:
        """The longest the client may now take over its next *size* bytes."""
        return self.grace + (self.sent + size) / self.rate - self.waited

    def took(self, size: int, seconds: float) -> None:
        """Record that the client took *size* bytes in *seconds*."""
        self.sent += size
        self.waited += seconds


def _is_asgi_24_or_newer(scope: Scope) -> bool:
    raw = scope.get("asgi", {}).get("spec_version", "2.0")
    if raw in _LEGACY_ASGI_VERSIONS:
        return False
    return tuple(map(int, raw.split("."))) >= (2, 4)


class DisconnectWatcher:
    """Lightweight single-task ``http.disconnect`` listener for ASGI < 2.4.

    Runs the guarded coroutine directly in the caller's task (avoiding AnyIO
    task-group creation and extra scheduling hops) while cancelling that task
    when ``http.disconnect`` arrives and keeping outer cancellations (such as
    ``TimeoutMiddleware``) distinct. Can be handed from pre-commit priming
    straight into :class:`ClosingStreamingResponse` so the listener is neither
    torn down nor recreated between the two phases.
    """

    __slots__ = (
        "_cancelled_target",
        "_closed",
        "_disconnected",
        "_ignore_receive_errors",
        "_receive",
        "_receive_error",
        "_target",
        "_task",
    )

    def __init__(self, receive: Receive) -> None:
        self._receive = receive
        self._disconnected = False
        self._receive_error: BaseException | None = None
        self._ignore_receive_errors = False
        self._target: asyncio.Task[Any] | None = None
        self._cancelled_target = False
        self._closed = False
        self._task: asyncio.Task[None] = asyncio.create_task(self._watch())

    @property
    def disconnected(self) -> bool:
        """Whether ``http.disconnect`` has already been observed."""
        return self._disconnected

    async def _watch(self) -> None:
        try:
            while True:
                message = await self._receive()
                if message.get("type") == "http.disconnect":
                    self._disconnected = True
                    target = self._target
                    if target is not None and not self._cancelled_target:
                        self._cancelled_target = True
                        target.cancel()
                    return
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if self._ignore_receive_errors and isinstance(exc, (OSError, RuntimeError)):
                return
            self._receive_error = exc
            target = self._target
            if target is not None and not self._cancelled_target:
                self._cancelled_target = True
                target.cancel()

    async def run(
        self,
        awaitable: Awaitable[_T],
        *,
        ignore_receive_errors: bool = False,
    ) -> tuple[_T | None, bool]:
        """Await *awaitable* in this task, returning ``(None, True)`` on disconnect."""
        if self._receive_error is not None:
            close = getattr(awaitable, "close", None)
            if callable(close):
                close()
            if not (
                ignore_receive_errors and isinstance(self._receive_error, (OSError, RuntimeError))
            ):
                raise self._receive_error
        if self._disconnected:
            close = getattr(awaitable, "close", None)
            if callable(close):
                close()
            return None, True

        current = asyncio.current_task()
        if current is None:
            return await awaitable, False

        base_cancelling = current.cancelling()
        self._ignore_receive_errors = ignore_receive_errors
        self._target = current
        self._cancelled_target = False
        try:
            return await awaitable, False
        except asyncio.CancelledError:
            if self._cancelled_target:
                self._cancelled_target = False
                if current.uncancel() > base_cancelling:
                    raise
                if self._receive_error is not None:
                    raise self._receive_error from None
                return None, True
            raise
        finally:
            self._target = None
            if self._cancelled_target:
                self._cancelled_target = False
                current.uncancel()

    async def aclose(self) -> None:
        """Cancel and await the disconnect watcher task; idempotent."""
        if self._closed:
            return
        self._closed = True
        self._target = None
        task = self._task
        if task.done():
            with contextlib.suppress(BaseException):
                task.exception()
            return
        current = asyncio.current_task()
        task.cancel()
        if current is not None and current.cancelling():
            with (
                anyio.CancelScope(shield=True),
                contextlib.suppress(asyncio.CancelledError),
            ):
                await task
            return
        try:
            await task
        except asyncio.CancelledError:
            if not task.done():
                with (
                    anyio.CancelScope(shield=True),
                    contextlib.suppress(asyncio.CancelledError),
                ):
                    await task
                raise
            if current is not None and current.cancelling():
                raise
        except BaseException:
            pass


class ClosingStreamingResponse(StreamingResponse):
    """A :class:`StreamingResponse` that closes its body iterator when it ends.

    With *send_timeout*, a send that the client leaves waiting that many
    seconds ends the response, as a client that went away would. With
    *min_send_rate* (bytes a second), so does a client that reads more slowly
    than that once it is *send_rate_grace* seconds behind (:class:`_Pace`).
    A rate needs a positive grace: with none, the response would end at its
    first send that has to wait.
    """

    def __init__(
        self,
        *args: Any,
        send_timeout: float | None = None,
        min_send_rate: float | None = None,
        send_rate_grace: float | None = None,
        disconnect_watcher: DisconnectWatcher | None = None,
        **kwargs: Any,
    ) -> None:
        """Take the :class:`StreamingResponse` arguments, and optional send limits.

        Raises:
            ValueError: *min_send_rate* is not positive, or is given without a
                positive *send_rate_grace*.
        """
        if min_send_rate is not None:
            if not min_send_rate > 0:
                raise ValueError(f"min_send_rate must be positive, not {min_send_rate!r}")
            if send_rate_grace is None or not send_rate_grace > 0:
                raise ValueError(
                    f"min_send_rate needs a positive send_rate_grace, not {send_rate_grace!r}"
                )
        super().__init__(*args, **kwargs)
        self.send_timeout = send_timeout
        self.min_send_rate = min_send_rate
        self.send_rate_grace = send_rate_grace
        self._disconnect_watcher = disconnect_watcher

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, then close the body, whether it finished or not."""
        try:
            if self.send_timeout is not None or self.min_send_rate is not None:
                pace = None
                if self.min_send_rate is not None and self.send_rate_grace is not None:
                    pace = _Pace(self.min_send_rate, self.send_rate_grace)
                send = _timed_send(send, self.send_timeout, pace)
            if scope["type"] == "websocket":
                if self._disconnect_watcher is not None:
                    await self._disconnect_watcher.aclose()
                    self._disconnect_watcher = None
                await super().__call__(scope, receive, send)
            elif _is_asgi_24_or_newer(scope):
                if self._disconnect_watcher is not None:
                    await self._disconnect_watcher.aclose()
                    self._disconnect_watcher = None
                try:
                    await self.stream_response(send)
                except OSError:
                    raise ClientDisconnect() from None
                if self.background is not None:
                    await self.background()
            else:
                watcher = self._disconnect_watcher
                self._disconnect_watcher = None
                if watcher is None:
                    watcher = DisconnectWatcher(receive)
                try:
                    await watcher.run(self.stream_response(send))
                finally:
                    await watcher.aclose()
                if self.background is not None:
                    await self.background()
        except SendTimedOut:
            logger.warning(
                "A client read nothing of a streaming response for %.0fs; ended it",
                self.send_timeout,
                extra={"event": "stream_send_timeout"},
            )
        except SendTooSlow as slow:
            # The time charged against the time elapsed tells a slow client
            # (nearly all of it charged) from a slow gateway (much of it spent
            # rendering, which is not charged; see _Pace on loop delay).
            logger.warning(
                "A client read a streaming response more slowly than %.0f bytes/s; "
                "ended it after %d bytes, taken at %.0f bytes/s over the %.1fs spent "
                "waiting on the client, of %.1fs since the response started",
                self.min_send_rate,
                slow.sent,
                slow.rate,
                slow.waited,
                slow.elapsed,
                extra={"event": "stream_send_too_slow"},
            )
        finally:
            if self._disconnect_watcher is not None:
                await self._disconnect_watcher.aclose()
                self._disconnect_watcher = None
            await close_body(self.body_iterator)


def _timed_send(send: Send, timeout: float | None, pace: _Pace | None) -> Send:
    """*send*, raising when one part waits longer than *timeout*, or than *pace* allows.

    :class:`SendTimedOut` for the first, :class:`SendTooSlow` for the second.
    """

    async def timed(message: Message) -> None:
        body = message.get("body", b"") if message["type"] == "http.response.body" else b""
        if len(body) <= SEND_PART_BYTES:
            await _send_in_time(send, message, len(body), timeout, pace)
            return
        more = message.get("more_body", False)
        for start in range(0, len(body), SEND_PART_BYTES):
            end = start + SEND_PART_BYTES
            chunk = body[start:end]
            part = {
                "type": "http.response.body",
                "body": chunk,
                "more_body": more or end < len(body),
            }
            await _send_in_time(send, part, len(chunk), timeout, pace)

    return timed


async def _send_in_time(
    send: Send, message: Message, size: int, timeout: float | None, pace: _Pace | None
) -> None:
    limit = math.inf if timeout is None else timeout
    allowance = math.inf if pace is None else pace.allowance(size)
    began = time.monotonic()
    with anyio.move_on_after(min(limit, allowance)) as scope:
        await send(message)
    if pace is not None:
        # A send cut short took none of its bytes, but its wait still counts.
        pace.took(0 if scope.cancelled_caught else size, time.monotonic() - began)
    if scope.cancelled_caught:
        if pace is not None and allowance < limit:
            raise SendTooSlow(pace.sent, pace.waited, time.monotonic() - pace.started)
        raise SendTimedOut


async def close_body(body: Any, *, quiet: bool = False) -> bool:
    """Close *body* if it can be closed, within a deadline, shielded from the request's cancellation.

    A body that finished, or that a cancellation already unwound, is closed
    already, and closing it again does nothing. A cancelled request (the
    gateway's timeout, a disconnect) is still being cancelled here, and the
    close must not be cut short by it, hence the shield. A close that hangs is
    cut short at :data:`CLOSE_TIMEOUT_SECONDS` instead, counted
    (:func:`abandoned_closes`) and logged; False is returned.

    Every close a body makes of what it wraps on the way out goes through here
    too (the chat stream's, the Responses events'): a shield with no deadline
    anywhere in that chain would stop the outermost deadline from reaching a
    hung close inside it, so each level carries its own. *quiet* also swallows
    a cancellation the closed body raises itself, for closes of an upstream
    reader whose own cancellation is not this request's concern.
    """
    if isinstance(body, types.AsyncGeneratorType) and body.ag_frame is None:
        return True
    aclose = getattr(body, "aclose", None)
    if aclose is None:
        return True
    swallowed: tuple[type[BaseException], ...] = (
        (Exception, asyncio.CancelledError) if quiet else (Exception,)
    )
    with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS, shield=True) as scope:
        try:
            await aclose()
        except swallowed:
            if not quiet and not scope.cancel_called:
                logger.warning("Closing a streaming response body failed", exc_info=True)
    # Read the deadline, not the exception: the body may swallow the cancellation.
    if not scope.cancel_called:
        return True
    global _ABANDONED_CLOSES
    _ABANDONED_CLOSES += 1
    logger.error(
        "Closing a streaming response body took over %.0fs; left unfinished",
        CLOSE_TIMEOUT_SECONDS,
        extra={"event": "stream_body_close_timeout"},
    )
    return False


async def await_cancelled_reader(reader_task: asyncio.Task[Any], source: Any = None) -> None:
    """Wait for a cancelled ``pump_stream`` reader to finish closing its upstream.

    Both ``await_while_connected`` (before the first byte) and Starlette's
    ``StreamingResponse`` task group (after response commit) cancel an AnyIO
    ``CancelScope`` on ``http.disconnect``, and graceful shutdown or external
    callers may also deliver a direct ``Task.cancel()`` while reader teardown is
    already in flight. Shielding this wait up to :data:`CLOSE_TIMEOUT_SECONDS`
    prevents outer cancel scopes or overlapping task cancellations from
    abandoning or re-cancelling *reader_task* mid-cleanup before upstream
    ``finally`` / ``aclose()`` finishes, while still cutting short wedged
    readers at :data:`CLOSE_TIMEOUT_SECONDS` or on explicit Stage-3 shutdown
    force-close and re-propagating any direct cancellation afterward.
    """
    if reader_task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await reader_task
        return

    force_ev: asyncio.Event | None = None
    force_ev_fn = getattr(source, "shutdown_force_close_event", None)
    if callable(force_ev_fn):
        candidate = force_ev_fn()
        if isinstance(candidate, asyncio.Event):
            force_ev = candidate

    if force_ev is not None and force_ev.is_set():
        reader_task.cancel()
        return

    enter_fn = getattr(source, "enter_reader_close", None)
    exit_fn = getattr(source, "exit_reader_close", None)
    if callable(enter_fn):
        enter_fn()

    deadline = time.monotonic() + CLOSE_TIMEOUT_SECONDS
    caught_cancel: asyncio.CancelledError | None = None
    timed_out = False
    force_waiter: asyncio.Task[Any] | None = None
    try:
        if force_ev is not None:
            force_waiter = asyncio.create_task(force_ev.wait())
        while not reader_task.done():
            if force_ev is not None and force_ev.is_set():
                reader_task.cancel()
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                timed_out = True
                break
            try:
                with anyio.move_on_after(remaining, shield=True) as scope:
                    if force_waiter is None:
                        done, _ = await asyncio.wait({reader_task})
                        if reader_task in done:
                            with contextlib.suppress(asyncio.CancelledError):
                                await reader_task
                    else:
                        done, _ = await asyncio.wait(
                            {reader_task, force_waiter},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if reader_task in done:
                            with contextlib.suppress(asyncio.CancelledError):
                                await reader_task
                        elif force_ev is not None and force_ev.is_set():
                            reader_task.cancel()
                            break
                if scope.cancel_called and not reader_task.done():
                    timed_out = True
                    break
            except asyncio.CancelledError as exc:
                if force_ev is not None and force_ev.is_set():
                    reader_task.cancel()
                    break
                if caught_cancel is None:
                    caught_cancel = exc
                continue
    finally:
        if force_waiter is not None and not force_waiter.done():
            force_waiter.cancel()
            while not force_waiter.done():
                with anyio.CancelScope(shield=True), contextlib.suppress(asyncio.CancelledError):
                    await force_waiter
        if callable(exit_fn):
            exit_fn()

    if timed_out and not reader_task.done():
        reader_task.cancel()
        global _ABANDONED_CLOSES
        _ABANDONED_CLOSES += 1
        logger.error(
            "Closing a streaming reader task took over %.0fs; left unfinished",
            CLOSE_TIMEOUT_SECONDS,
            extra={"event": "stream_reader_close_timeout"},
        )

    if caught_cancel is not None:
        raise caught_cancel
