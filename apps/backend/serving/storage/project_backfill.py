"""Create the Default project every account needs.

Projects landed after accounts and keys already existed, so every existing
account gets one Default project and its keys are attached to it. New signups
use the same function inline.

Ids are derived from the user id, so the work is idempotent: a second run finds
rows that already exist and does nothing, and a crash halfway through resumes
where it stopped.

Nothing here writes the personal organizations of ``0015_projects``
(``organizations``, ``org_members``, ``projects.org_id``, ``api_keys.org_id``):
a project and a key belong to their account alone, and ``0030_legacy_orgs_unused``
keeps an account's project names unique on ``projects.user_id``. A later
revision drops those objects.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    import asyncpg

logger = get_logger(__name__)

#: Highest number of accounts a single backfill pass touches before yielding.
BACKFILL_BATCH_SIZE = 500


def default_project_id(user_id: str) -> str:
    """Return the deterministic id of the account's Default project."""
    return f"proj_d_{user_id}"


async def ensure_default_project(conn: asyncpg.Connection, *, user_id: str) -> None:
    """Create the account's Default project if absent and attach the keys without a project."""
    async with conn.transaction():
        project_id = default_project_id(user_id)
        await conn.execute(
            "INSERT INTO projects (id, user_id, name, is_default) "
            "VALUES ($1, $2, 'Default', TRUE) ON CONFLICT (id) DO NOTHING",
            project_id,
            user_id,
        )
        await conn.execute(
            "UPDATE api_keys SET project_id = $1 WHERE user_id = $2 AND project_id IS NULL",
            project_id,
            user_id,
        )


async def backfill_projects(conn: asyncpg.Connection) -> int:
    """Give every account its Default project, in bounded batches.

    An account is visited when it has no Default project or a key without a
    project. Returns the number of accounts handled. Safe to call on every
    boot.
    """
    total = 0
    while True:
        rows = await conn.fetch(
            "SELECT u.id FROM users u "
            "WHERE NOT EXISTS (SELECT 1 FROM projects p WHERE p.id = 'proj_d_' || u.id) "
            "OR EXISTS (SELECT 1 FROM api_keys k WHERE k.user_id = u.id "
            "AND k.project_id IS NULL) "
            "ORDER BY u.created_at LIMIT $1",
            BACKFILL_BATCH_SIZE,
        )
        if not rows:
            return total
        for row in rows:
            await ensure_default_project(conn, user_id=row["id"])
        total += len(rows)
        logger.info(
            "project_backfill_batch",
            extra={"event": "project_backfill_batch", "accounts": len(rows)},
        )
