"""``0033_drop_legacy_orgs``: the personal organizations of ``0015_projects`` are dropped.

The release before it (any code from ``0030_legacy_orgs_unused`` on) keeps
serving while it runs, so part of this is what that release's transactions do
meanwhile, written here as the SQL that release issues. A release from before
``0030`` must refuse to start on the result.

Accounts, keys and projects are synthetic.
"""

from __future__ import annotations

import asyncio

import pytest

from migrations import COMPAT_TABLE, __main__ as cli
from migrations.compat import SchemaNotReady, code_chain, read_state, require_schema
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

#: The revision before this one. The floor is the release that stopped writing the organizations.
PREVIOUS = "0032_stats_retained_country"
REVISION = "0033_drop_legacy_orgs"
FLOOR = "0030_legacy_orgs_unused"
#: Where ``0030`` leaves the floor: its own, or the offline currency migration's.
FLOORS_BEFORE = ("0018_projects_owned_by_accounts", "0022_ledger_currency")
DROPPED_TABLES = ("organizations", "org_members")
DROPPED_INDEXES = ("idx_projects_org_name", "idx_projects_org_default", "idx_org_members_user")

#: The release before's key lookup of every request: ``api_keys``, ``users``, ``projects``.
KEY_LOOKUP = (
    "SELECT k.id FROM api_keys k LEFT JOIN users u ON u.id = k.user_id "
    "LEFT JOIN projects p ON p.id = k.project_id AND p.status = 'active' "
    "LEFT JOIN account_quotas aq ON aq.user_id = k.user_id WHERE k.key_hash = 'h-a'"
)
#: Its quota lookup of a session (``get_quota_context_for_user``).
QUOTA_LOOKUP = (
    "SELECT k.id FROM api_keys k LEFT JOIN users u ON u.id = k.user_id "
    "LEFT JOIN account_quotas aq ON aq.user_id = k.user_id "
    "LEFT JOIN projects p ON p.user_id = k.user_id AND p.is_default AND p.status = 'active' "
    "WHERE k.user_id = 'u-a'"
)
#: What every write of an account's keys or quota takes first (``_lock_account_keys``).
KEY_WRITERS_LOCK = (
    "SELECT pg_advisory_xact_lock_shared(hashtextextended('hybridinference:api-keys', 0))"
)
#: What a key creation reads next: a suspended account gets no key (``_insert_key``).
KEY_OWNER_STATUS = "SELECT status FROM users WHERE id = $1"
#: A sign-up's Default project and its keys (``ensure_default_project``).
DEFAULT_PROJECT = (
    "INSERT INTO projects (id, user_id, name, is_default) "
    "VALUES ($1, $2, 'Default', TRUE) ON CONFLICT (id) DO NOTHING"
)
ATTACH_KEYS = "UPDATE api_keys SET project_id = $1 WHERE user_id = $2 AND project_id IS NULL"


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _account_of_release_0(conn, user_id: str) -> None:
    """An account, its Default project and a key as the release before ``0030`` wrote them."""
    await conn.execute(
        "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'h')",
        user_id,
        f"{user_id}@example.edu",
    )
    await conn.execute(
        "INSERT INTO organizations (id, name, kind) VALUES ($1, $2, 'personal')",
        f"org_p_{user_id}",
        user_id,
    )
    await conn.execute(
        "INSERT INTO org_members (org_id, user_id, role) VALUES ($1, $2, 'owner')",
        f"org_p_{user_id}",
        user_id,
    )
    await conn.execute(
        "INSERT INTO projects (id, user_id, org_id, name, is_default) "
        "VALUES ($1, $2, $3, 'Default', TRUE)",
        f"proj_d_{user_id}",
        user_id,
        f"org_p_{user_id}",
    )
    await conn.execute(
        "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, project_id, org_id) "
        "VALUES ($1, $1, $2, $2, $3, $4)",
        f"h-{user_id}",
        user_id,
        f"proj_d_{user_id}",
        f"org_p_{user_id}",
    )


async def _account_of_release_1(conn, user_id: str) -> None:
    """The same as the release with ``0030`` writes it: no organization, no ``org_id``."""
    await conn.execute(
        "INSERT INTO users (id, email, password_hash) VALUES ($1, $2, 'h')",
        user_id,
        f"{user_id}@example.edu",
    )
    await conn.execute(DEFAULT_PROJECT, f"proj_d_{user_id}", user_id)
    await conn.execute(
        "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, project_id) "
        "VALUES ($1, $1, $2, $2, $3)",
        f"h-{user_id}",
        user_id,
        f"proj_d_{user_id}",
    )


async def _schema(conn) -> dict:
    """What the revision changes, as the catalog shows it."""
    return {
        "tables": sorted(
            [
                name
                for name in DROPPED_TABLES
                if await conn.fetchval("SELECT to_regclass($1)", name) is not None
            ]
        ),
        "org_id": sorted(
            row["table_name"]
            for row in await conn.fetch(
                "SELECT table_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND column_name = 'org_id' "
                "AND table_name = ANY($1::text[])",
                ["projects", "api_keys"],
            )
        ),
        "indexes": sorted(
            row["indexname"]
            for row in await conn.fetch(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = current_schema() AND indexname = ANY($1::text[])",
                list(DROPPED_INDEXES),
            )
        ),
        "foreign_keys_on_users": sorted(
            row["conname"]
            for row in await conn.fetch(
                "SELECT conname FROM pg_constraint "
                "WHERE contype = 'f' AND confrelid = 'users'::regclass"
            )
        ),
        "organizations_ledger_trigger": await conn.fetchval(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname = 'organizations_accounting_budget_amounts'"
        ),
        "user_id_nullable": await conn.fetchval(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'projects' "
            "AND column_name = 'user_id'"
        ),
    }


async def _rows(conn) -> dict:
    return {
        "projects": {
            row["id"]: (row["user_id"], row["name"], row["is_default"])
            for row in await conn.fetch("SELECT id, user_id, name, is_default FROM projects")
        },
        "keys": {
            row["key_hash"]: (row["user_id"], row["project_id"])
            for row in await conn.fetch("SELECT key_hash, user_id, project_id FROM api_keys")
        },
    }


@pytest.mark.parametrize("floor_before", FLOORS_BEFORE, ids=["floor-0018", "floor-ledger"])
async def test_the_revision_drops_the_organizations_and_raises_the_floor(scratch, floor_before):
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _account_of_release_0(conn, "u-old")
        await _account_of_release_1(conn, "u-new")
        await conn.execute(
            "INSERT INTO projects (id, user_id, name) VALUES ('proj_new_ci', 'u-new', 'CI')"
        )
        # A team organization of 0015 without projects goes with the table.
        await conn.execute(
            "INSERT INTO organizations (id, name, kind) VALUES ('org_team', 'Team', 'team')"
        )
        await conn.execute(
            f"UPDATE {COMPAT_TABLE} SET oldest_compatible_revision = $1", floor_before
        )
        before = await _schema(conn)
        rows = await _rows(conn)
    assert before["tables"] == sorted(DROPPED_TABLES)
    assert before["org_id"] == ["api_keys", "projects"]
    assert before["indexes"] == sorted(DROPPED_INDEXES)
    assert before["user_id_nullable"] == "YES"

    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        state = await read_state(conn)
        schema = await _schema(conn)
        assert await _rows(conn) == rows
    assert (state.revision, state.floor) == (REVISION, FLOOR)
    # Every other foreign key to an account stays.
    assert set(schema.pop("foreign_keys_on_users")) == set(before["foreign_keys_on_users"]) - {
        "org_members_user_id_fkey"
    }
    assert schema == {
        "tables": [],
        "org_id": [],
        "indexes": [],
        "organizations_ledger_trigger": 0,
        "user_id_nullable": "NO",
    }


async def test_ownerless_projects_stop_the_revision_and_are_named(scratch):
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _account_of_release_0(conn, "u-a")
        await conn.execute(
            "INSERT INTO organizations (id, name, kind) VALUES ('org_team', 'Team', 'team')"
        )
        for project_id, name in (("proj_team_b", "Secret B"), ("proj_team_a", "Secret A")):
            await conn.execute(
                "INSERT INTO projects (id, user_id, org_id, name) VALUES ($1, NULL, 'org_team', $2)",
                project_id,
                name,
            )
        before = (await _schema(conn), await _rows(conn), await read_state(conn))

    ids = "projects without an owning account: proj_team_a, proj_team_b"
    with pytest.raises(Exception, match=ids) as refused:
        await mig.upgrade(scratch, REVISION)

    # Ids only: a name is user content, and ends up in deploy logs.
    assert "Secret" not in str(refused.value)
    # The hint names the two ways out.
    hint = refused.value.orig.__cause__.hint
    assert "UPDATE projects SET user_id" in hint
    assert "DELETE FROM projects WHERE id" in hint
    async with mig.connected(scratch) as conn:
        assert (await _schema(conn), await _rows(conn), await read_state(conn)) == before
    assert before[2].revision == PREVIOUS


async def test_the_command_shows_the_way_out_of_the_refusal(scratch, monkeypatch, capsys):
    """``python -m migrations upgrade`` prints the hint of the refusal, not only its message."""
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await conn.execute(
            "INSERT INTO organizations (id, name, kind) VALUES ('org_team', 'Team', 'team')"
        )
        await conn.execute(
            "INSERT INTO projects (id, user_id, org_id, name) "
            "VALUES ('proj_team', NULL, 'org_team', 'Secret')"
        )
    _command_on(scratch, monkeypatch)

    with pytest.raises(Exception, match="projects without an owning account: proj_team"):
        await asyncio.to_thread(cli.upgrade, REVISION)

    err = capsys.readouterr().err
    assert "HINT: Give each project its account" in err
    assert "DELETE FROM projects WHERE id = '<id>'" in err
    async with mig.connected(scratch) as conn:
        assert (await read_state(conn)).revision == PREVIOUS


async def test_only_code_from_0030_on_starts_on_the_result(scratch):
    await mig.upgrade(scratch, REVISION)
    chain = code_chain()

    def through(revision: str) -> tuple[str, ...]:
        return chain[: chain.index(revision) + 1]

    async with mig.connected(scratch) as conn:
        # The release before 0030 still writes the organizations.
        with pytest.raises(SchemaNotReady, match=f"no longer supports code older than {FLOOR}"):
            await require_schema(conn, chain=through("0029_orgs"))
        # The release that stopped writing them, the oldest a rollback may return to.
        assert (await require_schema(conn, chain=through(FLOOR))).floor == FLOOR
        assert (await require_schema(conn, chain=through(REVISION))).revision == REVISION


async def test_a_fresh_install_runs_every_revision_to_this_one(scratch):
    """From ``0001_baseline`` on an empty database, as a new installation migrates."""
    await mig.upgrade(scratch, REVISION)

    async with mig.connected(scratch) as conn:
        state = await read_state(conn)
        schema = await _schema(conn)
        # Made by 0030, which ran before this one.
        made_by_0030 = await conn.fetchval("SELECT to_regclass('idx_projects_user_name')")
    assert (state.revision, state.floor) == (REVISION, FLOOR)
    assert (schema["tables"], schema["org_id"], schema["indexes"]) == ([], [], [])
    assert schema["user_id_nullable"] == "NO"
    assert made_by_0030 is not None


# -- the release before keeps serving while the revision runs --------------------------


async def _serving(scratch, monkeypatch) -> None:
    """A database at the previous revision with an account, its quota and a key in use."""
    await mig.upgrade(scratch, PREVIOUS)
    async with mig.connected(scratch) as conn:
        await _account_of_release_1(conn, "u-a")
        await conn.execute("UPDATE api_keys SET key_hash = 'h-a' WHERE key_hash = 'h-u-a'")
        await conn.execute(
            "INSERT INTO account_quotas (user_id, quota_daily_cost_usd) VALUES ('u-a', 5)"
        )
    _command_on(scratch, monkeypatch)


def _command_on(scratch, monkeypatch) -> None:
    """Point ``python -m migrations upgrade``, as a deploy runs it, at this database."""
    for name, value in postgres.target().app_env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DB_NAME", scratch)


def _upgrade() -> asyncio.Future:
    return asyncio.ensure_future(asyncio.to_thread(cli.upgrade, REVISION))


async def _revision(scratch) -> str | None:
    async with mig.connected(scratch) as conn:
        return (await read_state(conn)).revision


@pytest.mark.parametrize("lookup", [KEY_LOOKUP, QUOTA_LOOKUP], ids=["key", "session-quota"])
async def test_a_lookup_of_a_request_waits_for_the_revision_and_is_answered(
    scratch, monkeypatch, lookup
):
    """Both lookups take ``api_keys`` first, so they queue behind the revision holding nothing."""
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as slow, mig.connected(scratch) as request:
        # A slow request that read a key with its account and project, still open.
        transaction = slow.transaction()
        await transaction.start()
        await slow.fetch(KEY_LOOKUP)
        run = _upgrade()
        ours = [slow.get_server_pid(), request.get_server_pid()]
        await mig.until_waiting(scratch, besides=ours, table="api_keys")
        answered = asyncio.ensure_future(request.fetch(lookup))
        await mig.until_waiting(scratch, pid=ours[1], table="api_keys")
        assert not run.done()
        await transaction.commit()
        assert await asyncio.wait_for(run, 30) == 0
        assert len(await asyncio.wait_for(answered, 10)) == 1
    assert await _revision(scratch) == REVISION


async def test_a_key_creation_in_flight_finishes_and_the_revision_waits_for_it(
    scratch, monkeypatch
):
    """Key creation reads ``users`` and ``api_keys``, then ``projects``, then writes ``api_keys``."""
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as writer:
        transaction = writer.transaction()
        await transaction.start()
        await writer.execute(KEY_WRITERS_LOCK)
        await writer.fetchval(KEY_OWNER_STATUS, "u-a")
        await writer.fetchval(
            "SELECT COUNT(*) FROM api_keys WHERE user_id = 'u-a' AND status = 'active'"
        )
        run = _upgrade()
        await mig.until_waiting(scratch, besides=[writer.get_server_pid()], table="api_keys")
        await asyncio.wait_for(
            writer.fetch(
                "SELECT 1 FROM projects WHERE id = 'proj_d_u-a' AND user_id = 'u-a' "
                "AND status = 'active'"
            ),
            3,
        )
        await writer.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, project_id) "
            "VALUES ('h-b', 'hyi-b', 'u-a', 'u-a', 'proj_d_u-a')"
        )
        await transaction.commit()
        assert await asyncio.wait_for(run, 30) == 0
    assert await _revision(scratch) == REVISION


async def test_a_sign_up_in_flight_finishes_while_the_revision_tries_again(scratch, monkeypatch):
    """A sign-up writes ``users`` and ``projects`` before ``api_keys``: the order opposite the lookups'."""
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as signup:
        transaction = signup.transaction()
        await transaction.start()
        await signup.execute(
            "INSERT INTO users (id, email, password_hash) VALUES ('u-new', 'new@example.edu', 'h')"
        )
        await signup.execute(DEFAULT_PROJECT, "proj_d_u-new", "u-new")
        run = _upgrade()
        # The revision found users taken.
        await mig.until_blocked(scratch, besides=[signup.get_server_pid()])
        await asyncio.wait_for(signup.execute(ATTACH_KEYS, "proj_d_u-new", "u-new"), 3)
        await transaction.commit()
        assert await asyncio.wait_for(run, 30) == 0
    assert await _revision(scratch) == REVISION


async def test_a_service_account_in_flight_finishes_where_0030_could_deadlock(scratch, monkeypatch):
    """It holds ``users``, ``projects`` and ``api_keys`` before it takes the advisory lock.

    ``0030`` holds that lock while it waits for a table, and deadlocks with
    this write; this revision never takes it.
    """
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as writer:
        transaction = writer.transaction()
        await transaction.start()
        await writer.execute(
            "INSERT INTO users (id, email, password_hash, login_name, is_service_account) "
            "VALUES ('u-svc', NULL, 'h', 'svc', TRUE)"
        )
        await writer.execute(DEFAULT_PROJECT, "proj_d_u-svc", "u-svc")
        await writer.execute(ATTACH_KEYS, "proj_d_u-svc", "u-svc")
        run = _upgrade()
        await mig.until_waiting(scratch, besides=[writer.get_server_pid()], table="api_keys")
        # Its first key, under the advisory lock.
        await asyncio.wait_for(writer.execute(KEY_WRITERS_LOCK), 3)
        await writer.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('hybridinference:api-keys:' || $1, 0))",
            "u-svc",
        )
        await writer.fetchval(KEY_OWNER_STATUS, "u-svc")
        await writer.fetch("SELECT 1 FROM projects WHERE id = 'proj_d_u-svc'")
        await writer.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, project_id) "
            "VALUES ('h-svc', 'hyi-svc', 'u-svc', 'u-svc', 'proj_d_u-svc')"
        )
        await writer.execute(
            "INSERT INTO account_quotas (user_id, quota_daily_cost_usd) VALUES ('u-svc', 1000)"
        )
        await transaction.commit()
        assert await asyncio.wait_for(run, 30) == 0
    assert await _revision(scratch) == REVISION


async def test_a_hard_delete_in_flight_finishes_while_the_revision_tries_again(
    scratch, monkeypatch
):
    """It takes ``users``, ``projects``, ``organizations``, ``api_keys``, then ``org_members``."""
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as conn:
        await _account_of_release_0(conn, "u-gone")
        await conn.execute("UPDATE users SET status = 'deleted' WHERE id = 'u-gone'")
    async with mig.connected(scratch) as eraser:
        transaction = eraser.transaction()
        await transaction.start()
        await eraser.execute(KEY_WRITERS_LOCK)
        await eraser.fetchrow("SELECT status FROM users WHERE id = 'u-gone' FOR UPDATE")
        await eraser.execute(
            "DELETE FROM spend_counters "
            "WHERE scope_id IN (SELECT id FROM projects WHERE user_id = 'u-gone')"
        )
        await eraser.execute("DELETE FROM projects WHERE user_id = 'u-gone'")
        await eraser.execute("DELETE FROM account_quotas WHERE user_id = 'u-gone'")
        run = _upgrade()
        await mig.until_blocked(scratch, besides=[eraser.get_server_pid()])
        # The guarded delete of the placeholder organization.
        assert await eraser.fetchval("SELECT to_regclass('organizations')") is not None
        async with eraser.transaction():
            await asyncio.wait_for(
                eraser.execute("DELETE FROM organizations WHERE id = 'org_p_u-gone'"), 3
            )
        await asyncio.wait_for(
            eraser.execute(
                "DELETE FROM api_keys WHERE account_id = 'u-gone' OR user_id = 'u-gone'"
            ),
            3,
        )
        await asyncio.wait_for(eraser.execute("DELETE FROM users WHERE id = 'u-gone'"), 3)
        await transaction.commit()
        assert await asyncio.wait_for(run, 30) == 0
    async with mig.connected(scratch) as conn:
        assert await conn.fetchval("SELECT count(*) FROM users WHERE id = 'u-gone'") == 0
        assert (await read_state(conn)).revision == REVISION


async def test_a_table_held_too_long_stops_the_revision_and_requests_go_on(
    scratch, monkeypatch, capsys
):
    """While it tries again, the revision holds nothing a request waits for."""
    await _serving(scratch, monkeypatch)
    async with mig.connected(scratch) as holder, mig.connected(scratch) as request:
        # A console request that reads an account, slowly, in a transaction.
        held = holder.transaction()
        await held.start()
        await holder.fetch("SELECT id FROM users WHERE id = 'u-a'")
        run = _upgrade()
        ours = [holder.get_server_pid(), request.get_server_pid()]
        await mig.until_blocked(scratch, besides=ours)
        assert len(await asyncio.wait_for(request.fetch(KEY_LOOKUP), 1)) == 1

        assert await asyncio.wait_for(run, 30) == cli.EXIT_RETRY
        await held.commit()
    assert "a table lock was not available in time" in capsys.readouterr().err
    assert await _revision(scratch) == PREVIOUS
    assert await asyncio.to_thread(cli.upgrade, REVISION) == 0
