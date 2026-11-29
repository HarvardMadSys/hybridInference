"""Integration tests for ``query_users_at_daily_quota`` against real Postgres.

The predicate here is the quota gate's own — ``spend + estimate > cap`` — so
what matters is the boundary: a user the gate has started refusing must appear,
and a user with one more request left must not. That is a question about SQL
semantics (numeric vs float, the day key's TEXT comparison, the key join), so
it is asked of a real database rather than a mock.

Marked ``dbtest``: excluded from the default ``make test`` suite, run locally
with ``pytest -m dbtest tests/integration/``. CI runs it against PostgreSQL in
the dedicated ``db`` test shard.

Three behaviours have no other cover anywhere in the
suite. The unit tests in ``tests/unit/serving/storage/test_users_at_daily_quota.py``
mock asyncpg, so they can only check the shape of the SQL string, never what it
selects. These are the cases that only a real database can decide, and only
this file asks:

1. **An expired key is excluded** — ``test_expired_key_is_excluded``. Exercises
   ``k.expires_at > NOW()``, which no mock evaluates.
2. **A revoked key (and a suspended user) is excluded** —
   ``test_suspended_user_and_revoked_key_are_excluded``. Exercises the
   ``status = 'active'`` filters on both sides of the join.
3. **A NULL quota falls back to the enforcer's default of 1000** —
   ``test_null_quota_falls_back_to_the_enforcers_default``. Exercises
   ``COALESCE(k.quota_daily_cost_usd, $2)`` against a real pre-migration row.

If any of those three regressed, the default suite would stay green.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio

from serving import quota
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


_USER_PREFIX = "u-quota-"


@pytest_asyncio.fixture
async def postgres_op_store():
    """A bare PostgresOperationalStore on the test database.

    Same shape as ``tests/integration/serving/storage/test_postgres_role_quota.py`` —
    no cache wrapper, so seeded rows are visible to assertions immediately.
    """
    pool = await postgres.create_pool(min_size=1, max_size=5)

    store = PostgresOperationalStore(pool)
    await store.initialize()

    async def _wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute(f"DELETE FROM user_daily_cost WHERE user_id LIKE '{_USER_PREFIX}%'")
            await conn.execute(f"DELETE FROM api_keys WHERE user_id LIKE '{_USER_PREFIX}%'")
            await conn.execute(f"DELETE FROM users WHERE id LIKE '{_USER_PREFIX}%'")

    await _wipe()
    try:
        yield store
    finally:
        await _wipe()
        await pool.close()


async def _seed(
    store: PostgresOperationalStore,
    *,
    suffix: str,
    role: str = "pro",
    cap: Decimal,
    spend: Decimal,
    day: str | None = None,
    user_status: str = "active",
    key_status: str = "active",
    key_expires_at: datetime | None = None,
) -> str:
    """Create a user, their single active key, and today's cost counter row."""
    user_id = f"{_USER_PREFIX}{suffix}"
    await store.create_user(user_id=user_id, email=f"{suffix}@example.com", password_hash="x")
    # create_user always inserts role='free'; update to the desired role.
    if role != "free":
        await store.update_user_fields(user_id, role=role)
    await store.create_key(
        key_hash=f"hash-{user_id}",
        key_prefix=f"sk-{suffix}",
        user_id=user_id,
        account_id=user_id,
        quota_daily_cost_usd=cap,
        expires_at=key_expires_at,
    )
    # Status last on both rows: update_key refuses to touch a revoked row, so a
    # revoked key cannot be edited afterwards.
    if key_status != "active":
        await store.update_key(user_id, status=key_status)
    if user_status != "active":
        await store.update_user_fields(user_id, status=user_status)
    await store.increment_user_cost(user_id, float(spend), day=day)
    return user_id


def _ids(rows) -> list[str]:
    return [row[0] for row in rows]


async def test_user_the_gate_refuses_is_reported(postgres_op_store):
    """A fully consumed 20.00 cap is reported as already refused."""
    at_cap = await _seed(
        postgres_op_store, suffix="atcap", role="free", cap=Decimal("20.00"), spend=Decimal("20.00")
    )

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert _ids(rows) == [at_cap]
    _, role, spend, cap = rows[0]
    assert role == "free"
    assert spend == pytest.approx(20.00)
    assert cap == pytest.approx(20.00)
    # Belt and braces: the row is here for exactly the reason the gate would
    # refuse this account's next request.
    refusal = quota.first_refusal(account_quota_usd=cap, account_spent_usd=spend)
    assert refusal is not None
    assert (refusal.scope, refusal.window) == ("account", "day")


async def test_user_with_one_request_left_is_not_reported(postgres_op_store):
    """One estimate's worth of headroom is still headroom."""
    await _seed(
        postgres_op_store, suffix="under", role="free", cap=Decimal("20.00"), spend=Decimal("19.98")
    )

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert rows == []


async def test_overshoot_past_the_cap_is_reported(postgres_op_store):
    """A last request that cost more than the estimate leaves spend over cap."""
    over = await _seed(
        postgres_op_store, suffix="over", cap=Decimal("80.00"), spend=Decimal("80.18")
    )

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert _ids(rows) == [over]


async def test_caps_differ_within_one_role(postgres_op_store):
    """Why per-role thresholds cannot work, stated as a test.

    Both users are ``pro``. One is finished at 40, the other has 39 dollars
    left at the same spend. No single per-role number separates them.
    """
    capped = await _seed(
        postgres_op_store, suffix="pro40", cap=Decimal("40.00"), spend=Decimal("40.00")
    )
    await _seed(postgres_op_store, suffix="pro80", cap=Decimal("80.00"), spend=Decimal("40.00"))

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert _ids(rows) == [capped]


async def test_ordered_by_overage_not_by_spend(postgres_op_store):
    """The biggest spender is usually just the biggest allowance."""
    small = await _seed(
        postgres_op_store, suffix="small", role="free", cap=Decimal("20.00"), spend=Decimal("25.00")
    )  # $5 over
    large = await _seed(
        postgres_op_store, suffix="large", cap=Decimal("200.00"), spend=Decimal("201.00")
    )  # $1 over, but four times the spend

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert _ids(rows) == [small, large]


async def test_yesterdays_spend_is_not_todays(postgres_op_store):
    """The counter is keyed by TEXT day; only today's row counts."""
    yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    await _seed(
        postgres_op_store,
        suffix="yday",
        cap=Decimal("80.00"),
        spend=Decimal("80.00"),
        day=yesterday,
    )

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert rows == []


async def test_suspended_user_and_revoked_key_are_excluded(postgres_op_store):
    """Both are excluded because the enforcer resolves no cap for them.

    ``UserCostOverrunJob`` compensates for an already-reported user: when one
    leaves the result set it re-checks them with ``get_quota_context_for_user``,
    gets the same empty answer this exclusion produces, and holds the incident
    open rather than letting the stale sweep post a false "Recovered". (A user
    who leaves because their cap was *raised* still resolves there, and is
    allowed to close.)
    """
    await _seed(
        postgres_op_store,
        suffix="susp",
        cap=Decimal("80.00"),
        spend=Decimal("80.00"),
        user_status="suspended",
    )
    await _seed(
        postgres_op_store,
        suffix="revk",
        cap=Decimal("80.00"),
        spend=Decimal("80.00"),
        key_status="revoked",
    )

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert rows == []


async def test_expired_key_is_excluded(postgres_op_store):
    await _seed(
        postgres_op_store,
        suffix="expd",
        cap=Decimal("80.00"),
        spend=Decimal("80.00"),
        key_expires_at=datetime.now(UTC) - timedelta(hours=1),
    )

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert rows == []


async def test_null_quota_falls_back_to_the_enforcers_default(postgres_op_store):
    """A pre-migration row with no cap means the same 1000 the gate assumes."""
    await _seed(postgres_op_store, suffix="nullq", cap=Decimal("80.00"), spend=Decimal("999.00"))
    # Clear the column the way an old row would have it.
    async with postgres_op_store._pool.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET quota_daily_cost_usd = NULL WHERE user_id = $1",
            f"{_USER_PREFIX}nullq",
        )

    rows = await postgres_op_store.query_users_at_daily_quota()

    assert rows == []  # 999 + estimate is still under the 1000 default

    async with postgres_op_store._pool.acquire() as conn:
        await conn.execute(
            "UPDATE user_daily_cost SET cost_usd = $2 WHERE user_id = $1",
            f"{_USER_PREFIX}nullq",
            Decimal("1000.00"),
        )

    rows = await postgres_op_store.query_users_at_daily_quota()
    assert _ids(rows) == [f"{_USER_PREFIX}nullq"]
    assert rows[0][3] == pytest.approx(quota.DEFAULT_DAILY_QUOTA_USD)


async def test_limit_truncates_to_the_largest_overages(postgres_op_store):
    await _seed(
        postgres_op_store, suffix="t1", role="free", cap=Decimal("20.00"), spend=Decimal("30.00")
    )
    await _seed(
        postgres_op_store, suffix="t2", role="free", cap=Decimal("20.00"), spend=Decimal("25.00")
    )
    await _seed(
        postgres_op_store, suffix="t3", role="free", cap=Decimal("20.00"), spend=Decimal("21.00")
    )

    rows = await postgres_op_store.query_users_at_daily_quota(limit=2)

    assert _ids(rows) == [f"{_USER_PREFIX}t1", f"{_USER_PREFIX}t2"]
