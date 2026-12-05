"""OpenInfra: how many seconds of each engine rollup gave a time to first token.

``openinfra_engine_rollups.ttft_n`` counts the samples in a rollup's bucket
that have a ``ttft_avg_s``: the seconds in which at least one request began
answering. A rollup's ``ttft_avg_s`` is the mean of those samples, so a mean
over several buckets weighs each by its ``ttft_n``, as a mean of the samples
themselves would. Weighing every bucket the same let a quiet bucket with one
slow request count as much as a busy one full of fast ones, which on an engine
with sparse long prompts nearly doubled its time to first token.

The revision fills ``ttft_n`` for each rollup whose samples are still held,
and gives it the mean of those samples' ``ttft_avg_s``: that changes only the
hours computed from 20-minute rollups, which weighed them by sample count.
Rollups whose samples the retention has deleted, and those imported from the
dashboard's D1 database, keep ``ttft_n`` NULL and are weighed as before.

Expand: a nullable column the previous release neither reads nor writes. Its
rollup refresh rewrites the buckets it recomputes without touching ``ttft_n``,
so after a rollback those few buckets keep the count this release last wrote;
this release recomputes them at its next refresh.

Revision ID: 0036_openinfra_ttft_counts
Revises: 0035_user_portrait_summaries
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0036_openinfra_ttft_counts"
down_revision = "0035_user_portrait_summaries"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again.
STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE openinfra_engine_rollups ADD COLUMN IF NOT EXISTS ttft_n INTEGER",
    # Each rollup still without a count, from its bucket's samples (per-second
    # buckets since 0027_openinfra_archives); one whose samples are gone has
    # no row in the join and keeps NULL.
    "UPDATE openinfra_engine_rollups r SET ttft_n = c.n, ttft_avg_s = c.mean FROM ("
    "SELECT r2.grain, r2.bucket_ts, r2.engine_id, "
    "COUNT(s.ttft_avg_s)::int AS n, AVG(s.ttft_avg_s) AS mean "
    "FROM openinfra_engine_rollups r2 "
    "JOIN openinfra_engine_samples s ON s.engine_id = r2.engine_id "
    "AND s.bucket >= r2.bucket_ts / 1000 AND s.bucket < (r2.bucket_ts + r2.grain) / 1000 "
    "WHERE r2.ttft_n IS NULL "
    "GROUP BY r2.grain, r2.bucket_ts, r2.engine_id"
    ") c "
    "WHERE r.grain = c.grain AND r.bucket_ts = c.bucket_ts AND r.engine_id = c.engine_id",
)


def upgrade() -> None:
    """Add the count and fill it where the samples are still held."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the column: the previous release neither reads nor writes it.

    ``upgrade`` adds it with ``IF NOT EXISTS`` and fills only rollups without a
    count, so going back up after a downgrade still works.
    """
