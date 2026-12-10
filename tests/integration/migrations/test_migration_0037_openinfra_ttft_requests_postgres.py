"""``0037_openinfra_ttft_requests``: how many requests began answering in each engine sample."""

from __future__ import annotations

import importlib

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

REVISION = "0037_openinfra_ttft_requests"
#: On a 20-minute and an hour boundary.
T0 = 1_800_000_000_000


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _counts(conn) -> list[tuple[str, str, str]]:
    """Each engine table's ``ttft_n`` column: its table, type and nullability."""
    rows = await conn.fetch(
        "SELECT table_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND column_name = 'ttft_n' "
        "AND table_name IN ('openinfra_engines', 'openinfra_engine_samples')"
    )
    return sorted((r["table_name"], r["data_type"], r["is_nullable"]) for r in rows)


async def test_the_live_row_and_each_sample_get_a_count_older_samples_lack(scratch):
    await mig.upgrade(scratch, "0036_openinfra_ttft_counts")
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO openinfra_engine_samples (engine_id, bucket, ts, ttft_avg_s) "
            "VALUES ('e', $1, $2, 0.2)",
            T0 // 1_000,
            T0,
        )
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        assert await _counts(conn) == [
            ("openinfra_engine_samples", "double precision", "YES"),
            ("openinfra_engines", "double precision", "YES"),
        ]
        # A sample from before has no count, so a rollup weighs it as one request.
        assert await conn.fetchval("SELECT ttft_n FROM openinfra_engine_samples") is None


async def test_its_statements_can_run_again(scratch):
    """Going back up after a downgrade, which keeps the columns, still works."""
    await mig.upgrade(scratch, REVISION)
    revision = importlib.import_module(f"migrations.versions.{REVISION}")
    async with mig.connected(scratch) as conn:
        before = await _counts(conn)
        for statement in revision.STATEMENTS:
            await conn.execute(statement)
        assert await _counts(conn) == before
