"""``0034_user_portraits``: the daily portraits and their runs."""

from __future__ import annotations

import asyncpg
import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

VERSION_TABLE = "hybridinference_alembic_version"
REVISION = "0034_user_portraits"


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_a_portrait_is_one_per_account_and_day_and_leaves_with_it(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute("INSERT INTO users (id, email) VALUES ('u-1', 'a@example.edu')")
        await conn.execute(
            "INSERT INTO user_portraits (user_id, day, status, stats, topics, risk) "
            "VALUES ('u-1', '2026-12-02', 'ok', '{\"requests\": 3}', '{python}', 'low')"
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                "INSERT INTO user_portraits (user_id, day, status) "
                "VALUES ('u-1', '2026-12-02', 'error')"
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO user_portraits (user_id, day, status) "
                "VALUES ('u-1', '2026-12-03', 'maybe')"
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO user_portraits (user_id, day, status, risk) "
                "VALUES ('u-1', '2026-12-03', 'ok', 'extreme')"
            )
        await conn.execute("INSERT INTO user_portrait_runs (day) VALUES ('2026-12-02')")
        run = await conn.fetchrow("SELECT * FROM user_portrait_runs")
        await conn.execute("DELETE FROM users WHERE id = 'u-1'")
        left = await conn.fetchval("SELECT COUNT(*) FROM user_portraits")

    assert (run["triggered_by"], run["users_total"], run["finished_at"]) == ("schedule", 0, None)
    assert left == 0


async def test_the_revision_can_run_twice(scratch):
    """A downgrade keeps both tables; the next upgrade finds them and goes on."""
    # Pinned to this revision: past a later head, the rewind below would match
    # no row and the second upgrade would run nothing.
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute("INSERT INTO users (id, email) VALUES ('u-1', 'a@example.edu')")
        await conn.execute(
            "INSERT INTO user_portraits (user_id, day, status) VALUES ('u-1', '2026-12-02', 'ok')"
        )
        rewound = await conn.execute(
            f"UPDATE {VERSION_TABLE} SET version_num = '0033_signup_consent' "
            f"WHERE version_num = '{REVISION}'"
        )
    assert rewound == "UPDATE 1"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        kept = await conn.fetchval("SELECT COUNT(*) FROM user_portraits")
    assert kept == 1
