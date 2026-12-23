"""Run the schema migrations against a test database, and make scratch databases for it.

The migrations need a database of their own whenever a test compares what they
build: :func:`scratch_database` creates one on the test server (its name marks it
as a test database) and drops it afterwards.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import uuid
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from tests.fixtures import postgres

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


def url(database: str) -> str:
    """A SQLAlchemy URL for *database* on the test server."""
    db = postgres.target()
    return (
        f"postgresql+asyncpg://{quote(db.user, safe='')}:{quote(db.password, safe='')}"
        f"@{db.host}:{db.port}/{database}"
    )


def upgrade_sync(database: str, revision: str = "head") -> None:
    """Apply the migrations to *database* up to *revision*, from synchronous code."""
    from alembic import command

    from migrations import alembic_config

    command.upgrade(alembic_config(url(database)), revision)


async def upgrade(database: str, revision: str = "head") -> None:
    """Apply the migrations to *database* up to *revision*.

    Alembic runs its own event loop, so it gets a thread of its own.
    """
    await asyncio.to_thread(upgrade_sync, database, revision)


def downgrade_sync(database: str, revision: str) -> None:
    """Roll *database* back to *revision*, from synchronous code."""
    from alembic import command

    from migrations import alembic_config

    command.downgrade(alembic_config(url(database)), revision)


async def downgrade(database: str, revision: str) -> None:
    """Roll *database* back to *revision*.

    Alembic runs its own event loop, so it gets a thread of its own.
    """
    await asyncio.to_thread(downgrade_sync, database, revision)


@contextlib.asynccontextmanager
async def connected(database: str) -> AsyncIterator[Any]:
    """An asyncpg connection to *database* on the test server."""
    conn = await postgres.connect(database=database)
    try:
        yield conn
    finally:
        await conn.close()


async def _drop_databases(*names: str) -> None:
    admin = await postgres.connect_maintenance()
    try:
        for name in names:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await admin.close()


@contextlib.asynccontextmanager
async def scratch_database(*, template: str | None = None) -> AsyncIterator[str]:
    """Create an empty database (or a copy of *template*) for one test; drop it afterwards."""
    name = f"migration_test_{uuid.uuid4().hex[:12]}"
    await postgres.ensure_database(name, template=template)
    try:
        yield name
    finally:
        await _drop_databases(name)


#: This process's migrated databases to copy, by revision.
_templates: dict[str, str] = {}


@contextlib.asynccontextmanager
async def migrated_database(revision: str = "head") -> AsyncIterator[str]:
    """A database of its own for one test, already at *revision*; dropped afterwards.

    The first use in a process runs the migrations and later ones copy the
    result, a tenth of the time. A test of the migrations themselves runs them
    on a :func:`scratch_database` instead.
    """
    if revision not in _templates:
        # Named and marked so that `make test-db-local-reset` and `-clean` find
        # one that a killed run could not drop.
        template = f"{postgres.target().name}_template_{uuid.uuid4().hex[:8]}"
        await postgres.ensure_database(template)
        try:
            await postgres.record_owner([template], str(postgres._REPO_ROOT))
            await upgrade(template, revision)
        except BaseException:
            await _drop_databases(template)
            raise
        _templates[revision] = template
    async with scratch_database(template=_templates[revision]) as name:
        yield name


def drop_templates() -> None:
    """Drop what :func:`migrated_database` keeps, at the end of the test session."""
    if _templates:
        asyncio.run(_drop_databases(*_templates.values()))
        _templates.clear()


#: Revisions after the baseline that change the tables
#: :func:`migrations.baseline.api_logs.ensure_api_logs_schema` builds, oldest
#: first. Each exposes its statements as ``STATEMENTS``.
API_LOGS_REVISIONS = (
    "0004_user_usage_sums",
    "0005_drop_request_id_index",
    "0007_request_volume_by_source",
    "0010_storage_indexes",
)


async def ensure_api_logs_tables(conn: Any) -> None:
    """Build the ``api_logs`` tables on *conn* as the migrations leave them.

    For a test that builds them in a schema of its own: the frozen baseline,
    then the statements of every later revision that changes them.
    """
    from migrations.baseline.api_logs import ensure_api_logs_schema

    await ensure_api_logs_schema(conn)
    for name in API_LOGS_REVISIONS:
        for statement in importlib.import_module(f"migrations.versions.{name}").STATEMENTS:
            await conn.execute(statement)

    for statement in importlib.import_module(
        "migrations.versions.0015_projects"
    ).API_LOG_STATEMENTS:
        await conn.execute(statement)
    # The native accounting columns and the rollup's native sum.
    ledger = importlib.import_module("migrations.versions.0022_ledger_currency")
    for statement in (*ledger.API_LOG_STATEMENTS, *ledger.USAGE_STATEMENTS):
        await conn.execute(statement)


async def copy_hard_delete_tables(conn: Any) -> None:
    """Add to :func:`ensure_api_logs_tables` the others a hard delete of an account's data purges."""
    for table in (
        "alert_history_events",
        "experiment_results",
        "api_log_retained_language",
        "api_log_retained_client",
        "email_broadcast_recipients",
    ):
        await conn.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")


async def prepare_current_schema(conn: Any) -> None:
    """Build the current schema in a fixture's private search path.

    The revisions run in an Alembic environment, with the compatibility table,
    as ``env.py`` gives them: a contract revision reads the chain and raises the
    floor (``migrations.compat.raise_compat_floor``).
    """
    from alembic.operations import Operations
    from alembic.runtime.environment import EnvironmentContext
    from alembic.script import ScriptDirectory
    from sqlalchemy.ext.asyncio import create_async_engine

    from migrations import alembic_config
    from migrations.baseline import run
    from migrations.compat import ensure_compat_table

    await run(conn)
    schema = await conn.fetchval("SELECT current_schema()")
    database = await conn.fetchval("SELECT current_database()")
    config = alembic_config(url(database))
    scripts = ScriptDirectory.from_config(config)
    engine = create_async_engine(
        url(database), connect_args={"server_settings": {"search_path": schema}}
    )

    def apply_revisions(connection: Any) -> None:
        ensure_compat_table(connection)
        # Committed first: Alembic leaves a transaction already open to the
        # caller, and this one would end in a rollback.
        connection.commit()
        with EnvironmentContext(config, scripts) as environment:
            environment.configure(connection=connection)
            context = environment.get_context()
            with context.begin_transaction(), Operations.context(context):
                for revision in reversed(list(scripts.walk_revisions(base="0001_baseline"))):
                    if revision.revision != "0001_baseline":
                        revision.module.upgrade()

    try:
        async with engine.connect() as connection:
            await connection.run_sync(apply_revisions)
    finally:
        await engine.dispose()
