"""``0038_experiments``: each sampled request's two outcomes, side by side."""

from __future__ import annotations

import asyncpg
import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

VERSION_TABLE = "hybridinference_alembic_version"
REVISION = "0038_experiments"
PREVIOUS = "0037_openinfra_ttft_requests"

_MINIMAL_ROW = (
    "INSERT INTO experiment_results "
    "(experiment_id, experiment_version, variant_kind, shadow_request_id, source_model, surface) "
    "VALUES ($1, 1, 'engine', $2, 'model-a', 'chat')"
)

#: The columns that say which sample a row is and what it ran under.
_IDENTITY = {
    "experiment_id": "'t-1'",
    "experiment_version": "1",
    "variant_kind": "'engine'",
    "shadow_request_id": "'shd-1'",
}


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_a_sample_is_kept_once_per_experiment_and_shadow_request(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(_MINIMAL_ROW, "t-1", "shd-1")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(_MINIMAL_ROW, "t-1", "shd-1")
        # The key is the experiment's own: another experiment may use the same id.
        await conn.execute(_MINIMAL_ROW, "t-2", "shd-1")
        row = await conn.fetchrow(
            "SELECT stream, metadata, decline_reason, shadow_status, primary_request_id, "
            "target_mode, target_model, created_at "
            "FROM experiment_results WHERE experiment_id = 't-1'"
        )

    assert row["stream"] is False
    assert row["metadata"] == "{}"
    assert (row["decline_reason"], row["shadow_status"]) == (None, None)
    # The primary's request id is learned after the sample is taken, and a
    # variant of a kind other than ``engine`` names no target.
    assert (row["primary_request_id"], row["target_mode"], row["target_model"]) == (
        None,
        None,
        None,
    )
    assert row["created_at"] is not None


@pytest.mark.parametrize("missing", sorted(_IDENTITY))
async def test_a_sample_always_says_what_it_ran_under(scratch, missing):
    await mig.upgrade(scratch)
    columns = [column for column in _IDENTITY if column != missing]
    async with mig.connected(scratch) as conn:
        with pytest.raises(asyncpg.NotNullViolationError):
            await conn.execute(
                f"INSERT INTO experiment_results ({', '.join(columns)}, source_model, surface) "
                f"VALUES ({', '.join(_IDENTITY[column] for column in columns)}, 'm', 'chat')"
            )


async def test_the_vocabularies_are_open(scratch):
    """No CHECK constraint fixes a reason, status, kind or mode: new values must fit."""
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO experiment_results (experiment_id, experiment_version, variant_kind, "
            "shadow_request_id, source_model, surface, target_mode, target_model, "
            "decline_reason, shadow_status) "
            "VALUES ('t-1', 1, 'a-future-kind', 'shd-1', 'm', 'a-future-surface', "
            "'a-future-mode', 'm', 'a-future-reason', 'a-future-status')"
        )
        checks = await conn.fetchval(
            "SELECT COUNT(*) FROM pg_constraint "
            "WHERE conrelid = 'experiment_results'::regclass AND contype = 'c'"
        )
    assert checks == 0


async def test_the_lookups_have_indexes(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        indexes = {
            row["indexname"]: row["indexdef"]
            for row in await conn.fetch(
                "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'experiment_results'"
            )
        }

    assert "(experiment_id, created_at, id)" in indexes["idx_experiment_results_experiment_time"]
    assert (
        "(experiment_id, experiment_version, created_at)"
        in indexes["idx_experiment_results_version_time"]
    )
    assert "(created_at)" in indexes["idx_experiment_results_created"]
    assert "WHERE (user_id IS NOT NULL)" in indexes["idx_experiment_results_user"]
    assert "WHERE (credential_owner_id IS NOT NULL)" in indexes["idx_experiment_results_owner"]
    assert "UNIQUE" in indexes["experiment_results_pair_key"]
    assert "(experiment_id, shadow_request_id)" in indexes["experiment_results_pair_key"]


async def test_the_revision_can_run_twice(scratch):
    """A downgrade keeps the table; the next upgrade finds it and goes on."""
    # Pinned to this revision: past a later head, the rewind below would match
    # no row and the second upgrade would run nothing.
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute(_MINIMAL_ROW, "t-1", "shd-1")
        rewound = await conn.execute(
            f"UPDATE {VERSION_TABLE} SET version_num = '{PREVIOUS}' "
            f"WHERE version_num = '{REVISION}'"
        )
    assert rewound == "UPDATE 1"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        kept = await conn.fetchval("SELECT COUNT(*) FROM experiment_results")
    assert kept == 1
