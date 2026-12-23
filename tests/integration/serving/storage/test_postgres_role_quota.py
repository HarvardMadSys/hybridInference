"""Integration tests for Postgres role-quota helpers."""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio

from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def postgres_op_store():
    """Provide a bare PostgresOperationalStore pointed at the test database.

    Mirrors the pattern in tests/fixtures/auth_backend.py (_init_pg_backend)
    but returns the raw PostgresOperationalStore (no cache wrapper) so that
    seed writes are immediately visible to assertions.
    """
    pool = await postgres.create_pool(min_size=1, max_size=5)

    store = PostgresOperationalStore(pool)
    await store.initialize()

    # Wipe rows seeded by previous test runs so each test starts clean.
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM api_keys WHERE key_prefix LIKE 'sk-%'")
        await conn.execute("DELETE FROM users WHERE id LIKE 'u-pro-%' OR id LIKE 'u-free-%'")

    try:
        yield store
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM api_keys WHERE key_prefix LIKE 'sk-%'")
            await conn.execute("DELETE FROM users WHERE id LIKE 'u-pro-%' OR id LIKE 'u-free-%'")
        await pool.close()


# ---------------------------------------------------------------------------
# Seed helper
# ---------------------------------------------------------------------------


async def _seed_user_with_key(
    store: PostgresOperationalStore,
    *,
    user_id: str,
    email: str,
    role: str,
    quota: Decimal = Decimal("100.00"),
    status: str = "active",
) -> None:
    """Create a user (default role=free) then patch the role, then add a key."""
    await store.create_user(
        user_id=user_id,
        email=email,
        password_hash="x",
    )
    # create_user always inserts role='free'; update to desired role.
    if role != "free":
        await store.update_user_fields(user_id, role=role)

    await store.create_key(
        key_hash=f"hash-{user_id}",
        # The first six characters are shared by every ``u-pro-*``/``u-free-*``
        # fixture, but production enforces unique key prefixes.
        key_prefix=f"sk-{user_id}",
        user_id=user_id,
        account_id=user_id,
        quota_daily_cost_usd=quota,
    )

    # create_key has no status param (rows default to 'active' via the schema);
    # apply a non-active status with a follow-up update_key instead.
    if status != "active":
        await store.update_key(user_id, status=status)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_count_active_keys_for_role(postgres_op_store: PostgresOperationalStore):
    await _seed_user_with_key(postgres_op_store, user_id="u-pro-1", email="p1@x.com", role="pro")
    await _seed_user_with_key(postgres_op_store, user_id="u-pro-2", email="p2@x.com", role="pro")
    await _seed_user_with_key(postgres_op_store, user_id="u-free-1", email="f1@x.com", role="free")
    await _seed_user_with_key(
        postgres_op_store,
        user_id="u-pro-rev",
        email="pr@x.com",
        role="pro",
        status="revoked",
    )

    keys, users = await postgres_op_store.count_active_keys_for_role("pro")
    assert keys == 2
    assert users == 2


async def test_apply_role_quota_updates_only_matching_role(
    postgres_op_store: PostgresOperationalStore,
):
    await _seed_user_with_key(postgres_op_store, user_id="u-pro-1", email="p1@x.com", role="pro")
    await _seed_user_with_key(postgres_op_store, user_id="u-free-1", email="f1@x.com", role="free")

    updated = await postgres_op_store.apply_role_quota("pro", Decimal("250.00"))
    assert updated == 1

    pro_key = await postgres_op_store.get_active_key_by_account("u-pro-1")
    free_key = await postgres_op_store.get_active_key_by_account("u-free-1")
    assert pro_key is not None
    assert free_key is not None
    assert pro_key["quota_daily_cost_usd"] == Decimal("250.00")
    assert free_key["quota_daily_cost_usd"] == Decimal("100.00")


async def test_apply_role_quota_skips_revoked_keys(
    postgres_op_store: PostgresOperationalStore,
):
    await _seed_user_with_key(
        postgres_op_store,
        user_id="u-pro-rev",
        email="pr@x.com",
        role="pro",
        status="revoked",
    )
    updated = await postgres_op_store.apply_role_quota("pro", Decimal("250.00"))
    assert updated == 0
