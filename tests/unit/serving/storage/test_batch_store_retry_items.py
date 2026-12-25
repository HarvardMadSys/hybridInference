"""Reading a batch's failed requests for a retry shares the event loop."""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from serving.storage.batch_store import BatchStore
from tests.fixtures.event_loop import other_task


async def test_decoding_a_retrys_requests_lets_other_tasks_run():
    request = {"model": "m", "messages": [{"role": "user", "content": "x" * 100_000}]}
    text = json.dumps(request)
    rows = [{"custom_id": f"r{n}", "model_id": "m", "request": text} for n in range(60)]  # 6 MB
    conn = SimpleNamespace(fetch=AsyncMock(return_value=rows), fetchval=AsyncMock(return_value=2))
    pool = SimpleNamespace(acquire=lambda: contextlib.nullcontext(conn))

    async with other_task() as other:
        items, skipped = await BatchStore(pool).retryable_failed_items("batch", frozenset())

    assert other.turns >= 5
    assert skipped == 2
    assert items == [{**row, "request": request, "bytes": len(text)} for row in rows]
