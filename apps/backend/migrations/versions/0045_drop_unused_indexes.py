"""Drop five indexes that no query needs, one of which slows every request.

- ``idx_spend_counters_period`` ``(period)``: every read of ``spend_counters``
  names its scope, and the primary key ``(scope_id, period)`` serves it. Just
  after a UTC day or month begins, the planner's statistics know no row of the
  new period, so it takes this index to be as selective as the key, and the
  spend lookup of every authenticated request reads the row of every scope.
- ``idx_auth_sessions_jti`` ``(jti)``: a session's ``jti`` is written on every
  refresh and never looked up.
- ``idx_auth_sessions_token`` ``(refresh_token_hash) WHERE NOT revoked`` and
  ``idx_users_email`` ``(email)``: copies of the indexes behind the UNIQUE
  constraints on the same columns.
- ``idx_broadcast_recipients_broadcast`` ``(broadcast_id)``: the first column of
  both the unique ``(broadcast_id, user_id)`` and the ``(broadcast_id, status)``
  indexes, which stay.

Nothing the previous release runs needs any of them, and no constraint is
theirs, so dropping them is an expand revision. Like
``0006_drop_batch_finished_index`` they are dropped concurrently, outside the
revision's transaction; each wait is bounded by the run's lock timeout, and an
interrupted drop is finished by the next run.

Revision ID: 0045_drop_unused_indexes
Revises: 0044_route_override_revisions
Create Date: 2026-12-23
"""

from __future__ import annotations

from alembic import op

revision = "0045_drop_unused_indexes"
down_revision = "0044_route_override_revisions"
branch_labels = None
depends_on = None
compatibility = "expand"

#: The statements, in order, each run on its own outside a transaction.
STATEMENTS = (
    "DROP INDEX CONCURRENTLY IF EXISTS idx_spend_counters_period",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_auth_sessions_jti",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_auth_sessions_token",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_users_email",
    "DROP INDEX CONCURRENTLY IF EXISTS idx_broadcast_recipients_broadcast",
)


def upgrade() -> None:
    """Drop the indexes, concurrently."""
    # CONCURRENTLY cannot run inside a transaction block.
    with op.get_context().autocommit_block():
        for statement in STATEMENTS:
            op.execute(statement)


def downgrade() -> None:
    """Leave the indexes dropped: no query needs them."""
