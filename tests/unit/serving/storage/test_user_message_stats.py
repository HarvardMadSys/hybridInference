"""The figures of the newest user message on a log row, and that a long one does not hold the loop."""

from __future__ import annotations

import asyncio
import math
import random
from collections import Counter
from unittest.mock import AsyncMock

import pytest

from serving.storage import postgres_log, utils
from tests.fixtures.api_log_capture import _store_with_capture


def _entropy(text: str) -> float:
    n = len(text)
    return -sum((count / n) * math.log2(count / n) for count in Counter(text).values())


@pytest.mark.parametrize(
    ("alphabet", "length"),
    [("x", 47), ("abc \n", 47), *(("aé中😀。", length) for length in (1, 9, 10, 11, 20, 47))],
)
async def test_the_entropy_is_that_of_the_whole_text(monkeypatch, alphabet, length):
    """To the last bit: the automation score averages it over old rows and new ones."""
    monkeypatch.setattr(utils, "_COUNT_SLICE_CHARS", 10)
    text = "".join(random.Random(length).choices(alphabet, k=length))

    assert await utils._shannon_entropy(text) == _entropy(text)


@pytest.mark.parametrize("rows", [1, 2])
async def test_other_tasks_run_while_a_long_message_is_counted(monkeypatch, rows):
    """Counted in one piece, a million characters held the event loop for some 40 ms."""
    store, _ = _store_with_capture()
    written = AsyncMock(return_value=0)
    monkeypatch.setattr(postgres_log, "insert_api_logs_row", written)
    monkeypatch.setattr(postgres_log, "insert_api_logs_rows", written)
    row = {
        "request_id": "req-1",
        "model_id": "m",
        "provider": "p",
        "prompt": [{"role": "user", "content": "a long message " * 70_000}],
        "response": None,
        "usage": None,
        "latency_ms": 1,
        "status_code": 200,
    }
    turns = 0

    async def another_request() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    other = asyncio.create_task(another_request())
    await store.log_requests([row] * rows)
    other.cancel()

    written.assert_awaited()
    assert turns >= 10 * rows
