"""A log batch is written in parts of bounded size, so large rows do not hold the event loop."""

import contextlib

import pytest

from serving.storage import postgres_log
from serving.storage.postgres_log import PostgresLogStore

LARGE = "x" * (1 << 20)


class _Pool:
    @contextlib.asynccontextmanager
    async def acquire(self):
        yield object()


def _row(index: int, text: str) -> dict:
    return {
        "request_id": f"req-{index}",
        "model_id": "m",
        "provider": "p",
        "prompt": [{"role": "user", "content": text}],
        "response": None,
        "usage": None,
        "latency_ms": 1,
        "status_code": 200,
    }


@pytest.fixture
def writes(monkeypatch):
    """The request ids of each write, in order."""
    written: list[list[str]] = []

    async def one(conn, *, columns, values, fence_keys, args):
        written.append([args[0]])
        return False

    async def many(conn, *, column_args, row_fence_keys, **kwargs):
        assert len(column_args[0]) == len(row_fence_keys)
        written.append(list(column_args[0]))
        return 0

    monkeypatch.setattr(postgres_log, "insert_api_logs_row", one)
    monkeypatch.setattr(postgres_log, "insert_api_logs_rows", many)
    return written


async def _log(texts: list[str], *, store_full_prompts: bool = True) -> None:
    store = PostgresLogStore(_Pool(), store_full_prompts=store_full_prompts, fence_secret="s" * 32)
    await store.log_requests([_row(index, text) for index, text in enumerate(texts)])


async def test_small_rows_share_one_write(writes):
    await _log(["hello"] * 64)

    assert writes == [[f"req-{index}" for index in range(64)]]


@pytest.mark.parametrize("stored", [True, False])
async def test_rows_of_large_conversations_are_written_one_at_a_time(writes, stored):
    """Also where the conversations are not stored: their newest message is read all the same."""
    await _log([LARGE] * 8, store_full_prompts=stored)

    assert writes == [[f"req-{index}"] for index in range(8)]


async def test_the_rows_after_a_large_one_start_another_write(writes):
    await _log(["hello", LARGE, "hello", "hello"])

    assert writes == [["req-0", "req-1"], ["req-2", "req-3"]]
