"""Let an administrator retry the failed deliveries of an email broadcast.

- ``email_broadcasts.attempt`` counts the retries. Each one raises it, so a
  process still finishing an earlier send, or holding a job for one that was
  cancelled, can tell that the broadcast is no longer its own.
- ``email_broadcast_recipients.attempt`` is the send a recipient belongs to. A
  retry takes only the recipients that failed: one still ``pending`` from a
  send that was cancelled or interrupted keeps its number and is not mailed.
- ``email_broadcast_recipients.address_invalid`` records that the provider
  reported the address itself as undeliverable, which a retry leaves out. For
  failures recorded so far it is read from the two reasons Cloudflare's
  transport gives such an address; the other reasons do not say.
- ``email_broadcasts.retry_state`` is where a retry stands: ``scheduled``, then
  ``sending``, and ``NULL`` when none is under way. The ``status`` stays the one
  the broadcast ended in, so an earlier release, beside this one or after a
  rollback, leaves a retry alone. It would send a broadcast whose ``status``
  went back to ``scheduled`` to everyone still ``pending``.

Expand only: earlier releases name the columns they insert and read, and never
read these.

Revision ID: 0048_broadcast_retries
Revises: 0047_phone_attempt_purpose
Create Date: 2026-12-27
"""

from __future__ import annotations

from alembic import op

revision = "0048_broadcast_retries"
down_revision = "0047_phone_attempt_purpose"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again.
STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE email_broadcasts "
    "ADD COLUMN IF NOT EXISTS attempt INT NOT NULL DEFAULT 0, "
    "ADD COLUMN IF NOT EXISTS retry_state TEXT",
    "ALTER TABLE email_broadcast_recipients "
    "ADD COLUMN IF NOT EXISTS attempt INT NOT NULL DEFAULT 0, "
    "ADD COLUMN IF NOT EXISTS address_invalid BOOLEAN NOT NULL DEFAULT FALSE",
    "UPDATE email_broadcast_recipients SET address_invalid = TRUE "
    "WHERE status = 'failed' AND NOT address_invalid "
    "AND (error LIKE '%bounced permanently%' OR error LIKE '%suppression list%')",
)


def upgrade() -> None:
    """Add the columns, and mark the addresses already reported undeliverable."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the columns: earlier code never reads them."""
