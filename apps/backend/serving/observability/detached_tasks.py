"""Work a request leaves running after its response, counted until it ends.

A request can start work that outlives it: a rejection's request-log row, an
interrupted Responses object being saved, an alert being sent. Nothing awaits
that work, so a process that stops while it runs loses it. Each such task is
registered here, by a short name, for as long as it runs, so that whoever has
to know whether the process has finished everything it started -- the release
handoff's seal (:mod:`serving.servers.handoff`) -- can count it.

Registering keeps the task referenced, which is what stops the event loop from
collecting it half-way; callers need no set of their own for that.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection, Coroutine

_PENDING: dict[asyncio.Task[Any], str] = {}


def detach(coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task[Any]:
    """Run *coro* in a task of its own, counted under *name* until it ends."""
    return track(asyncio.ensure_future(coro), name=name)


def track(task: asyncio.Task[Any], *, name: str) -> asyncio.Task[Any]:
    """Count an already started *task* under *name* until it ends; return it."""
    if task.done():
        return task
    _PENDING[task] = name
    task.add_done_callback(_forget)
    return task


def _forget(task: asyncio.Task[Any]) -> None:
    _PENDING.pop(task, None)


def pending() -> dict[str, int]:
    """How many registered tasks are still running, by name."""
    return dict(Counter(name for task, name in _PENDING.items() if not task.done()))


async def drain(
    *,
    names: Collection[str] | None = None,
    timeout: float = 5.0,
) -> bool:
    """Wait up to *timeout* seconds for matching detached tasks on the current loop to finish.

    Cancels any matching tasks still pending when the budget expires so downstream pool
    teardown never hangs indefinitely. Returns ``True`` if all matching tasks finished cleanly.
    """
    loop = asyncio.get_running_loop()
    allowed = frozenset(names) if names is not None else None
    deadline = loop.time() + max(0.0, float(timeout))

    def _matching() -> list[asyncio.Task[Any]]:
        return [
            task
            for task, task_name in list(_PENDING.items())
            if not task.done()
            and task.get_loop() is loop
            and (allowed is None or task_name in allowed)
        ]

    while True:
        tasks = _matching()
        if not tasks:
            return True
        remaining = deadline - loop.time()
        if remaining <= 0.0:
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks, timeout=0.1)
            return False
        _, still_pending = await asyncio.wait(tasks, timeout=remaining)
        if still_pending:
            for task in still_pending:
                task.cancel()
            await asyncio.wait(still_pending, timeout=0.1)
            return False


def rejection_log(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    """Write a refused request's request-log row in a task of its own, counted as such.

    The write counts its own failure (:func:`serving.observability.rejection_log.lost_rows`);
    this also counts a task that ends in an error or is cancelled before it wrote.
    """
    return detach(_counting_a_loss(coro), name="rejection_log")


async def _counting_a_loss(coro: Coroutine[Any, Any, Any]) -> Any:
    from serving.observability.rejection_log import record_lost_row

    try:
        return await coro
    except BaseException:
        record_lost_row()
        raise
