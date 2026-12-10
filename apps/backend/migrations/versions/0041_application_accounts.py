"""Application accounts: the accounts an application had the gateway make for its users.

An application this deployment allows may ask for an API key on an account of
its own user, which the gateway makes the first time
(``serving.servers.routers.application_accounts``). The application names its
user by a handle: a random value it made for that user and sends unchanged
every time. ``application_accounts`` binds each ``(application, handle)`` to the
account made for it, so later requests come back to that account and to no
other. It is never matched by email or anything else.

- ``application`` is the application's name, the host of its API key
  authorization callback, lowercase.
- ``handle_hash`` is the SHA-256 of the handle; the handle itself is never
  stored, so a read of this table names no account an application could ask for.
- ``user_id`` is the account made for it; one account has at most one binding.
- ``created_at`` counts the accounts an application made in the last hour,
  against the deployment's limit.

A row leaves with its account: an erased account's handle gets a new account
the next time it is asked for.

Expand only: a new table that earlier code never reads.

Revision ID: 0041_application_accounts
Revises: 0040_explicit_deployment_type
Create Date: 2026-12-07
"""

from __future__ import annotations

from alembic import op

revision = "0041_application_accounts"
down_revision = "0040_explicit_deployment_type"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again (``IF NOT EXISTS``).
STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS application_accounts ("
    "application TEXT NOT NULL, "
    "handle_hash TEXT NOT NULL CHECK (handle_hash ~ '^[0-9a-f]{64}$'), "
    "user_id TEXT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "PRIMARY KEY (application, handle_hash)"
    ")",
    # How many accounts an application made in the last hour.
    "CREATE INDEX IF NOT EXISTS idx_application_accounts_created "
    "ON application_accounts (application, created_at)",
)


def upgrade() -> None:
    """Add the binding table."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the table: unread by earlier code, it is harmless there.

    ``upgrade`` adds it with ``IF NOT EXISTS``, so going back up after a
    downgrade still works.
    """
