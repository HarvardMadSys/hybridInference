"""Public stats: weekly country counts kept after the rollup drops them, and a backfill record.

The hourly country rollup (``geo_hourly_demand``) keeps 90 days. The public
stats job now checkpoints each closed week the rollup fully holds into
``api_log_retained_country``, so the all-time country count on ``/stats`` does
not fall when the rollup ages a week out. The backfill tool
(``serving.analytics.public_stats_backfill``) fills weeks from before the
checkpoint existed out of the ``api_logs`` archives. Only aggregates are
stored: a week, a country, its continent and a request count.

``api_log_retained_backfill`` records each range the backfill tool added to
the retained tables, so the same rows are never added twice.

Expand only: earlier code does not read either table.

Revision ID: 0032_public_stats_retained_country
Revises: 0031_organization_status
Create Date: 2026-11-29
"""

from __future__ import annotations

from alembic import op

revision = "0032_public_stats_retained_country"
down_revision = "0031_organization_status"
branch_labels = None
depends_on = None
compatibility = "expand"


def upgrade() -> None:
    """Create the weekly country checkpoint and the backfill record."""
    op.execute(
        "CREATE TABLE IF NOT EXISTS api_log_retained_country ("
        "week DATE NOT NULL, "
        "country_code TEXT NOT NULL, "
        "continent_code TEXT NOT NULL, "
        "requests BIGINT NOT NULL, "
        "PRIMARY KEY (week, country_code)"
        ")"
    )
    op.execute(
        "CREATE TABLE IF NOT EXISTS api_log_retained_backfill ("
        "id BIGSERIAL PRIMARY KEY, "
        "tables TEXT[] NOT NULL, "
        "range_from TIMESTAMPTZ, "
        "range_until TIMESTAMPTZ NOT NULL, "
        "rows_counted BIGINT NOT NULL, "
        "source TEXT NOT NULL DEFAULT '', "
        "ran_at TIMESTAMPTZ NOT NULL DEFAULT NOW()"
        ")"
    )


def downgrade() -> None:
    """Keep the tables: earlier code does not name them, and their rows cannot be rebuilt."""
