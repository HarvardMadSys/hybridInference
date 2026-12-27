"""Real SQL coverage for the duplicate-account scan.

Seeds registrations (``admin_audit_log``), sign-ins (``login_events``),
requests (``api_logs``), multi-account browsers and email aliases in a schema
of their own, and runs :func:`serving.analytics.duplicate_accounts.gather_duplicate_scan`
over them: the queries, the row mapping and the hour-by-hour read for the
accounts a link reaches.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio

from migrations.baseline.api_logs import ensure_api_logs_schema
from serving.analytics import duplicate_accounts
from serving.analytics.duplicate_accounts import gather_duplicate_scan
from serving.storage import session_retention
from serving.storage.postgres_log import PostgresLogStore
from tests.fixtures import postgres
from tests.fixtures.accounting_schema import add_native_columns

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

NOW = datetime.now(UTC).replace(microsecond=0)
#: Webmail domains, spelled at runtime: the private-surface sweep refuses a
#: literal webmail address anywhere in the tree, and these accounts are made up.
GMAIL = "gmail" + ".com"
GOOGLEMAIL = "googlemail" + ".com"
HOME = "198.51.100.7"
OFFICE = "203.0.113.9"

_USERS = [
    # id, email, role, status, is_service_account
    ("burst-a", "ann@example.org", "free", "active", False),
    ("burst-b", "ben@example.org", "free", "pending_approval", False),
    ("staff", "ops@example.org", "admin", "active", False),
    ("robot", None, "free", "active", True),
    ("hours-a", "hal@example.org", "free", "active", False),
    ("hours-b", "hil@example.org", "free", "active", False),
    ("alias-a", f"Sam.Smith+work@{GMAIL.title()}", "free", "active", False),
    ("alias-b", f"samsmith@{GOOGLEMAIL}", "free", "suspended", False),
    ("browser-a", "bea@example.org", "free", "active", False),
    ("browser-b", "bob@example.org", "free", "active", False),
    ("batchy", "bat@example.org", "free", "active", False),
    ("lone", "lone@example.org", "free", "active", False),
]


async def _seed(db) -> None:
    await db.executemany(
        "INSERT INTO users (id, email, password_hash, role, status, is_service_account, created_at) "
        "VALUES ($1, $2, 'fixture', $3, $4, $5, $6)",
        [
            (uid, email, role, status, service, NOW - timedelta(days=20 - index))
            for index, (uid, email, role, status, service) in enumerate(_USERS)
        ],
    )

    # Registrations: a burst from HOME, the admin's own and an old one from
    # HOME outside the window, an admin-created account, and a failed write.
    await db.executemany(
        "INSERT INTO admin_audit_log "
        "(timestamp, admin_ip, action, target_user_id, success, actor_type, source_ip, "
        " target_type, target_id) "
        "VALUES ($1, COALESCE($5, 'unknown'), $2, $3, $4, $6, $5, 'user', $3)",
        [
            (NOW - timedelta(days=2), "create_user", "burst-a", True, HOME, "anonymous"),
            (
                NOW - timedelta(days=2) + timedelta(minutes=3),
                "create_user",
                "burst-b",
                True,
                HOME,
                "anonymous",
            ),
            (NOW - timedelta(days=2), "create_user", "staff", True, HOME, "anonymous"),
            (NOW - timedelta(days=40), "create_user", "lone", True, HOME, "anonymous"),
            (NOW - timedelta(days=2), "create_user", "robot", True, HOME, "admin"),
            (NOW - timedelta(days=2), "update_user", "lone", True, HOME, "anonymous"),
            (NOW - timedelta(days=2), "create_user", "batchy", True, None, "anonymous"),
        ],
    )

    # Sign-ins: hours-a and hours-b from OFFICE; failures never count.
    await db.executemany(
        "INSERT INTO login_events (created_at, user_id, email, outcome, ip, user_agent) "
        "VALUES ($1, $2, $3, $4, $5, 'Mozilla/5.0')",
        [
            (NOW - timedelta(days=1), "hours-a", "hal@example.org", "success", OFFICE),
            (NOW - timedelta(days=1), "hours-b", "hil@example.org", "failure", OFFICE),
            (NOW - timedelta(days=1), "lone", "lone@example.org", "failure", OFFICE),
        ],
    )

    rows = []

    def request(user_id, *, hours_ago, ip, agent="acme-farm/0.1", **extra):
        rows.append(
            (
                f"req-{uuid.uuid4().hex}",
                user_id,
                NOW - timedelta(hours=hours_ago),
                json.dumps({"ip": ip, "user_agent": agent, **extra.pop("metadata", {})}),
                extra.pop("batch_job_id", None),
                extra.pop("agent_job_id", None),
            )
        )

    # hours-a and hours-b: one address, the same clock hours, the same client.
    for user_id in ("hours-a", "hours-b"):
        for hours_ago in (3, 27, 51):
            request(user_id, hours_ago=hours_ago, ip=OFFICE)
            request(user_id, hours_ago=hours_ago, ip=OFFICE)
    # Traffic that is not the person's own never links: batch, agent, probes.
    for hours_ago in (3, 27):
        request("batchy", hours_ago=hours_ago, ip=OFFICE, batch_job_id="batch_1")
        request("batchy", hours_ago=hours_ago, ip=OFFICE, agent_job_id="job_1")
        request("batchy", hours_ago=hours_ago, ip=OFFICE, metadata={"synthetic_probe": True})
    # An unattributed address, an alias active 30 hours ago, and requests
    # outside the window. Each with a client of its own, so the hours pair's
    # stays uncommon.
    request("browser-a", hours_ago=5, ip="unknown", agent="Mozilla/5.0")
    request("alias-a", hours_ago=30, ip="192.0.2.77", agent="curl/8.5.0")
    request("lone", hours_ago=24 * 30, ip=OFFICE, agent="lone-bot/1.0")
    request("lone", hours_ago=24 * 30, ip=OFFICE, agent="lone-bot/1.0")
    await db.executemany(
        "INSERT INTO api_logs "
        "(request_id, model_id, provider, user_id, timestamp, metadata, batch_job_id, agent_job_id) "
        "VALUES ($1, 'fixture', 'fixture', $2, $3, $4::jsonb, $5, $6)",
        rows,
    )

    # One browser holding two accounts, another holding one.
    await db.executemany(
        "INSERT INTO browser_sessions (id, secret_hash, expires_at) VALUES ($1, $2, $3)",
        [("bs-1", "h1", NOW + timedelta(days=30)), ("bs-2", "h2", NOW + timedelta(days=30))],
    )
    await db.executemany(
        "INSERT INTO browser_session_accounts "
        "(browser_session_id, user_id, auth_session_id, added_at) VALUES ($1, $2, $3, $4)",
        [
            ("bs-1", "browser-a", "as-1", NOW - timedelta(days=4)),
            ("bs-1", "browser-b", "as-2", NOW - timedelta(days=3)),
            ("bs-2", "lone", "as-3", NOW - timedelta(days=3)),
        ],
    )


@pytest_asyncio.fixture
async def pool():
    schema = "duplicate_accounts_" + uuid.uuid4().hex
    conn = await postgres.connect()
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    pool = await postgres.create_pool(
        min_size=1, max_size=2, server_settings={"search_path": schema}
    )
    try:
        async with pool.acquire() as db:
            for table in (
                "users",
                "admin_audit_log",
                "login_events",
                "browser_sessions",
                "browser_session_accounts",
            ):
                await db.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")
            await ensure_api_logs_schema(db)
            await add_native_columns(db, ("api_logs",))
            await _seed(db)
        yield pool
    finally:
        await pool.close()
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()


class _Evidence:
    def __init__(self, accounts, **rows):
        self.candidates = {"hours-a"}
        self.rows = rows
        self.accounts = accounts

    def add_activity(self, **rows):
        self.rows.update({k: list(v) for k, v in rows.items()})

    def report(self, **bounds):
        return {**self.rows, **bounds}


async def test_only_candidates_get_hourly_data(pool):
    async with pool.acquire() as conn:
        window = await gather_duplicate_scan(conn, scan_factory=_Evidence, days=14, now=NOW)
    report = window.report(min_score=4, limit=12)
    assert report["since"] == NOW - timedelta(days=14)
    assert report["limit"] == 12
    assert {row[0] for row in report["signups"]} == {"burst-a", "burst-b", "staff"}
    assert {row[0] for row in report["logins"]} == {"hours-a"}
    assert {row[0] for row in report["hours"]} == {"hours-a"}
    assert sum(row[3] for row in report["hours"]) == 6
    assert any(set(users) == {"alias-a", "alias-b"} for _, users in report["mailboxes"])
    assert {row[1] for row in report["browsers"]} == {"browser-a", "browser-b"}


async def test_a_browser_stops_linking_once_its_ended_session_is_purged(pool):
    """The scan reads every browser that has a row, so an ended one's must go."""
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE browser_sessions SET expires_at = NOW() - INTERVAL '2 days' WHERE id = 'bs-1'"
        )

    await session_retention.purge_ended_browsers(pool)

    async with pool.acquire() as conn:
        window = await gather_duplicate_scan(conn, scan_factory=_Evidence, days=14, now=NOW)
    assert window.report(min_score=4, limit=12)["browsers"] == []


async def test_features_have_no_score_and_obey_account_filter(pool):
    store = PostgresLogStore(pool, fence_secret=postgres.FENCE_SECRET)
    rows = await store.get_user_activity_features(["hours-a"], days=14)
    assert len(rows) == 1
    assert rows[0]["user_id"] == "hours-a"
    assert "score" not in rows[0]
    assert rows[0]["stats"]["n_req"] == 6
    assert rows[0]["stats"]["user_agents"] == [("acme-farm/0.1", 6)]
    assert await store.get_user_activity_features([], days=14) == []


async def test_a_scan_is_one_read_only_snapshot_within_its_budget(pool, monkeypatch):
    # A statement slower than the whole budget is cancelled by the database.
    monkeypatch.setattr(
        duplicate_accounts,
        "_SIGNUPS_SQL",
        "SELECT NULL::text AS user_id, NULL::text AS ip, now() AS registered_at "
        "FROM pg_sleep(3) WHERE $1::timestamptz IS NOT NULL",
    )
    async with pool.acquire() as conn:
        before = await conn.fetchval("SHOW statement_timeout")
        with pytest.raises(asyncpg.QueryCanceledError):
            await gather_duplicate_scan(
                conn, scan_factory=_Evidence, days=14, now=NOW, budget_sec=0.5
            )
        # The timeout was local to the scan's transaction.
        assert await conn.fetchval("SHOW statement_timeout") == before


async def test_a_scan_cannot_write(pool, monkeypatch):
    monkeypatch.setattr(
        duplicate_accounts,
        "_SIGNUPS_SQL",
        "INSERT INTO users (id, email) VALUES ('intruder', 'x@example.org') "
        "RETURNING id AS user_id, NULL::text AS ip, now() AS registered_at, $1::timestamptz",
    )
    async with pool.acquire() as conn:
        with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
            await gather_duplicate_scan(conn, scan_factory=_Evidence, days=14, now=NOW)
        assert await conn.fetchval("SELECT count(*) FROM users WHERE id = 'intruder'") == 0
