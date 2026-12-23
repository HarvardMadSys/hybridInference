"""Reset and verification links are kept by the hash of their token (Postgres).

A read of ``password_reset_tokens`` or ``email_verification_tokens`` must not
yield a link that works. The store is given, and keeps, only the hash; rows an
earlier release wrote hold the token itself, and are still found by its hash
until they expire. Dead links are swept when another is issued.
"""

from __future__ import annotations

import secrets
import time
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from serving.auth.mail_links import hash_link_token, new_link_token
from serving.storage import postgres_operational
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

USER = "user_mail_link_tokens"
TABLES = ("password_reset_tokens", "email_verification_tokens")


@pytest_asyncio.fixture
async def pool():
    """A pool on the test database, with no links for the test account."""
    pool = await postgres.create_pool(min_size=1, max_size=4)

    async def clean() -> None:
        async with pool.acquire() as conn:
            for table in TABLES:
                await conn.execute(f"DELETE FROM {table} WHERE user_id = $1", USER)

    await clean()
    try:
        yield pool
    finally:
        await clean()
        await pool.close()


@pytest_asyncio.fixture
async def store(pool):
    op_store = PostgresOperationalStore(pool)
    await op_store.initialize()
    return op_store


async def _create(store, table: str, token_hash: str, **fields) -> None:
    fields.setdefault("user_id", USER)
    fields.setdefault("expires_at", datetime.now(UTC) + timedelta(hours=1))
    if table == "password_reset_tokens":
        await store.create_reset_token(token_hash=token_hash, **fields)
    else:
        await store.create_verification_token(token_hash=token_hash, **fields)


async def _get(store, table: str, token_hash: str):
    if table == "password_reset_tokens":
        return await store.get_reset_token(token_hash)
    return await store.get_verification_token(token_hash)


async def _insert_raw(pool, table: str, token: str, expires_at: datetime) -> None:
    """Write a row as a release that stored the token itself did."""
    async with pool.acquire() as conn:
        await conn.execute(
            f"INSERT INTO {table} (token, user_id, expires_at) VALUES ($1, $2, $3)",
            token,
            USER,
            expires_at,
        )


async def _stored(pool, table: str) -> list[str]:
    """What a reader of *table* finds for the test account, sorted."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(f"SELECT token FROM {table} WHERE user_id = $1", USER)
    return sorted(row["token"] for row in rows)


@pytest.mark.parametrize("table", TABLES)
async def test_a_link_is_kept_and_found_by_the_hash_of_its_token(store, pool, table):
    token_hash = new_link_token()[1]

    await _create(store, table, token_hash)

    assert await _stored(pool, table) == [token_hash]
    row = await _get(store, table, token_hash)
    assert row is not None
    assert row["user_id"] == USER
    # A row says nothing a link could be made of.
    assert "token" not in row


@pytest.mark.parametrize("table", TABLES)
async def test_a_link_stored_before_links_were_hashed_is_found_by_the_hash_of_its_token(
    store, pool, table
):
    """Mailed before the upgrade, it keeps working until it expires."""
    token = secrets.token_urlsafe(32)
    await _insert_raw(pool, table, token, datetime.now(UTC) + timedelta(hours=1))

    row = await _get(store, table, hash_link_token(token))

    assert row is not None
    assert (row["user_id"], row["used_at"]) == (USER, None)


@pytest.mark.parametrize("table", TABLES)
async def test_a_value_in_digest_form_is_never_taken_for_a_token(store, pool, table):
    """Only a row not in digest form is hashed to find it.

    Hashing a stored digest as well would find its row by the hash of the
    digest, and the digest, read from the table, would be a working link.
    """
    token_hash = hash_link_token(secrets.token_urlsafe(32))
    await _create(store, table, token_hash)

    assert await _get(store, table, hash_link_token(token_hash)) is None


async def test_a_verification_link_is_marked_used_by_the_hash_of_its_token(store, pool):
    """As it is found; a reset link is spent by ``redeem_reset_token`` instead."""
    token_hash = new_link_token()[1]
    await store.create_verification_token(
        token_hash=token_hash, user_id=USER, expires_at=datetime.now(UTC) + timedelta(hours=1)
    )
    token = secrets.token_urlsafe(32)
    await _insert_raw(
        pool, "email_verification_tokens", token, datetime.now(UTC) + timedelta(hours=1)
    )

    await store.mark_verification_used(hash_link_token(token_hash))
    assert (await store.get_verification_token(token_hash))["used_at"] is None

    for spent in (token_hash, hash_link_token(token)):
        await store.mark_verification_used(spent)
        assert (await store.get_verification_token(spent))["used_at"] is not None


async def test_a_verification_link_keeps_the_address_it_proves(store):
    token_hash = new_link_token()[1]

    await store.create_verification_token(
        token_hash=token_hash,
        user_id=USER,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
        pending_email="new-address@example.com",
    )

    assert (await store.get_verification_token(token_hash))["pending_email"] == (
        "new-address@example.com"
    )


@pytest.mark.parametrize("table", TABLES)
async def test_issuing_a_link_sweeps_the_links_dead_for_a_week(store, pool, table):
    now = datetime.now(UTC)
    long_dead = secrets.token_urlsafe(32)
    lately_dead = secrets.token_urlsafe(32)
    await _insert_raw(pool, table, long_dead, now - timedelta(days=8))
    await _insert_raw(pool, table, lately_dead, now - timedelta(days=6))

    token_hash = new_link_token()[1]
    await _create(store, table, token_hash)

    assert await _stored(pool, table) == sorted([lately_dead, token_hash])
    # A link that died lately still answers as expired, not as unknown.
    assert await _get(store, table, hash_link_token(lately_dead)) is not None


@pytest.mark.parametrize("table", TABLES)
async def test_only_a_digest_is_stored_as_a_link(store, pool, table):
    """A token passed by mistake would sit in the table as a working link."""
    token = secrets.token_urlsafe(32)

    for wrong in (token, hash_link_token(token).upper(), hash_link_token(token)[:-1], ""):
        with pytest.raises(ValueError, match="SHA-256"):
            await _create(store, table, wrong)

    assert await _stored(pool, table) == []


@pytest.mark.parametrize("table", TABLES)
async def test_rows_are_hashed_only_while_one_is_in_token_form(store, pool, table, monkeypatch):
    """Once no row an earlier release wrote is left, a link is found on the primary key.

    Hashing every row keeps a lookup off the index, so a flood of unknown
    tokens would scan the table once a request. The answer is asked once per
    interval, so a row such a release writes during a rolling deploy is found
    after at most that long.
    """
    async with pool.acquire() as conn, conn.transaction():
        # This connection alone sees the table without such rows.
        await conn.execute(f"DELETE FROM {table} WHERE octet_length(token) <> 64")
        assert await store._link_match(conn, table) == postgres_operational._LINK_TOKEN_IS

    await _insert_raw(
        pool, table, secrets.token_urlsafe(32), datetime.now(UTC) + timedelta(hours=1)
    )
    async with pool.acquire() as conn:
        # Within the interval the answer stands ...
        assert await store._link_match(conn, table) == postgres_operational._LINK_TOKEN_IS
        # ... and once it has passed the table is asked again.
        monkeypatch.setattr(postgres_operational, "_LEGACY_LINK_RECHECK_SECONDS", 0.0)
        assert await store._link_match(conn, table) == postgres_operational._LINK_TOKEN_MATCHES


@pytest.mark.parametrize("table", TABLES)
async def test_on_the_primary_key_a_link_is_still_found_by_the_hash_of_its_token(
    store, pool, table
):
    token = secrets.token_urlsafe(32)
    await _create(store, table, hash_link_token(token))
    # As a process finds the table once no row in token form is left.
    store._legacy_link_rows[table] = (time.monotonic(), False)

    assert (await _get(store, table, hash_link_token(token)))["user_id"] == USER
    # A value read from the table is still no token.
    assert await _get(store, table, hash_link_token(hash_link_token(token))) is None
