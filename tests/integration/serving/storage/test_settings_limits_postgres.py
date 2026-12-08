"""Inserting a ``site_settings`` row held to a limit on how many rows a key prefix holds.

``insert_setting_within_limits`` is how an experiment is created: the gateway
may hold so many experiments, and the research platform so many of them, and
creates that race each other must not pass either limit together.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio

from migrations.baseline import operational_store
from serving.storage.base import SettingsLimitReached
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def store():
    """A disposable schema, and connections enough for every insert to run at once."""
    admin = await postgres.connect(timeout=2)
    schema = f"settings_limits_test_{uuid.uuid4().hex}"
    pool = None
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        pool = await postgres.create_pool(
            min_size=2, max_size=12, server_settings={"search_path": schema}
        )
        async with pool.acquire() as conn:
            await operational_store.create_tables(conn)  # the baseline's, in this schema
        yield PostgresOperationalStore(pool)
    finally:
        if pool is not None:
            await pool.close()
        await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await admin.close()


async def _keys(store, prefix: str) -> list[str]:
    return sorted(
        str(row["key"]) for row in await store.list_settings() if row["key"].startswith(prefix)
    )


async def test_a_row_is_inserted_once_and_never_replaced(store):
    assert await store.insert_setting_within_limits("experiment:a", "1", "json", "admin-1", [])
    assert not await store.insert_setting_within_limits("experiment:a", "2", "json", "admin-2", [])

    row = await store.get_setting("experiment:a")
    assert (row["value"], row["updated_by"]) == ("1", "admin-1")


async def test_a_row_that_would_pass_a_limit_is_not_written(store):
    limits = [("experiment:", 3), ("experiment:oe-", 1)]
    assert await store.insert_setting_within_limits("experiment:oe-a", "{}", "json", None, limits)

    with pytest.raises(SettingsLimitReached) as research:
        await store.insert_setting_within_limits("experiment:oe-b", "{}", "json", None, limits)
    assert (research.value.prefix, research.value.most) == ("experiment:oe-", 1)

    assert await store.insert_setting_within_limits("experiment:x", "{}", "json", None, limits)
    assert await store.insert_setting_within_limits("experiment:y", "{}", "json", None, limits)
    with pytest.raises(SettingsLimitReached) as every:
        await store.insert_setting_within_limits("experiment:z", "{}", "json", None, limits)
    assert every.value.prefix == "experiment:"

    assert await _keys(store, "experiment:") == [
        "experiment:oe-a",
        "experiment:x",
        "experiment:y",
    ]


async def test_rows_of_other_prefixes_do_not_count(store):
    await store.set_setting("experiments_enabled", "true", "bool", None)

    assert await store.insert_setting_within_limits(
        "experiment:a", "{}", "json", None, [("experiment:", 1)]
    )


async def test_inserts_at_once_never_pass_a_limit_together(store):
    most = 3

    async def insert(n: int) -> bool:
        try:
            return await store.insert_setting_within_limits(
                f"experiment:oe-{n}", "{}", "json", None, [("experiment:oe-", most)]
            )
        except SettingsLimitReached:
            return False

    inserted = await asyncio.gather(*(insert(n) for n in range(10)))

    assert sum(inserted) == most
    assert len(await _keys(store, "experiment:oe-")) == most
