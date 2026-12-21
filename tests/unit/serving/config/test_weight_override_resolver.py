from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from serving.config.weight_overrides import WeightOverrideResolver


@pytest.mark.asyncio
async def test_invalidate_model_clears_one_cached_entry():
    store = AsyncMock()
    store.list_weight_overrides_for_model.side_effect = [
        [{"endpoint_id": "m:local", "weight": 1}],
        [{"endpoint_id": "n:local", "weight": 2}],
        [{"endpoint_id": "m:local", "weight": 3}],
    ]
    resolver = WeightOverrideResolver(store, ttl=60.0)

    assert await resolver.get_for_model("m") == {"m:local": 1.0}
    assert await resolver.get_for_model("n") == {"n:local": 2.0}

    resolver.invalidate_model("m")

    assert await resolver.get_for_model("m") == {"m:local": 3.0}
    assert await resolver.get_for_model("n") == {"n:local": 2.0}
    assert store.list_weight_overrides_for_model.await_count == 3


@pytest.mark.asyncio
async def test_clear_model_removes_sync_snapshot_and_fences_inflight_fetch():
    release_fetch = asyncio.get_running_loop().create_future()

    async def list_for_model(_model_id: str):
        await release_fetch
        return [{"endpoint_id": "m:stale", "weight": 9}]

    store = AsyncMock()
    store.list_all_weight_overrides.return_value = [
        {"model_id": "m", "endpoint_id": "m:visible", "weight": 2}
    ]
    store.list_weight_overrides_for_model.side_effect = list_for_model
    resolver = WeightOverrideResolver(store)
    await resolver.load_all()
    task = asyncio.create_task(resolver.get_for_model("m"))
    await asyncio.sleep(0)

    resolver.clear_model("m")
    release_fetch.set_result(None)

    assert await task == {"m:stale": 9.0}
    assert resolver.get_snapshot_for_model("m") == {}


@pytest.mark.asyncio
async def test_invalidate_cache_clears_all_entries():
    store = AsyncMock()
    store.list_weight_overrides_for_model.side_effect = [
        [{"endpoint_id": "m:local", "weight": 1}],
        [{"endpoint_id": "n:local", "weight": 2}],
        [{"endpoint_id": "m:local", "weight": 3}],
        [{"endpoint_id": "n:local", "weight": 4}],
    ]
    resolver = WeightOverrideResolver(store, ttl=60.0)

    await resolver.get_for_model("m")
    await resolver.get_for_model("n")
    resolver.invalidate_cache()

    assert await resolver.get_for_model("m") == {"m:local": 3.0}
    assert await resolver.get_for_model("n") == {"n:local": 4.0}


@pytest.mark.asyncio
async def test_stale_get_for_model_does_not_overwrite_newer_local_snapshot():
    release_fetch = None

    async def list_for_model(_model_id: str):
        nonlocal release_fetch
        future = release_fetch
        if future is None:
            raise AssertionError("release future was not initialized")
        await future
        return [{"endpoint_id": "m:remote", "weight": 1}]

    store = AsyncMock()
    store.list_weight_overrides_for_model.side_effect = list_for_model
    resolver = WeightOverrideResolver(store)
    release_fetch = __import__("asyncio").get_running_loop().create_future()

    task = __import__("asyncio").create_task(resolver.get_for_model("m"))
    await __import__("asyncio").sleep(0)
    resolver.set_override("m", "m:remote", 4)
    release_fetch.set_result(None)

    assert await task == {"m:remote": 1.0}
    assert resolver.get_snapshot_for_model("m") == {"m:remote": 4.0}


@pytest.mark.asyncio
async def test_clear_model_fences_inflight_full_snapshot_refresh():
    started = asyncio.Event()
    release = asyncio.Event()

    async def list_all():
        started.set()
        await release.wait()
        return [{"model_id": "m", "endpoint_id": "m:stale", "weight": 9}]

    store = AsyncMock()
    store.list_all_weight_overrides.side_effect = list_all
    resolver = WeightOverrideResolver(store)
    resolver.set_override("m", "m:visible", 2)

    task = asyncio.create_task(resolver.load_all())
    await started.wait()
    resolver.clear_model("m")
    release.set()

    assert await task is False
    assert resolver.get_snapshot_for_model("m") == {}
