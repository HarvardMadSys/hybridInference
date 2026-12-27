"""Join codes against PostgreSQL: what makes one usable, and who gets the last use.

What a mock cannot show: that a use, the account and its tag are stored
together or not at all, that two sign-ups cannot both take the last use, and
that a code outlives neither its tag nor its revocation.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio

from serving.auth.join_codes import generate_join_code, hash_join_code
from serving.exceptions import JoinCodeUnavailableError
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

PREFIX = "u-jointest-"
TAG = "jointest-class"
ADMIN = f"{PREFIX}admin"


async def _cleanup(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM join_codes WHERE id LIKE 'jointest-%'")
        await conn.execute("DELETE FROM users WHERE id LIKE $1", f"{PREFIX}%")
        await conn.execute("DELETE FROM user_tags WHERE name = $1", TAG)


@pytest_asyncio.fixture
async def store():
    pool = await postgres.create_pool(min_size=1, max_size=12)
    op_store = PostgresOperationalStore(pool)
    await op_store.initialize()
    await _cleanup(pool)
    await op_store.create_user(user_id=ADMIN, email="admin@jointest.example", password_hash="x")
    await op_store.create_user_tag(TAG, {})
    try:
        yield op_store
    finally:
        await _cleanup(pool)
        await pool.close()


async def _code(store, name: str = "a", *, max_uses: int = 3, **fields):
    values = {
        "label": "CS 101",
        "tag": TAG,
        "email_domain": None,
        "expires_at": datetime.now(UTC) + timedelta(days=1),
        "created_by": ADMIN,
        **fields,
    }
    row = await store.create_join_code(
        code_id=f"jointest-{name}",
        code_hash=hash_join_code(generate_join_code()),
        max_uses=max_uses,
        **values,
    )
    return row


async def _sign_up(store, name: str, code_id: str) -> str:
    user_id = f"{PREFIX}{name}"
    await store.create_user(
        user_id=user_id,
        email=f"{name}@jointest.example",
        password_hash="x",
        join_code_id=code_id,
    )
    return user_id


async def _uses(store, code_id: str) -> int:
    return next(row["uses"] for row in await store.list_join_codes() if row["id"] == code_id)


async def test_a_use_makes_the_account_a_member_of_the_tag(store):
    code = await _code(store)

    user_id = await _sign_up(store, "one", code["id"])

    assert await _uses(store, code["id"]) == 1
    (membership,) = await store.get_user_tag_memberships(user_id)
    assert (membership["name"], membership["source"]) == (TAG, "manual")
    assert membership["assigned_by"] == ADMIN
    (account,) = await store.list_join_code_accounts(code["id"])
    assert (account["user_id"], account["email_verified"]) == (user_id, False)
    assert (await store.get_user_by_id(user_id))["role"] == "free"


async def test_only_one_of_many_racing_sign_ups_takes_the_last_use(store):
    code = await _code(store, max_uses=1)

    results = await asyncio.gather(
        *(_sign_up(store, f"racer-{i}", code["id"]) for i in range(10)), return_exceptions=True
    )

    won = [r for r in results if isinstance(r, str)]
    assert len(won) == 1
    assert all(isinstance(r, JoinCodeUnavailableError) for r in results if not isinstance(r, str))
    assert await _uses(store, code["id"]) == 1
    # The others left no account behind.
    async with store._pool.acquire() as conn:
        made = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE id LIKE $1", f"{PREFIX}racer-%"
        )
    assert made == 1


async def test_a_sign_up_that_fails_gives_its_use_back(store):
    code = await _code(store)
    await _sign_up(store, "taken", code["id"])

    with pytest.raises(asyncpg.UniqueViolationError):
        await store.create_user(
            user_id=f"{PREFIX}again",
            email="taken@jointest.example",
            password_hash="x",
            join_code_id=code["id"],
        )

    assert await _uses(store, code["id"]) == 1


async def test_deleting_an_account_gives_no_use_back(store):
    code = await _code(store)
    user_id = await _sign_up(store, "gone", code["id"])

    async with store._pool.acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id = $1", user_id)

    assert await _uses(store, code["id"]) == 1
    assert await store.list_join_code_accounts(code["id"]) == []


@pytest.mark.parametrize("end", ["revoked", "expired", "used_up", "tag_deleted"])
async def test_a_code_that_ended_takes_nobody(store, end):
    code = await _code(store, max_uses=1)
    async with store._pool.acquire() as conn:
        code_hash = await conn.fetchval(
            "SELECT code_hash FROM join_codes WHERE id = $1", code["id"]
        )
    assert await store.get_join_code(code_hash) == code

    if end == "revoked":
        row, changed = await store.revoke_join_code(code["id"], revoked_by=ADMIN)
        assert changed
        assert row["revoked_by"] == ADMIN
        # Again changes nothing, and keeps when and by whom it was.
        again, changed = await store.revoke_join_code(code["id"], revoked_by=None)
        assert not changed
        assert again == row
    elif end == "expired":
        async with store._pool.acquire() as conn:
            await conn.execute(
                "UPDATE join_codes SET expires_at = NOW() - INTERVAL '1 second' WHERE id = $1",
                code["id"],
            )
    elif end == "used_up":
        await _sign_up(store, "last", code["id"])
    else:
        assert await store.delete_user_tag(TAG)

    assert (await store.get_join_code(code_hash))["status"] == end
    with pytest.raises(JoinCodeUnavailableError):
        await _sign_up(store, "late", code["id"])
    assert await store.get_user_by_id(f"{PREFIX}late") is None
    (row,) = await store.list_join_codes()
    assert row["status"] == end


async def test_sign_ups_and_deleting_the_tag_never_deadlock(store):
    code = await _code(store, max_uses=100)

    results = await asyncio.gather(
        *(_sign_up(store, f"d-{i}", code["id"]) for i in range(5)),
        store.delete_user_tag(TAG),
        *(_sign_up(store, f"e-{i}", code["id"]) for i in range(5)),
        return_exceptions=True,
    )

    for result in results:
        assert isinstance(result, (str, bool, JoinCodeUnavailableError)), repr(result)
    # No account came through without the tag's row being there at the time.
    assert await _uses(store, code["id"]) == sum(isinstance(r, str) for r in results)


async def test_a_code_needs_a_tag_that_exists(store):
    assert await _code(store, tag="jointest-missing") is None


async def test_live_codes_are_listed_first(store):
    await _code(store, "old")
    await _code(store, "new")
    await store.revoke_join_code("jointest-new", revoked_by=None)

    assert [row["id"] for row in await store.list_join_codes()] == ["jointest-old", "jointest-new"]
    assert await store.revoke_join_code("jointest-none", revoked_by=None) is None
    assert await store.list_join_code_accounts("jointest-none") is None
