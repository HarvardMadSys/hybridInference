"""Compatibility for callers that still use DatabaseLogger as a log store."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from serving.storage import DatabaseLogger
from serving.storage.postgres_log import PostgresLogStore
from tests.fixtures import postgres
from tests.fixtures.api_log_capture import _store_with_capture


async def test_positional_log_request_uses_the_production_insert():
    store, conn = _store_with_capture()
    logger = DatabaseLogger({}, False)
    logger.pool = store.pool
    await logger.log_request(
        "req-1",
        "model",
        "provider",
        "private prompt",
        {"id": "msg_1", "content": "private response"},
        None,
        17,
        200,
        metadata={"api_key_id": 42, "project_id": "p1", "response_id": "forged"},
        served_model_id="served",
    )

    args = conn.execute.await_args.args
    assert args[1:4] == ("req-1", "model", "provider")
    assert args[18:21] == (None, None, None)
    assert json.loads(args[25])["response_id"] == "msg_1"
    assert args[34] == "served"
    assert args[38:40] == (42, "p1")


async def test_reads_share_a_store_until_the_pool_or_log_policy_changes():
    logger = DatabaseLogger({})
    logger.pool = MagicMock()
    with (
        patch.object(PostgresLogStore, "get_stats", autospec=True) as stats,
        patch.object(PostgresLogStore, "get_model_activity", autospec=True) as activity,
    ):
        stats.return_value = [{"count": 2}]
        activity.return_value = {"m::p": {"request_count": 2}}
        assert await logger.get_stats("m", "p", 7) == stats.return_value
        first = stats.await_args.args[0]
        stats.assert_awaited_once_with(first, model_id="m", provider="p", hours=7)
        assert await logger.get_model_activity(15) == activity.return_value
        activity.assert_awaited_once_with(first, window_minutes=15)

        logger.store_full_prompts = False
        await logger.get_stats()
        assert stats.await_args.args[0].store_full_prompts is False
        logger.fence_secret = postgres.FENCE_SECRET
        await logger.get_stats()
        assert stats.await_args.args[0].fence_secret == postgres.FENCE_SECRET
        logger.pool = MagicMock()
        await logger.get_stats()
        assert stats.await_args.args[0].pool is logger.pool


async def test_cleanup_restores_the_uninitialized_guards():
    logger = DatabaseLogger({})
    store, conn = _store_with_capture()
    logger.pool = store.pool
    logger.pool.close = AsyncMock()
    conn.fetch = AsyncMock(return_value=[])
    await logger.get_stats()
    await logger.cleanup()

    assert await logger.get_model_activity() == {}
    assert await logger.get_stats() == []
    with pytest.raises(RuntimeError, match="DatabaseLogger not initialized"):
        await logger.log_request("req", "m", "p", "hi", None, None, 1, 500)
    conn.fetch.assert_awaited_once()
    conn.execute.assert_not_awaited()
