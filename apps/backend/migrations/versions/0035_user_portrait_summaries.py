"""User portrait summaries: a model-written summary of an account's past month.

- ``user_portrait_summaries``: one row per account, its latest summary of the
  past 30 UTC days (``period_start`` .. ``period_end``), written on an
  administrator's request from the daily portraits of those days
  (:mod:`serving.admin.user_portrait_summaries`). It holds the analysis
  model's ``overview`` of the period, a Markdown ``summary``, an overall
  ``risk`` level with its ``concerns``, the ``model``, how many daily
  portraits it read (``days``), and who asked for it (``generated_by``). A new
  summary replaces the account's earlier one. The row goes with the account
  (``ON DELETE CASCADE``). Only administrators read it.

Expand only: a new table that earlier code never reads.

Revision ID: 0035_user_portrait_summaries
Revises: 0034_user_portraits
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision = "0035_user_portrait_summaries"
down_revision = "0034_user_portraits"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again (``IF NOT EXISTS``).
STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS user_portrait_summaries ("
    "user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, "
    "period_start DATE NOT NULL, "
    "period_end DATE NOT NULL, "
    "days INTEGER NOT NULL DEFAULT 0, "
    "overview TEXT NOT NULL, "
    "summary TEXT, "
    "risk TEXT CHECK (risk IN ('none', 'low', 'medium', 'high')), "
    "concerns TEXT, "
    "model TEXT, "
    "generated_by TEXT, "
    "generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "CHECK (period_start <= period_end)"
    ")",
)


def upgrade() -> None:
    """Add the table."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the table: unread by earlier code, it is harmless there.

    ``upgrade`` adds it with ``IF NOT EXISTS``, so going back up after a
    downgrade still works and finds the summaries already written.
    """
