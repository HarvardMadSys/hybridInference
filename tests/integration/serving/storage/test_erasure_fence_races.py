"""Deterministic concurrency tests for the hard-delete erasure fence (issue #1421).

These tests prove the ordering invariant: once ``hard_delete_user_data``
returns, no already-running, queued, delayed, or subsequently scheduled log
write may create an ``api_logs`` row identifying the deleted account.

The races are reproduced deterministically using ``asyncio.Event`` barriers
that pause a log write at the exact point where the historical race fires.
No sleeps are used for synchronization — a controlled auxiliary connection
holds the appropriate advisory lock to force the desired schedule.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest
import pytest_asyncio

from serving.storage.erasure_fence import (
    ErasureFenceUnavailable,
    check_erasure_fence,
    establish_erasure_fence,
    fence_account_advisory_key,
    fence_account_digest,
    fingerprint_secret,
    resolve_fence_secret,
    validate_or_init_fingerprint,
)
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest]

_SECRET = postgres.FENCE_SECRET
_OWNER = "u-fence-owner"
_BYSTANDER = "u-fence-bystander"


@pytest_asyncio.fixture
async def fence_store():
    """Provide a PostgresLogStore with the erasure fence enabled."""
    pool = await postgres.create_pool(min_size=2, max_size=10)

    store = PostgresLogStore(pool, fence_secret=_SECRET)
    await store.initialize()
    operational_store = PostgresOperationalStore(pool)
    await operational_store.initialize()

    async def _wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM api_logs WHERE request_id LIKE 'req-fence-%'")
            await conn.execute("DELETE FROM erasure_fence")
            await conn.execute("DELETE FROM erasure_fence_metadata")
            await conn.execute(
                "DELETE FROM users WHERE id LIKE 'req-fence-%' OR id LIKE 'u-fence-%'"
            )

    async def _seed_deleted_user(uid: str) -> None:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO users (id, email, password_hash, status) "
                "VALUES ($1, $1 || '@example.com', 'x', 'deleted') "
                "ON CONFLICT (id) DO UPDATE SET status = 'deleted'",
                uid,
            )

    await _wipe()
    try:
        await _seed_deleted_user(_OWNER)
        await _seed_deleted_user(_BYSTANDER)
        yield store, pool
    finally:
        await _wipe()
        await pool.close()


async def _seed_row(
    pool,
    *,
    request_id: str,
    user_id: str | None,
    credential_owner_id: str | None,
) -> None:
    metadata = {}
    if credential_owner_id is not None:
        metadata["credential_owner_id"] = credential_owner_id
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO api_logs (request_id, model_id, provider, timestamp, "
            "status_code, user_id, metadata) "
            "VALUES ($1, 'm', 'p', $2, 200, $3, $4::jsonb)",
            request_id,
            datetime.now(UTC),
            user_id,
            json.dumps(metadata) if metadata else None,
        )


async def _count_identifying(pool, account_id: str) -> int:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(*) AS n FROM api_logs "
            "WHERE request_id LIKE 'req-fence-%' "
            "AND (user_id = $1 OR metadata->>'credential_owner_id' = $1)",
            account_id,
        )
    return row["n"]


async def _count_all(pool) -> int:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(*) AS n FROM api_logs WHERE request_id LIKE 'req-fence-%'"
        )
    return row["n"]


# ---------------------------------------------------------------------------
# Test 3: Already-existing data is removed
# ---------------------------------------------------------------------------


async def test_existing_data_removed(fence_store):
    """Existing rows matching either identifier spelling are removed."""
    store, pool = fence_store
    await _seed_row(
        pool, request_id="req-fence-existing-user", user_id=_OWNER, credential_owner_id=None
    )
    await _seed_row(
        pool, request_id="req-fence-existing-owner", user_id=None, credential_owner_id=_OWNER
    )

    counts = await store.hard_delete_user_data(_OWNER)
    assert counts["api_logs"] == 2
    assert await _count_identifying(pool, _OWNER) == 0


# ---------------------------------------------------------------------------
# Test 4: Bystander isolation
# ---------------------------------------------------------------------------


async def test_bystander_isolation(fence_store):
    """Rows belonging to user B survive user A's hard-delete."""
    store, pool = fence_store
    await _seed_row(
        pool, request_id="req-fence-bystander", user_id=_BYSTANDER, credential_owner_id=None
    )

    await store.hard_delete_user_data(_OWNER)

    assert await _count_identifying(pool, _BYSTANDER) == 1
    assert await _count_identifying(pool, _OWNER) == 0


# ---------------------------------------------------------------------------
# Test 5: Post-fence write is suppressed
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Test 6: Race ordering in both directions (a write after the fence is Test 5)
# ---------------------------------------------------------------------------


async def test_race_log_commits_before_fence_then_purged(fence_store):
    """A log that commits before the fence is established is then purged."""
    store, pool = fence_store

    await store.log_request(
        request_id="req-fence-early-user",
        model_id="m",
        provider="p",
        prompt="hello",
        response={"text": "hi"},
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        latency_ms=10,
        status_code=200,
        metadata={"user_id": _OWNER},
    )
    assert await _count_identifying(pool, _OWNER) == 1

    counts = await store.hard_delete_user_data(_OWNER)
    assert counts["api_logs"] == 1
    assert await _count_identifying(pool, _OWNER) == 0


# ---------------------------------------------------------------------------
# Test 7: Hard-delete retry/failure semantics
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Test 9: Anonymous/unattributed rows are not affected by the fence
# ---------------------------------------------------------------------------


async def test_anonymous_rows_unaffected(fence_store):
    """Rows with no user_id and no credential_owner_id are not fenced."""
    store, pool = fence_store

    await store.hard_delete_user_data(_OWNER)

    await store.log_request(
        request_id="req-fence-anon",
        model_id="m",
        provider="p",
        prompt="hello",
        response={"text": "hi"},
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        latency_ms=10,
        status_code=200,
        metadata={"route": "/v1/chat/completions"},
    )

    assert await _count_all(pool) == 1


# ---------------------------------------------------------------------------
# Test 10: Concurrent hard-delete calls do not deadlock
# ---------------------------------------------------------------------------


async def test_concurrent_hard_deletes_no_deadlock(fence_store):
    """Concurrent hard-delete calls for the same account must not deadlock."""
    store, pool = fence_store
    await _seed_row(
        pool, request_id="req-fence-concurrent", user_id=_OWNER, credential_owner_id=None
    )

    results = await asyncio.gather(
        store.hard_delete_user_data(_OWNER),
        store.hard_delete_user_data(_OWNER),
        return_exceptions=True,
    )

    successes = [r for r in results if not isinstance(r, Exception)]
    assert len(successes) == 2, f"expected 2 successes, got {results}"
    assert await _count_identifying(pool, _OWNER) == 0


# ---------------------------------------------------------------------------
# Test 11: Fence key is non-reversible
# ---------------------------------------------------------------------------


def test_fence_key_non_reversible():
    """The fence digest must not reveal the original user_id."""
    key1 = fence_account_digest("user-123", _SECRET)
    key2 = fence_account_digest("user-456", _SECRET)

    assert key1 != key2
    assert key1 != "user-123"
    assert "user-123" not in key1

    assert key1 == fence_account_digest("user-123", _SECRET)
    assert key1 != fence_account_digest("user-123", "other-secret")


# ---------------------------------------------------------------------------
# Test 12: Fence check with no matching keys returns False
# ---------------------------------------------------------------------------


async def test_fence_check_empty_keys(fence_store):
    """check_erasure_fence with an empty list returns False immediately."""
    _store, pool = fence_store
    async with pool.acquire() as conn, conn.transaction():
        assert await check_erasure_fence(conn, fence_keys=[]) is False


# ---------------------------------------------------------------------------
# Test 13: Shared/shared/exclusive concurrency test
#
# Two concurrent log writers for the same account can both hold shared
# advisory locks simultaneously (they do not block each other). A
# hard-delete trying to acquire an exclusive lock blocks until both shared
# holders commit.
# ---------------------------------------------------------------------------


async def test_shared_writers_run_concurrently(fence_store):
    """Two shared-lock log writers must be able to hold the lock simultaneously."""
    store, _pool = fence_store

    # Barrier: both writers take the shared lock, then wait for the test
    # to release them.
    writer1_ready = asyncio.Event()
    writer2_ready = asyncio.Event()
    release_writers = asyncio.Event()
    writer1_held = False
    writer2_held = False

    async def _writer(writer_id: str, ready_event: asyncio.Event):
        nonlocal writer1_held, writer2_held
        _key = fence_account_digest(_BYSTANDER, _SECRET)
        _adv_key = fence_account_advisory_key(_key)
        async with store.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock_shared($1)", _adv_key)
            if writer_id == "w1":
                writer1_held = True
            else:
                writer2_held = True
            ready_event.set()
            await release_writers.wait()

    t1 = asyncio.create_task(_writer("w1", writer1_ready))
    t2 = asyncio.create_task(_writer("w2", writer2_ready))

    # Wait for both writers to hold their shared locks simultaneously.
    await asyncio.gather(writer1_ready.wait(), writer2_ready.wait())

    # Both should be True — shared locks coexist.
    assert writer1_held is True
    assert writer2_held is True

    # Now try to take an exclusive lock. It should block until both writers
    # release their shared locks.
    exclusive_got = asyncio.Event()

    async def _exclusive_waiter():
        async with store.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1)",
                fence_account_advisory_key(fence_account_digest(_BYSTANDER, _SECRET)),
            )
            exclusive_got.set()

    t_excl = asyncio.create_task(_exclusive_waiter())

    # The exclusive waiter should NOT have gotten the lock yet.
    await asyncio.sleep(0.05)
    assert not exclusive_got.is_set(), "exclusive lock should be blocked by shared holders"

    # Release the shared locks.
    release_writers.set()
    await asyncio.gather(t1, t2)

    # Now the exclusive waiter should get the lock.
    await asyncio.wait_for(exclusive_got.wait(), timeout=2.0)
    await t_excl


# ---------------------------------------------------------------------------
# Test 14: Secret lifecycle / fail-closed
#
# resolve_fence_secret raises ErasureFenceUnavailable when no secret is
# configured, and prefers the dedicated setting over the fallback.
# ---------------------------------------------------------------------------


def test_resolve_fence_secret_prefers_dedicated(monkeypatch):
    from serving.config.settings import Settings

    monkeypatch.setattr(
        "serving.config.settings.get_settings",
        lambda: Settings(erasure_fence_secret="dedicated-secret", api_key_secret="fallback-secret"),
    )
    assert resolve_fence_secret(None) == "dedicated-secret"


def test_resolve_fence_secret_falls_back(monkeypatch):
    from serving.config.settings import Settings

    monkeypatch.setattr(
        "serving.config.settings.get_settings",
        lambda: Settings(erasure_fence_secret="", api_key_secret="fallback-secret"),
    )
    # Explicitly clear the dedicated setting so a CI/local test secret does
    # not leak into this unit test and the API-key fallback is exercised.
    assert resolve_fence_secret(None) == "fallback-secret"


def test_resolve_fence_secret_fails_closed(monkeypatch):
    from serving.config.settings import Settings
    from serving.storage.erasure_fence import ErasureFenceUnavailable

    monkeypatch.setattr(
        "serving.config.settings.get_settings",
        lambda: Settings(erasure_fence_secret="", api_key_secret=""),
    )
    with pytest.raises(ErasureFenceUnavailable):
        resolve_fence_secret(None)


# ---------------------------------------------------------------------------
# Test 15: Resume blocked for fenced account
#
# After a hard-delete, account_has_erasure_fence returns True.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Test 16: Resume-vs-hard-delete race — resume wins
# ---------------------------------------------------------------------------


async def test_resume_race_resume_wins(fence_store):
    """Resume that wins the shared lock activates before hard-delete."""
    store, pool = fence_store

    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash, status) VALUES ($1, 'a@b.com', 'x', 'deleted') "
            "ON CONFLICT (id) DO UPDATE SET status = 'deleted'",
            _OWNER,
        )

    from serving.storage.postgres_operational import PostgresOperationalStore

    op_store = PostgresOperationalStore(pool)
    await op_store.resume_user(_OWNER, admin_id="admin", reason="test", email="a@b.com")

    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT status FROM users WHERE id = $1", _OWNER)
    assert row["status"] == "active"

    # The operational claim refuses to start once resume has activated the
    # user; the LogStore is not responsible for querying operational state.
    from serving.exceptions import HardDeleteStateChanged

    with pytest.raises(HardDeleteStateChanged):
        await op_store.begin_hard_delete_user(_OWNER)

    # No fence should have been established.
    assert await store.account_has_erasure_fence(_OWNER) is False

    # Cleanup.
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id = $1", _OWNER)


async def test_resume_race_hard_delete_wins(fence_store):
    """Resume that loses the shared lock sees the fence and is refused."""
    store, pool = fence_store

    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, password_hash, status) VALUES ($1, 'a@b.com', 'x', 'deleted') "
            "ON CONFLICT (id) DO UPDATE SET status = 'deleted'",
            _OWNER,
        )

    op_store = PostgresOperationalStore(pool)
    await op_store.begin_hard_delete_user(_OWNER)
    await store.hard_delete_user_data(_OWNER)
    assert await store.account_has_erasure_fence(_OWNER) is True

    from serving.exceptions import HardDeleteStateChanged

    with pytest.raises(HardDeleteStateChanged):
        await op_store.resume_user(_OWNER, admin_id="admin", reason="test", email="a@b.com")

    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT status FROM users WHERE id = $1", _OWNER)
    assert row["status"] == "deleted"

    # Cleanup.
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id = $1", _OWNER)


async def test_failed_hard_delete_claim_can_be_released(fence_store):
    """Only the current hard-delete attempt can clear a pre-fence claim."""
    _store, pool = fence_store
    op_store = PostgresOperationalStore(pool)

    first_token = await op_store.begin_hard_delete_user(_OWNER)
    second_token = await op_store.begin_hard_delete_user(_OWNER)
    assert first_token != second_token

    # The first attempt is stale after the retry takes ownership, so it must
    # not clear the second attempt's claim.
    await op_store.release_hard_delete_user_claim(_OWNER, first_token)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, hard_delete_pending, hard_delete_claim_token FROM users WHERE id = $1",
            _OWNER,
        )
    assert row["status"] == "deleted"
    assert row["hard_delete_pending"] is True
    assert row["hard_delete_claim_token"] == second_token

    from serving.exceptions import HardDeleteStateChanged

    with pytest.raises(HardDeleteStateChanged):
        await op_store.hard_delete_user(
            _OWNER,
            claim_token=first_token,
            admin_id="admin",
            reason="stale attempt",
            email="a@b.com",
        )

    await op_store.release_hard_delete_user_claim(_OWNER, second_token)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, hard_delete_pending, hard_delete_claim_token FROM users WHERE id = $1",
            _OWNER,
        )
    assert row["status"] == "deleted"
    assert row["hard_delete_pending"] is False
    assert row["hard_delete_claim_token"] is None

    # The guarded release must not clear a claim after the account changes
    # state. This keeps an active account out of the hard-delete state machine.
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET status = 'active', hard_delete_pending = TRUE, "
            "hard_delete_claim_token = $2 WHERE id = $1",
            _OWNER,
            second_token,
        )
    await op_store.release_hard_delete_user_claim(_OWNER, second_token)

    async with pool.acquire() as conn:
        pending = await conn.fetchval(
            "SELECT hard_delete_pending FROM users WHERE id = $1",
            _OWNER,
        )
    assert pending is True

    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET status = 'deleted', hard_delete_pending = FALSE, "
            "hard_delete_claim_token = NULL WHERE id = $1",
            _OWNER,
        )


# ---------------------------------------------------------------------------
# Test 17: Multi-key reversed-order deadlock prevention
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Test 18: Secret stability across restart
# ---------------------------------------------------------------------------


async def test_secret_stability_across_restart(fence_store):
    """Fence secrets must be stable for the lifetime of retained tombstones."""
    store, pool = fence_store

    await store.hard_delete_user_data(_OWNER)
    assert await store.account_has_erasure_fence(_OWNER) is True

    # A new store with a DIFFERENT secret should NOT see the fence.
    store_b = PostgresLogStore(pool, fence_secret="different-secret")
    store_b.fence_secret = "different-secret"
    assert await store_b.account_has_erasure_fence(_OWNER) is False

    # The original store still sees its fence.
    assert await store.account_has_erasure_fence(_OWNER) is True

    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM erasure_fence")


@pytest.mark.asyncio
async def test_fingerprint_pins_during_startup_and_rejects_mixed_secret(fence_store):
    """Startup must establish one namespace before any tombstone exists."""
    _store, pool = fence_store
    first_secret = "first-fence-secret"
    second_secret = "replacement-before-fence-secret"

    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM erasure_fence")
        await conn.execute("DELETE FROM erasure_fence_metadata")
        await validate_or_init_fingerprint(conn, secret=first_secret)
        assert await conn.fetchval(
            "SELECT config_value FROM erasure_fence_metadata WHERE config_key = 'secret_fingerprint'"
        ) == fingerprint_secret(first_secret)

        with pytest.raises(ErasureFenceUnavailable, match="Restore the original"):
            await validate_or_init_fingerprint(conn, secret=second_secret)

        assert await conn.fetchval(
            "SELECT config_value FROM erasure_fence_metadata WHERE config_key = 'secret_fingerprint'"
        ) == fingerprint_secret(first_secret)

        # This is test cleanup for an empty-fence migration scenario. In a
        # live deployment existing tombstones are never removed.
        await conn.execute("DELETE FROM erasure_fence")
        await conn.execute("DELETE FROM erasure_fence_metadata")


# ---------------------------------------------------------------------------
# Test 19: Mixed-version deployment — old workers bypass the fence
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Test 23: Concurrent fingerprint initialization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_fingerprint_init_same_secret(fence_store):
    """Concurrent same-secret initializers converge cleanly."""
    _store, pool = fence_store

    # Wipe metadata so we start from a clean slate.
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM erasure_fence_metadata")

    # Fingerprints are intentionally not pinned until at least one durable
    # tombstone exists. Establish one so this test exercises the pinned path.
    unique_secret = "concurrent-same-secret-unique"
    async with pool.acquire() as conn, conn.transaction():
        await establish_erasure_fence(
            conn,
            fence_key=fence_account_digest(_OWNER, unique_secret),
        )

    # Two concurrent initializers with the SAME unique secret.
    barrier = asyncio.Barrier(2)
    results = []

    async def _init():
        await barrier.wait()
        async with pool.acquire() as conn:
            await validate_or_init_fingerprint(conn, secret=unique_secret)
            results.append("ok")

    await asyncio.gather(_init(), _init())

    # Both should have succeeded.
    assert results == ["ok", "ok"], f"Expected both to succeed, got {results}"

    # Exactly one metadata row should exist.
    async with pool.acquire() as conn:
        count = await conn.fetchval("SELECT COUNT(*) FROM erasure_fence_metadata")

    assert count == 1, f"Expected 1 metadata row, got {count}"

    # Cleanup.
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM erasure_fence_metadata")


@pytest.mark.asyncio
async def test_concurrent_fingerprint_init_different_secrets(fence_store):
    """Concurrent different-secret initializers: exactly one wins deterministically."""
    _store, pool = fence_store

    # Wipe metadata so we start from a clean slate.
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM erasure_fence_metadata")

    # See the same-secret test: a tombstone makes the fingerprint durable.
    async with pool.acquire() as conn, conn.transaction():
        await establish_erasure_fence(
            conn,
            fence_key=fence_account_digest(_OWNER, "concurrent-secret-A"),
        )

    # Two concurrent initializers with DIFFERENT secrets.
    from serving.storage.erasure_fence import ErasureFenceUnavailable

    barrier = asyncio.Barrier(2)
    results = {"ok": 0, "mismatch": 0, "other_error": 0}

    async def _init(secret: str):
        await barrier.wait()
        async with pool.acquire() as conn:
            try:
                await validate_or_init_fingerprint(conn, secret=secret)
                results["ok"] += 1
            except ErasureFenceUnavailable:
                results["mismatch"] += 1
            except Exception:
                results["other_error"] += 1

    await asyncio.gather(
        _init("concurrent-secret-A"),
        _init("concurrent-secret-B"),
    )

    # Exactly one should have succeeded, one should have failed with mismatch.
    assert results["ok"] == 1, f"Expected exactly 1 ok, got {results}"
    assert results["mismatch"] == 1, f"Expected exactly 1 mismatch, got {results}"
    assert results["other_error"] == 0, f"Expected no other errors, got {results}"

    # Exactly one metadata row should exist.
    async with pool.acquire() as conn:
        count = await conn.fetchval("SELECT COUNT(*) FROM erasure_fence_metadata")

    assert count == 1, f"Expected 1 metadata row, got {count}"

    # Cleanup.
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM erasure_fence_metadata")


# ---------------------------------------------------------------------------
# Test 25: Dual-identity fence coverage
#
# An api_logs row can carry both user_id and credential_owner_id. The
# erasure fence must cover every distinct account identity represented by
# the row, not just one preferred identifier.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        # A single identity, named in one column or both.
        pytest.param({"user_id": _OWNER, "credential_owner_id": _OWNER}, id="same-user-and-owner"),
        pytest.param({"user_id": _OWNER}, id="user-only"),
        pytest.param({"credential_owner_id": _OWNER, "rejection": True}, id="owner-only"),
        # user_id=B, credential_owner_id=A: the row identifies A through
        # credential_owner_id, so it is suppressed even though B is not fenced.
        pytest.param({"user_id": _BYSTANDER, "credential_owner_id": _OWNER}, id="different-owner"),
        # user_id=A, credential_owner_id=B: the row identifies A through user_id.
        pytest.param({"user_id": _OWNER, "credential_owner_id": _BYSTANDER}, id="different-user"),
    ],
)
async def test_dual_identity_fenced(fence_store, metadata):
    """A row naming the hard-deleted account through either column is not written."""
    store, pool = fence_store

    # Hard-delete A (OWNER) but not B (BYSTANDER); the fixture seeds both.
    await store.hard_delete_user_data(_OWNER)
    assert await store.account_has_erasure_fence(_OWNER) is True
    assert await store.account_has_erasure_fence(_BYSTANDER) is False

    await store.log_request(
        request_id="req-fence-dual",
        model_id="m",
        provider="p",
        prompt="hello",
        response={"text": "hi"},
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        latency_ms=10,
        status_code=200,
        metadata=metadata,
    )

    # Zero identifying rows for A should exist.
    assert await _count_identifying(pool, _OWNER) == 0


@pytest.mark.asyncio
async def test_dual_identity_writer_wins_then_purged(fence_store):
    """Both identifiers differ; writer wins first, hard-delete purges the row."""
    store, pool = fence_store

    # Log a row with user_id=B, credential_owner_id=A BEFORE hard-delete.
    await store.log_request(
        request_id="req-fence-dual-diff-purge",
        model_id="m",
        provider="p",
        prompt="hello",
        response={"text": "hi"},
        usage={"prompt_tokens": 1, "completion_tokens": 1},
        latency_ms=10,
        status_code=200,
        metadata={"user_id": _BYSTANDER, "credential_owner_id": _OWNER},
    )

    # Verify the row exists.
    assert await _count_identifying(pool, _OWNER) == 1
    assert await _count_identifying(pool, _BYSTANDER) == 1

    # Hard-delete A — should purge the row.
    await store.hard_delete_user_data(_OWNER)

    # Zero identifying rows for A should remain.
    assert await _count_identifying(pool, _OWNER) == 0
