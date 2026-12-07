"""``0036_openinfra_ttft_counts``: each engine rollup's count of samples with a time to first token."""

from __future__ import annotations

import importlib

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

REVISION = "0036_openinfra_ttft_counts"
#: On a 20-minute and an hour boundary.
T0 = 1_800_000_000_000
MINUTE = 60_000
GRAIN_20M = 20 * MINUTE
GRAIN_1H = 60 * MINUTE


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _rollups_from_before(conn) -> None:
    """Samples, and the rollups the release before computed from them.

    Three fast first tokens and a second without one in the first 20 minutes,
    one slow first token in the next; the hour weighed its 20-minute rollups by
    their samples. A rollup a day earlier has lost its samples to the retention.
    """
    for offset, ttft in ((0, 0.2), (1_000, 0.2), (2_000, 0.2), (3_000, None), (GRAIN_20M, 20.0)):
        await conn.execute(
            "INSERT INTO openinfra_engine_samples (engine_id, bucket, ts, ttft_avg_s) "
            "VALUES ('e', $1, $2, $3)",
            (T0 + offset) // 1_000,
            T0 + offset,
            ttft,
        )
    for grain, bucket_ts, samples, ttft in (
        (GRAIN_20M, T0, 4, 0.2),
        (GRAIN_20M, T0 + GRAIN_20M, 1, 20.0),
        (GRAIN_1H, T0, 5, (4 * 0.2 + 20.0) / 5),
        (GRAIN_1H, T0 - 24 * GRAIN_1H, 3600, 0.7),
    ):
        await conn.execute(
            "INSERT INTO openinfra_engine_rollups (grain, bucket_ts, engine_id, samples, ttft_avg_s) "
            "VALUES ($1, $2, 'e', $3, $4)",
            grain,
            bucket_ts,
            samples,
            ttft,
        )


async def _rollups(conn) -> list[tuple]:
    rows = await conn.fetch(
        "SELECT grain, bucket_ts, ttft_avg_s, ttft_n FROM openinfra_engine_rollups "
        "ORDER BY grain, bucket_ts"
    )
    return [(r["grain"], r["bucket_ts"], round(r["ttft_avg_s"], 6), r["ttft_n"]) for r in rows]


async def test_rollups_with_their_samples_get_a_count_and_the_samples_mean(scratch):
    await mig.upgrade(scratch, "0035_user_portrait_summaries")
    async with mig.connected(scratch) as conn:
        await _rollups_from_before(conn)
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        rollups = await _rollups(conn)
    assert rollups == [
        (GRAIN_20M, T0, 0.2, 3),
        (GRAIN_20M, T0 + GRAIN_20M, 20.0, 1),
        # The day-old hour has no samples left: it keeps its mean and no count.
        (GRAIN_1H, T0 - 24 * GRAIN_1H, 0.7, None),
        # Recomputed from its samples, (3 * 0.2 + 20) / 4, not (4 * 0.2 + 20) / 5.
        (GRAIN_1H, T0, 5.15, 4),
    ]


async def test_its_statements_can_run_again(scratch):
    """Going back up after a downgrade, which keeps the column, still works."""
    await mig.upgrade(scratch, "0035_user_portrait_summaries")
    async with mig.connected(scratch) as conn:
        await _rollups_from_before(conn)
    await mig.upgrade(scratch, REVISION)
    revision = importlib.import_module(f"migrations.versions.{REVISION}")
    async with mig.connected(scratch) as conn:
        before = await _rollups(conn)
        for statement in revision.STATEMENTS:
            await conn.execute(statement)
        after = await _rollups(conn)
    assert after == before
