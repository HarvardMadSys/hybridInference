"""PR #1733 remediation regressions against a real PostgreSQL.

The lease itself was already covered; these tests close the gaps the November
28 review named: a legacy NULL lease in the resume path, a renewal racing a
stale takeover, a superseded worker's in-flight purge, the lock-free gap
between renewal and the LogStore transaction, and every account writer that
bypasses ``update_user_fields``. Synchronization uses row locks and events,
not sleeps as the arbiter of an outcome.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio

from serving.exceptions import HardDeleteStateChanged
from serving.storage.base import HardDeleteRecoveryMode
from serving.storage.erasure_fence import fence_account_advisory_key, fence_account_digest
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

_SECRET = postgres.FENCE_SECRET
_OLD_TOKEN = "pr1733-old-claim-token"


@pytest_asyncio.fixture
async def env():
    pool = await postgres.create_pool(min_size=4, max_size=12)
    store = PostgresOperationalStore(pool, fence_secret=_SECRET)
    log_store = PostgresLogStore(pool, fence_secret=_SECRET)

    async def seed(*, claimed: bool = True, legacy_null: bool = False) -> str:
        uid = f"pr1733-{uuid.uuid4().hex[:12]}"
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO users (id, email, status, hard_delete_pending, "
                "hard_delete_claim_token, hard_delete_claimed_at) "
                "VALUES ($1, $2, 'deleted', $3, $4, "
                "CASE WHEN $5 THEN NULL ELSE NOW() - interval '90 minutes' END)",
                uid,
                f"{uid}@example.com",
                claimed,
                _OLD_TOKEN if claimed else None,
                legacy_null,
            )
        return uid

    try:
        yield store, log_store, pool, seed
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM erasure_fence")
            await conn.execute("DELETE FROM api_logs WHERE user_id LIKE 'pr1733-%'")
            await conn.execute("DELETE FROM users WHERE id LIKE 'pr1733-%'")
        await pool.close()


async def _row(pool, uid):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT status, hard_delete_pending, hard_delete_claim_token, "
            "hard_delete_claimed_at, hard_delete_claim_recovered, preferences, "
            "avatar_data_url, email_verified FROM users WHERE id = $1",
            uid,
        )


async def test_resume_stamps_a_legacy_null_lease_then_allows_recovery(env):
    """A NULL lease from the previous release must not be unresumable forever."""
    store, _log, pool, seed = env
    uid = await seed(claimed=True, legacy_null=True)

    with pytest.raises(HardDeleteStateChanged, match="before claim leases"):
        await store.resume_user(uid)
    stamped = await _row(pool, uid)
    assert stamped["hard_delete_claimed_at"] is not None
    assert stamped["hard_delete_pending"] is True

    # The stamp committed, so recovery now runs the grace period from it.
    with pytest.raises(HardDeleteStateChanged, match="grace period"):
        await store.resume_user(uid, recover_stale_claim=True)

    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET hard_delete_claimed_at = NOW() - interval '90 minutes' WHERE id = $1",
            uid,
        )
    await store.resume_user(uid, recover_stale_claim=True)
    resumed = await _row(pool, uid)
    assert resumed["status"] == "active"
    assert resumed["hard_delete_pending"] is False
    assert resumed["hard_delete_claim_token"] is None


async def test_renewal_racing_a_stale_takeover_has_exactly_one_winner(env):
    """A renewal and a recovery under the same row lock cannot both proceed."""
    store, _log, pool, seed = env
    uid = await seed(claimed=True)
    assert (await _row(pool, uid))["hard_delete_claim_token"] == _OLD_TOKEN

    # Hold the row lock so both coroutines reach the lock together. The lock
    # release, not the scheduling delay, decides which one wins.
    async with pool.acquire() as conn:
        await conn.execute("BEGIN")
        await conn.fetchrow("SELECT id FROM users WHERE id = $1 FOR UPDATE", uid)
        renew = asyncio.create_task(store.renew_hard_delete_user_claim(uid, _OLD_TOKEN))
        takeover = asyncio.create_task(
            store.begin_hard_delete_user(
                uid, recovery_mode=HardDeleteRecoveryMode.PRE_FENCE_OPERATOR
            )
        )
        await asyncio.sleep(0.05)
        assert not renew.done() and not takeover.done()
        await conn.execute("COMMIT")

    results = await asyncio.gather(renew, takeover, return_exceptions=True)
    final = await _row(pool, uid)
    if final["hard_delete_claim_token"] == _OLD_TOKEN:
        # Renewal refreshed the lease first: takeover must have been refused.
        assert results[0] is None
        assert isinstance(results[1], HardDeleteStateChanged)
        assert final["hard_delete_claim_recovered"] is False
    else:
        # Takeover replaced the token first: the old renewal must fail closed.
        assert isinstance(results[0], HardDeleteStateChanged)
        assert results[1].token != _OLD_TOKEN
        assert final["hard_delete_claim_recovered"] is True
        with pytest.raises(HardDeleteStateChanged):
            await store.renew_hard_delete_user_claim(uid, _OLD_TOKEN)
    # If the renewal won, the old token still owns the claim and still works.
    if final["hard_delete_claim_token"] == _OLD_TOKEN:
        await store.renew_hard_delete_user_claim(uid, _OLD_TOKEN)


async def test_superseded_worker_cannot_finish_an_inflight_purge(env):
    """A recovered claim invalidates a worker already inside its final stage."""
    store, _log, pool, seed = env
    uid = await seed(claimed=True)
    fresh = await store.begin_hard_delete_user(
        uid, recovery_mode=HardDeleteRecoveryMode.PRE_FENCE_OPERATOR
    )
    assert fresh.token != _OLD_TOKEN

    with pytest.raises(HardDeleteStateChanged):
        await store.renew_hard_delete_user_claim(uid, _OLD_TOKEN)
    with pytest.raises(HardDeleteStateChanged):
        await store.hard_delete_user(
            uid,
            claim_token=_OLD_TOKEN,
            admin_id="ops",
            reason="superseded",
            email=None,
            actor=None,
        )
    still_claimed = await _row(pool, uid)
    assert still_claimed["hard_delete_pending"] is True
    assert still_claimed["hard_delete_claim_token"] == fresh.token


async def test_guard_holds_the_claim_and_fence_locks_across_the_log_stage(env):
    """The renewal-to-LogStore gap no longer admits a takeover or a resume."""
    store, _log_store, pool, seed = env
    uid = await seed(claimed=True)
    key = fence_account_digest(uid, _SECRET)
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval("SELECT pg_try_advisory_lock($1)", fence_account_advisory_key(key))
            is True
        )  # free before the guard takes it
        await conn.execute("SELECT pg_advisory_unlock($1)", fence_account_advisory_key(key))

    async with store.hard_delete_claim_guard(uid, _OLD_TOKEN, fence_secret=_SECRET) as guarded:
        assert guarded is not None
        takeover = asyncio.create_task(
            store.begin_hard_delete_user(
                uid, recovery_mode=HardDeleteRecoveryMode.PRE_FENCE_OPERATOR
            )
        )
        resume = asyncio.create_task(store.resume_user(uid, recover_stale_claim=True))
        await asyncio.sleep(0.05)
        assert not takeover.done() and not resume.done()

    await asyncio.gather(takeover, resume, return_exceptions=True)
    # The claim was checked under the row lock, so a wrong token never enters.
    with pytest.raises(HardDeleteStateChanged):
        async with store.hard_delete_claim_guard(uid, "wrong-token", fence_secret=_SECRET):
            pass  # pragma: no cover - the guard raises before the body


async def test_every_direct_account_writer_refuses_a_claimed_account(env):
    """Avatar, all preference writers, email verification and key settings."""
    store, _log, pool, seed = env
    uid = await seed(claimed=True)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET preferences = '{}'::jsonb, avatar_data_url = 'before', "
            "email_verified = FALSE WHERE id = $1",
            uid,
        )
    calls = (
        (store.set_user_avatar, (uid, "after")),
        (store.set_user_preference, (uid, "locale", "en")),
        (store.delete_user_preference, (uid, "locale")),
        (store.set_user_preference_if_newer, (uid, "locale", {"value": "en"}, datetime.now(UTC))),
        (store.mark_user_email_verified, (uid,)),
        (store.update_key, (uid,)),
    )
    for method, args in calls:
        try:
            await method(*args, **({"notes": "x"} if method.__name__ == "update_key" else {}))
        except HardDeleteStateChanged:
            continue
        pytest.fail(f"{method.__name__} wrote to a claimed account without refusing")

    before = await _row(pool, uid)
    assert before["hard_delete_pending"] is True
    assert before["hard_delete_claim_token"] == _OLD_TOKEN
    assert before["avatar_data_url"] == "before"
    assert before["email_verified"] is False
    assert before["preferences"] in ("{}", {})
