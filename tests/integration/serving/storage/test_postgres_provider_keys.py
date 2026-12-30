"""Integration tests for the provider-key methods of the operational store (Postgres).

Beyond CRUD these carry access control: a key's ``min_role`` reserves upstream
capacity for a tier, and the pool is built from what these queries return. The
admin routes are tested with the store mocked, so this is where their SQL runs.
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from serving.storage.base import ProviderKeyState
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def postgres_op_store():
    """Provide a clean PostgresOperationalStore for provider_api_keys tests."""
    pool = await postgres.create_pool(min_size=1, max_size=5)

    store = PostgresOperationalStore(pool)
    await store.initialize()

    async def _wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM provider_api_keys")
            await conn.execute(
                "DELETE FROM provider_env_key_min_roles WHERE provider LIKE 'itest-%'"
            )
            await conn.execute(
                "DELETE FROM disabled_provider_env_keys WHERE provider LIKE 'itest-%'"
            )
            await conn.execute("DELETE FROM provider_definitions WHERE provider LIKE 'itest-%'")

    await _wipe()
    try:
        yield store
    finally:
        await _wipe()
        await pool.close()


async def test_provider_keys_round_trip(postgres_op_store: PostgresOperationalStore):
    """add → list → list_full → delete cycle behaves as documented."""
    raw_key = "sk-zai-integration-1234567890abcdef"
    key_id = await postgres_op_store.add_provider_key(
        provider="zai",
        api_key=raw_key,
        label="ops-test",
        created_by=None,
    )
    assert key_id

    rows = await postgres_op_store.list_provider_keys("zai")
    assert len(rows) == 1
    row = rows[0]
    assert row.id == key_id
    assert row.provider == "zai"
    assert row.label == "ops-test"
    assert row.status == "active"
    # key_prefix is masked — the raw secret must not appear.
    assert raw_key not in row.key_prefix

    raws = await postgres_op_store.list_provider_keys_full("zai")
    assert raws == [raw_key]

    deleted = await postgres_op_store.delete_provider_key(key_id)
    assert deleted is True

    assert await postgres_op_store.list_provider_keys("zai") == []
    assert await postgres_op_store.list_provider_keys_full("zai") == []
    assert await postgres_op_store.delete_provider_key(key_id) is False


async def test_a_row_stored_under_an_older_mask_is_listed_under_the_current_one(
    postgres_op_store: PostgresOperationalStore,
):
    """A 20-character key saved when 16 or more showed 12 characters shows its last 4 now."""
    raw_key = "gpu-key-0123456789ab"
    key_id = await postgres_op_store.add_provider_key(
        provider="zai", api_key=raw_key, label=None, created_by=None
    )
    async with postgres_op_store._pool.acquire() as conn:
        await conn.execute(
            "UPDATE provider_api_keys SET key_prefix = $1 WHERE id = $2", "gpu-key-...89ab", key_id
        )

    (row,) = await postgres_op_store.list_provider_keys("zai")

    assert row.key_prefix == "...89ab"


async def _add(store: PostgresOperationalStore, api_key: str, **kwargs) -> str:
    return await store.add_provider_key(
        provider=kwargs.pop("provider", "itest-p"),
        api_key=api_key,
        label=None,
        created_by=None,
        **kwargs,
    )


async def test_a_shared_credential_takes_its_strictest_reservation(
    postgres_op_store: PostgresOperationalStore,
):
    """Two rows may hold the same raw key; the pool can enforce only one tier."""
    store = postgres_op_store
    await _add(store, "sk-shared", min_role="pro")
    await _add(store, "sk-shared", min_role="internal")
    await _add(store, "sk-shared", min_role="free")
    await _add(store, "sk-open")

    assert await store.list_provider_key_min_roles("itest-p") == {
        "sk-shared": "internal",
        "sk-open": "free",
    }


async def test_reservations_leave_out_disabled_and_excluded_rows(
    postgres_op_store: PostgresOperationalStore,
):
    store = postgres_op_store
    strict = await _add(store, "sk-shared", min_role="admin")
    await _add(store, "sk-shared", min_role="pro")
    disabled = await _add(store, "sk-disabled", min_role="internal")
    await _add(store, "sk-other-provider", provider="itest-q", min_role="admin")
    assert await store.set_provider_key_status(disabled, "disabled") is True

    # A disabled row neither serves nor reserves.
    assert await store.list_provider_key_min_roles("itest-p") == {"sk-shared": "admin"}
    assert await store.list_provider_keys_full("itest-p") == ["sk-shared", "sk-shared"]
    # Excluding the strict row (a reload replacing it) leaves the other's tier.
    assert await store.list_provider_key_min_roles("itest-p", exclude_ids={strict}) == {
        "sk-shared": "pro"
    }
    assert await store.list_provider_keys_full("itest-p", exclude_ids={strict}) == ["sk-shared"]
    # The admin list still shows the disabled row, so it can be re-enabled.
    statuses = {row.id: row.status for row in await store.list_provider_keys("itest-p")}
    assert statuses[disabled] == "disabled"


async def test_the_bulk_read_answers_as_the_reads_of_each_provider(
    postgres_op_store: PostgresOperationalStore,
):
    store = postgres_op_store
    added: dict[tuple[str, str], str] = {}
    for provider, label, raw, role in [
        ("itest-a", "loose", "sk-duplicate", "free"),
        ("itest-a", "strict", "sk-duplicate", "admin"),
        ("itest-a", "middle", "sk-duplicate", "pro"),
        ("itest-a", "bound", "sk-bound", "pro"),
        ("itest-a", "off", "sk-disabled", "admin"),
        ("itest-b", "same-value", "sk-duplicate", "free"),
        ("itest-unasked", "other", "sk-unasked", "free"),
    ]:
        added[provider, label] = await store.add_provider_key(
            provider=provider, api_key=raw, label=label, created_by=None, min_role=role
        )
    await store.set_provider_key_status(added["itest-a", "off"], "disabled")
    for provider in ("itest-a", "itest-unasked"):
        await store.disable_provider_env_key(
            provider=provider, key_hash="h1", key_prefix="sk-1...", disabled_by=None
        )
        await store.set_provider_env_key_min_role(
            provider=provider, key_hash="h2", key_prefix="sk-2...", min_role="pro", updated_by=None
        )
    # One of two rows with the same value is bound: the other still shares it.
    bound = {added["itest-a", "bound"], added["itest-a", "strict"]}
    providers = ["itest-a", "itest-b", "itest-empty"]
    one_by_one = {
        provider: ProviderKeyState(
            active=set(await store.list_provider_keys_full(provider)),
            shared=set(await store.list_provider_keys_full(provider, exclude_ids=bound)),
            disabled_env_hashes=await store.list_disabled_provider_env_key_hashes(provider),
            env_min_roles=await store.list_provider_env_key_min_roles(provider),
            key_min_roles=await store.list_provider_key_min_roles(provider),
        )
        for provider in providers
    }
    queries: list[str] = []
    async with store._pool.acquire() as conn:
        with conn.query_logger(lambda query: queries.append(query.query)):
            states = await store.on_connection(conn).list_provider_key_states(
                providers, bound_ids=bound
            )

    assert states == one_by_one
    assert states["itest-a"] == (
        {"sk-duplicate", "sk-bound"},
        {"sk-duplicate"},
        {"h1"},
        {"h2": "pro"},
        {"sk-duplicate": "admin", "sk-bound": "pro"},
    )
    assert len(queries) == 3


async def test_min_role_round_trips_and_refuses_an_unknown_tier(
    postgres_op_store: PostgresOperationalStore,
):
    """An unknown tier would reserve the key for nobody, so it is never written."""
    store = postgres_op_store
    key_id = await _add(store, "sk-tiered")

    assert await store.get_provider_key_min_role(key_id) == "free"
    assert await store.set_provider_key_min_role(key_id, "pro") is True
    assert await store.get_provider_key_min_role(key_id) == "pro"
    with pytest.raises(ValueError, match="min_role"):
        await store.set_provider_key_min_role(key_id, "enterprise")
    assert await store.get_provider_key_min_role(key_id) == "pro"

    assert await store.set_provider_key_min_role("no-such-id", "pro") is False
    assert await store.get_provider_key_min_role("no-such-id") is None


async def test_status_accepts_only_active_and_disabled(
    postgres_op_store: PostgresOperationalStore,
):
    store = postgres_op_store
    key_id = await _add(store, "sk-status")

    with pytest.raises(ValueError, match="status"):
        await store.set_provider_key_status(key_id, "revoked")
    assert await store.set_provider_key_status("no-such-id", "disabled") is False
    assert await store.set_provider_key_status(key_id, "disabled") is True
    assert await store.list_provider_keys_full("itest-p") == []
    assert await store.set_provider_key_status(key_id, "active") is True
    assert await store.list_provider_keys_full("itest-p") == ["sk-status"]


async def test_raw_values_are_read_by_row(postgres_op_store: PostgresOperationalStore):
    store = postgres_op_store
    first = await _add(store, "sk-raw-1")
    second = await _add(store, "sk-raw-2")
    await store.set_provider_key_status(second, "disabled")

    assert await store.get_provider_key_full(first) == ("itest-p", "sk-raw-1")
    assert await store.get_provider_key_full("no-such-id") is None
    # Every row, disabled included: the admin reveal works on either.
    assert await store.list_provider_key_values("itest-p") == {
        first: "sk-raw-1",
        second: "sk-raw-2",
    }


async def test_an_env_key_reservation_is_upserted_and_free_removes_it(
    postgres_op_store: PostgresOperationalStore,
):
    """Unreserved is the absence of a row, so the table lists only held-back keys."""
    store = postgres_op_store

    async def reserve(min_role: str, prefix: str = "sk-env…1") -> None:
        await store.set_provider_env_key_min_role(
            provider="itest-p",
            key_hash="h-env-1",
            key_prefix=prefix,
            min_role=min_role,
            updated_by="admin@example.com",
        )

    await reserve("pro")
    await reserve("internal", prefix="sk-env…2")
    assert await store.list_provider_env_key_reservations("itest-p") == [
        ("h-env-1", "sk-env…2", "internal")
    ]
    assert await store.list_provider_env_key_min_roles("itest-p") == {"h-env-1": "internal"}

    with pytest.raises(ValueError, match="min_role"):
        await reserve("enterprise")
    assert await store.list_provider_env_key_min_roles("itest-p") == {"h-env-1": "internal"}

    await reserve("free")
    assert await store.list_provider_env_key_reservations("itest-p") == []
    await reserve("free")  # clearing an absent reservation is not an error


async def test_an_env_key_tombstone_is_upserted_listed_newest_first_and_lifted(
    postgres_op_store: PostgresOperationalStore,
):
    store = postgres_op_store
    for key_hash, prefix in (("h-old", "sk-old"), ("h-new", "sk-new"), ("h-old", "sk-old2")):
        await store.disable_provider_env_key(
            provider="itest-p", key_hash=key_hash, key_prefix=prefix, disabled_by=None
        )
    await store.disable_provider_env_key(
        provider="itest-q", key_hash="h-old", key_prefix="sk-q", disabled_by=None
    )

    # Re-disabling h-old refreshed it: one row, newest prefix, now the latest.
    assert await store.list_disabled_provider_env_keys("itest-p") == [
        ("h-old", "sk-old2"),
        ("h-new", "sk-new"),
    ]
    assert await store.enable_provider_env_key("itest-p", "h-old") is True
    assert await store.enable_provider_env_key("itest-p", "h-old") is False
    assert await store.list_disabled_provider_env_key_hashes("itest-p") == {"h-new"}
    # Per provider: the same hash elsewhere stays disabled.
    assert await store.list_disabled_provider_env_key_hashes("itest-q") == {"h-old"}


async def test_a_removed_env_key_stays_excluded_until_a_plain_disable(
    postgres_op_store: PostgresOperationalStore,
):
    """``removed`` hides a delete from re-enable, and a later disable clears it.

    The hash stays in the disabled set the whole time, so pools keep excluding it.
    """
    store = postgres_op_store
    await store.disable_provider_env_key(
        provider="itest-p",
        key_hash="h-removed",
        key_prefix="sk-rem",
        disabled_by="admin",
        removed=True,
    )
    assert await store.list_removed_provider_env_key_hashes("itest-p") == {"h-removed"}
    assert "h-removed" in await store.list_disabled_provider_env_key_hashes("itest-p")
    assert await store.list_disabled_provider_env_keys("itest-p") == [("h-removed", "sk-rem")]

    await store.disable_provider_env_key(
        provider="itest-p",
        key_hash="h-removed",
        key_prefix="sk-rem2",
        disabled_by="admin",
    )
    assert await store.list_removed_provider_env_key_hashes("itest-p") == set()
    assert await store.list_disabled_provider_env_key_hashes("itest-p") == {"h-removed"}
    assert await store.list_disabled_provider_env_keys("itest-p") == [("h-removed", "sk-rem2")]


# --- a custom provider created without a key ------------------------------------------

GPU_BOX = "itest-gpu-box"


async def _define(store: PostgresOperationalStore, serves_without_key: bool | None):
    return await store.upsert_provider_definition(
        provider=GPU_BOX,
        display_name="GPU box",
        adapter_kind="openai_compat",
        default_base_url="http://10.20.30.40:8000/v1",
        created_by=None,
        serves_without_key=serves_without_key,
    )


async def _marked(store: PostgresOperationalStore) -> bool:
    row = await store.get_provider_definition(GPU_BOX)
    assert row is not None
    [listed] = [d for d in await store.list_provider_definitions() if d.provider == GPU_BOX]
    assert listed.serves_without_key is row.serves_without_key
    return row.serves_without_key


async def test_a_provider_created_without_a_key_is_marked_until_it_is_given_one(
    postgres_op_store: PostgresOperationalStore,
):
    created = await _define(postgres_op_store, True)
    assert created.serves_without_key is True
    assert await _marked(postgres_op_store) is True

    key_id = await postgres_op_store.add_provider_key(
        provider=GPU_BOX, api_key="sk-gpu-box-later-1234567890", label="later", created_by=None
    )

    assert await _marked(postgres_op_store) is False
    # Its key gone, it still needs one.
    assert await postgres_op_store.delete_provider_key(key_id)
    assert await _marked(postgres_op_store) is False


@pytest.mark.parametrize(
    ("first", "then", "marked"),
    [
        (None, None, False),  # a definition says nothing: it needs a key
        (True, None, True),  # an edit that says nothing keeps the mark
        (True, False, False),
        (False, True, True),  # a restore marks one that has no key row
    ],
)
async def test_the_mark_is_set_cleared_or_kept_as_the_write_says(
    postgres_op_store: PostgresOperationalStore, first, then, marked
):
    await _define(postgres_op_store, first)
    updated = await _define(postgres_op_store, then)

    assert updated.serves_without_key is marked
    assert await _marked(postgres_op_store) is marked


@pytest.mark.parametrize("status", ["active", "disabled"])
async def test_a_provider_with_a_key_row_is_never_marked(
    postgres_op_store: PostgresOperationalStore, status
):
    """Judged in the statement that writes the mark, disabled rows included."""
    key_id = await postgres_op_store.add_provider_key(
        provider=GPU_BOX, api_key="sk-gpu-box-orphan-1234567890", label="old", created_by=None
    )
    assert await postgres_op_store.set_provider_key_status(key_id, status)

    created = await _define(postgres_op_store, True)

    assert created.serves_without_key is False
    assert (await _define(postgres_op_store, True)).serves_without_key is False


async def test_a_key_written_inside_a_restore_clears_the_mark_with_it(
    postgres_op_store: PostgresOperationalStore,
):
    """On one connection, in its transaction: rolled back, the provider stays as it was."""
    await _define(postgres_op_store, True)

    async with postgres_op_store._pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        bound = postgres_op_store.on_connection(conn)
        await bound.add_provider_key(
            provider=GPU_BOX, api_key="sk-gpu-box-restored-1234567890", label="r", created_by=None
        )
        assert (await bound.get_provider_definition(GPU_BOX)).serves_without_key is False
        await transaction.rollback()

    assert await _marked(postgres_op_store) is True
    assert await postgres_op_store.list_provider_keys(GPU_BOX) == []


@pytest.mark.parametrize("marked_before", [False, True])
async def test_a_key_added_while_a_restore_marks_the_provider_clears_the_mark(
    postgres_op_store: PostgresOperationalStore, marked_before
):
    """Two connections: the key insert waits for the restore, then clears the mark after it.

    A configuration restore marks the provider in its transaction once it has
    found no key row, and it cannot see a key another connection has inserted
    but not committed. The ``provider_key_added`` trigger takes the row's lock
    whatever its mark, so the insert waits for the restore to commit and then
    clears the mark. Matching only a row already marked, the trigger passed the
    row it saw unmarked; the insert still waited (both bump the routing
    version), but both committed and left a marked provider beside a key row.
    """
    await _define(postgres_op_store, marked_before)

    async with postgres_op_store._pool.acquire() as conn:
        restore = conn.transaction()
        await restore.start()
        bound = postgres_op_store.on_connection(conn)
        try:
            # Restore step 2, then step 3b: the backup marks the provider.
            await _define(bound, False)
            assert (await _define(bound, True)).serves_without_key is True
            # Another administrator adds a key on another connection meanwhile.
            added = asyncio.create_task(
                postgres_op_store.add_provider_key(
                    provider=GPU_BOX,
                    api_key="sk-gpu-box-concurrent-1234567890",
                    label="concurrent",
                    created_by=None,
                )
            )
            done, _pending = await asyncio.wait({added}, timeout=1)
            assert not done, "the key insert finished before the restore committed"
        except BaseException:
            await restore.rollback()
            raise
        await restore.commit()

    key_id = await asyncio.wait_for(added, timeout=10)
    assert await _marked(postgres_op_store) is False
    assert [row.id for row in await postgres_op_store.list_provider_keys(GPU_BOX)] == [key_id]
