"""Accounts, keys and projects without the personal organizations of ``0015_projects``.

Since ``0030_legacy_orgs_unused`` nothing writes ``organizations``,
``org_members``, ``projects.org_id`` or ``api_keys.org_id``, and
``0031_drop_legacy_orgs`` drops them, possibly while the service runs. The
service must run on both schemas, and through the change: here the real
revisions migrate a database of the test's own, to ``UNUSED`` or to the head.

Accounts and keys are synthetic.
"""

from __future__ import annotations

from decimal import Decimal

import asyncpg
import pytest
import pytest_asyncio

from migrations.compat import require_schema
from serving.servers.routers.projects import _is_duplicate_name
from serving.storage.accounting_schema import require_accounting_schema
from serving.storage.postgres_operational import PostgresOperationalStore
from serving.storage.project_backfill import backfill_projects, default_project_id
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]

#: The revision of the release that stopped the writes.
UNUSED = "0030_legacy_orgs_unused"

#: Every way an account comes to exist, and the one that holds the first key.
ACCOUNTS = ("u-admin", "u-password", "u-service", "u-phone", "u-sso", "u-bare")


@pytest_asyncio.fixture
async def database(request):
    """A store on a scratch database at ``request.param``, ``UNUSED`` or ``"head"``.

    The head, where ``0031_drop_legacy_orgs`` dropped the organizations, is
    reached while the store is serving, as when the next release migrates: its
    one pooled connection has run every project query at ``UNUSED``, so it holds
    their prepared statements.
    """
    async with mig.scratch_database() as name:
        await mig.upgrade(name, UNUSED)
        pool = await postgres.create_pool(database=name, min_size=1, max_size=1)
        store = PostgresOperationalStore(pool)
        try:
            if request.param == "head":
                await store.create_user(
                    user_id="u-warm", email="warm@example.edu", password_hash="synthetic"
                )
                await _run_the_project_queries(store, "u-warm", "proj_warm")
                async with mig.connected(name) as conn:
                    # The first administrator needs a database without accounts.
                    await conn.execute("DELETE FROM users WHERE id = 'u-warm'")
                await mig.upgrade(name)
            yield store
        finally:
            await pool.close()


async def _run_the_project_queries(
    store: PostgresOperationalStore, user_id: str, project_id: str
) -> None:
    """Every query of the store that returns project rows, the same text each time."""
    created = await store.create_project(project_id=project_id, user_id=user_id, name="Queries")
    assert created["id"] == project_id
    assert project_id in {row["id"] for row in await store.list_projects(user_id)}
    assert (await store.get_project(user_id, project_id))["name"] == "Queries"
    updated = await store.update_project(user_id, project_id, {"description": "Ran"})
    assert updated["description"] == "Ran"
    # Inside a transaction, where a stale prepared statement cannot be retried.
    assert (await store.get_default_project(user_id))["id"] == default_project_id(user_id)


async def _create_every_kind_of_account(store: PostgresOperationalStore) -> None:
    """Sign-up on every path, a key, a project and a Default project the backfill gives."""
    # The first administrator, while the database holds no account.
    assert await store.create_first_admin(
        user_id="u-admin",
        login_name="admin",
        password_hash="synthetic",
        user_name="Admin",
        marker_key="setup:test-marker",
        marker_value="done",
        code_key="setup:test-code",
    )
    await store.create_user(
        user_id="u-password", email="password@example.edu", password_hash="synthetic"
    )
    await store.create_service_account(
        user_id="u-service",
        login_name="service",
        password_hash="synthetic",
        user_name="Service",
        role="free",
        key_hash="h-service",
        key_prefix="hyi-svc",
    )
    assert await store.create_phone_user(
        user_id="u-phone",
        phone="+15555550100",
        user_name="Phone",
        status="active",
        signup_reason=None,
    )
    assert await store.create_sso_user(
        user_id="u-sso",
        email="sso@example.edu",
        user_name="SSO",
        role="free",
        status="active",
        identity_id="identity-sso",
        provider_id="example-univ",
        issuer="https://idp.example.edu",
        subject="subject-sso",
    )
    await store.create_key(key_hash="h-password", key_prefix="hyi-pwd", user_id="u-password")
    await store.create_project(project_id="proj_named", user_id="u-password", name="Named")
    await store.create_key(
        key_hash="h-named", key_prefix="hyi-nmd", user_id="u-password", project_id="proj_named"
    )
    async with store._pool.acquire() as conn:
        # An account and a key from before projects: the startup backfill gives
        # it its Default project and attaches the key.
        await conn.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ('u-bare', 'bare@example.edu', 'h')"
        )
        await conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id) "
            "VALUES ('h-bare', 'hyi-bare', 'u-bare', 'u-bare')"
        )
        assert await backfill_projects(conn) == 1
        assert await backfill_projects(conn) == 0
    assert (await store.get_default_project("u-bare"))["id"] == default_project_id("u-bare")


async def _projects_and_keys(store: PostgresOperationalStore) -> tuple[dict, dict]:
    async with store._pool.acquire() as conn:
        projects = {
            row["id"]: (row["user_id"], row["is_default"])
            for row in await conn.fetch("SELECT id, user_id, is_default FROM projects")
        }
        keys = {
            row["key_hash"]: row["project_id"]
            for row in await conn.fetch("SELECT key_hash, project_id FROM api_keys")
        }
    return projects, keys


def _expected() -> tuple[dict, dict]:
    projects = {default_project_id(user): (user, True) for user in ACCOUNTS}
    projects["proj_named"] = ("u-password", False)
    keys = {
        "h-service": default_project_id("u-service"),
        "h-password": default_project_id("u-password"),
        "h-named": "proj_named",
        "h-bare": default_project_id("u-bare"),
    }
    return projects, keys


@pytest.mark.parametrize("database", [UNUSED], indirect=True)
async def test_no_account_path_writes_a_personal_organization(database):
    store = database
    await _create_every_kind_of_account(store)

    assert await _projects_and_keys(store) == _expected()
    async with store._pool.acquire() as conn:
        written = {
            "organizations": await conn.fetchval("SELECT count(*) FROM organizations"),
            "org_members": await conn.fetchval("SELECT count(*) FROM org_members"),
            "projects.org_id": await conn.fetchval(
                "SELECT count(*) FROM projects WHERE org_id IS NOT NULL"
            ),
            "api_keys.org_id": await conn.fetchval(
                "SELECT count(*) FROM api_keys WHERE org_id IS NOT NULL"
            ),
        }
    assert written == dict.fromkeys(written, 0)


@pytest.mark.parametrize("database", ["head"], indirect=True)
async def test_the_service_runs_where_the_organizations_were_dropped(database):
    store = database
    # The startup checks.
    await require_schema(store._pool)
    await require_accounting_schema(store._pool)
    # The first query after the drops is one the connection prepared before them,
    # in a transaction, where asyncpg cannot prepare it again. It names its
    # columns, none of them dropped, so the cached plan still holds.
    assert await store.get_default_project("u-warm") is None
    # The revision did drop them.
    async with store._pool.acquire() as conn:
        dropped = await conn.fetchval(
            "SELECT to_regclass('organizations') IS NULL AND to_regclass('org_members') IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE column_name = 'org_id' AND table_name IN ('projects', 'api_keys'))"
        )
    assert dropped

    await _create_every_kind_of_account(store)
    assert await _projects_and_keys(store) == _expected()
    await _run_the_project_queries(store, "u-password", "proj_after")

    # A rename, and a name in use refused by the index on the account.
    renamed = await store.update_project("u-password", "proj_named", {"name": "Renamed"})
    assert renamed["name"] == "Renamed"
    with pytest.raises(asyncpg.UniqueViolationError) as refused:
        await store.create_project(project_id="proj_again", user_id="u-password", name="renamed")
    assert _is_duplicate_name(refused.value)

    # Cost recording, in USD and in the ledger's own counters.
    await store.increment_user_cost("u-password", 0.25, project_id="proj_named")
    await store.increment_user_cost_amount(
        "u-password", Decimal("0.5"), project_id=default_project_id("u-password")
    )
    assert (await store.get_project_spend("proj_named"))[0] == pytest.approx(0.25)
    assert (await store.get_project_spend(default_project_id("u-password")))[0] == pytest.approx(
        0.5
    )

    # A hard delete.
    await store.delete_user("u-password")
    claim = await store.begin_hard_delete_user("u-password")
    counts = await store.hard_delete_user("u-password", claim_token=claim)
    assert counts["users"] == 1
    async with store._pool.acquire() as conn:
        assert not await conn.fetchval("SELECT 1 FROM projects WHERE user_id = 'u-password'")
        assert not await conn.fetchval("SELECT 1 FROM users WHERE id = 'u-password'")


class _DroppedAfterTheCheck:
    """A connection on which ``organizations`` still exists when asked, and is gone at once."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    async def fetchval(self, query, *args):
        if "to_regclass('organizations')" in query:
            return "organizations"
        return await self._conn.fetchval(query, *args)


@pytest.mark.parametrize("database", ["head"], indirect=True)
async def test_a_table_dropped_after_the_check_costs_the_erasure_only_that_delete(database):
    """The next release's revision may drop ``organizations`` between the check and the delete."""
    from serving.storage.postgres_operational import _delete_legacy_organization

    async with database._pool.acquire() as conn, conn.transaction():
        await _delete_legacy_organization(_DroppedAfterTheCheck(conn), "u-gone")
        # The savepoint kept the erasure's transaction usable.
        assert await conn.fetchval("SELECT count(*) FROM users") == 0
