"""OpenInfra: how many requests began answering in each engine sample.

A reporter samples an engine once a second, and a sample's ``ttft_avg_s`` is
the mean time to first token of the requests that began answering in its
window. ``ttft_n`` is how many there were. A rollup weighed each sample with a
time to first token once, so a second in which several fast requests began
answering counted as much as one in which a single slow one did, which held a
busy engine's mean below the mean over its requests.

A rollup now weighs each sample by its ``ttft_n``, and one sent without it once,
as before: samples written before this revision, and those of a reporter that
does not send it, keep their weight. The live engine row keeps the newest
sample's figures, so it gets the column too.

Expand: nullable columns the previous release neither reads nor writes: it
names the columns it inserts and reads its rows by name. Its rollup refresh
weighs each sample once again, so after a rollback the buckets it recomputes
count seconds; this release recomputes them at its next refresh.

Revision ID: 0037_openinfra_ttft_requests
Revises: 0036_openinfra_ttft_counts
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0037_openinfra_ttft_requests"
down_revision = "0036_openinfra_ttft_counts"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The engine metrics the revision adds, after those ``0026_openinfra`` created.
_ENGINE: tuple[str, ...] = ("ttft_n",)

#: The revision's statements, in order; each can run again.
STATEMENTS: tuple[str, ...] = tuple(
    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} DOUBLE PRECISION"
    for table in ("openinfra_engines", "openinfra_engine_samples")
    for name in _ENGINE
)


def upgrade() -> None:
    """Add the count to the live engine row and to each sample."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the columns: the previous release neither reads nor writes them.

    ``upgrade`` adds them with ``IF NOT EXISTS``, so going back up after a
    downgrade still works.
    """
