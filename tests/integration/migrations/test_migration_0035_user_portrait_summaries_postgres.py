"""``0035_user_portrait_summaries``: an account's latest summary of its month."""

from __future__ import annotations

from datetime import date

import asyncpg
import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

VERSION_TABLE = "hybridinference_alembic_version"
REVISION = "0035_user_portrait_summaries"

START, END = date(2026, 11, 4), date(2026, 12, 3)

_INSERT = (
    "INSERT INTO user_portrait_summaries (user_id, period_start, period_end, overview, risk) "
    "VALUES ($1, $2, $3, 'A student.', $4)"
)


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_a_summary_is_one_per_account_and_leaves_with_it(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO users (id, email) VALUES ('u-1', 'a@example.edu'), "
            "('u-2', 'b@example.edu')"
        )
        await conn.execute(_INSERT, "u-1", START, END, "low")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(_INSERT, "u-1", date(2026, 11, 5), date(2026, 12, 4), "none")
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(_INSERT, "u-2", START, END, "extreme")
        with pytest.raises(asyncpg.CheckViolationError):
            # The period cannot end before it starts.
            await conn.execute(_INSERT, "u-2", END, START, "none")
        row = await conn.fetchrow("SELECT * FROM user_portrait_summaries")
        await conn.execute("DELETE FROM users WHERE id = 'u-1'")
        left = await conn.fetchval("SELECT COUNT(*) FROM user_portrait_summaries")

    assert (row["days"], row["summary"], row["generated_at"] is not None) == (0, None, True)
    assert left == 0


async def test_the_revision_can_run_twice(scratch):
    """A downgrade keeps the table; the next upgrade finds it and goes on."""
    # Pinned to this revision: past a later head, the rewind below would match
    # no row and the second upgrade would run nothing.
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute("INSERT INTO users (id, email) VALUES ('u-1', 'a@example.edu')")
        await conn.execute(_INSERT, "u-1", START, END, "none")
        rewound = await conn.execute(
            f"UPDATE {VERSION_TABLE} SET version_num = '0034_user_portraits' "
            f"WHERE version_num = '{REVISION}'"
        )
    assert rewound == "UPDATE 1"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        kept = await conn.fetchval("SELECT COUNT(*) FROM user_portrait_summaries")
    assert kept == 1
