"""Experiments: each sampled request's two outcomes, side by side.

- ``experiment_results``: one row per request an experiment sampled. An
  experiment (an ``experiment:<experiment_id>`` site setting) runs a sampled
  request a second time, in shadow, with one part of the gateway changed (its
  variant), and throws the shadow's answer away; the row keeps both outcomes
  side by side. The ``primary_*`` columns describe the answer the user got,
  the ``shadow_*`` columns the shadow's. A sample the gateway declined to run
  (a full in-flight cap, a spent budget, a target in backoff) keeps a row too,
  with ``decline_reason`` saying why and no ``shadow_*`` outcome, so the share
  dropped under load stays visible. The row is keyed by the shadow's request
  id, minted when the sample is taken: ``(experiment_id, shadow_request_id)``
  is unique, so a row written twice is kept once. ``primary_request_id``, the
  id of the user's request in ``api_logs``, is filled in once it is known.
  ``experiment_version`` and ``variant_kind`` record what the shadow ran
  under, so results can be read since an edit. The ``target_*`` columns name an
  engine variant's target, and are empty for other kinds. The prompt and both
  answers are kept only when the experiment asked for text and the deployment
  stores full content; otherwise only their lengths and keyed hashes. An
  account's hard delete removes the rows naming it (``user_id`` or
  ``credential_owner_id``), and the gateway deletes rows older than the
  configured retention. The vocabularies (``decline_reason``,
  ``shadow_status``, ``variant_kind``, ``target_mode``) are left open: they
  will grow.

Expand only: a new table that earlier code never reads.

Revision ID: 0038_experiments
Revises: 0037_openinfra_ttft_requests
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0038_experiments"
down_revision = "0037_openinfra_ttft_requests"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again (``IF NOT EXISTS``).
STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS experiment_results ("
    "id BIGSERIAL PRIMARY KEY, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), "
    "experiment_id TEXT NOT NULL, "
    "experiment_version BIGINT NOT NULL, "
    "variant_kind TEXT NOT NULL, "
    "shadow_request_id TEXT NOT NULL, "
    "primary_request_id TEXT, "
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
    "target_mode TEXT, "
    "target_model TEXT, "
    "target_route_id TEXT, "
    "shadow_endpoint_id TEXT, "
    "shadow_served_model_id TEXT, "
    "shadow_status TEXT, "
    "shadow_status_code INTEGER, "
    "shadow_error_class TEXT, "
    "shadow_error TEXT, "
    "shadow_started_after_ms INTEGER, "
    "shadow_latency_ms INTEGER, "
    "shadow_ttft_ms INTEGER, "
    "shadow_prompt_tokens INTEGER, "
    "shadow_completion_tokens INTEGER, "
    "shadow_reasoning_tokens INTEGER, "
    "shadow_cache_read_tokens INTEGER, "
    "shadow_cost_usd NUMERIC(12, 8), "
    "shadow_finish_reason TEXT, "
    "shadow_response_chars INTEGER, "
    "shadow_response_hash BIGINT, "
    "prompt TEXT, "
    "primary_response TEXT, "
    "shadow_response TEXT, "
    "metadata JSONB NOT NULL DEFAULT '{}'::jsonb, "
    "CONSTRAINT experiment_results_pair_key UNIQUE (experiment_id, shadow_request_id)"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_experiment_results_experiment_time "
    "ON experiment_results (experiment_id, created_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_experiment_results_version_time "
    "ON experiment_results (experiment_id, experiment_version, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_experiment_results_created ON experiment_results (created_at)",
    "CREATE INDEX IF NOT EXISTS idx_experiment_results_user "
    "ON experiment_results (user_id) WHERE user_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_experiment_results_owner "
    "ON experiment_results (credential_owner_id) WHERE credential_owner_id IS NOT NULL",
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
