"""A ``PostgresLogStore`` over a mocked pool that captures the ``api_logs`` insert it runs:
``_store_with_capture`` returns the store and its connection, ``_log`` logs one request
through it.

They lived in ``tests/unit/serving/storage/test_served_model_logging.py``, which other
test modules imported. Imported from a test module, the helpers loaded a second copy of
it; from here there is one.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from serving.storage.postgres_log import PostgresLogStore


def _store_with_capture():
    conn = MagicMock()
    conn.execute = AsyncMock(return_value="INSERT 0 1")
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    return PostgresLogStore(pool, store_full_prompts=True), conn


async def _log(store, **overrides):
    base = {
        "request_id": "req-1",
        "model_id": "glm-5.1",
        "provider": "zhipu",
        "prompt": [{"role": "user", "content": "hi"}],
        "response": {"message": {"content": "ok"}},
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        "latency_ms": 10,
        "status_code": 200,
    }
    base.update(overrides)
    await store.log_request(**base)
