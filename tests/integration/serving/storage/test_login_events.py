"""Postgres-fixture tests for the login_events table and store methods.

Needs the PostgreSQL test database (``dbtest``; see tests/fixtures/postgres.py).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest]


@pytest.fixture
async def store() -> PostgresOperationalStore:
    pool = await postgres.create_pool(min_size=1, max_size=2)
    s = PostgresOperationalStore(pool)
    await s.initialize()
    # Clean slate for this test run. Some tests (e.g., the hard-delete-user
    # test) seed `users` rows with fixed IDs that would PK-conflict on rerun
    # if not removed; clean those up too.
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM login_events")
        await conn.execute("DELETE FROM users WHERE id IN ('doomed', 'kept')")
    try:
        yield s
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM users WHERE id IN ('doomed', 'kept')")
            await conn.execute("DELETE FROM login_events")
        await pool.close()


@pytest.mark.asyncio
async def test_record_login_event_success(store: PostgresOperationalStore):
    await store.record_login_event(
        email="alice@example.com",
        outcome="success",
        failure_reason=None,
        user_id="u1",
        ip="203.0.113.5",
        user_agent="curl/8",
    )
    async with store._pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM login_events WHERE email=$1", "alice@example.com")
    assert row["outcome"] == "success"
    assert row["failure_reason"] is None
    assert row["user_id"] == "u1"
    assert row["ip"] == "203.0.113.5"
    assert row["user_agent"] == "curl/8"


@pytest.mark.asyncio
async def test_record_login_event_failure_unknown_user(store: PostgresOperationalStore):
    await store.record_login_event(
        email="bogus@example.com",
        outcome="failure",
        failure_reason="user_not_found",
        user_id=None,
        ip=None,
        user_agent=None,
    )
    async with store._pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM login_events WHERE email=$1", "bogus@example.com")
    assert row["user_id"] is None
    assert row["outcome"] == "failure"
    assert row["failure_reason"] == "user_not_found"


@pytest.mark.asyncio
async def test_record_login_event_rejects_bad_outcome(store: PostgresOperationalStore):
    """The CHECK constraint rejects unknown outcome values."""
    with pytest.raises(asyncpg.exceptions.CheckViolationError):
        await store.record_login_event(
            email="x@y.com",
            outcome="maybe",
            failure_reason=None,
            user_id=None,
            ip=None,
            user_agent=None,
        )


@pytest.mark.asyncio
async def test_purge_older_than_days(store: PostgresOperationalStore):
    # Insert two rows: one fresh, one 30 days old.
    await store.record_login_event(
        email="fresh@example.com",
        outcome="success",
        failure_reason=None,
        user_id="u_fresh",
        ip=None,
        user_agent=None,
    )
    async with store._pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO login_events (created_at, email, outcome, failure_reason, user_id) "
            "VALUES ($1, $2, $3, $4, $5)",
            datetime.now(UTC) - timedelta(days=30),
            "old@example.com",
            "success",
            None,
            "u_old",
        )

    deleted = await store.purge_login_events_older_than(7)
    assert deleted == 1

    async with store._pool.acquire() as conn:
        rows = await conn.fetch("SELECT email FROM login_events ORDER BY created_at")
    assert [r["email"] for r in rows] == ["fresh@example.com"]


@pytest.mark.asyncio
async def test_purge_for_user(store: PostgresOperationalStore):
    for uid, email in (("u1", "a@x.com"), ("u1", "a@x.com"), ("u2", "b@x.com")):
        await store.record_login_event(
            email=email,
            outcome="success",
            failure_reason=None,
            user_id=uid,
            ip=None,
            user_agent=None,
        )
    deleted = await store.purge_login_events_for_user("u1")
    assert deleted == 2
    async with store._pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM login_events")
    assert [r["user_id"] for r in rows] == ["u2"]


@pytest.mark.asyncio
async def test_initialize_is_idempotent(store: PostgresOperationalStore):
    # Calling initialize twice must not raise.
    await store.initialize()
    await store.initialize()


@pytest.mark.asyncio
async def test_hard_delete_user_sweeps_login_events(store: PostgresOperationalStore):
    """hard_delete_user removes the user's login_events rows + reports count."""
    # Seed a target user + an unrelated user, each with login events.
    async with store._pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, email, user_name, password_hash, role, status) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            "doomed",
            "d@x.com",
            "Doomed",
            "$2b$12$X",
            "free",
            "deleted",
        )
        await conn.execute(
            "INSERT INTO users (id, email, user_name, password_hash, role, status) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            "kept",
            "k@x.com",
            "Kept",
            "$2b$12$X",
            "free",
            "active",
        )

    for _ in range(3):
        await store.record_login_event(
            email="d@x.com",
            outcome="success",
            failure_reason=None,
            user_id="doomed",
            ip=None,
            user_agent=None,
        )
    await store.record_login_event(
        email="k@x.com",
        outcome="success",
        failure_reason=None,
        user_id="kept",
        ip=None,
        user_agent=None,
    )

    claim_token = await store.begin_hard_delete_user("doomed")
    counts = await store.hard_delete_user(
        "doomed",
        claim_token=claim_token,
        admin_id="admin1",
        reason="test",
        email="d@x.com",
    )
    assert counts.get("login_events") == 3

    async with store._pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM login_events")
    assert {r["user_id"] for r in rows} == {"kept"}


@pytest.mark.asyncio
async def test_hard_delete_user_wipes_refused_sign_ins_recorded_under_its_names_alone(
    store: PostgresOperationalStore,
):
    """A rate-limited sign-in is recorded with no user id, only the name typed."""
    async with store._pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO users (id, email, login_name, phone, status) VALUES ($1, $2, $3, $4, $5)",
            [
                ("doomed", "d@x.com", "doomed-name", "+12025550101", "deleted"),
                ("kept", "dd@x.com", "doomed-name2", "+12025550102", "active"),
            ],
        )

    async def refused(name: str, user_id: str | None = None) -> None:
        await store.record_login_event(
            email=name,
            outcome="failure",
            failure_reason="rate_limited",
            user_id=user_id,
            ip="203.0.113.5",
            user_agent=None,
        )

    async def refused_phone(phone: str) -> None:
        await store.record_phone_login_event(
            phone=phone,
            email=None,
            outcome="failure",
            failure_reason="rate_limited",
            user_id=None,
            ip="203.0.113.5",
            user_agent=None,
        )

    # The account's own names, typed in any case.
    for name in ("d@x.com", "D@x.com", "doomed-name"):
        await refused(name)
    await refused_phone("+12025550101")
    # Names that only resemble them, single sign-on's stand-in, and a row that
    # names another account.
    others = ["dd@x.com", "d_x.com", "d@x.com.example", "doomed-name2", "sso:google"]
    for name in others:
        await refused(name)
    await refused_phone("+12025550102")
    await refused("d@x.com", user_id="kept")

    counts = await store.hard_delete_user(
        "doomed", claim_token=await store.begin_hard_delete_user("doomed")
    )

    assert counts["login_events"] == 4
    async with store._pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id, email, phone FROM login_events ORDER BY id")
    assert [tuple(row) for row in rows] == [
        *((None, name, None) for name in others),
        (None, None, "+12025550102"),
        ("kept", "d@x.com", None),
    ]


@pytest.mark.asyncio
async def test_hard_delete_user_without_an_email_or_phone_keeps_everyone_elses_events(
    store: PostgresOperationalStore,
):
    async with store._pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (id, login_name, status) VALUES ('doomed', 'doomed-name', 'deleted')"
        )
    for name in ("d@x.com", "doomed-name"):
        await store.record_login_event(
            email=name,
            outcome="failure",
            failure_reason="user_not_found",
            user_id=None,
            ip=None,
            user_agent=None,
        )

    counts = await store.hard_delete_user(
        "doomed", claim_token=await store.begin_hard_delete_user("doomed")
    )

    assert counts["login_events"] == 1
    async with store._pool.acquire() as conn:
        assert await conn.fetchval("SELECT email FROM login_events") == "d@x.com"


@pytest.mark.asyncio
async def test_hard_delete_user_wipes_its_grants_and_identity_codes(
    store: PostgresOperationalStore,
):
    expires_at = datetime.now(UTC) + timedelta(minutes=5)
    async with store._pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO users (id, email, status) VALUES ($1, $2, $3)",
            [("doomed", "d@x.com", "deleted"), ("kept", "k@x.com", "active")],
        )
        await conn.execute("DELETE FROM agent_grants WHERE user_id IN ('doomed', 'kept')")
        await conn.execute("DELETE FROM identity_auth_codes WHERE user_id IN ('doomed', 'kept')")
    for user_id in ("doomed", "kept"):
        await store.upsert_agent_grant(
            grant_id=f"grant-{user_id}",
            user_id=user_id,
            external_job_id=f"job-{user_id}",
            external_attempt_id="1",
            allowed_models=["m"],
            expires_at=expires_at,
        )
        await store.create_identity_auth_code(
            code_hash=f"hash-{user_id}",
            user_id=user_id,
            client_id="openeval",
            redirect_uri="https://openeval.example.test/callback",
            code_challenge="challenge",
            expires_at=expires_at,
        )

    counts = await store.hard_delete_user(
        "doomed", claim_token=await store.begin_hard_delete_user("doomed")
    )

    assert (counts["agent_grants"], counts["identity_auth_codes"]) == (1, 1)
    assert await store.get_agent_grant("grant-doomed") is None
    assert await store.consume_identity_auth_code("hash-doomed") is None
    # Another account's are left, and still work.
    assert await store.get_agent_grant("grant-kept") is not None
    assert await store.consume_identity_auth_code("hash-kept") is not None
    async with store._pool.acquire() as conn:
        await conn.execute("DELETE FROM agent_grants WHERE user_id = 'kept'")
        await conn.execute("DELETE FROM identity_auth_codes WHERE user_id = 'kept'")
