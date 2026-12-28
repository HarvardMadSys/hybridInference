"""PostgreSQL persistence for join codes (``join_codes``, ``join_code_redemptions``).

A use is taken in the transaction that creates the account (:func:`take_use`,
from ``PostgresOperationalStore.create_user``), by an ``UPDATE`` whose
condition is the whole of what makes a code usable. Two sign-ups for the last
use therefore queue on the code's row, and the second finds it used up; and a
sign-up that then fails, for an address already taken say, gives its use back.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import asyncpg

from serving.exceptions import JoinCodeUnavailableError
from serving.storage.user_tags import add_manual_members

if TYPE_CHECKING:
    from datetime import datetime

#: What makes a code usable (alias ``c``).
_LIVE = (
    "c.revoked_at IS NULL AND c.tag IS NOT NULL AND c.expires_at > NOW() AND c.uses < c.max_uses"
)

#: A code's columns, without its hash, and what became of it.
_COLUMNS = (
    "c.id, c.label, c.tag, c.email_domain, c.max_uses, c.uses, c.expires_at, "
    "c.created_at, c.created_by, c.revoked_at, c.revoked_by, "
    "CASE WHEN c.revoked_at IS NOT NULL THEN 'revoked' "
    "WHEN c.tag IS NULL THEN 'tag_deleted' "
    "WHEN c.expires_at <= NOW() THEN 'expired' "
    "WHEN c.uses >= c.max_uses THEN 'used_up' "
    "ELSE 'live' END AS status"
)


async def take_use(conn: Any, code_id: str) -> None:
    """Take one use of a code for the account this transaction is creating.

    The tag is locked before the code, the order in which deleting a tag
    reaches the two, so the two never wait on each other.

    Raises:
        JoinCodeUnavailableError: the code has no use left to take, whatever
            the reason; the caller's transaction must not commit.
    """
    await conn.execute(
        "SELECT 1 FROM user_tags t JOIN join_codes c ON c.tag = t.name "
        "WHERE c.id = $1 FOR KEY SHARE OF t",
        code_id,
    )
    taken = await conn.fetchval(
        f"UPDATE join_codes c SET uses = c.uses + 1 WHERE c.id = $1 AND {_LIVE} RETURNING c.id",
        code_id,
    )
    if taken is None:
        raise JoinCodeUnavailableError


async def record_redemption(conn: Any, code_id: str, user_id: str) -> None:
    """Record the account a use went to, and give it the code's tag.

    The membership is a manual one, given by the administrator who made the
    code.
    """
    code = await conn.fetchrow("SELECT tag, created_by FROM join_codes WHERE id = $1", code_id)
    await conn.execute(
        "INSERT INTO join_code_redemptions (user_id, code_id) VALUES ($1, $2)", user_id, code_id
    )
    await add_manual_members(conn, code["tag"], [user_id], assigned_by=code["created_by"])


class PostgresJoinCodesMixin:
    """Persist join codes and the accounts they made."""

    _pool: Any

    async def create_join_code(
        self,
        *,
        code_id: str,
        code_hash: str,
        label: str,
        tag: str,
        email_domain: str | None,
        max_uses: int,
        expires_at: datetime,
        created_by: str | None,
    ) -> dict[str, Any] | None:
        """Store a new code; None when no tag of that name exists."""
        async with self._pool.acquire() as conn:
            try:
                row = await conn.fetchrow(
                    "INSERT INTO join_codes AS c (id, code_hash, label, tag, email_domain, "
                    "max_uses, expires_at, created_by) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) "
                    f"RETURNING {_COLUMNS}",
                    code_id,
                    code_hash,
                    label,
                    tag,
                    email_domain,
                    max_uses,
                    expires_at,
                    created_by,
                )
            except asyncpg.ForeignKeyViolationError as exc:
                if exc.constraint_name == "join_codes_tag_fkey":
                    return None
                raise
        return dict(row)

    async def list_join_codes(self) -> list[dict[str, Any]]:
        """Every code, live ones first, then the newest."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM join_codes c "
                f"ORDER BY ({_LIVE}) DESC, c.created_at DESC, c.id"
            )
        return [dict(row) for row in rows]

    async def get_join_code(self, code_hash: str) -> dict[str, Any] | None:
        """The code of this hash, whatever its ``status``, or None."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM join_codes c WHERE c.code_hash = $1", code_hash
            )
        return dict(row) if row is not None else None

    async def revoke_join_code(
        self, code_id: str, *, revoked_by: str | None
    ) -> tuple[dict[str, Any], bool] | None:
        """Stop a code; ``(code, whether this call stopped it)``, or None when there is none.

        The accounts it made stay as they are.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            changed = await conn.fetchval(
                "UPDATE join_codes SET revoked_at = NOW(), revoked_by = $2 "
                "WHERE id = $1 AND revoked_at IS NULL RETURNING id",
                code_id,
                revoked_by,
            )
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM join_codes c WHERE c.id = $1", code_id
            )
        return (dict(row), changed is not None) if row is not None else None

    async def list_join_code_accounts(self, code_id: str) -> list[dict[str, Any]] | None:
        """The accounts a code made, the latest first; None when there is no such code."""
        async with self._pool.acquire() as conn:
            if not await conn.fetchval("SELECT 1 FROM join_codes WHERE id = $1", code_id):
                return None
            rows = await conn.fetch(
                "SELECT r.user_id, r.redeemed_at, u.email, u.user_name, u.status, u.email_verified "
                "FROM join_code_redemptions r JOIN users u ON u.id = r.user_id "
                "WHERE r.code_id = $1 ORDER BY r.redeemed_at DESC, r.user_id",
                code_id,
            )
        return [dict(row) for row in rows]
