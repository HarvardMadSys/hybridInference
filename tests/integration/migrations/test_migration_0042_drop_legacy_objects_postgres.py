"""``0042_drop_legacy_objects``: what only older releases used is dropped.

The personal organizations of ``0015_projects``, the rollback mirror of
``0014_legacy_catalog_mirror``, the withdrawn agent invitations of
``0016_agent_provisioning`` and the grants' old ``allowed_mcp`` column go,
``projects.user_id`` becomes ``NOT NULL``, and a release from before
``0030_legacy_orgs_unused`` refuses to start on the result.

Accounts, keys and projects are synthetic.
"""

from __future__ import annotations

import json

import pytest

from migrations.compat import SchemaNotReady, code_chain, read_state, require_schema
from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

PREVIOUS = "0041_application_accounts"
REVISION = "0042_drop_legacy_objects"
FLOOR = "0030_legacy_orgs_unused"

DROPPED_TABLES = (
    "organizations",
    "org_members",
    "route_catalog",
    "agent_invite_tokens",
    "agent_provisioned_accounts",
)
DROPPED_COLUMNS = (
    ("projects", "org_id"),
    ("api_keys", "org_id"),
    ("api_keys", "credential_scope"),
    ("agent_grants", "allowed_mcp"),
)


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _account(conn, user_id: str) -> None:
    """An account with a Default project and a key, as the release before writes them."""
    await conn.execute(
        "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'h')",
        user_id,
        f"{user_id}@example.edu",
    )
    await conn.execute(
        "INSERT INTO projects (id, user_id, name, is_default) VALUES ($1, $2, 'Default', TRUE)",
        f"proj_d_{user_id}",
        user_id,
    )
    await conn.execute(
        "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, project_id) "
        "VALUES ($1, $1, $2, $2, $3)",
        f"h-{user_id}",
        user_id,
        f"proj_d_{user_id}",
    )


async def _what_older_releases_left(conn) -> None:
    """Rows only a release from before ``0030`` (or ``0017``, or ``0012``) wrote."""
    await conn.execute(
        "INSERT INTO organizations (id, name, kind) VALUES ('org_p_u-a', 'u-a', 'personal')"
    )
    await conn.execute(
        "INSERT INTO org_members (org_id, user_id, role) VALUES ('org_p_u-a', 'u-a', 'owner')"
    )
    await conn.execute("UPDATE projects SET org_id = 'org_p_u-a' WHERE user_id = 'u-a'")
    await conn.execute(
        "UPDATE api_keys SET org_id = 'org_p_u-a', credential_scope = 'agent' WHERE user_id = 'u-a'"
    )
    await conn.execute(
        "INSERT INTO agent_invite_tokens (token_hash, agent_account_id, email, expires_at) "
        "VALUES ('t-hash', 'agent-1', 'u-a@example.edu', NOW())"
    )
    await conn.execute(
        "INSERT INTO agent_provisioned_accounts (agent_account_id, user_id) "
        "VALUES ('agent-1', 'u-a')"
    )
    # As the service created the table before the versioned migrations.
    await conn.execute(
        "ALTER TABLE agent_grants ADD COLUMN allowed_mcp JSONB NOT NULL DEFAULT '[]'::jsonb"
    )


async def _schema(conn) -> dict:
    """What the revision changes, as the catalog shows it."""
    tables = [
        table
        for table in DROPPED_TABLES
        if await conn.fetchval("SELECT to_regclass($1)", table) is not None
    ]
    return {
        "tables": sorted(tables),
        "columns": sorted(
            (row["table_name"], row["column_name"])
            for row in await conn.fetch(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND (table_name, column_name) IN "
                "(SELECT * FROM unnest($1::text[], $2::text[]))",
                [table for table, _ in DROPPED_COLUMNS],
                [column for _, column in DROPPED_COLUMNS],
            )
        ),
        "user_id_nullable": await conn.fetchval(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'projects' "
            "AND column_name = 'user_id'"
        ),
        "mirror": await conn.fetchval(
            "SELECT count(*) FROM pg_trigger WHERE tgname = 'legacy_catalog_mirror'"
        )
        + await conn.fetchval(
            "SELECT count(*) FROM pg_proc WHERE proname = 'mirror_legacy_catalog'"
        ),
        "organizations_ledger_trigger": await conn.fetchval(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname = 'organizations_accounting_budget_amounts'"
        ),
    }


async def _rows(conn) -> dict:
    return {
        "projects": {
            row["id"]: row["user_id"]
            for row in await conn.fetch("SELECT id, user_id FROM projects ORDER BY id")
        },
        "keys": {
            row["key_hash"]: row["project_id"]
            for row in await conn.fetch("SELECT key_hash, project_id FROM api_keys ORDER BY 1")
        },
    }


async def test_the_revision_drops_the_legacy_objects_and_raises_the_floor(scratch):
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _account(conn, "u-a")
        await _account(conn, "u-b")
        await _what_older_releases_left(conn)
        before = await _schema(conn)
        rows = await _rows(conn)
    assert before["tables"] == sorted(DROPPED_TABLES)
    assert before["columns"] == sorted(DROPPED_COLUMNS)
    assert before["user_id_nullable"] == "YES"
    assert before["mirror"] == 2
    assert before["organizations_ledger_trigger"] == 1

    await mig.upgrade(scratch, REVISION)
    async with mig.connected(scratch) as conn:
        state = await read_state(conn)
        after = await _schema(conn)
        # The accounts' projects and keys are untouched.
        assert await _rows(conn) == rows
        # A catalog write is no longer mirrored anywhere.
        await conn.execute(
            "INSERT INTO app_config (key, value, source) VALUES ('MODEL_CATALOG', $1, 'admin') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            json.dumps({"models": []}),
        )
    assert state.revision == REVISION
    assert state.floor == FLOOR
    assert after == {
        "tables": [],
        "columns": [],
        "user_id_nullable": "NO",
        "mirror": 0,
        "organizations_ledger_trigger": 0,
    }


async def test_a_project_without_an_account_stops_the_revision(scratch):
    """A ``team`` project of ``0015`` has no owner: refused by id, and nothing changes."""
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _account(conn, "u-a")
        await conn.execute(
            "INSERT INTO organizations (id, name, kind) VALUES ('org_team', 'Team', 'team')"
        )
        await conn.execute(
            "INSERT INTO projects (id, org_id, name) VALUES ('proj_team', 'org_team', 'Secret')"
        )
        before = (await _schema(conn), await _rows(conn), await read_state(conn))
    with pytest.raises(Exception, match="projects without an owning account: proj_team") as refused:
        await mig.upgrade(scratch)
    # Ids only: a name is user content, and ends up in deploy logs.
    assert "Secret" not in str(refused.value)
    async with mig.connected(scratch) as conn:
        assert (await _schema(conn), await _rows(conn), await read_state(conn)) == before
    assert before[2].revision == PREVIOUS


async def test_only_code_from_0030_on_starts_on_the_result(scratch):
    await mig.upgrade(scratch, REVISION)
    chain = code_chain()

    def through(revision: str) -> tuple[str, ...]:
        return chain[: chain.index(revision) + 1]

    async with mig.connected(scratch) as conn:
        with pytest.raises(SchemaNotReady, match=f"no longer supports code older than {FLOOR}"):
            await require_schema(conn, chain=through("0029_orgs"))
        for revision in (FLOOR, PREVIOUS):
            assert (await require_schema(conn, chain=through(revision))).floor == FLOOR
        assert (await require_schema(conn, chain=through(REVISION))).revision == REVISION
