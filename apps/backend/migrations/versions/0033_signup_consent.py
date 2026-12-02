"""Accounts: what each one confirmed at sign-up, and when it consented to research.

``users.signup_consent`` is the set of confirmations the account gave when it
was created:

- ``terms``: the deployment's Terms of Service (age and terms), and no
  research consent;
- ``research``: the terms, and consent to research participation and research
  data sharing, which sign-up asks for while ``signup_research_consent`` is on;
- ``none``: no consent step: an account that single sign-on created, the
  first-run setup administrator, or a service account.

NULL is an account created before the gateway recorded it. Nothing is
backfilled: the confirmations were checked only in the browser, so the gateway
cannot vouch for any of them.

``users.research_consent_at`` is when the account consented to research use of
its requests: at sign-up, or later when the console asked it at sign-in. NULL
is no consent. A research export takes only the requests an account sent at or
after it.

Expand only: two nullable columns that earlier code neither reads nor writes.
Every row earlier code inserts gets NULL in both, which the CHECK allows.

Revision ID: 0033_signup_consent
Revises: 0032_stats_retained_country
Create Date: 2026-12-02
"""

from __future__ import annotations

from alembic import op

revision = "0033_signup_consent"
down_revision = "0032_stats_retained_country"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statement; it can run again (``IF NOT EXISTS`` skips a column,
#: with its CHECK, that a downgrade kept).
STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE users "
    "ADD COLUMN IF NOT EXISTS signup_consent TEXT "
    "CHECK (signup_consent IN ('terms', 'research', 'none')), "
    "ADD COLUMN IF NOT EXISTS research_consent_at TIMESTAMPTZ",
)


def upgrade() -> None:
    """Add both columns, NULL for every account that exists."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep both columns: earlier code does not name them.

    What an account consented to stays recorded, and the release that reads
    the columns finds it again after the next upgrade.
    """
