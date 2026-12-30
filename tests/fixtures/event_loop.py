"""Count the turns a piece of work gives the event loop's other tasks."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class OtherTask:
    """A task beside the one under test; ``turns`` counts how often it ran."""

    turns = 0

    async def run(self) -> None:
        """Take every turn the event loop gives."""
        while True:
            self.turns += 1
            await asyncio.sleep(0)


@contextlib.asynccontextmanager
async def other_task() -> AsyncIterator[OtherTask]:
    """Run an :class:`OtherTask` beside the block."""
    other = OtherTask()
    running = asyncio.create_task(other.run())
    try:
        yield other
    finally:
        running.cancel()
