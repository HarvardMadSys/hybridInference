"""``0033_signup_consent``: what an account confirmed at sign-up, and its research consent."""

from __future__ import annotations

import asyncpg
import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

VERSION_TABLE = "hybridinference_alembic_version"
REVISION = "0033_signup_consent"


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_existing_accounts_have_no_recorded_consent(scratch):
    """Nothing is backfilled: the gateway never checked the confirmations itself."""
    await mig.upgrade(scratch, "0032_stats_retained_country")
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO users (id, email, user_name, status) "
            "VALUES ('u-1', 'a@example.edu', 'Ada', 'active')"
        )

    await mig.upgrade(scratch)

    async with mig.connected(scratch) as conn:
        row = await conn.fetchrow(
            "SELECT email, user_name, signup_consent, research_consent_at "
            "FROM users WHERE id = 'u-1'"
        )

    assert dict(row) == {
        "email": "a@example.edu",
        "user_name": "Ada",
        "signup_consent": None,
        "research_consent_at": None,
    }


async def test_a_write_of_the_previous_release_still_works(scratch):
    """The previous release names neither column: its insert and its update must pass."""
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash, user_name, email_verified, status, "
            "signup_reason, login_name, is_service_account) "
            "VALUES ('u-1', 'a@example.edu', 'hash', 'Ada', FALSE, 'active', NULL, NULL, FALSE)"
        )
        await conn.execute("UPDATE users SET user_name = 'Ada L.' WHERE id = 'u-1'")
        row = await conn.fetchrow(
            "SELECT user_name, signup_consent, research_consent_at FROM users WHERE id = 'u-1'"
        )

    assert dict(row) == {"user_name": "Ada L.", "signup_consent": None, "research_consent_at": None}


async def test_the_consent_set_has_three_values(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        for index, value in enumerate(("terms", "research", "none")):
            await conn.execute(
                "INSERT INTO users (id, email, signup_consent) VALUES ($1, $2, $3)",
                f"u-{index}",
                f"user{index}@example.edu",
                value,
            )
        stored = await conn.fetch("SELECT signup_consent FROM users ORDER BY id")

        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("UPDATE users SET signup_consent = 'neutral' WHERE id = 'u-0'")

    assert [row["signup_consent"] for row in stored] == ["terms", "research", "none"]


async def test_the_revision_can_run_twice(scratch):
    """A database that already has the columns (a downgrade keeps them) upgrades again."""
    # Pinned to this revision: past a later head, the rewind below would match
    # no row and the second upgrade would run nothing.
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO users (id, email, signup_consent, research_consent_at) "
            "VALUES ('u-1', 'a@example.edu', 'research', '2026-12-02T10:00:00Z')"
        )
        rewound = await conn.execute(
            f"UPDATE {VERSION_TABLE} SET version_num = '0032_stats_retained_country' "
            f"WHERE version_num = '{REVISION}'"
        )
    assert rewound == "UPDATE 1"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        row = await conn.fetchrow(
            "SELECT signup_consent, research_consent_at IS NOT NULL AS consented "
            "FROM users WHERE id = 'u-1'"
        )
        checks = await conn.fetchval(
            "SELECT COUNT(*) FROM pg_constraint "
            "WHERE conrelid = 'users'::regclass AND contype = 'c' "
            "AND pg_get_constraintdef(oid) LIKE '%signup_consent%'"
        )

    assert dict(row) == {"signup_consent": "research", "consented": True}
    assert checks == 1
