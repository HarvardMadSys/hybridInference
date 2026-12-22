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


@contextlib.asynccontextmanager
async def scratch_database() -> AsyncIterator[str]:
    """Create an empty database for one test; drop it afterwards."""
    name = f"migration_test_{uuid.uuid4().hex[:12]}"
    await postgres.ensure_database(name)
    try:
        yield name
    finally:
        admin = await postgres.connect_maintenance()
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await admin.close()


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
    await ensure_content_ring(conn)


async def ensure_content_ring(conn: Any) -> None:
    """Build the content ring and ``api_logs_full`` on *conn*, as the migrations leave them.

    For a test that builds ``api_logs`` in a schema of its own and writes, reads
    or deletes request content: after every ``api_logs`` column it adds, since
    the view lists the columns the table has.
    """
    ring = importlib.import_module("migrations.versions.0044_api_log_content_ring")
    for statement in (*ring.STATEMENTS, *ring.CONCURRENT_INDEXES.values()):
        await conn.execute(statement)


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
