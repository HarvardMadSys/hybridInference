"""``python -m serving.auth.rotate_user_keys`` against PostgreSQL."""

from __future__ import annotations

import pytest
import pytest_asyncio

from serving.auth import rotate_user_keys as cli
from serving.config import settings as settings_module
from serving.servers.auth import decrypt_api_key, encrypt_api_key, hash_api_key
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

#: (user id, role, service account, key prefix): one account of each kind.
ACCOUNTS = [
    ("u-rot-free", "free", False, "hyi-rotfree1"),
    ("u-rot-admin", "admin", False, "hyi-rotadmn1"),
    ("u-rot-svc", "free", True, "hyi-rotsvc01"),
]
USERS = [a[0] for a in ACCOUNTS]
PREFIXES = [a[3] for a in ACCOUNTS]


async def _forget(conn) -> None:
    await conn.execute("DELETE FROM api_keys WHERE account_id = ANY($1::text[])", USERS)
    await conn.execute("DELETE FROM admin_audit_log WHERE target_user_id = ANY($1::text[])", USERS)
    await conn.execute("DELETE FROM users WHERE id = ANY($1::text[])", USERS)


@pytest_asyncio.fixture
async def database(monkeypatch, tmp_path):
    for name, value in postgres.target().app_env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("API_KEY_SECRET", "integration-rotate-secret")
    settings_module.get_settings.cache_clear()
    monkeypatch.chdir(tmp_path)  # the command must not find a .env

    pool = await postgres.create_pool(min_size=1, max_size=4)
    store = PostgresOperationalStore(pool)
    async with pool.acquire() as conn:
        await _forget(conn)
    old_keys = {}
    for user_id, role, service, prefix in ACCOUNTS:
        await store.create_user(
            user_id=user_id,
            email=f"{user_id}@example.com",
            password_hash="x",
            is_service_account=service,
        )
        old_key = prefix + "-old-secret-for-the-test"
        old_keys[prefix] = old_key
        async with pool.acquire() as conn:
            await conn.execute("UPDATE users SET role = $2 WHERE id = $1", user_id, role)
            await conn.execute(
                "INSERT INTO api_keys (key_hash, api_key_encrypted, key_prefix, user_id, "
                "account_id, status) VALUES ($1, $2, $3, $4, $4, 'active')",
                hash_api_key(old_key),
                encrypt_api_key(old_key),
                prefix,
                user_id,
            )
    try:
        yield pool, old_keys
    finally:
        async with pool.acquire() as conn:
            await _forget(conn)
        await pool.close()
        settings_module.get_settings.cache_clear()


async def _key(pool, user_id: str):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT id, key_hash, key_prefix, api_key_encrypted, status FROM api_keys "
            "WHERE account_id = $1",
            user_id,
        )


async def test_rotates_end_users_and_leaves_internal_keys(database):
    pool, old_keys = database
    before = {user_id: await _key(pool, user_id) for user_id in USERS}
    only = [arg for prefix in PREFIXES for arg in ("--only-prefix", prefix)]

    # main runs its own event loop; run it in a thread so the test's loop is free.
    import asyncio

    status = await asyncio.to_thread(cli.main, ["--apply", "--yes", *only])

    assert status == 0
    free = await _key(pool, "u-rot-free")
    assert free["id"] == before["u-rot-free"]["id"]  # same key row, new secret
    assert free["status"] == "active"
    assert free["key_hash"] != hash_api_key(old_keys["hyi-rotfree1"])
    new_key = decrypt_api_key(free["api_key_encrypted"])
    assert free["key_hash"] == hash_api_key(new_key)
    assert free["key_prefix"] == new_key[:12]

    for user_id in ("u-rot-admin", "u-rot-svc"):
        assert dict(await _key(pool, user_id)) == dict(before[user_id])

    async with pool.acquire() as conn:
        audits = await conn.fetch(
            "SELECT action, details FROM admin_audit_log WHERE target_user_id = ANY($1::text[])",
            USERS,
        )
    assert [a["action"] for a in audits] == ["regenerate_key"]


async def test_dry_run_changes_nothing(database):
    pool, _old_keys = database
    before = {user_id: dict(await _key(pool, user_id)) for user_id in USERS}
    only = [arg for prefix in PREFIXES for arg in ("--only-prefix", prefix)]

    import asyncio

    assert await asyncio.to_thread(cli.main, only) == 0
    assert {user_id: dict(await _key(pool, user_id)) for user_id in USERS} == before
