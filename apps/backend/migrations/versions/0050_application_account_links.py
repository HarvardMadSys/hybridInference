"""Let an application's handle stand for an account its owner already had.

- ``application_account_links`` binds an ``(application, handle)`` to the
  account whose owner linked it, ahead of the account ``application_accounts``
  says was made for it. An account has one link for each application, and can
  be linked to several. As there, only the handle's SHA-256 is stored, and a
  row leaves with its account.
- ``identity_auth_codes.scope`` is what the account's owner allowed beside the
  sign-in: ``api_key`` lets the application have a key on the account.

Expand only: a table and a column that earlier code never reads. While that
code runs, a linked handle gets its keys on the account made for it.

Revision ID: 0050_application_account_links
Revises: 0049_broadcast_retries
Create Date: 2026-12-29
"""

from __future__ import annotations

from alembic import op

revision = "0050_application_account_links"
down_revision = "0049_broadcast_retries"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again.
STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS application_account_links ("
    "application TEXT NOT NULL, "
    "handle_hash TEXT NOT NULL CHECK (handle_hash ~ '^[0-9a-f]{64}$'), "
    "user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "PRIMARY KEY (application, handle_hash), "
    "UNIQUE (user_id, application)"
    ")",
    "ALTER TABLE identity_auth_codes ADD COLUMN IF NOT EXISTS scope TEXT",
)


def upgrade() -> None:
    """Add the table and the column."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep both: unread by earlier code, they are harmless there."""
