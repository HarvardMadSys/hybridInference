"""Writing mirror results without ever holding up a request or the request log.

The rows go through a queue of their own, never the ``api_logs`` queue, to one
worker that writes them one at a time, so mirroring holds at most one database
connection. The queue is bounded: when the database is slower than the
samples come, the oldest waiting row is dropped and counted, as the request
log drops its oldest payload. Rows are measurements, so losing one costs a
sample, never a request.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections import deque
from typing import TYPE_CHECKING

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from serving.storage.traffic_mirror_store import MirrorSample, TrafficMirrorStore

logger = get_logger(__name__)

#: Rows waiting to be written, at most.
MAX_QUEUED = 2048


class ResultWriter:
    """A bounded queue of result rows and the one worker that writes them."""

    def __init__(
        self,
        store: TrafficMirrorStore,
        *,
        max_queued: int = MAX_QUEUED,
        on_written: Callable[[MirrorSample], None] | None = None,
    ) -> None:
        """Write to *store*, holding at most *max_queued* rows.

        *on_written* is told of each row the store wrote, in the worker; what
        it raises is logged, never the writer's concern.
        """
        self._store = store
        self._on_written = on_written
        self._queue: deque[MirrorSample] = deque()
        self._max_queued = max_queued
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._writing = False
        self._closed = False
        #: Rows written, rows the store refused or failed, and rows dropped
        #: from the queue unwritten.
        self.written = 0
        self.not_written = 0
        self.dropped = 0

    @property
    def unwritten(self) -> int:
        """Rows queued or being written."""
        return len(self._queue) + (1 if self._writing else 0)

    def put(self, sample: MirrorSample) -> None:
        """Queue a row; never blocks or raises.

        A full queue drops its oldest row. A closed writer drops the row.
        """
        if self._closed:
            self.dropped += 1
            return
        if len(self._queue) >= self._max_queued:
            self._queue.popleft()
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 100 == 0:
                logger.warning(
                    "traffic mirror results queue full: dropped the oldest row "
                    "(%d dropped so far, bound %d)",
                    self.dropped,
                    self._max_queued,
                )
        self._queue.append(sample)
        self._wake.set()

    def start(self) -> None:
        """Start the worker, in an empty context of its own."""
        if self._task is None or self._task.done():
            self._closed = False
            self._task = asyncio.create_task(
                self._run(), name="traffic_mirror_writer", context=contextvars.Context()
            )

    async def stop(self, *, timeout_s: float = 5.0) -> None:
        """Write what is queued, for at most *timeout_s*, then stop; drops the rest."""
        self._closed = True
        task, self._task = self._task, None
        if task is None:
            self.dropped += len(self._queue)
            self._queue.clear()
            return
        self._wake.set()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if self._queue:
            self.dropped += len(self._queue)
            logger.warning(
                "traffic mirror results writer stopped with %d rows unwritten", len(self._queue)
            )
            self._queue.clear()

    async def _run(self) -> None:
        while True:
            if not self._queue:
                if self._closed:
                    return
                self._wake.clear()
                await self._wake.wait()
                continue
            sample = self._queue.popleft()
            self._writing = True
            try:
                written = bool(await self._store.record(sample))
            except Exception:
                # record() never raises; a store double might.
                written = False
            finally:
                self._writing = False
            if not written:
                self.not_written += 1
                continue
            self.written += 1
            if self._on_written is not None:
                try:
                    self._on_written(sample)
                except Exception:
                    logger.warning("traffic mirror: counting a written row failed", exc_info=True)
