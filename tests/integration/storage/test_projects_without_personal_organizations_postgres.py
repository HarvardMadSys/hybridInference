"""Accounts, keys and projects without the personal organizations of ``0015_projects``.

Since ``0030_legacy_orgs_unused`` nothing writes ``organizations``,
``org_members``, ``projects.org_id`` or ``api_keys.org_id``. The release that
drops them (``0031``) may run while this code serves, and this code is the
oldest a rollback may return to afterwards: it must run on that schema too.
Here the drops are applied by hand to a database of the test's own.

Accounts and keys are synthetic.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from serving.storage.postgres_operational import PostgresOperationalStore
from serving.storage.project_backfill import backfill_projects, default_project_id
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]

#: What the contract revision after ``0030_legacy_orgs_unused`` drops.
RELEASE_2_DROPS = (
    "ALTER TABLE projects DROP COLUMN org_id",
    "ALTER TABLE api_keys DROP COLUMN org_id",
    "DROP TABLE org_members",
    "DROP TABLE organizations",
    "ALTER TABLE projects ALTER COLUMN user_id SET NOT NULL",
)

#: Every way an account comes to exist, and the one that holds the first key.
ACCOUNTS = ("u-admin", "u-password", "u-service", "u-phone", "u-sso", "u-bare")


@pytest_asyncio.fixture
async def database(request):
    """A store on a scratch database at head; ``request.param`` "dropped" applies the drops."""
    async with mig.scratch_database() as name:
        await mig.upgrade(name)
        pool = await postgres.create_pool(database=name, min_size=1, max_size=4)
        try:
            if request.param == "dropped":
                async with pool.acquire() as conn:
                    for statement in RELEASE_2_DROPS:
                        await conn.execute(statement)
            yield PostgresOperationalStore(pool)
        finally:
            await pool.close()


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


@pytest.mark.parametrize("database", ["release-1"], indirect=True)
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
