"""``0048_join_codes``: what the tables hold a code to whatever writes them."""

from __future__ import annotations

import asyncpg
import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

_CODE = (
    "INSERT INTO join_codes (id, code_hash, label, tag, max_uses, uses, expires_at) "
    "VALUES ($1, $2, 'CS 101', 'unattended', $3, $4, NOW() + INTERVAL '1 day')"
)


@pytest.fixture
async def scratch():
    async with mig.migrated_database() as name:
        yield name


@pytest.mark.parametrize(
    ("digest", "max_uses", "uses"),
    [
        pytest.param("ABCD-EFGH-JKLM", 1, 0, id="the-code-itself"),
        pytest.param("a" * 64, 0, 0, id="no-uses"),
        pytest.param("a" * 64, 2, 3, id="more-uses-than-allowed"),
    ],
)
async def test_a_code_out_of_bounds_is_refused(scratch, digest, max_uses, uses):
    async with mig.connected(scratch) as conn:
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(_CODE, "c-1", digest, max_uses, uses)


async def test_an_account_has_one_code_at_most(scratch):
    async with mig.connected(scratch) as conn:
        await conn.execute(_CODE, "c-1", "a" * 64, 5, 0)
        await conn.execute(_CODE, "c-2", "b" * 64, 5, 0)
        await conn.execute("INSERT INTO users (id, login_name) VALUES ('u-1', 'one')")
        redeem = "INSERT INTO join_code_redemptions (user_id, code_id) VALUES ('u-1', $1)"
        await conn.execute(redeem, "c-1")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(redeem, "c-2")
