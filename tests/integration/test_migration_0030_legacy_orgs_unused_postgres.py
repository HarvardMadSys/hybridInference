"""``0030_legacy_orgs_unused``: the personal organizations of ``0015_projects`` stop mattering.

The release before it keeps running on the result, so part of this is what its
writes do afterwards, written here as the SQL that release issues. A release
from before ``0018_projects_owned_by_accounts`` must refuse to start on it.

Accounts, keys and projects are synthetic.
"""

from __future__ import annotations

import asyncpg
import pytest

from migrations import COMPAT_TABLE
from migrations.compat import SchemaNotReady, code_chain, read_state, require_schema
from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

PREVIOUS = "0029_orgs"
REVISION = "0030_legacy_orgs_unused"
FLOOR = "0018_projects_owned_by_accounts"
LEDGER = "0022_ledger_currency"
BRIDGES = (
    ("projects", "projects_adopt_legacy_owner"),
    ("account_quotas", "account_quotas_mirror_to_organization"),
    ("organizations", "organizations_carry_legacy_writes"),
)
NEW_INDEXES = ("idx_projects_user_name", "idx_projects_user_default")


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _personal_account(conn, user_id: str) -> None:
    """An account as the release before this revision provisions it."""
    await conn.execute(
        "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'h')",
        user_id,
        f"{user_id}@example.edu",
    )
    await conn.execute(
        "INSERT INTO organizations (id, name, kind) VALUES ($1, $2, 'personal') "
        "ON CONFLICT (id) DO NOTHING",
        f"org_p_{user_id}",
        user_id,
    )
    await conn.execute(
        "INSERT INTO org_members (org_id, user_id, role) VALUES ($1, $2, 'owner') "
        "ON CONFLICT (org_id, user_id) DO NOTHING",
        f"org_p_{user_id}",
        user_id,
    )
    await _project(conn, f"proj_d_{user_id}", user_id, "Default", default=True)


async def _project(conn, project_id: str, user_id: str | None, name: str, **fields) -> None:
    await conn.execute(
        "INSERT INTO projects (id, user_id, org_id, name, is_default) VALUES ($1, $2, $3, $4, $5)",
        project_id,
        user_id,
        fields.get("org_id", f"org_p_{user_id}"),
        name,
        fields.get("default", False),
    )


async def _ownerless_personal_project(conn, project_id: str, user_id: str) -> None:
    """A project the release before ``0018`` created while that revision ran: no owner."""
    await conn.execute("ALTER TABLE projects DISABLE TRIGGER projects_adopt_legacy_owner")
    await _project(conn, project_id, None, "Late", org_id=f"org_p_{user_id}")
    await conn.execute("ALTER TABLE projects ENABLE TRIGGER projects_adopt_legacy_owner")


async def _schema(conn) -> dict:
    """What the revision changes, as the catalog shows it."""
    return {
        "org_id_nullable": await conn.fetchval(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'projects' "
            "AND column_name = 'org_id'"
        ),
        "indexes": {
            row["indexname"]: row["indexdef"]
            for row in await conn.fetch(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() AND indexname = ANY($1::text[])",
                list(NEW_INDEXES),
            )
        },
        "bridges": sorted(
            row["tgname"]
            for row in await conn.fetch(
                "SELECT tgname FROM pg_trigger WHERE tgname = ANY($1::text[])",
                [trigger for _, trigger in BRIDGES],
            )
        ),
        "bridge_functions": sorted(
            row["proname"]
            for row in await conn.fetch(
                "SELECT proname FROM pg_proc WHERE proname = ANY($1::text[])",
                [trigger for _, trigger in BRIDGES],
            )
        ),
        "organizations_ledger_trigger": await conn.fetchval(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname = 'organizations_accounting_budget_amounts'"
        ),
    }


async def _owners(conn) -> dict:
    return {
        row["id"]: row["user_id"] for row in await conn.fetch("SELECT id, user_id FROM projects")
    }


@pytest.mark.parametrize("ledger_floor", [None, LEDGER], ids=["floor-unset", "floor-at-ledger"])
async def test_the_revision_raises_the_floor_and_hands_projects_to_their_accounts(
    scratch, ledger_floor
):
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _personal_account(conn, "u-a")
        await _project(conn, "proj_a_eval", "u-a", "Eval")
        await _personal_account(conn, "u-b")
        await _ownerless_personal_project(conn, "proj_b_late", "u-b")
        # A team organization of 0015: its projects have no account, and stay so.
        await conn.execute(
            "INSERT INTO organizations (id, name, kind) VALUES ('org_team', 'Team', 'team')"
        )
        await _project(conn, "proj_team", None, "Team work", org_id="org_team")
        if ledger_floor:
            # What the offline currency migration leaves (ops/accounting_currency.py).
            await conn.execute(
                f"INSERT INTO {COMPAT_TABLE} (id, oldest_compatible_revision, set_by_revision) "
                "VALUES (TRUE, $1, 'ops/accounting_currency.py')",
                ledger_floor,
            )
        assert (await _owners(conn))["proj_b_late"] is None

    await mig.upgrade(scratch)

    async with mig.connected(scratch) as conn:
        state = await read_state(conn)
        schema = await _schema(conn)
        owners = await _owners(conn)
    assert state.revision == REVISION
    assert state.floor == (ledger_floor or FLOOR)
    assert schema["org_id_nullable"] == "YES"
    assert schema["indexes"] == {
        "idx_projects_user_name": (
            "CREATE UNIQUE INDEX idx_projects_user_name ON public.projects "
            "USING btree (user_id, lower(name)) WHERE (status = 'active'::text)"
        ),
        "idx_projects_user_default": (
            "CREATE UNIQUE INDEX idx_projects_user_default ON public.projects "
            "USING btree (user_id) WHERE is_default"
        ),
    }
    assert schema["bridges"] == []
    assert schema["bridge_functions"] == []
    # The release before this one still requires it at startup.
    assert schema["organizations_ledger_trigger"] == 1
    assert owners == {
        "proj_d_u-a": "u-a",
        "proj_a_eval": "u-a",
        "proj_d_u-b": "u-b",
        "proj_b_late": "u-b",
        "proj_team": None,
    }


async def test_the_release_before_keeps_working_on_the_result(scratch):
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _personal_account(conn, "u-old")
    await mig.upgrade(scratch)

    async with mig.connected(scratch) as conn:
        # It provisions an account, a project and a key its own way ...
        await _personal_account(conn, "u-new")
        await _project(conn, "proj_new_ci", "u-new", "CI")
        await conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, project_id, org_id) "
            "VALUES ('h-new', 'hyi-new', 'u-new', 'u-new', 'proj_new_ci', 'org_p_u-new')"
        )
        # ... and writes the account quota, which no longer reaches the organization.
        await conn.execute(
            "INSERT INTO account_quotas (user_id, quota_daily_cost_usd, quota_monthly_cost_usd) "
            "VALUES ('u-new', 2, 20) ON CONFLICT (user_id) DO UPDATE SET "
            "quota_daily_cost_usd = EXCLUDED.quota_daily_cost_usd, "
            "quota_monthly_cost_usd = EXCLUDED.quota_monthly_cost_usd"
        )
        budget = await conn.fetchrow(
            "SELECT budget_daily_usd, budget_monthly_usd FROM organizations "
            "WHERE id = 'org_p_u-new'"
        )
        assert tuple(budget) == (None, None)

        # Its own name check: between two projects it wrote, PostgreSQL names
        # the older index, which is the one its 409 recognizes.
        with pytest.raises(asyncpg.UniqueViolationError) as created:
            await _project(conn, "proj_new_ci2", "u-new", "ci")
        assert created.value.constraint_name == "idx_projects_org_name"
        await _project(conn, "proj_new_other", "u-new", "Other")
        with pytest.raises(asyncpg.UniqueViolationError) as renamed:
            await conn.execute("UPDATE projects SET name = 'Ci' WHERE id = 'proj_new_other'")
        assert renamed.value.constraint_name == "idx_projects_org_name"
        # Against a project this release wrote, without org_id, the new index refuses.
        await _project(conn, "proj_old_named", "u-old", "Named", org_id=None)
        with pytest.raises(asyncpg.UniqueViolationError) as against_new:
            await _project(conn, "proj_old_named2", "u-old", "NAMED")
        assert against_new.value.constraint_name == "idx_projects_user_name"


@pytest.mark.parametrize(
    ("duplicate", "ids"),
    [
        (("proj_team_eval", "SECRET EVAL", False), "one name: proj_a_eval, proj_team_eval"),
        (
            ("proj_team_default", "Team default", True),
            "two Default projects: proj_d_u-a, proj_team_default",
        ),
    ],
    ids=["one-name", "two-defaults"],
)
async def test_projects_an_account_cannot_tell_apart_stop_the_revision(scratch, duplicate, ids):
    """The indexes on the organization allowed them: they belong to two organizations."""
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _personal_account(conn, "u-a")
        await _project(conn, "proj_a_eval", "u-a", "Secret Eval")
        await _personal_account(conn, "u-b")
        await _ownerless_personal_project(conn, "proj_b_late", "u-b")
        await conn.execute(
            "INSERT INTO organizations (id, name, kind) VALUES ('org_team', 'Team', 'team')"
        )
        project_id, name, default = duplicate
        await _project(conn, project_id, "u-a", name, org_id="org_team", default=default)
        before = (await _schema(conn), await _owners(conn), await read_state(conn))

    with pytest.raises(Exception, match=ids) as refused:
        await mig.upgrade(scratch)

    # Ids only: a name is user content, and ends up in deploy logs.
    assert "Secret Eval" not in str(refused.value)
    assert "SECRET EVAL" not in str(refused.value)
    async with mig.connected(scratch) as conn:
        # Nothing changed, the adoption included.
        assert (await _schema(conn), await _owners(conn), await read_state(conn)) == before
    assert before[2].revision == PREVIOUS
    assert before[1]["proj_b_late"] is None


async def test_only_code_from_0018_on_starts_on_the_result(scratch):
    await mig.upgrade(scratch)
    chain = code_chain()

    def through(revision: str) -> tuple[str, ...]:
        return chain[: chain.index(revision) + 1]

    async with mig.connected(scratch) as conn:
        with pytest.raises(SchemaNotReady, match=f"no longer supports code older than {FLOOR}"):
            await require_schema(conn, chain=through("0017_revoke_scoped_keys"))
        # The release that stopped reading the organizations, and the release before this one.
        for revision in (FLOOR, PREVIOUS):
            assert (await require_schema(conn, chain=through(revision))).floor == FLOOR
        assert (await require_schema(conn)).revision == REVISION
