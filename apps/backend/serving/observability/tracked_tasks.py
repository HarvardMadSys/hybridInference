"""Tracked fire-and-forget task scheduler.

Wraps asyncio.ensure_future to emit a structured ``tracked_task_completed``
log event on success or failure. Consumed by TrackedTaskFailureRateRule
in serving.observability.alert_rules. A failure is a WARNING; a success is
DEBUG, and reaches that rule at any log level (:func:`_log_success`).

Use this for any background work where the caller doesn't await the
result (DB writes, telemetry, cost increments). The naked
``asyncio.ensure_future`` / ``asyncio.create_task`` patterns are
permitted only for tasks whose completion is otherwise observable
(e.g., the AlertEngine drain task).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

from serving.observability.log_handler import hand_to_alert_handlers

if TYPE_CHECKING:
    from collections.abc import Awaitable

log = logging.getLogger(__name__)

_TRACKED_TASKS: set[asyncio.Task[None]] = set()


def tracked_task(coro: Awaitable[None], *, name: str) -> asyncio.Task[None]:
    """Schedule ``coro`` and emit a tracked_task_completed log event when done.

    The ``name`` becomes the dimension key for the alert rule —
    use a short, stable identifier (e.g., "request_log", "cost_increment",
    "embedding_cost_increment"). Returns the wrapping task; callers normally
    discard the return value.
    """

    async def _runner() -> None:
        start = time.monotonic()
        try:
            await coro
            with contextlib.suppress(Exception):
                # Never let logging itself escape.
                _log_success(name, start)
        except Exception as e:
            with contextlib.suppress(Exception):
                # Never let logging itself escape.
                _log_failure(name, start, e)

    task = asyncio.ensure_future(_runner())
    _TRACKED_TASKS.add(task)
    _NAMES[task] = name
    task.add_done_callback(_forget)
    return task


def tracked_batch_task(coro: Awaitable[None], *, name: str) -> asyncio.Task[None]:
    """Schedule a batched coroutine in ``_TRACKED_TASKS`` without a batch-level completion event.

    Per-item ``tracked_task_completed`` records are emitted by *coro* via
    :func:`record_tracked_task_outcome`, while :func:`pending_tracked_tasks`
    still reports the running batch task under *name*. Non-cancellation
    exceptions are caught as a last-resort guard so a background worker loop
    cannot be crashed by an unhandled error.
    """

    async def _runner() -> None:
        start = time.monotonic()
        try:
            await coro
        except Exception as e:
            with contextlib.suppress(Exception):
                _log_failure(name, start, e)

    task = asyncio.ensure_future(_runner())
    _TRACKED_TASKS.add(task)
    _NAMES[task] = name
    task.add_done_callback(_forget)
    return task


def record_tracked_task_outcome(name: str, *, start: float, error: Exception | None = None) -> None:
    """Emit one ``tracked_task_completed`` event for an item inside a batched task.

    Batched background writers execute one ``asyncio.Task`` for many items
    while keeping per-item failure-rate accounting in
    ``TrackedTaskFailureRateRule``. Call inside each item's own
    ``contextvars.Context`` so request attribution and shadow-run filtering
    match a single-item :func:`tracked_task`.
    """
    with contextlib.suppress(Exception):
        if error is None:
            _log_success(name, start)
        else:
            _log_failure(name, start, error)


def _log_failure(name: str, start: float, exc: Exception) -> None:
    log.warning(
        "tracked_task_completed",
        extra={
            "event": "tracked_task_completed",
            "task_name": name,
            "success": False,
            "duration_ms": int((time.monotonic() - start) * 1000),
            "error": str(exc)[:200],
            "error_type": type(exc).__name__,
        },
        exc_info=False,
    )


def _log_success(name: str, start: float) -> None:
    """Log a success at DEBUG, and count it for the failure-rate alert at any level.

    A line per success was the largest share of the INFO log (a few such tasks
    run per request) and told an operator nothing. ``TrackedTaskFailureRateRule``
    still needs every one: it divides the failures by all completions, and
    seeing failures alone it would read any burst as a 100% failure rate. So
    below DEBUG, where no record would be made, the record goes to the alert
    engine alone (:func:`hand_to_alert_handlers`); at DEBUG, logging delivers it
    there as it does any record.
    """
    extra = {
        "event": "tracked_task_completed",
        "task_name": name,
        "success": True,
        "duration_ms": int((time.monotonic() - start) * 1000),
    }
    if log.isEnabledFor(logging.DEBUG):
        log.debug("tracked_task_completed", extra=extra)
        return
    record = log.makeRecord(
        log.name, logging.DEBUG, __file__, 0, "tracked_task_completed", (), None, extra=extra
    )
    hand_to_alert_handlers(record)


#: The name each running tracked task was given, for :func:`pending_tracked_tasks`.
_NAMES: dict[asyncio.Task[None], str] = {}


def _forget(task: asyncio.Task[None]) -> None:
    _TRACKED_TASKS.discard(task)
    _NAMES.pop(task, None)


def pending_tracked_tasks() -> dict[str, int]:
    """How many tracked tasks are still running, by the name each was given.

    Read by the release handoff (:mod:`serving.servers.handoff`): a process is
    not finished while a cost increment or a request-log write it started is
    still running.
    """
    counts: dict[str, int] = {}
    for task in list(_TRACKED_TASKS):
        if not task.done():
            name = _NAMES.get(task, "unnamed")
            counts[name] = counts.get(name, 0) + 1
    return counts
