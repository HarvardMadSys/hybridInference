"""The test-database entry point against a real PostgreSQL server."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from tests.fixtures import postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


@pytest.fixture
def fresh_database(monkeypatch):
    """Point the entry point at a database that does not exist yet; drop it after."""
    postgres.worker_dsn()  # skip (or fail) here if there is no server at all
    name = f"entrypoint_test_{uuid.uuid4().hex[:12]}"
    monkeypatch.setenv("TEST_DB_NAME", name)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    yield name

    async def _drop() -> None:
        admin = await postgres.connect_maintenance()
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
        finally:
            await admin.close()

    asyncio.run(_drop())


def test_clean_drops_only_the_databases_of_a_removed_checkout(fresh_database, tmp_path):
    """`make test-db-local-clean`: a gone checkout's copies go, nothing else does."""
    gone, live = tmp_path / "removed-worktree", tmp_path / "live-worktree"
    gone.mkdir()
    live.mkdir()

    async def _scenario() -> tuple[list[str], set[str]]:
        await postgres.prepare_databases(1, owner=str(gone))
        await postgres.ensure_database(f"{fresh_database}_live")
        await postgres._record_owner([f"{fresh_database}_live"], str(live))
        await postgres.ensure_database(f"{fresh_database}_unmarked")
        gone.rmdir()

        # Scoped to this test's databases: other checkouts' are not ours to judge.
        dropped = await postgres.drop_orphaned_databases(prefix=fresh_database)

        admin = await postgres.connect_maintenance()
        try:
            rows = await admin.fetch(
                "SELECT datname FROM pg_database WHERE starts_with(datname, $1)", fresh_database
            )
            remaining = {row["datname"] for row in rows}
            for name in remaining:
                await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        finally:
            await admin.close()
        return dropped, remaining

    dropped, remaining = asyncio.run(_scenario())

    assert set(dropped) == {fresh_database, f"{fresh_database}_gw0"}
    assert remaining == {f"{fresh_database}_live", f"{fresh_database}_unmarked"}


def test_prepare_refuses_a_database_another_live_checkout_owns(fresh_database, tmp_path):
    """A name inherited from another worktree's shell must not move its databases.

    Taking them over would record the second checkout as their owner, and
    removing that checkout would then let ``clean`` drop the first one's.
    """
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()

    async def _scenario() -> None:
        await postgres.prepare_databases(1, owner=str(first))
        with pytest.raises(postgres.TestDatabaseConfigError, match="belongs to"):
            await postgres.prepare_databases(1, owner=str(second))
        await postgres.prepare_databases(1, owner=str(first))  # its own: fine
        first.rmdir()
        await postgres.prepare_databases(1, owner=str(second))  # gone: taken over
        assert await postgres.drop_orphaned_databases(prefix=fresh_database) == []

        admin = await postgres.connect_maintenance()
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{fresh_database}_gw0" WITH (FORCE)')
        finally:
            await admin.close()

    asyncio.run(_scenario())
