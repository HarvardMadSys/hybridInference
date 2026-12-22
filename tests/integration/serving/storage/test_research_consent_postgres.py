"""Research consent against PostgreSQL: what sign-up records, and consent given later.

What a mock cannot show: that consent given at sign-up is timed by the insert
itself (the row's ``created_at``), that recording it again keeps the first
time, and that the fresh read sees a consent the cached row does not.
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio

from serving.storage.cache import CachedOperationalStore
from serving.storage.cache_backend import InMemoryCache
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

PREFIX = "u-consent-"
PHONE = "+8613800138123"


async def _cleanup(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM projects WHERE user_id LIKE $1", f"{PREFIX}%")
        await conn.execute("DELETE FROM users WHERE id LIKE $1", f"{PREFIX}%")


@pytest_asyncio.fixture
async def store():
    pool = await postgres.create_pool(min_size=1, max_size=5)
    op_store = PostgresOperationalStore(pool)
    await op_store.initialize()
    await _cleanup(pool)
    try:
        yield op_store
    finally:
        await _cleanup(pool)
        await pool.close()


async def _sign_up(store: PostgresOperationalStore, name: str, consent):
    await store.create_user(
        user_id=f"{PREFIX}{name}",
        email=f"{name}@consent.example.edu",
        password_hash="hash",
        user_name=name,
        signup_consent=consent,
    )
    return await store.get_user_by_id(f"{PREFIX}{name}")


async def test_research_consent_at_sign_up_is_timed_with_the_account(store):
    user = await _sign_up(store, "research", "research")

    assert user["signup_consent"] == "research"
    assert user["research_consent_at"] == user["created_at"]


async def test_a_sign_up_under_the_terms_records_no_research_consent(store):
    user = await _sign_up(store, "terms", "terms")

    assert (user["signup_consent"], user["research_consent_at"]) == ("terms", None)


async def test_an_account_whose_path_records_nothing_has_no_consent(store):
    user = await _sign_up(store, "unrecorded", None)

    assert (user["signup_consent"], user["research_consent_at"]) == (None, None)


async def test_a_phone_sign_up_records_its_consent(store):
    created = await store.create_phone_user(
        user_id=f"{PREFIX}phone",
        phone=PHONE,
        user_name="Phone",
        status="active",
        signup_reason=None,
        signup_consent="research",
    )
    user = await store.get_user_by_id(f"{PREFIX}phone")

    assert created is True
    assert user["signup_consent"] == "research"
    assert user["research_consent_at"] == user["created_at"]


async def test_consent_given_later_is_recorded_once_with_its_first_time(store):
    await _sign_up(store, "later", "terms")
    user_id = f"{PREFIX}later"

    first = await store.record_research_consent(user_id)
    await asyncio.sleep(0.01)
    again = await store.record_research_consent(user_id)
    user = await store.get_user_by_id(user_id)

    assert first is not None
    assert again == first
    assert user["research_consent_at"] == first
    # What the account confirmed at sign-up is history, and stays as it was.
    assert user["signup_consent"] == "terms"
    assert await store.get_research_consent_at(user_id) == first


async def test_consent_for_an_account_that_does_not_exist_records_nothing(store):
    assert await store.record_research_consent(f"{PREFIX}missing") is None
    assert await store.get_research_consent_at(f"{PREFIX}missing") is None


async def test_the_fresh_read_sees_a_consent_the_cached_row_predates(store):
    """Another process recorded the consent: this process's cached row still says none."""
    await _sign_up(store, "cached", "terms")
    user_id = f"{PREFIX}cached"
    here = CachedOperationalStore(store, InMemoryCache())
    there = CachedOperationalStore(store, InMemoryCache())
    assert (await here.get_user_by_id(user_id))["research_consent_at"] is None

    consented_at = await there.record_research_consent(user_id)

    assert (await here.get_user_by_id(user_id))["research_consent_at"] is None
    assert await here.get_research_consent_at(user_id) == consented_at
    # The process that recorded it dropped its own cached row.
    assert (await there.get_user_by_id(user_id))["research_consent_at"] == consented_at
