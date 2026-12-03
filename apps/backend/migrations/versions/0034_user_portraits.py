"""User portraits: a model-written picture of each account that spends enough.

- ``user_portraits``: one row per account per UTC day its spend reached the
  configured line. The sweep (:mod:`serving.admin.user_portraits`) writes the
  day's measured activity (``stats``) and, from a sample of that day's user turns, the
  analysis model's ``portrait`` of who the account appears to be, its
  ``labels`` (short descriptions of the account itself, which the model keeps
  stable from day to day; the account's current labels are its latest
  portrait's, and they are separate from user tags), a ``summary`` of what it
  did, the day's ``topics``, and a ``risk`` level with the
  model's ``concerns``. ``status`` is ``ok``, ``no_content`` (no stored
  prompts to read, so only the stats) or ``error`` (the model call failed;
  ``error`` says why; ``attempts`` counts the tries, which a sweep caps). The
  rows go with the account (``ON DELETE CASCADE``). Only administrators read
  them.
- ``user_portrait_runs``: the latest sweep of each day: when it started and
  finished, how many accounts were over the line and how many are done or
  failed, and who started it (``schedule`` or an administrator's id).

Expand only: two new tables that earlier code never reads.

Revision ID: 0034_user_portraits
Revises: 0033_signup_consent
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision = "0034_user_portraits"
down_revision = "0033_signup_consent"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again (``IF NOT EXISTS``).
STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS user_portraits ("
    "user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
    "day DATE NOT NULL, "
    "status TEXT NOT NULL CHECK (status IN ('ok', 'no_content', 'error')), "
    "stats JSONB NOT NULL DEFAULT '{}'::jsonb, "
    "portrait TEXT, "
    "summary TEXT, "
    "topics TEXT[] NOT NULL DEFAULT '{}', "
    "labels TEXT[] NOT NULL DEFAULT '{}', "
    "risk TEXT CHECK (risk IN ('none', 'low', 'medium', 'high')), "
    "concerns TEXT, "
    "model TEXT, "
    "sampled_requests INTEGER NOT NULL DEFAULT 0, "
    "error TEXT, "
    "attempts INTEGER NOT NULL DEFAULT 1, "
    "generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "PRIMARY KEY (user_id, day)"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_user_portraits_day ON user_portraits (day)",
    "CREATE TABLE IF NOT EXISTS user_portrait_runs ("
    "day DATE PRIMARY KEY, "
    "started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "finished_at TIMESTAMPTZ, "
    "users_total INTEGER NOT NULL DEFAULT 0, "
    "users_done INTEGER NOT NULL DEFAULT 0, "
    "users_failed INTEGER NOT NULL DEFAULT 0, "
    "triggered_by TEXT NOT NULL DEFAULT 'schedule', "
    "error TEXT"
    ")",
)


def upgrade() -> None:
    """Add the two tables."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep both tables: unread by earlier code, they are harmless there.

    ``upgrade`` adds them with ``IF NOT EXISTS``, so going back up after a
    downgrade still works and finds the portraits already written.
    """
