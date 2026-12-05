"""Traffic mirroring: the paired outcomes of mirror tests.

- ``traffic_mirror_results``: one row per request a mirror test sampled. A
  mirror test (a ``traffic_mirror:<test_id>`` site setting) sends a copy of a
  sampled request to a second target and throws the copy's answer away; the
  row keeps both outcomes side by side. The ``primary_*`` columns describe the
  answer the user got, the ``mirror_*`` columns the copy's. A sample the
  gateway declined to copy (a full in-flight cap, a spent budget, a target in
  backoff) keeps a row too, with ``decline_reason`` saying why and no
  ``mirror_*`` outcome, so the share dropped under load stays visible. The
  prompt and both answers are kept only when the test asked for text and the
  deployment stores full content; otherwise only their lengths and keyed
  hashes. ``(test_id, primary_request_id)`` is unique, so a row written twice
  is kept once. An account's hard delete removes the rows naming it
  (``user_id`` or ``credential_owner_id``), and the gateway deletes rows older
  than the configured retention. The vocabularies (``decline_reason``,
  ``mirror_status``, ``mirror_mode``) are left open: they will grow.

Expand only: a new table that earlier code never reads.

Revision ID: 0036_traffic_mirrors
Revises: 0035_user_portrait_summaries
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision = "0036_traffic_mirrors"
down_revision = "0035_user_portrait_summaries"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again (``IF NOT EXISTS``).
STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS traffic_mirror_results ("
    "id BIGSERIAL PRIMARY KEY, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "test_id TEXT NOT NULL, "
    "primary_request_id TEXT NOT NULL, "
    "mirror_request_id TEXT, "
    "source_model TEXT NOT NULL, "
    "surface TEXT NOT NULL, "
    "stream BOOLEAN NOT NULL DEFAULT FALSE, "
    "request_source TEXT, "
    "user_id TEXT, "
    "credential_owner_id TEXT, "
    "role TEXT, "
    "prompt_chars INTEGER, "
    "decline_reason TEXT, "
    "primary_status_code INTEGER, "
    "primary_endpoint_id TEXT, "
    "primary_served_model_id TEXT, "
    "primary_latency_ms INTEGER, "
    "primary_ttft_ms INTEGER, "
    "primary_prompt_tokens INTEGER, "
    "primary_completion_tokens INTEGER, "
    "primary_reasoning_tokens INTEGER, "
    "primary_cache_read_tokens INTEGER, "
    "primary_cost_usd NUMERIC(12, 8), "
    "primary_finish_reason TEXT, "
    "primary_error TEXT, "
    "primary_response_chars INTEGER, "
    "primary_response_hash BIGINT, "
    "mirror_mode TEXT NOT NULL, "
    "mirror_target_model TEXT NOT NULL, "
    "mirror_route_id TEXT, "
    "mirror_endpoint_id TEXT, "
    "mirror_served_model_id TEXT, "
    "mirror_status TEXT, "
    "mirror_status_code INTEGER, "
    "mirror_error_class TEXT, "
    "mirror_error TEXT, "
    "mirror_started_after_ms INTEGER, "
    "mirror_latency_ms INTEGER, "
    "mirror_ttft_ms INTEGER, "
    "mirror_prompt_tokens INTEGER, "
    "mirror_completion_tokens INTEGER, "
    "mirror_reasoning_tokens INTEGER, "
    "mirror_cache_read_tokens INTEGER, "
    "mirror_cost_usd NUMERIC(12, 8), "
    "mirror_finish_reason TEXT, "
    "mirror_response_chars INTEGER, "
    "mirror_response_hash BIGINT, "
    "prompt TEXT, "
    "primary_response TEXT, "
    "mirror_response TEXT, "
    "metadata JSONB NOT NULL DEFAULT '{}'::jsonb, "
    "CONSTRAINT traffic_mirror_results_pair_key UNIQUE (test_id, primary_request_id)"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_traffic_mirror_results_test_time "
    "ON traffic_mirror_results (test_id, created_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_traffic_mirror_results_created "
    "ON traffic_mirror_results (created_at)",
    "CREATE INDEX IF NOT EXISTS idx_traffic_mirror_results_user "
    "ON traffic_mirror_results (user_id) WHERE user_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_traffic_mirror_results_owner "
    "ON traffic_mirror_results (credential_owner_id) WHERE credential_owner_id IS NOT NULL",
)


def upgrade() -> None:
    """Add the table and its indexes."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the table: unread by earlier code, it is harmless there.

    ``upgrade`` adds it with ``IF NOT EXISTS``, so going back up after a
    downgrade still works and finds the results already written. The retention
    job of a later upgrade removes rows that aged out in between.
    """
