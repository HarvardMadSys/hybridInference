"""Join codes: a sign-up that gives one needs no approval, and its account a tag.

- ``join_codes``: one row per code an administrator made. Only the SHA-256 of
  the code is stored (``code_hash``), so a read of this table lets nobody in.
  A code gives accounts ``tag``, up to ``max_uses`` of them, until
  ``expires_at`` or until it is revoked (``revoked_at``). ``uses`` only
  rises, so deleting an account gives no use back. ``email_domain`` limits the
  code to addresses at one domain, or below it when it starts with ``*.``;
  NULL takes any address. Deleting the tag leaves ``tag`` NULL, which no
  sign-up accepts: a code never makes an account without the limits it was
  made with.
- ``join_code_redemptions``: which account each code made. An account signs up
  once, so it has at most one row, which leaves with it.

Expand only: two new tables that earlier code never reads.

Revision ID: 0048_join_codes
Revises: 0047_phone_attempt_purpose
Create Date: 2026-12-27
"""

from __future__ import annotations

from alembic import op

revision = "0048_join_codes"
down_revision = "0047_phone_attempt_purpose"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again (``IF NOT EXISTS``).
STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS join_codes ("
    "id TEXT PRIMARY KEY, "
    "code_hash TEXT NOT NULL UNIQUE CHECK (code_hash ~ '^[0-9a-f]{64}$'), "
    "label TEXT NOT NULL, "
    "tag TEXT REFERENCES user_tags(name) ON DELETE SET NULL, "
    "email_domain TEXT, "
    "max_uses INTEGER NOT NULL CHECK (max_uses >= 1), "
    "uses INTEGER NOT NULL DEFAULT 0 CHECK (uses BETWEEN 0 AND max_uses), "
    "expires_at TIMESTAMPTZ NOT NULL, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "created_by TEXT REFERENCES users(id) ON DELETE SET NULL, "
    "revoked_at TIMESTAMPTZ, "
    "revoked_by TEXT REFERENCES users(id) ON DELETE SET NULL"
    ")",
    "CREATE TABLE IF NOT EXISTS join_code_redemptions ("
    "user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, "
    "code_id TEXT NOT NULL REFERENCES join_codes(id) ON DELETE CASCADE, "
    "redeemed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()"
    ")",
    # The accounts one code made.
    "CREATE INDEX IF NOT EXISTS idx_join_code_redemptions_code "
    "ON join_code_redemptions (code_id, redeemed_at)",
)


def upgrade() -> None:
    """Add the two tables."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep both tables: unread by earlier code, they are harmless there.

    ``upgrade`` adds them with ``IF NOT EXISTS``, so going back up after a
    downgrade still works.
    """
