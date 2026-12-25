from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from serving.config.weight_overrides import WeightOverrideResolver


@pytest.mark.asyncio
async def test_clear_model_clears_one_models_overrides():
    store = AsyncMock()
    store.list_all_weight_overrides.return_value = [
        {"model_id": "m", "endpoint_id": "m:local", "weight": 1},
        {"model_id": "n", "endpoint_id": "n:local", "weight": 2},
    ]
    resolver = WeightOverrideResolver(store)
    assert await resolver.load_all() is True

    resolver.clear_model("m")

    assert resolver.get_snapshot_for_model("m") == {}
    assert resolver.get_snapshot_for_model("n") == {"n:local": 2.0}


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
