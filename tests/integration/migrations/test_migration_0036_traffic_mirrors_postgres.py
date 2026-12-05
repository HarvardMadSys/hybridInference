"""``0036_traffic_mirrors``: the paired outcomes of mirror tests."""

from __future__ import annotations

import asyncpg
import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

VERSION_TABLE = "hybridinference_alembic_version"
REVISION = "0036_traffic_mirrors"

_MINIMAL_ROW = (
    "INSERT INTO traffic_mirror_results "
    "(test_id, primary_request_id, source_model, surface, mirror_mode, mirror_target_model) "
    "VALUES ($1, $2, 'model-a', 'chat', 'route', 'model-a')"
)


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_a_pair_is_kept_once_per_test_and_primary_request(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(_MINIMAL_ROW, "t-1", "req-1")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(_MINIMAL_ROW, "t-1", "req-1")
        # The same request may be a sample of another test.
        await conn.execute(_MINIMAL_ROW, "t-2", "req-1")
        row = await conn.fetchrow(
            "SELECT stream, metadata, decline_reason, mirror_status, created_at "
            "FROM traffic_mirror_results WHERE test_id = 't-1'"
        )

    assert row["stream"] is False
    assert row["metadata"] == "{}"
    assert (row["decline_reason"], row["mirror_status"]) == (None, None)
    assert row["created_at"] is not None


async def test_the_vocabularies_are_open(scratch):
    """No CHECK constraint fixes a reason, status or mode: new values must fit."""
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO traffic_mirror_results (test_id, primary_request_id, source_model, "
            "surface, mirror_mode, mirror_target_model, decline_reason, mirror_status) "
            "VALUES ('t-1', 'req-1', 'm', 'a-future-surface', 'a-future-mode', 'm', "
            "'a-future-reason', 'a-future-status')"
        )
        checks = await conn.fetchval(
            "SELECT COUNT(*) FROM pg_constraint "
            "WHERE conrelid = 'traffic_mirror_results'::regclass AND contype = 'c'"
        )
    assert checks == 0


async def test_the_lookups_have_indexes(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        indexes = {
            row["indexname"]: row["indexdef"]
            for row in await conn.fetch(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE tablename = 'traffic_mirror_results'"
            )
        }

    assert "(test_id, created_at, id)" in indexes["idx_traffic_mirror_results_test_time"]
    assert "(created_at)" in indexes["idx_traffic_mirror_results_created"]
    assert "WHERE (user_id IS NOT NULL)" in indexes["idx_traffic_mirror_results_user"]
    assert "WHERE (credential_owner_id IS NOT NULL)" in indexes["idx_traffic_mirror_results_owner"]
    assert "UNIQUE" in indexes["traffic_mirror_results_pair_key"]


async def test_the_revision_can_run_twice(scratch):
    """A downgrade keeps the table; the next upgrade finds it and goes on."""
    # Pinned to this revision: past a later head, the rewind below would match
    # no row and the second upgrade would run nothing.
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute(_MINIMAL_ROW, "t-1", "req-1")
        rewound = await conn.execute(
            f"UPDATE {VERSION_TABLE} SET version_num = '0035_user_portrait_summaries' "
            f"WHERE version_num = '{REVISION}'"
        )
    assert rewound == "UPDATE 1"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        kept = await conn.fetchval("SELECT COUNT(*) FROM traffic_mirror_results")
    assert kept == 1
