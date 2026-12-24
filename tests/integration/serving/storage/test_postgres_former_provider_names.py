"""Rows stored under an adapter kind that now belongs to a provider, against the real tables."""

from __future__ import annotations

from uuid import uuid4

import pytest

from serving.config import provider_names
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]


@pytest.fixture
async def stored(monkeypatch):
    """A store, a kind stored as a provider, and the provider it then belongs to."""
    monkeypatch.setattr(provider_names, "_PROVIDER_BY_KIND", {})
    suffix = uuid4().hex[:12]
    kind, provider = f"acme_plan_{suffix}", f"acme_{suffix}"
    pool = await postgres.create_pool(min_size=1, max_size=2)
    try:
        yield PostgresOperationalStore(pool), pool, kind, provider
    finally:
        async with pool.acquire() as conn:
            for table in (
                "disabled_providers",
                "provider_route_configs",
                "provider_route_candidates",
            ):
                await conn.execute(
                    f"DELETE FROM {table} WHERE provider = ANY($1::text[])", [kind, provider]
                )
        await pool.close()


async def test_a_provider_switched_off_as_the_kind_stays_off_until_switched_on(stored):
    store, pool, kind, provider = stored
    await store.set_provider_disabled(kind, "admin")
    provider_names.assign_kind_to_provider(kind, provider)

    async def disabled():
        rows = await store.list_disabled_providers()
        return [row["provider"] for row in rows if row["provider"] in {kind, provider}]

    assert await disabled() == [provider]

    # Switched off again under its current name: two rows, one provider.
    await store.set_provider_disabled(provider, "second-admin")
    assert await disabled() == [provider]
    assert [
        row["updated_by"]
        for row in await store.list_disabled_providers()
        if row["provider"] == provider
    ] == ["second-admin"]

    assert await store.clear_provider_disabled(provider) is True
    assert await disabled() == []
    async with pool.acquire() as conn:
        assert not await conn.fetchval(
            "SELECT COUNT(*) FROM disabled_providers WHERE provider = ANY($1::text[])",
            [kind, provider],
        )


async def test_saved_routes_are_read_under_the_provider(stored):
    store, pool, kind, provider = stored
    model_id = f"former-name-{kind}"
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO provider_route_configs "
            "(model_id, route_id, provider, base_url, provider_model_id) "
            "VALUES ($1, 'edited', $2, 'https://plan.example/v1', 'm')",
            model_id,
            kind,
        )
        await conn.execute(
            "INSERT INTO provider_route_candidates "
            "(model_id, route_id, route_type, provider, base_url, provider_model_id) "
            "VALUES ($1, 'added', 'on_demand', $2, 'https://plan.example/v1', 'm')",
            model_id,
            kind,
        )
    provider_names.assign_kind_to_provider(kind, provider)

    def names(rows):
        return [(row["route_id"], row["provider"]) for row in rows if row["model_id"] == model_id]

    assert names(await store.list_provider_route_configs_for_model(model_id)) == [
        ("edited", provider)
    ]
    assert names(await store.list_all_provider_route_configs()) == [("edited", provider)]
    assert names(await store.list_provider_route_candidates_for_model(model_id)) == [
        ("added", provider)
    ]
    assert names(await store.list_all_provider_route_candidates()) == [("added", provider)]
