"""The backup and restore commands of ``docs/operator/database.md``, run as the page has them."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

PAGE = Path(__file__).resolve().parents[3] / "docs" / "operator" / "database.md"


async def _ask_server(shell: str) -> None:
    """Let the PostgreSQL server run *shell*.

    ``docker exec`` runs the page's commands there too. The machine of the tests
    may have no ``pg_dump``, or one of another version.
    """
    conn = await postgres.connect_maintenance()
    try:
        program = shell.replace("'", "''")
        await conn.execute(f"COPY (SELECT WHERE false) TO PROGRAM '{program}'")
    finally:
        await conn.close()


async def _follow_page(tool: str, database: str, redirect: str) -> list[str]:
    """Run the page's *tool* command for *database*; return what it prints, then its exit status.

    *redirect* names the dump. The command runs in the background, because
    ``DROP DATABASE`` waits for an answer of every server process, and one that
    waits for a program gives none.
    """
    [command] = re.findall(rf"sh -c 'exec {tool} [^']*'", PAGE.read_text(encoding="utf-8"))
    environment = f"POSTGRES_USER={postgres.target().user} POSTGRES_DB={database}"
    log = f"/tmp/{database}.{tool}"
    await _ask_server(
        f"({environment} {command} {redirect} 2> {log}; echo exit $? >> {log}) > /dev/null 2>&1 &"
    )
    conn = await postgres.connect_maintenance()
    try:
        while True:
            printed = await conn.fetchval("SELECT pg_read_file($1, 0, 100000, true)", log)
            lines = (printed or "").splitlines()
            if lines and lines[-1].startswith("exit "):
                return lines
            await asyncio.sleep(0.1)
    finally:
        await conn.close()


@pytest.fixture
async def database():
    """A database of its own, and where the server keeps its backup."""
    async with mig.scratch_database() as name:
        try:
            yield name, f"/tmp/{name}.dump"
        finally:
            await _ask_server(f"rm -f /tmp/{name}.*")


async def test_a_restore_over_an_upgraded_database_brings_back_the_backup(database):
    """A table newer than the backup refers to ``users``, which cannot be dropped alone."""
    name, dump = database
    await mig.upgrade(name, "0040_explicit_deployment_type")
    async with mig.connected(name) as conn:
        await conn.execute("INSERT INTO users (id, login_name) VALUES ('u-1', 'before')")
    assert await _follow_page("pg_dump", name, f"> {dump}") == ["exit 0"]
    await mig.upgrade(name)
    async with mig.connected(name) as conn:
        await conn.execute("UPDATE users SET login_name = 'after'")
        await conn.execute("INSERT INTO users (id, login_name) VALUES ('u-2', 'later')")

    assert await _follow_page("pg_restore", name, f"< {dump}") == ["exit 0"]

    async with mig.connected(name) as conn:
        users = await conn.fetch("SELECT id, login_name FROM users")
        later = await conn.fetchval("SELECT to_regclass('application_accounts')")
    assert [tuple(user) for user in users] == [("u-1", "before")]
    assert later is None
    await mig.upgrade(name)


async def test_a_restore_changes_nothing_while_a_client_is_connected(database):
    """PostgreSQL waits five seconds for the client to leave, then refuses the drop."""
    name, dump = database
    async with mig.connected(name) as conn:
        await conn.execute("CREATE TABLE notes AS SELECT 'before' AS note")
        assert await _follow_page("pg_dump", name, f"> {dump}") == ["exit 0"]
        await conn.execute("UPDATE notes SET note = 'after'")

        printed = await _follow_page("pg_restore", name, f"< {dump}")

        assert "is being accessed by other users" in "\n".join(printed)
        assert printed[-1] == "exit 1"
        assert await conn.fetchval("SELECT note FROM notes") == "after"
