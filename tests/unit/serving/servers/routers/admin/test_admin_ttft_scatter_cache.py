"""``/admin/ttft-scatter`` served from the refreshing cache.

The scatter ranks every successful streaming request of the last 90 days to keep
the newest points of each series -- seconds on a production-sized ``api_logs``.
The endpoint serves the kept result, says when it was computed
(``generated_at``), and on ``refresh=true`` starts a new computation and answers
at once with ``refreshing`` set. The query itself is unchanged.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.schemas_admin import (
    AdminTtftScatterModel,
    AdminTtftScatterPoint,
    AdminTtftScatterResponse,
)
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers import admin
from serving.servers.routers.admin import metrics

pytestmark = pytest.mark.asyncio

#: The view's own store, which the fixture below replaces.
_STORED_VIEW = metrics.TTFT_SCATTER.store


class _MemoryStore:
    """Stands in for ``admin_view_results``: these tests have no database."""

    def __init__(self) -> None:
        self.rows: dict = {}

    async def generation(self, key):
        return 0

    async def read(self, key):
        return self.rows.get(key)

    async def write(self, key, value, computed_at, generation):
        self.rows[key] = (value, computed_at, generation)
        return True


@pytest.fixture(autouse=True)
def _reset_cache(monkeypatch):
    metrics.TTFT_SCATTER.clear()
    monkeypatch.setattr(metrics.TTFT_SCATTER, "store", _MemoryStore())
    yield
    metrics.TTFT_SCATTER.clear()


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _scatter(ttft_ms: int) -> AdminTtftScatterResponse:
    point = AdminTtftScatterPoint(
        prompt_tokens=100, ttft_ms=ttft_ms, cache_hit=False, timestamp=datetime.now(UTC)
    )
    return AdminTtftScatterResponse(
        generated_at=datetime.now(UTC),
        models=[AdminTtftScatterModel(model_id="m", provider="p", points=[point])],
    )


def _client() -> AsyncClient:
    app = FastAPI(title="Admin TTFT scatter cache test")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=FixedRouter(), db_pools=MagicMock(pool=object())
    )
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.include_router(admin.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_scatter_is_computed_once_and_says_when(monkeypatch):
    loader = AsyncMock(side_effect=[_scatter(111), _scatter(222)])
    monkeypatch.setattr(metrics, "_load_ttft_scatter", loader)

    async with _client() as client:
        first = (await client.get("/admin/ttft-scatter")).json()
        second = (await client.get("/admin/ttft-scatter")).json()
        refreshing = (await client.get("/admin/ttft-scatter?refresh=true")).json()
        await _settle()
        refreshed = (await client.get("/admin/ttft-scatter")).json()

    assert first == second
    assert first["refreshing"] is False
    assert first["models"][0]["points"][0]["ttft_ms"] == 111
    assert datetime.fromisoformat(first["generated_at"].replace("Z", "+00:00"))
    # The refresh answers at once with the kept scatter, flagged.
    assert refreshing == {**first, "refreshing": True}
    assert refreshed["models"][0]["points"][0]["ttft_ms"] == 222
    assert refreshed["generated_at"] >= first["generated_at"]
    assert loader.await_count == 2


async def test_a_provider_gets_only_its_own_series_from_the_kept_scatter(monkeypatch):
    def series(model_id: str, provider: str) -> AdminTtftScatterModel:
        point = AdminTtftScatterPoint(
            prompt_tokens=100, ttft_ms=50, cache_hit=False, timestamp=datetime.now(UTC)
        )
        return AdminTtftScatterModel(model_id=model_id, provider=provider, points=[point])

    scatter = AdminTtftScatterResponse(
        generated_at=datetime.now(UTC),
        models=[series("a", "vllm"), series("b", "zai"), series("c", "vllm")],
    )
    loader = AsyncMock(return_value=scatter)
    monkeypatch.setattr(metrics, "_load_ttft_scatter", loader)

    async with _client() as client:
        vllm = (await client.get("/admin/ttft-scatter", params={"provider": "vllm"})).json()
        zai = (await client.get("/admin/ttft-scatter", params={"provider": "zai"})).json()
        unknown = (await client.get("/admin/ttft-scatter", params={"provider": "nope"})).json()
        everything = (await client.get("/admin/ttft-scatter")).json()

    assert [(m["model_id"], m["provider"]) for m in vllm["models"]] == [
        ("a", "vllm"),
        ("c", "vllm"),
    ]
    assert [m["model_id"] for m in zai["models"]] == ["b"]
    assert unknown["models"] == []
    assert unknown["generated_at"] == everything["generated_at"]
    # Filtering a response leaves the kept scatter whole, and computes nothing.
    assert [m["model_id"] for m in everything["models"]] == ["a", "b", "c"]
    assert loader.await_count == 1


async def test_the_stored_scatter_is_encoded_off_the_event_loop(monkeypatch):
    """Up to 120,000 points: encoding them on the loop would hold up every request."""
    stored = AsyncMock(return_value=True)
    monkeypatch.setattr(metrics.admin_view_results, "write", stored)
    threads = []
    encode = AdminTtftScatterModel.model_dump_json

    def recorded(self, **kwargs):
        threads.append(threading.get_ident())
        return encode(self, **kwargs)

    monkeypatch.setattr(AdminTtftScatterModel, "model_dump_json", recorded)
    scatter = _scatter(111)
    scatter.models.append(scatter.models[0].model_copy(update={"provider": "q"}))

    for value in (scatter, AdminTtftScatterResponse(generated_at=datetime.now(UTC), models=[])):
        assert await _STORED_VIEW.write(object(), value, value.generated_at, 0) is True

        payload = stored.await_args.args[3]
        assert isinstance(payload, str)
        # What is stored is the response, without the state of the request it served.
        assert json.loads(payload) == value.model_dump(
            mode="json", exclude={"refreshing", "refresh_error"}
        )
    assert len(threads) == 2
    assert threading.get_ident() not in threads


async def test_a_scatter_yields_to_the_loop_between_two_series(monkeypatch):
    now = datetime.now(UTC)
    rows = [
        {
            "model_id": model_id,
            "provider": "p",
            "prompt_tokens": [10] * points,
            "ttft_ms": [20] * points,
            "cache_hit": [None] * points,
            "timestamp": [now] * points,
        }
        for model_id, points in (("few", 1), ("many", 2))
    ]
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value.fetch = AsyncMock(return_value=rows)

    loading = asyncio.create_task(metrics._load_ttft_scatter(pool))
    turns = 0
    while not loading.done():
        await asyncio.sleep(0)
        turns += 1

    assert turns > len(rows)
    # The series with the most points comes first.
    assert [m.model_id for m in loading.result().models] == ["many", "few"]
