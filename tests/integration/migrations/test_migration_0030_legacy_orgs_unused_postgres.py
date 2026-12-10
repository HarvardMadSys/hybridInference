"""``0030_legacy_orgs_unused``: the personal organizations of ``0015_projects`` stop mattering.

The release before it keeps running on the result, so part of this is what its
writes do afterwards, written here as the SQL that release issues. A release
from before ``0018_projects_owned_by_accounts`` must refuse to start on it.

Accounts, keys and projects are synthetic.
"""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from migrations import COMPAT_TABLE, __main__ as cli
from migrations.compat import SchemaNotReady, code_chain, read_state, require_schema
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

PREVIOUS = "0029_orgs"
REVISION = "0030_legacy_orgs_unused"
FLOOR = "0018_projects_owned_by_accounts"
LEDGER = "0022_ledger_currency"
#: The last revision with the organizations, which ``0042_drop_legacy_objects`` drops.
WITH_ORGANIZATIONS = "0041_application_accounts"
BRIDGES = (
    ("projects", "projects_adopt_legacy_owner"),
    ("account_quotas", "account_quotas_mirror_to_organization"),
    ("organizations", "organizations_carry_legacy_writes"),
)
NEW_INDEXES = ("idx_projects_user_name", "idx_projects_user_default")

#: What every write of an account's keys or quota takes first in the release
#: before this one (``_lock_account_keys``).
KEY_WRITERS_LOCK = (
    "SELECT pg_advisory_xact_lock_shared(hashtextextended('hybridinference:api-keys', 0))"
)
#: The same lock, exclusive: a write that spans accounts (``_lock_all_account_keys``).
ALL_KEY_WRITERS_LOCK = (
    "SELECT pg_advisory_xact_lock(hashtextextended('hybridinference:api-keys', 0))"
)
#: That release's key lookup of every request: ``projects``, then ``account_quotas``.
KEY_LOOKUP = (
    "SELECT k.id FROM api_keys k LEFT JOIN users u ON u.id = k.user_id "
    "LEFT JOIN projects p ON p.id = k.project_id AND p.status = 'active' "
    "LEFT JOIN account_quotas aq ON aq.user_id = k.user_id WHERE k.key_hash = 'h-a'"
)
#: Its quota lookup of a session (``get_quota_context_for_user``): the other order.
QUOTA_LOOKUP = (
    "SELECT k.id FROM api_keys k LEFT JOIN users u ON u.id = k.user_id "
    "LEFT JOIN account_quotas aq ON aq.user_id = k.user_id "
    "LEFT JOIN projects p ON p.user_id = k.user_id AND p.is_default AND p.status = 'active' "
    "WHERE k.user_id = 'u-a'"
)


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

    await mig.upgrade(scratch, REVISION)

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
    await mig.upgrade(scratch, WITH_ORGANIZATIONS)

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
    await mig.upgrade(scratch, REVISION)
    chain = code_chain()

    def through(revision: str) -> tuple[str, ...]:
        return chain[: chain.index(revision) + 1]

    async with mig.connected(scratch) as conn:
        with pytest.raises(SchemaNotReady, match=f"no longer supports code older than {FLOOR}"):
            await require_schema(conn, chain=through("0017_revoke_scoped_keys"))
        # The release that stopped reading the organizations, and the release before this one.
        for revision in (FLOOR, PREVIOUS):
            assert (await require_schema(conn, chain=through(revision))).floor == FLOOR
        assert (await require_schema(conn, chain=through(REVISION))).revision == REVISION


# -- the release before keeps serving while the revision runs --------------------------


async def _serving(scratch, monkeypatch) -> None:
    """A database at the previous revision with an account, its quota and a key in use."""
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _personal_account(conn, "u-a")
        await conn.execute(
            "INSERT INTO account_quotas (user_id, quota_daily_cost_usd) VALUES ('u-a', 5)"
        )
        await conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, project_id, org_id) "
            "VALUES ('h-a', 'hyi-a', 'u-a', 'u-a', 'proj_d_u-a', 'org_p_u-a')"
        )
    # ``python -m migrations upgrade``, as a deploy runs it, on this database.
    for name, value in postgres.target().app_env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DB_NAME", scratch)


def _upgrade() -> asyncio.Future:
    # Up to this revision: the ones after it are not what these tests time.
    return asyncio.ensure_future(asyncio.to_thread(cli.upgrade, REVISION))


#: A backend of this database that waits for a lock it has not been granted:
#: not one of ``$1``, ``$3`` when given; ``$2`` names the table, NULL an
#: advisory lock.
_WAITING = (
    "SELECT a.pid FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid AND NOT l.granted "
    "WHERE a.datname = current_database() AND a.wait_event_type = 'Lock' "
    "AND a.pid <> ALL($1::int[]) AND ($3::int IS NULL OR a.pid = $3::int) "
    "AND CASE WHEN $2::text IS NULL THEN l.locktype = 'advisory' "
    "ELSE l.relation = to_regclass($2::text) END "
    "LIMIT 1"
)


async def _until_waiting(scratch, *, besides=(), pid=None, table=None, timeout=10.0) -> int:
    """The pid of a backend, *pid* or any not of *besides*, once it waits for a lock on *table*.

    *table* None: an advisory lock. Polled, never a fixed sleep: the test fails
    after *timeout* seconds instead of going on before the wait began.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    async with mig.connected(scratch) as watch:
        while (found := await watch.fetchval(_WAITING, list(besides), table, pid)) is None:
            if loop.time() >= deadline:
                pytest.fail(f"nothing waited for a lock on {table or 'the advisory lock'}")
            await asyncio.sleep(0.02)
    return found


async def test_a_key_creation_in_flight_finishes_and_the_revision_waits_for_it(
    scratch, monkeypatch
):
    """Key creation reads ``account_quotas`` before ``projects``: the order opposite the revision's."""
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as writer:
        transaction = writer.transaction()
        await transaction.start()
        await writer.execute(KEY_WRITERS_LOCK)
        await writer.fetch("SELECT * FROM account_quotas WHERE user_id = 'u-a'")
        run = _upgrade()
        await _until_waiting(scratch, besides=[writer.get_server_pid()])
        await asyncio.wait_for(writer.fetch("SELECT 1 FROM projects WHERE id = 'proj_d_u-a'"), 3)
        await writer.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, project_id, org_id) "
            "VALUES ('h-b', 'hyi-b', 'u-a', 'u-a', 'proj_d_u-a', 'org_p_u-a')"
        )
        await transaction.commit()
        assert await asyncio.wait_for(run, 30) == 0
    async with mig.connected(scratch) as conn:
        assert (await read_state(conn)).revision == REVISION


@pytest.mark.parametrize("lookup", [KEY_LOOKUP, QUOTA_LOOKUP], ids=["key", "session-quota"])
async def test_a_lookup_of_a_request_waits_for_the_revision_and_is_answered(
    scratch, monkeypatch, lookup
):
    """The two lookups read ``projects`` and ``account_quotas`` in opposite orders."""
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as slow, mig.connected(scratch) as request:
        # A slow request that read a key with its project and quota, still open:
        # the revision waits for it.
        transaction = slow.transaction()
        await transaction.start()
        await slow.fetch(KEY_LOOKUP)
        run = _upgrade()
        ours = [slow.get_server_pid(), request.get_server_pid()]
        await _until_waiting(scratch, besides=ours, table="projects")
        answered = asyncio.ensure_future(request.fetch(lookup))
        # Queued behind the revision; the quota lookup holds account_quotas meanwhile.
        await _until_waiting(scratch, pid=ours[1], table="projects")
        assert not run.done()
        await transaction.commit()
        assert await asyncio.wait_for(run, 30) == 0
        assert len(await asyncio.wait_for(answered, 10)) == 1


async def test_a_deadlock_with_the_running_release_exits_75(scratch, monkeypatch, capsys):
    """Creating a service account takes the advisory lock after its first writes.

    Which of two deadlocked transactions PostgreSQL ends is not left to a race:
    it ends the one whose own deadlock check finds the cycle. Here the account's
    write asks for the advisory lock first, queued behind the revision while
    another key write holds it, and checks only after 30 s. The revision gets the
    lock, then waits for ``organizations`` with the cycle already there: its
    check, a second later, finds it.
    """
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as writer, mig.connected(scratch) as holder:
        # A key write that spans accounts, a role's quota, holds the advisory lock.
        held = holder.transaction()
        await held.start()
        await holder.execute(ALL_KEY_WRITERS_LOCK)
        transaction = writer.transaction()
        await transaction.start()
        await writer.execute("SET LOCAL deadlock_timeout = '30s'")
        await writer.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ('u-svc', NULL, 'h')"
        )
        await writer.execute(
            "INSERT INTO organizations (id, name, kind) VALUES ('org_p_u-svc', 'u-svc', 'personal')"
        )
        await _project(writer, "proj_d_u-svc", "u-svc", "Default", default=True)
        ours = [writer.get_server_pid(), holder.get_server_pid()]
        run = _upgrade()
        await _until_waiting(scratch, besides=ours)
        locked = asyncio.ensure_future(writer.execute(KEY_WRITERS_LOCK))
        await _until_waiting(scratch, pid=ours[0])
        await held.commit()

        assert await asyncio.wait_for(run, 30) == cli.EXIT_RETRY
        # PostgreSQL ended the revision; the write goes on.
        await asyncio.wait_for(locked, 5)
        await transaction.commit()
    # Ended by PostgreSQL's deadlock check, not by the lock timeout, whose
    # message also says to run it again.
    assert "it deadlocked with a transaction of the running release" in capsys.readouterr().err
    async with mig.connected(scratch) as conn:
        assert (await read_state(conn)).revision == PREVIOUS
    assert await asyncio.to_thread(cli.upgrade, "head") == 0
