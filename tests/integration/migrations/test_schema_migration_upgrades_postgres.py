"""Upgrading databases that already hold something: old rows, held locks, failed and concurrent runs."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys

import asyncpg
import pytest
from alembic import command

from migrations import (
    LOCK_NOT_AVAILABLE,
    MIGRATIONS_DIR,
    MigrationInProgress,
    __main__ as cli,
    alembic_config,
    sqlstate,
)
from migrations.compat import read_state
from tests.fixtures import migrations as mig, postgres, schema_snapshot

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

#: These tests are about the baseline; later revisions have tests of their own.
BASELINE = "0001_baseline"

# A step in the middle of the baseline and its last one, as ``module.function`` under ``migrations.baseline``.
BASELINE_STEPS = (
    "operational_store.create_tables",
    "alert_history.ensure_schema",
)


@pytest.fixture
async def scratch():
    async with mig.scratch_database() as name:
        yield name


async def _describe(database: str) -> dict:
    async with mig.connected(database) as conn:
        return await schema_snapshot.describe(conn)


async def _revision(database: str) -> str | None:
    async with mig.connected(database) as conn:
        return (await read_state(conn)).revision


async def _forget_migrations(conn: asyncpg.Connection) -> None:
    """Make a migrated database look like one only startup ever built."""
    await conn.execute("DROP TABLE hybridinference_alembic_version")
    await conn.execute("DROP TABLE hybridinference_schema_compat")


async def _age(conn: asyncpg.Connection) -> None:
    """Give a baseline database the shape and the rows older releases left behind."""
    await _forget_migrations(conn)
    # Roles from before tier and role merged, under the wider CHECK of the time.
    await conn.execute("ALTER TABLE users DROP CONSTRAINT users_role_check")
    await conn.execute(
        "ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN "
        "('trial', 'free', 'pro', 'internal', 'admin', 'internal_group', 'developer'))"
    )
    await conn.execute("ALTER TABLE users ALTER COLUMN role DROP NOT NULL")
    await conn.execute("ALTER TABLE users ALTER COLUMN role DROP DEFAULT")
    await conn.execute("ALTER TABLE users DROP CONSTRAINT users_status_check")
    await conn.execute(
        "ALTER TABLE users ADD CONSTRAINT users_status_check "
        "CHECK (status IN ('active', 'suspended', 'deleted'))"
    )
    await conn.executemany(
        "INSERT INTO users (id, email, role) VALUES ($1, $2, $3)",
        [
            ("u-null", "null@example.com", None),
            ("u-trial", "trial@example.com", "trial"),
            ("u-developer", "developer@example.com", "developer"),
            ("u-group", "group@example.com", "internal_group"),
            ("u-pro", "pro@example.com", "pro"),
        ],
    )
    # Every account had an email and a password before first-run setup and
    # phone sign-in, which also brought login names and phone numbers.
    await conn.execute("DROP INDEX idx_users_login_name, idx_users_phone_unique")
    await conn.execute(
        "ALTER TABLE users DROP COLUMN login_name, DROP COLUMN phone, DROP COLUMN phone_verified"
    )
    await conn.execute("ALTER TABLE users ALTER COLUMN email SET NOT NULL")
    await conn.execute("UPDATE users SET password_hash = 'legacy-hash'")
    await conn.execute("ALTER TABLE users ALTER COLUMN password_hash SET NOT NULL")
    await conn.execute("ALTER TABLE login_events DROP COLUMN phone")
    await conn.execute("ALTER TABLE login_events ALTER COLUMN email SET NOT NULL")
    # Keys from before account_id, one of them for an account that is gone, and
    # the retired tier column.
    await conn.execute("ALTER TABLE api_keys ADD COLUMN tier TEXT")
    await conn.executemany(
        "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, tier) "
        "VALUES ($1, $2, $3, NULL, 'pro')",
        [("hash-kept", "sk-kept", "u-pro"), ("hash-orphan", "sk-orphan", "u-gone")],
    )
    # Hashes very old releases stored on every request.
    await conn.execute(
        "ALTER TABLE api_logs ADD COLUMN prompt_hash TEXT, ADD COLUMN response_hash TEXT"
    )
    await conn.execute("CREATE INDEX idx_api_logs_prompt_hash ON api_logs (prompt_hash)")
    await conn.execute("CREATE INDEX idx_api_logs_response_hash ON api_logs (response_hash)")
    # A model hidden behind the trial role.
    await conn.execute(
        "INSERT INTO model_visibility_overrides (model_id, required_role) VALUES ('m-trial', 'trial')"
    )
    # Constraints from before hard delete and account deletion by phone.
    await conn.execute(
        "ALTER TABLE signup_allowed_domains DROP CONSTRAINT signup_allowed_domains_created_by_fkey, "
        "ADD CONSTRAINT signup_allowed_domains_created_by_fkey "
        "FOREIGN KEY (created_by) REFERENCES users(id)"
    )
    await conn.execute(
        "ALTER TABLE phone_auth_codes DROP CONSTRAINT phone_auth_codes_purpose_check, "
        "ADD CONSTRAINT phone_auth_codes_purpose_check CHECK (purpose IN ('signup', 'login', 'bind'))"
    )


async def test_an_old_database_converges_and_its_old_rows_are_converted(scratch):
    await mig.upgrade(scratch, BASELINE)
    async with mig.connected(scratch) as conn:
        await _age(conn)

    await mig.upgrade(scratch, BASELINE)

    assert schema_snapshot.differences(schema_snapshot.load(), await _describe(scratch)) == []
    async with mig.connected(scratch) as conn:
        roles = dict(await conn.fetch("SELECT id, role FROM users"))
        owners = dict(await conn.fetch("SELECT key_hash, account_id FROM api_keys"))
        override = await conn.fetchval(
            "SELECT required_role FROM model_visibility_overrides WHERE model_id = 'm-trial'"
        )
        assert (await read_state(conn)).revision == "0001_baseline"
    assert roles == {
        "u-null": "free",
        "u-trial": "free",
        "u-developer": "internal",
        "u-group": "internal",
        "u-pro": "pro",
    }
    # The account that is gone keeps its NULL: there is no owner to give it.
    assert owners == {"hash-kept": "u-pro", "hash-orphan": None}
    assert override == "free"


async def test_going_back_up_after_a_downgrade_keeps_the_schema_and_what_was_stored(scratch):
    """A downgrade keeps what the revisions added, so each finds its own objects on the way up.

    In two legs: ``0042_drop_legacy_objects`` drops tables earlier revisions
    index, so a database past it goes back no further.
    """
    seeds = (
        "INSERT INTO users (id, email, signup_consent, research_consent_at) "
        "VALUES ('u-1', 'a@example.edu', 'research', NOW())",
        "INSERT INTO orgs (id, name, status) VALUES ('o-1', 'One', 'suspended')",
        "UPDATE spend_accounting SET mode = 'shared' WHERE id",
        "UPDATE user_tags SET max_concurrent_requests = 2",
        "INSERT INTO disabled_provider_env_keys (provider, key_hash, key_prefix, removed) "
        "VALUES ('zai', 'h-kept', 'sk-kept', TRUE)",
    )
    stored = (
        "SELECT signup_consent, research_consent_at FROM users",
        "SELECT name, status FROM orgs",
        "SELECT mode FROM spend_accounting",
        "SELECT name, max_concurrent_requests FROM user_tags",
        "SELECT removed FROM disabled_provider_env_keys",
    )
    marked = (
        "INSERT INTO provider_definitions "
        "(provider, display_name, adapter_kind, default_base_url, serves_without_key) "
        "VALUES ('gpu-box', 'GPU', 'openai_compat', 'http://10.20.30.40:8000/v1', TRUE)",
    )
    for lowest, highest, writes, reads in (
        (BASELINE, "0041_application_accounts", seeds, stored),
        (
            "0042_drop_legacy_objects",
            "head",
            marked,
            (*stored, "SELECT serves_without_key FROM provider_definitions"),
        ),
    ):
        await mig.upgrade(scratch, highest)
        async with mig.connected(scratch) as conn:
            for statement in writes:
                await conn.execute(statement)
            before = [await conn.fetch(query) for query in reads]
        schema = await _describe(scratch)

        await mig.downgrade(scratch, lowest)
        await mig.upgrade(scratch, highest)

        assert schema_snapshot.differences(schema, await _describe(scratch)) == []
        async with mig.connected(scratch) as conn:
            assert [await conn.fetch(query) for query in reads] == before


async def test_rows_the_migration_cannot_fix_stop_it_until_they_are_fixed(scratch):
    await mig.upgrade(scratch, BASELINE)
    async with mig.connected(scratch) as conn:
        await _forget_migrations(conn)
        await conn.execute(
            "ALTER TABLE email_broadcast_recipients "
            "DROP CONSTRAINT email_broadcast_recipients_broadcast_user_uniq, "
            "DROP CONSTRAINT email_broadcast_recipients_broadcast_id_user_id_key"
        )
        await conn.execute(
            "INSERT INTO email_broadcasts (id, subject, body_html, body_text, created_by) "
            "VALUES ('b-1', 'Hello', '<p>Hi</p>', 'Hi', 'admin')"
        )
        for _ in range(2):
            await conn.execute(
                "INSERT INTO email_broadcast_recipients (broadcast_id, user_id, email) "
                "VALUES ('b-1', 'u-1', 'u1@example.com')"
            )

    with pytest.raises(asyncpg.UniqueViolationError):
        await mig.upgrade(scratch, BASELINE)
    assert await _revision(scratch) is None

    async with mig.connected(scratch) as conn:
        await conn.execute(
            "DELETE FROM email_broadcast_recipients WHERE ctid NOT IN "
            "(SELECT min(ctid) FROM email_broadcast_recipients GROUP BY broadcast_id, user_id)"
        )
    await mig.upgrade(scratch, BASELINE)
    assert await _revision(scratch) == "0001_baseline"


@pytest.mark.parametrize("step", BASELINE_STEPS)
async def test_a_run_that_fails_partway_is_finished_by_the_next(scratch, step, monkeypatch):
    module_name, function = step.split(".")
    module = importlib.import_module(f"migrations.baseline.{module_name}")

    async def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError(f"injected failure in {step}")

    with monkeypatch.context() as patch:
        patch.setattr(module, function, fail)
        with pytest.raises(RuntimeError, match="injected failure"):
            await mig.upgrade(scratch, BASELINE)
    assert await _revision(scratch) is None

    await mig.upgrade(scratch, BASELINE)

    assert schema_snapshot.differences(schema_snapshot.load(), await _describe(scratch)) == []
    assert await _revision(scratch) == "0001_baseline"


async def _hold_api_keys(database: str) -> tuple[asyncpg.Connection, object]:
    """Hold ``ACCESS SHARE`` on ``api_keys`` in an open transaction, as ``pg_dump`` does."""
    holder = await postgres.connect(database=database)
    transaction = holder.transaction()
    await transaction.start()
    await holder.execute("LOCK TABLE api_keys IN ACCESS SHARE MODE")
    return holder, transaction


async def test_a_held_table_lock_stops_the_run_and_the_rerun_finishes(scratch):
    await mig.upgrade(scratch, BASELINE)
    async with mig.connected(scratch) as conn:
        await _forget_migrations(conn)
        # Dropping it needs ACCESS EXCLUSIVE, which the reader's lock blocks.
        await conn.execute("ALTER TABLE api_keys ADD COLUMN tier TEXT")
    holder, transaction = await _hold_api_keys(scratch)
    try:
        with pytest.raises(Exception) as caught:
            await mig.upgrade(scratch, BASELINE)
        assert sqlstate(caught.value) == LOCK_NOT_AVAILABLE
        assert await _revision(scratch) is None
    finally:
        await transaction.rollback()
        await holder.close()

    await mig.upgrade(scratch, BASELINE)

    assert schema_snapshot.differences(schema_snapshot.load(), await _describe(scratch)) == []


async def test_the_command_exits_75_and_names_the_session_holding_the_lock(
    scratch, monkeypatch, capsys
):
    await mig.upgrade(scratch, BASELINE)
    async with mig.connected(scratch) as conn:
        await _forget_migrations(conn)
        await conn.execute("ALTER TABLE api_keys ADD COLUMN tier TEXT")
    for name, value in postgres.target().app_env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DB_NAME", scratch)
    holder, transaction = await _hold_api_keys(scratch)
    try:
        await holder.execute("SET application_name = 'pg_dump'")
        exit_code = await asyncio.to_thread(cli.upgrade, "head")
        holder_pid = holder.get_server_pid()
    finally:
        await transaction.rollback()
        await holder.close()

    assert exit_code == cli.EXIT_RETRY
    err = capsys.readouterr().err
    assert f"pid {holder_pid} pg_dump" in err
    assert "api_keys (AccessShareLock)" in err


def _command_env(database: str) -> dict[str, str]:
    """The environment ``python -m migrations`` reads, pointed at *database*."""
    env = {**os.environ, **postgres.target().app_env(), "DB_NAME": database}
    env["PYTHONPATH"] = os.pathsep.join([str(MIGRATIONS_DIR.parent), env.get("PYTHONPATH", "")])
    return env


async def _run_command(database: str, *args: str) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "migrations",
        *args,
        env=_command_env(database),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    return process.returncode, output.decode()


async def test_a_settled_database_migrates_alongside_a_backup(scratch):
    """What a deployment's first migration meets: every table held, as by ``pg_dump``.

    A database that today's startup has already brought to the baseline needs no
    strong lock: every step reads the catalog and finds nothing to change. So
    the first run succeeds next to a nightly backup instead of waiting for it.
    """
    await mig.upgrade(scratch, BASELINE)
    async with mig.connected(scratch) as conn:
        await _forget_migrations(conn)
        tables = [
            r["tablename"]
            for r in await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ]
    dump = await postgres.connect(database=scratch)
    transaction = dump.transaction(isolation="repeatable_read", readonly=True)
    await transaction.start()
    try:
        for table in tables:
            await dump.execute(f'LOCK TABLE "{table}" IN ACCESS SHARE MODE')
        await mig.upgrade(scratch, BASELINE)
    finally:
        await transaction.rollback()
        await dump.close()

    assert await _revision(scratch) == "0001_baseline"
    assert schema_snapshot.differences(schema_snapshot.load(), await _describe(scratch)) == []


async def test_an_open_write_bounds_the_wait_and_never_queues_other_writes(scratch):
    """What the first migration meets on a live database: a write not yet committed.

    ``CREATE INDEX IF NOT EXISTS`` takes the table's SHARE lock before it looks
    for the index, so even a settled database waits for every open write, and
    while it waits every later write queues behind it. The baseline's own
    connection must give up after the same 3 s as the revision statements, and
    a write issued meanwhile must not wait for longer than that.
    """
    await mig.upgrade(scratch, BASELINE)
    async with mig.connected(scratch) as conn:
        await _forget_migrations(conn)
    writer = await postgres.connect(database=scratch)
    transaction = writer.transaction()
    await transaction.start()
    other = await postgres.connect(database=scratch)
    writer_pid = writer.get_server_pid()
    try:
        await writer.execute("UPDATE users SET id = id WHERE false")
        started = asyncio.get_running_loop().time()
        run = asyncio.ensure_future(_run_command(scratch, "upgrade"))
        await asyncio.sleep(1)
        write_started = asyncio.get_running_loop().time()
        await asyncio.wait_for(other.execute("UPDATE users SET id = id WHERE false"), 10)
        write_waited = asyncio.get_running_loop().time() - write_started
        exit_code, output = await asyncio.wait_for(run, timeout=30)
        run_took = asyncio.get_running_loop().time() - started
    finally:
        await transaction.rollback()
        await writer.close()
        await other.close()

    assert exit_code == cli.EXIT_RETRY, output
    assert run_took < 8, output
    assert write_waited < 4
    assert f"pid {writer_pid}" in output
    assert await _revision(scratch) is None


@pytest.mark.parametrize(
    ("floor", "exit_code", "said"),
    [(None, 0, "nothing to migrate"), ("0099_later_marker", 1, "migration not run")],
)
async def test_an_earlier_release_finds_nothing_to_apply_on_a_later_schema(
    scratch, monkeypatch, capsys, floor, exit_code, said
):
    """A restored image whose migrations still run, as a Compose dependency or init container would.

    Alembic alone fails on a revision it cannot locate. The command instead
    starts nothing, says why, and exits 0 when the later schema still
    supports this code, 1 when its floor is one this code does not know.
    """
    await mig.upgrade(scratch, BASELINE)
    async with mig.connected(scratch) as conn:
        await conn.execute("UPDATE hybridinference_alembic_version SET version_num = '0100_later'")
        if floor is not None:
            await conn.execute(
                "INSERT INTO hybridinference_schema_compat "
                "(id, oldest_compatible_revision, set_by_revision) VALUES (TRUE, $1, '0100_later')",
                floor,
            )
    for name, value in postgres.target().app_env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DB_NAME", scratch)

    assert await asyncio.to_thread(cli.upgrade, "head") == exit_code
    out = capsys.readouterr()
    assert said in (out.out + out.err)
    assert await _revision(scratch) == "0100_later"


async def test_concurrent_runs_take_turns(scratch):
    """Two deploys migrating at once: one waits for the other, neither fails."""
    results = await asyncio.gather(
        _run_command(scratch, "upgrade"), _run_command(scratch, "upgrade")
    )

    assert [code for code, _ in results] == [0, 0], results

    # The command migrates to head, so compare with one run to head.
    async with mig.scratch_database() as once:
        await mig.upgrade(once)
        assert schema_snapshot.differences(await _describe(once), await _describe(scratch)) == []
    async with mig.connected(scratch) as conn:
        assert await conn.fetchval("SELECT count(*) FROM hybridinference_alembic_version") == 1


async def test_a_run_that_cannot_get_the_run_lock_changes_nothing(scratch):
    holder = await postgres.connect(database=scratch)
    try:
        await holder.execute(
            "SELECT pg_advisory_lock(hashtext('hybridinference:schema-migrations'))"
        )
        config = alembic_config(mig.url(scratch))
        config.attributes["run_lock_wait"] = "1s"
        with pytest.raises(MigrationInProgress):
            await asyncio.to_thread(command.upgrade, config, "head")
    finally:
        await holder.close()

    async with mig.connected(scratch) as conn:
        assert (
            await conn.fetchval("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'") == 0
        )
