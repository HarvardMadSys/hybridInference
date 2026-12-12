"""``0043_keyless_providers``: which custom providers serve without a key, and its trigger."""

from __future__ import annotations

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

VERSION_TABLE = "hybridinference_alembic_version"
REVISION = "0043_keyless_providers"
PREVIOUS = "0042_drop_legacy_objects"

#: How the release before this one writes a definition and a key: naming its columns.
_DEFINITION = (
    "INSERT INTO provider_definitions (provider, display_name, adapter_kind, default_base_url) "
    "VALUES ($1, $1, 'openai_compat', 'http://10.20.30.40:8000/v1')"
)
_KEY = (
    "INSERT INTO provider_api_keys (id, provider, api_key, key_prefix) "
    "VALUES ($1, $2, 'sk-later-1234567890', 'sk-later...7890')"
)
_MARK = "UPDATE provider_definitions SET serves_without_key = TRUE WHERE provider = $1"
_MARKED = "SELECT provider, serves_without_key FROM provider_definitions ORDER BY provider"


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def test_every_existing_provider_still_needs_a_key(scratch):
    """Each was created with a key: none becomes one that serves without."""
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await conn.execute(_DEFINITION, "acme")
        await conn.execute(_KEY, "k-acme", "acme")
        await conn.execute(_DEFINITION, "keys-deleted")

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        marked = [tuple(row) for row in await conn.fetch(_MARKED)]
        column = await conn.fetchrow(
            "SELECT is_nullable, column_default FROM information_schema.columns "
            "WHERE table_name = 'provider_definitions' AND column_name = 'serves_without_key'"
        )
    assert marked == [("acme", False), ("keys-deleted", False)]
    assert column["is_nullable"] == "NO" and column["column_default"] == "false"


async def test_a_key_added_by_any_release_clears_the_mark(scratch):
    """The release before this one adds keys too, during a rollback: the trigger sees them."""
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        for provider in ("gpu-box", "lab-box"):
            await conn.execute(_DEFINITION, provider)
            await conn.execute(_MARK, provider)
        await conn.execute(_KEY, "k-gpu", "gpu-box")
        # A key of a provider with no definition, as a built-in one has, changes nothing.
        await conn.execute(_KEY, "k-zai", "zai")
        marked = [tuple(row) for row in await conn.fetch(_MARKED)]
        # Deleting the key does not give the mark back.
        await conn.execute("DELETE FROM provider_api_keys WHERE id = 'k-gpu'")
        after_delete = await conn.fetchval(
            "SELECT serves_without_key FROM provider_definitions WHERE provider = 'gpu-box'"
        )

    assert marked == [("gpu-box", False), ("lab-box", True)]
    assert after_delete is False


async def test_a_rolled_back_key_leaves_the_mark(scratch):
    """Cleared in the transaction that adds the key, and only if it commits."""
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute(_DEFINITION, "gpu-box")
        await conn.execute(_MARK, "gpu-box")
        transaction = conn.transaction()
        await transaction.start()
        await conn.execute(_KEY, "k-gpu", "gpu-box")
        await transaction.rollback()
        marked = await conn.fetchval(
            "SELECT serves_without_key FROM provider_definitions WHERE provider = 'gpu-box'"
        )
    assert marked is True


async def test_the_revision_can_run_twice(scratch):
    """A downgrade keeps the column and the trigger; the next upgrade finds them and goes on."""
    # Pinned to this revision: past a later head, the rewind below would match
    # no row and the second upgrade would run nothing.
    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        await conn.execute(_DEFINITION, "gpu-box")
        await conn.execute(_MARK, "gpu-box")
        rewound = await conn.execute(
            f"UPDATE {VERSION_TABLE} SET version_num = '{PREVIOUS}' "
            f"WHERE version_num = '{REVISION}'"
        )
    assert rewound == "UPDATE 1"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        triggers = await conn.fetchval(
            "SELECT COUNT(*) FROM pg_trigger WHERE tgname = 'provider_key_added' "
            "AND tgrelid = 'provider_api_keys'::regclass"
        )
        marked = [tuple(row) for row in await conn.fetch(_MARKED)]
        await conn.execute(_KEY, "k-gpu", "gpu-box")
        cleared = [tuple(row) for row in await conn.fetch(_MARKED)]
    assert triggers == 1
    assert marked == [("gpu-box", True)]
    assert cleared == [("gpu-box", False)]
