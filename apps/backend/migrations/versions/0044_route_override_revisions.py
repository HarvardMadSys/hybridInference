"""Track effective weight and availability edits in the routing revision.

The trigger from 0013 records the model for overrides and route state, and
the shared @providers scope for provider exclusions. This also covers edits
made by older workers during a rolling upgrade.

Revision ID: 0044_route_override_revisions
Revises: 0043_keyless_providers
"""

from __future__ import annotations

from alembic import op

revision = "0044_route_override_revisions"
down_revision = "0043_keyless_providers"
branch_labels = None
depends_on = None
compatibility = "expand"


def upgrade() -> None:
    """Advance the existing counters in the transaction that edits the route."""
    # A Fixed-only offload policy also determines whether a switch is valid.
    op.execute(
        """CREATE OR REPLACE FUNCTION routing_config_changed() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE item jsonb; model text; setting text; next_revision bigint;
    BEGIN
        IF TG_OP = 'DELETE' THEN item := to_jsonb(OLD); ELSE item := to_jsonb(NEW); END IF;
        IF TG_TABLE_NAME = 'site_settings' THEN
            setting := item->>'key';
            IF starts_with(setting, 'model_router_strategy:')
               OR starts_with(setting, 'model_required_role:')
               OR starts_with(setting, 'model_offload_route:') THEN
                model := substring(setting FROM position(':' IN setting) + 1);
            ELSE RETURN NULL; END IF;
        ELSE model := COALESCE(item->>'model_id', '@providers'); END IF;
        INSERT INTO config_source_revisions AS r (source,epoch,revision,contracts)
        VALUES ('routing', substr(md5(random()::text || clock_timestamp()::text),1,16),1,'{}'::jsonb)
        ON CONFLICT(source) DO UPDATE SET revision=r.revision+1, updated_at=NOW()
        RETURNING revision INTO next_revision;
        INSERT INTO routing_config_revisions AS r (model_id, revision) VALUES (model, next_revision)
        ON CONFLICT (model_id) DO UPDATE SET revision = EXCLUDED.revision;
        RETURN NULL;
    END $$"""
    )
    for table in ("provider_weight_overrides", "provider_route_states", "disabled_providers"):
        op.execute(
            f"""DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'runtime_routing_changed'
                           AND tgrelid = '{table}'::regclass) THEN
                CREATE TRIGGER runtime_routing_changed AFTER INSERT OR UPDATE OR DELETE
                ON {table} FOR EACH ROW EXECUTE FUNCTION routing_config_changed();
            END IF; END $$"""
        )


def downgrade() -> None:
    """Keep the triggers since earlier workers understand routing revisions."""
