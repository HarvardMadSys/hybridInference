"""A password sign-in's session, and a password change, decided under the account's lock (Postgres).

``create_session`` given the hash a sign-in checked stores the session only
while the account still has that password, is active and does not sign in
through single sign-on only. ``set_user_password`` given ``replacing`` writes
only over the password its caller checked. Both read the account under the
lock every write of a password takes, so a write that commits while either
waits is what it finds: a check made before the lock, or a read that does not
wait for it, would find the password the write replaces.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from serving.storage.base import PasswordChangedError
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

if TYPE_CHECKING:
    from collections.abc import Awaitable

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

CHECKED = "hash-the-sign-in-checked"
REPLACED = "hash-a-reset-wrote-since"


@pytest.fixture
def accounts() -> list[str]:
    """The synthetic accounts a test made, removed with their sessions after it."""
    return []


@pytest_asyncio.fixture
async def pool(accounts):
    """Room for the call under test, the connection holding the account, and an observer."""
    pool = await postgres.create_pool(min_size=1, max_size=4)
    try:
        yield pool
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM auth_sessions WHERE user_id = ANY($1::text[])", accounts
            )
            await conn.execute(
                "DELETE FROM org_memberships WHERE user_id = ANY($1::text[])", accounts
            )
            await conn.execute("DELETE FROM orgs WHERE id LIKE 'o-pwsession-%'")
            await conn.execute("DELETE FROM users WHERE id = ANY($1::text[])", accounts)
        await pool.close()


@pytest_asyncio.fixture
async def store(pool) -> PostgresOperationalStore:
    return PostgresOperationalStore(pool)


async def _account(store: PostgresOperationalStore, accounts: list[str], **fields: Any) -> str:
    tag = uuid.uuid4().hex[:12]
    user_id = f"u-pwsession-{tag}"
    accounts.append(user_id)
    await store.create_user(
        user_id=user_id,
        email=f"pwsession-{tag}@example.test",
        password_hash=CHECKED,
        email_verified=True,
    )
    if fields:
        await store.update_user_fields(user_id, **fields)
    return user_id


def _sign_in(
    store: PostgresOperationalStore, user_id: str, password_hash: str | None = CHECKED
) -> Awaitable[bool]:
    sid = uuid.uuid4().hex
    return store.create_session(
        session_id=f"as-{sid}",
        user_id=user_id,
        refresh_token_hash=f"refresh-{sid}",
        jti=f"jti-{sid}",
        sid=f"sid-{sid}",
        expires_at=datetime.now(UTC) + timedelta(days=30),
        password_hash=password_hash,
    )


async def _sessions(pool: Any, user_id: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT count(*) FROM auth_sessions WHERE user_id = $1", user_id)


async def _password(pool: Any, user_id: str) -> str | None:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT password_hash FROM users WHERE id = $1", user_id)


async def _while_a_write_holds_the_account(pool: Any, user_id: str, write: str, call) -> Any:
    """Run *call* while another transaction holds the account and makes *write*.

    The other transaction takes the lock a password write takes, makes *write*,
    and commits only once *call* is waiting for that lock: what *call* decides,
    it decides on the committed write. The waiter is seen from a third
    connection, outside any transaction (``pg_stat_activity`` answers a
    transaction from its first snapshot).
    """
    async with pool.acquire() as holder, pool.acquire() as observer:
        transaction = holder.transaction()
        await transaction.start()
        await holder.execute("SELECT 1 FROM users WHERE id = $1 FOR UPDATE", user_id)
        await holder.execute(write, user_id)
        task = asyncio.create_task(call())
        try:
            async with asyncio.timeout(15):
                while not await observer.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND query LIKE '%FROM users WHERE id = $1 FOR UPDATE')"
                ):
                    assert not task.done(), "the call did not wait for the account's lock"
                    await asyncio.sleep(0.02)
        except BaseException:
            task.cancel()
            await transaction.rollback()
            await asyncio.gather(task, return_exceptions=True)
            raise
        await transaction.commit()
        return await asyncio.gather(task, return_exceptions=True)


async def test_a_session_is_stored_while_the_account_has_the_password_checked(
    store, pool, accounts
):
    user_id = await _account(store, accounts)

    assert await _sign_in(store, user_id) is True

    assert await _sessions(pool, user_id) == 1


async def test_no_session_is_stored_once_the_password_was_replaced(store, pool, accounts):
    user_id = await _account(store, accounts)
    await store.update_user_fields(user_id, password_hash=REPLACED)

    assert await _sign_in(store, user_id) is False

    assert await _sessions(pool, user_id) == 0


@pytest.mark.parametrize("status", ["suspended", "pending_approval", "deleted"])
async def test_no_session_is_stored_for_an_account_that_is_not_active(
    store, pool, accounts, status
):
    user_id = await _account(store, accounts, status=status)

    assert await _sign_in(store, user_id) is False

    assert await _sessions(pool, user_id) == 0


async def test_no_session_is_stored_for_an_account_that_does_not_exist(store, pool):
    assert await _sign_in(store, "u-pwsession-nobody") is False

    assert await _sessions(pool, "u-pwsession-nobody") == 0


async def test_no_session_is_stored_for_a_member_that_signs_in_through_sso_only(
    store, pool, accounts
):
    """A member keeps no way in by password, whatever its row still holds."""
    user_id = await _account(store, accounts)
    organization_id = f"o-pwsession-{uuid.uuid4().hex[:8]}"
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO orgs (id, name) VALUES ($1, $2)", organization_id, organization_id
        )
        await conn.execute(
            "INSERT INTO org_memberships (user_id, organization_id) VALUES ($1, $2)",
            user_id,
            organization_id,
        )

    assert await _sign_in(store, user_id) is False

    assert await _sessions(pool, user_id) == 0


async def test_without_a_password_the_session_is_stored_as_asked(store, pool):
    """Single sign-on and first-run setup check no password: nothing to compare."""
    assert await _sign_in(store, "u-pwsession-sso", password_hash=None) is True

    assert await _sessions(pool, "u-pwsession-sso") == 1
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM auth_sessions WHERE user_id = 'u-pwsession-sso'")


async def test_a_sign_in_waiting_for_a_password_write_finds_it(store, pool, accounts):
    user_id = await _account(store, accounts)

    [stored] = await _while_a_write_holds_the_account(
        pool,
        user_id,
        f"UPDATE users SET password_hash = '{REPLACED}' WHERE id = $1",
        lambda: _sign_in(store, user_id),
    )

    assert stored is False
    assert await _sessions(pool, user_id) == 0


async def test_a_sign_in_waiting_for_another_write_is_not_refused_for_it(store, pool, accounts):
    """Only the password is compared: a rename or a sign-in time in between refuses nothing."""
    user_id = await _account(store, accounts)

    [stored] = await _while_a_write_holds_the_account(
        pool,
        user_id,
        "UPDATE users SET user_name = 'Renamed', last_login_at = NOW() WHERE id = $1",
        lambda: _sign_in(store, user_id),
    )

    assert stored is True
    assert await _sessions(pool, user_id) == 1


async def test_a_change_writes_over_the_password_it_checked(store, pool, accounts):
    user_id = await _account(store, accounts)

    assert await store.set_user_password(user_id, "hash-new", replacing=CHECKED) is True

    assert await _password(pool, user_id) == "hash-new"


async def test_a_change_does_not_write_over_a_password_replaced_since(store, pool, accounts):
    user_id = await _account(store, accounts)
    await store.update_user_fields(user_id, password_hash=REPLACED)

    with pytest.raises(PasswordChangedError):
        await store.set_user_password(user_id, "hash-new", replacing=CHECKED)

    assert await _password(pool, user_id) == REPLACED


async def test_a_change_waiting_for_a_reset_does_not_undo_it(store, pool, accounts):
    user_id = await _account(store, accounts)

    [outcome] = await _while_a_write_holds_the_account(
        pool,
        user_id,
        f"UPDATE users SET password_hash = '{REPLACED}' WHERE id = $1",
        lambda: store.set_user_password(user_id, "hash-new", replacing=CHECKED),
    )

    assert isinstance(outcome, PasswordChangedError)
    assert await _password(pool, user_id) == REPLACED


async def test_a_password_written_without_a_check_is_written_as_before(store, pool, accounts):
    """The operator's reset command checks no password: it writes whatever the account has."""
    user_id = await _account(store, accounts)
    await store.update_user_fields(user_id, password_hash=REPLACED)

    assert await store.set_user_password(user_id, "hash-new") is True

    assert await _password(pool, user_id) == "hash-new"
