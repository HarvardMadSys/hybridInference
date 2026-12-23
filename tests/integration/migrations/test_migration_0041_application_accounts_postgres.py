"""``0041_application_accounts``: the accounts an application had made, by handle."""

from __future__ import annotations

import asyncpg
import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

APP = "agents.example.org"
DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64

_USER = "INSERT INTO users (id, login_name) VALUES ($1, $2)"
_BIND = "INSERT INTO application_accounts (application, handle_hash, user_id) VALUES ($1, $2, $3)"


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_a_handle_is_bound_to_one_account_and_an_account_to_one_handle(scratch):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(_USER, "u-1", "app-one")
        await conn.execute(_USER, "u-2", "app-two")
        await conn.execute(_BIND, APP, DIGEST, "u-1")
        created = await conn.fetchval(
            "SELECT created_at FROM application_accounts WHERE user_id = 'u-1'"
        )

        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(_BIND, APP, DIGEST, "u-2")
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(_BIND, "other.example.org", OTHER_DIGEST, "u-1")
        # The same handle from another application is another binding.
        await conn.execute(_BIND, "other.example.org", DIGEST, "u-2")

    assert created is not None


@pytest.mark.parametrize(
    "digest",
    ["a" * 63, "a" * 65, "A" * 64],
)
async def test_only_a_sha256_digest_is_stored(scratch, digest):
    await mig.upgrade(scratch)
    async with mig.connected(scratch) as conn:
        await conn.execute(_USER, "u-1", "app-one")
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(_BIND, APP, digest, "u-1")
