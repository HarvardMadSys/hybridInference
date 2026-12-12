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
                log.warning(
                    "tracked_task_completed",
                    extra={
                        "event": "tracked_task_completed",
                        "task_name": name,
                        "success": False,
                        "duration_ms": int((time.monotonic() - start) * 1000),
                        "error": str(e)[:200],
                        "error_type": type(e).__name__,
                    },
                    exc_info=False,
                )

    task = asyncio.ensure_future(_runner())
    _TRACKED_TASKS.add(task)
    _NAMES[task] = name
    task.add_done_callback(_forget)
    return task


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
