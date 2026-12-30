"""Integration tests for application accounts (Postgres).

The unit tests use a fake store that binds a handle once because it was written
to. What keeps two first requests for one handle from making two accounts, an
application within its hourly accounts, and a revoke to the keys it means, is
Postgres, and only a real database can show that.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio

from serving.exceptions import ApplicationAccountLimitReachedError
from serving.storage.postgres_operational import PostgresOperationalStore
from serving.utils.application_accounts import handle_hash, new_login_name
from serving.utils.key_authorization import application_key_metadata
from serving.utils.phone_auth import phone_identity_unverified
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

APP = "agents.store-test.example.org"
OTHER_APP = "other.store-test.example.org"
HANDLE = handle_hash("h" * 43)
OTHER_HANDLE = handle_hash("k" * 43)


@pytest_asyncio.fixture
async def store():
    """A PostgresOperationalStore with no account made for the test applications."""
    pool = await postgres.create_pool(min_size=2, max_size=12)
    store = PostgresOperationalStore(pool)
    await store.initialize()

    async def clean() -> None:
        async with pool.acquire() as conn:
            made = await conn.fetch(
                "SELECT user_id FROM application_accounts WHERE application = ANY($1::text[])",
                [APP, OTHER_APP],
            )
            ids = [row["user_id"] for row in made]
            await conn.execute("DELETE FROM api_keys WHERE user_id = ANY($1::text[])", ids)
            await conn.execute("DELETE FROM users WHERE id = ANY($1::text[])", ids)

    await clean()
    try:
        yield store
    finally:
        await clean()
        await pool.close()


def _new_id() -> str:
    return f"user-app-{uuid.uuid4().hex[:16]}"


async def _make(
    store: PostgresOperationalStore,
    digest: str = HANDLE,
    *,
    application: str = APP,
    per_hour: int = 60,
    user_id: str | None = None,
) -> tuple[str, bool]:
    return await store.create_application_account(
        application=application,
        handle_hash=digest,
        user_id=user_id or _new_id(),
        login_name=new_login_name(),
        user_name=application,
        per_hour=per_hour,
    )


async def _key(
    store: PostgresOperationalStore, user_id: str, metadata: dict[str, str] | None
) -> int:
    """An active key on the account, as issue_account_key leaves one."""
    async with store._pool.acquire() as conn:
        return await conn.fetchval(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, metadata) "
            "VALUES ($1, $4, $2, $2, $3::jsonb) RETURNING id",
            f"hash-{uuid.uuid4().hex}",
            user_id,
            json.dumps(metadata) if metadata is not None else None,
            f"hyi-{uuid.uuid4().hex[:8]}",
        )


async def _revoke(store: PostgresOperationalStore, user_id: str, key_id: int) -> bool:
    """Revoke the key as its owner does; whether that disconnected an application."""
    async with store._pool.acquire() as conn:
        prefix = await conn.fetchval("SELECT key_prefix FROM api_keys WHERE id = $1", key_id)
    result = await store.delete_account_key(user_id, prefix, new_key_daily_quota_usd=Decimal(5))
    assert result.status == "revoked"
    return result.disconnected_application


async def test_a_made_account_is_active_and_nobody_signs_in_to_it(store) -> None:
    user_id, made = await _make(store)

    assert made is True
    async with store._pool.acquire() as conn:
        user = await conn.fetchrow("SELECT * FROM users WHERE id = $1", user_id)
        projects = await conn.fetchval("SELECT COUNT(*) FROM projects WHERE user_id = $1", user_id)
        bound = await conn.fetchrow(
            "SELECT application, handle_hash FROM application_accounts WHERE user_id = $1",
            user_id,
        )
    assert (user["status"], user["role"]) == ("active", "free")
    assert (user["email"], user["password_hash"], user["phone"]) == (None, None, None)
    assert user["email_verified"] is False
    assert user["is_service_account"] is False
    assert user["login_name"].startswith("app-")
    assert user["user_name"] == APP
    # It confirmed nothing here, so a research export leaves it out.
    assert user["signup_consent"] == "none"
    assert user["research_consent_at"] is None
    assert projects == 1
    assert dict(bound) == {"application": APP, "handle_hash": HANDLE}
    assert await store.application_account_user(application=APP, handle_hash=HANDLE) == user_id
    # A binding is the application's own: the same handle elsewhere is nobody.
    assert await store.application_account_user(application=OTHER_APP, handle_hash=HANDLE) is None


async def test_a_key_on_a_made_account_authenticates(store) -> None:
    """Its login name is what keeps the key from looking like an unproven phone's."""
    user_id, _ = await _make(store)
    key_id = await _key(store, user_id, application_key_metadata(APP))
    async with store._pool.acquire() as conn:
        key_hash = await conn.fetchval("SELECT key_hash FROM api_keys WHERE id = $1", key_id)

    row = await store.get_auth_context_lightweight(key_hash)

    assert row is not None
    assert row["login_name"].startswith("app-")
    assert phone_identity_unverified(dict(row)) is False


async def test_a_bound_handle_comes_back_to_its_account(store) -> None:
    first, made = await _make(store)
    again, made_again = await _make(store)

    assert (made, made_again) == (True, False)
    assert again == first
    async with store._pool.acquire() as conn:
        count = await conn.fetchval(
            "SELECT COUNT(*) FROM application_accounts WHERE application = $1", APP
        )
    assert count == 1


async def test_concurrent_first_requests_for_one_handle_make_one_account(store) -> None:
    ids = [_new_id() for _ in range(8)]

    results = await asyncio.gather(*(_make(store, user_id=user_id) for user_id in ids))

    assert len({user_id for user_id, _ in results}) == 1
    assert sum(made for _, made in results) == 1
    async with store._pool.acquire() as conn:
        users = await conn.fetchval("SELECT COUNT(*) FROM users WHERE id = ANY($1::text[])", ids)
    assert users == 1, "the requests that found the binding inserted nobody"


async def test_an_application_makes_at_most_its_hourly_accounts(store) -> None:
    await _make(store, HANDLE, per_hour=1)

    with pytest.raises(ApplicationAccountLimitReachedError):
        await _make(store, OTHER_HANDLE, per_hour=1)
    with pytest.raises(ApplicationAccountLimitReachedError):
        await _make(store, OTHER_HANDLE, application=APP, per_hour=0)

    # The limit is each application's own, and a made account is still found.
    _, made = await _make(store, OTHER_HANDLE, application=OTHER_APP, per_hour=1)
    assert made is True
    first = await store.application_account_user(application=APP, handle_hash=HANDLE)
    assert first is not None
    assert await _make(store, HANDLE, per_hour=0) == (first, False)


async def test_concurrent_requests_stay_within_the_hourly_limit(store) -> None:
    digests = [handle_hash(f"{n:02d}" * 20) for n in range(6)]

    results = await asyncio.gather(
        *(_make(store, digest, per_hour=3) for digest in digests), return_exceptions=True
    )

    made = [result for result in results if isinstance(result, tuple)]
    refused = [result for result in results if isinstance(result, Exception)]
    assert len(made) == 3
    assert len(refused) == 3
    assert all(isinstance(error, ApplicationAccountLimitReachedError) for error in refused)


async def test_a_binding_leaves_with_its_account(store) -> None:
    user_id, _ = await _make(store)
    async with store._pool.acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id = $1", user_id)

    assert await store.application_account_user(application=APP, handle_hash=HANDLE) is None
    again, made = await _make(store)
    assert made is True
    assert again != user_id


async def test_only_the_applications_older_keys_are_revoked(store) -> None:
    user_id, _ = await _make(store)
    older = await _key(store, user_id, application_key_metadata(APP))
    other_app = await _key(store, user_id, application_key_metadata(OTHER_APP))
    by_hand = await _key(store, user_id, None)
    newest = await _key(store, user_id, application_key_metadata(APP))
    later = await _key(store, user_id, application_key_metadata(APP))

    revoked = await store.revoke_older_application_keys(
        user_id=user_id, application=APP, newer_than=newest
    )

    assert revoked == 1
    async with store._pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, status, revoked_at FROM api_keys WHERE user_id = $1", user_id
        )
    status = {row["id"]: row["status"] for row in rows}
    assert status == {
        older: "revoked",
        other_app: "active",
        by_hand: "active",
        newest: "active",
        # A key made after this one belongs to a later request, which revokes in turn.
        later: "active",
    }
    assert all((row["revoked_at"] is not None) == (row["id"] == older) for row in rows)
    assert (
        await store.revoke_older_application_keys(
            user_id=user_id, application=APP, newer_than=newest
        )
        == 0
    )


async def test_a_link_comes_before_the_account_made_and_moves(store) -> None:
    made, _ = await _make(store, HANDLE)
    owned, _ = await _make(store, OTHER_HANDLE, application=OTHER_APP)

    async def link(application: str, digest: str) -> str | None:
        return await store.link_application_account(
            application=application, handle_hash=digest, user_id=owned
        )

    async def user(application: str, digest: str) -> str | None:
        return await store.application_account_user(application=application, handle_hash=digest)

    assert await link(APP, HANDLE) == made
    assert await user(APP, HANDLE) == owned
    assert await _make(store, HANDLE) == (owned, False)
    # An account can be linked to several applications, by one handle in each.
    assert await link(OTHER_APP, HANDLE) is None
    assert await link(APP, OTHER_HANDLE) is None
    assert await user(APP, OTHER_HANDLE) == owned
    assert await user(OTHER_APP, HANDLE) == owned
    assert await user(APP, HANDLE) == made
    # The link leaves with the account.
    async with store._pool.acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id = $1", owned)
    assert await user(APP, OTHER_HANDLE) is None


async def test_an_account_made_for_one_handle_and_linked_by_another_has_one(store) -> None:
    """Both handles would else get keys on it, each request revoking the other's."""
    made, _ = await _make(store, HANDLE)

    await store.link_application_account(application=APP, handle_hash=OTHER_HANDLE, user_id=made)

    assert await store.application_account_user(application=APP, handle_hash=OTHER_HANDLE) == made
    assert await store.application_account_user(application=APP, handle_hash=HANDLE) is None
    again, made_again = await _make(store, HANDLE)
    assert made_again is True
    assert again != made


async def test_an_unlinked_handle_stands_for_the_account_made_for_it(store) -> None:
    made, _ = await _make(store, HANDLE)
    owned, _ = await _make(store, OTHER_HANDLE, application=OTHER_APP)
    await store.link_application_account(application=APP, handle_hash=HANDLE, user_id=owned)

    await store.unlink_application_account(application=APP, handle_hash=HANDLE)

    assert await store.application_account_user(application=APP, handle_hash=HANDLE) == made


async def test_revoking_an_applications_key_disconnects_it(store) -> None:
    made, _ = await _make(store, HANDLE)
    await store.link_application_account(application=OTHER_APP, handle_hash=HANDLE, user_id=made)
    mine = await _key(store, made, None)
    theirs = await _key(store, made, application_key_metadata(APP))

    other = await _key(store, made, application_key_metadata(APP))

    async def disconnect(key_id: int) -> bool:
        return await _revoke(store, made, key_id)

    assert await disconnect(mine) is False
    assert await store.application_account_user(application=APP, handle_hash=HANDLE) == made
    assert await disconnect(theirs) is True
    assert await store.application_account_user(application=APP, handle_hash=HANDLE) is None
    # Nor does a key it was given meanwhile outlive the binding.
    async with store._pool.acquire() as conn:
        assert await conn.fetchval("SELECT status FROM api_keys WHERE id = $1", other) == "revoked"
    # Another application's binding is its own.
    assert await store.application_account_user(application=OTHER_APP, handle_hash=HANDLE) == made


async def test_revoking_a_key_gives_no_account_of_the_hour_back(store) -> None:
    """A user could otherwise open, disconnect and be made another account without end."""
    made, _ = await _make(store, HANDLE, per_hour=1)
    key = await _key(store, made, application_key_metadata(APP))
    assert await _revoke(store, made, key) is True

    with pytest.raises(ApplicationAccountLimitReachedError):
        await _make(store, HANDLE, per_hour=1)

    # It is disconnected once: a later key for the application ends nothing more.
    again = await _key(store, made, application_key_metadata(APP))
    assert await _revoke(store, made, again) is False
    # With room in the hour, the handle gets another account.
    another, created = await _make(store, HANDLE, per_hour=2)
    assert created and another != made


async def test_concurrent_links_leave_one_binding(store) -> None:
    user_id, _ = await _make(store, HANDLE)
    digests = [handle_hash(f"{n:02d}" * 20) for n in range(6)]

    await asyncio.gather(
        *(
            store.link_application_account(application=APP, handle_hash=digest, user_id=user_id)
            for digest in digests
        )
    )

    async with store._pool.acquire() as conn:
        bound = await conn.fetchval(
            "SELECT COUNT(*) FROM application_account_links WHERE user_id = $1", user_id
        )
    assert bound == 1


async def test_an_account_is_unopened_until_someone_can_sign_in_to_it(store) -> None:
    async def unopened(digest: str = HANDLE) -> str | None:
        return await store.unopened_application_account(application=APP, handle_hash=digest)

    assert await unopened() is None
    made, _ = await _make(store, HANDLE)
    other, _ = await _make(store, OTHER_HANDLE)
    assert await unopened() == made
    # A password alone does not close it: nobody could reset it without an email.
    assert await store.set_user_password(made, "hash")
    assert await unopened() == made
    async with store._pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET email = $2 WHERE id = $1", made, f"{made}@example.test"
        )
    assert await unopened() is None
    await store.link_application_account(application=APP, handle_hash=OTHER_HANDLE, user_id=made)
    assert other
    assert await unopened(OTHER_HANDLE) is None


async def test_an_opening_link_is_spent_only_while_the_account_is_unopened(store) -> None:
    made, _ = await _make(store, HANDLE)

    async def redeem(number: int) -> str:
        digest = f"{number:064x}"
        await store.create_reset_token(
            token_hash=digest, user_id=made, expires_at=datetime.now(UTC) + timedelta(minutes=5)
        )
        return (await store.redeem_reset_token(digest, password_hash="h", unopened=True)).outcome

    assert await redeem(1) == "reset"
    async with store._pool.acquire() as conn:
        await conn.execute("UPDATE users SET phone = '+15550100' WHERE id = $1", made)
    assert await redeem(2) == "invalid"
