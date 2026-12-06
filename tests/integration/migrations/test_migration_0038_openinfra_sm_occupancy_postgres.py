"""``0038_openinfra_sm_occupancy``: each GPU's warp occupancy, from DCGM."""

from __future__ import annotations

import importlib

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

REVISION = "0038_openinfra_sm_occupancy"
T0 = 1_800_000_000_000
_TABLES = ("openinfra_gpus", "openinfra_gpu_samples", "openinfra_gpu_rollups")


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _columns(conn) -> list[tuple[str, str, str]]:
    """Each GPU table's ``sm_occupancy`` column: its table, type and nullability."""
    rows = await conn.fetch(
        "SELECT table_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND column_name = 'sm_occupancy' "
        "AND table_name = ANY($1::text[])",
        list(_TABLES),
    )
    return sorted((r["table_name"], r["data_type"], r["is_nullable"]) for r in rows)


async def test_each_gpu_table_gets_a_column_older_samples_lack(scratch):
    await mig.upgrade(scratch, "0037_openinfra_ttft_requests")
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO openinfra_gpu_samples (gpu_id, bucket, ts, tensor_active) "
            "VALUES ('g', $1, $2, 0.4)",
            T0 // 1_000,
            T0,
        )
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        assert await _columns(conn) == sorted(
            (table, "double precision", "YES") for table in _TABLES
        )
        assert await conn.fetchval("SELECT sm_occupancy FROM openinfra_gpu_samples") is None


async def test_its_statements_can_run_again(scratch):
    """Going back up after a downgrade, which keeps the columns, still works."""
    await mig.upgrade(scratch, REVISION)
    revision = importlib.import_module(f"migrations.versions.{REVISION}")
    async with mig.connected(scratch) as conn:
        before = await _columns(conn)
        for statement in revision.STATEMENTS:
            await conn.execute(statement)
        assert await _columns(conn) == before
