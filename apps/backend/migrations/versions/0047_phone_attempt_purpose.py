"""Record what each phone code was asked for.

``phone_auth_attempts.purpose`` holds the purpose of a send, so that a number's
sends can be counted per kind of code. It is NULL for a verification, and for a
send an earlier release recorded, which counts for every kind.

Expand only: earlier releases name the columns they insert, and never read this
one.

Revision ID: 0047_phone_attempt_purpose
Revises: 0046_routewise_revisions
Create Date: 2026-12-24
"""

from __future__ import annotations

from alembic import op

revision = "0047_phone_attempt_purpose"
down_revision = "0046_routewise_revisions"
branch_labels = None
depends_on = None
compatibility = "expand"


def upgrade() -> None:
    """Add the column."""
    op.execute("ALTER TABLE phone_auth_attempts ADD COLUMN IF NOT EXISTS purpose TEXT")


def downgrade() -> None:
    """Keep the column: earlier code never reads it."""
