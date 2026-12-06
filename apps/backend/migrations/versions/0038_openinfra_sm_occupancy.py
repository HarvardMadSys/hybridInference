"""OpenInfra: each GPU's warp occupancy, from DCGM.

``sm_occupancy`` is DCGM's ``DCGM_FI_PROF_SM_OCCUPANCY``: the ratio of the warps
resident on an SM to the most it can hold, averaged over the GPU's SMs, from 0
to 1. Next to ``tensor_active`` it tells a GPU whose SMs are busy but hold few
warps (latency-bound, small batches) from one that is full. Like the other
DCGM ratios it is NULL on a host without dcgm-exporter, or whose exporter does
not collect the field.

The live GPU row, each sample and each rollup get the column; rows written
before this revision keep NULL, which the dashboard shows as no data.

Expand: nullable columns the previous release neither reads nor writes: it
names the columns it inserts and reads its rows by name. Its rollup refresh
rewrites the buckets it recomputes without touching ``sm_occupancy``, so after
a rollback those buckets keep the value this release last wrote; this release
recomputes them at its next refresh.

Revision ID: 0038_openinfra_sm_occupancy
Revises: 0037_openinfra_ttft_requests
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0038_openinfra_sm_occupancy"
down_revision = "0037_openinfra_ttft_requests"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The GPU metrics the revision adds, after those ``0026_openinfra`` created.
_GPU: tuple[str, ...] = ("sm_occupancy",)

#: The revision's statements, in order; each can run again.
STATEMENTS: tuple[str, ...] = tuple(
    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} DOUBLE PRECISION"
    for table in ("openinfra_gpus", "openinfra_gpu_samples", "openinfra_gpu_rollups")
    for name in _GPU
)


def upgrade() -> None:
    """Add warp occupancy to the live GPU row, each sample and each rollup."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the columns: the previous release neither reads nor writes them.

    ``upgrade`` adds them with ``IF NOT EXISTS``, so going back up after a
    downgrade still works.
    """
