"""Track RouteWise settings, visibility overrides, Nimbus routes, and DB key pins in revisions.

Extends ``routing_config_changed()`` so edits to global RouteWise runtime
settings advance ``@routewise_defaults``, per-model RouteWise and visibility
overrides advance their canonical model counter, ``nimbus_model_routes``
advances only the models whose definitions changed, and changes to shared DB
``api_key_id`` bindings on routes or Nimbus engines also advance ``@providers``.

Revision ID: 0046_routewise_revisions
Revises: 0045_drop_unused_indexes
"""

from __future__ import annotations

from alembic import op

revision = "0046_routewise_revisions"
down_revision = "0045_drop_unused_indexes"
branch_labels = None
depends_on = None
compatibility = "expand"


def upgrade() -> None:
    """Extend routing revision triggers while keeping prior workers compatible."""
    op.execute(
        """CREATE OR REPLACE FUNCTION routing_config_changed() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE
        old_item jsonb;
        new_item jsonb;
        item jsonb;
        model text;
        setting text;
        next_revision bigint;
        also_providers boolean := false;
        old_key text;
        new_key text;
        changed_models text[] := ARRAY[]::text[];
        old_doc jsonb;
        new_doc jsonb;
        old_pinned jsonb;
        new_pinned jsonb;
        raw_old text;
        raw_new text;
        m text;
    BEGIN
        IF TG_OP IN ('UPDATE', 'DELETE') THEN old_item := to_jsonb(OLD); END IF;
        IF TG_OP IN ('INSERT', 'UPDATE') THEN new_item := to_jsonb(NEW); END IF;
        item := COALESCE(new_item, old_item);
        IF TG_TABLE_NAME = 'site_settings' THEN
            setting := item->>'key';
            IF starts_with(setting, 'model_router_strategy:')
               OR starts_with(setting, 'model_required_role:')
               OR starts_with(setting, 'model_offload_route:') THEN
                model := substring(setting FROM position(':' IN setting) + 1);
                IF model IS NULL OR model = '' THEN RETURN NULL; END IF;
                changed_models := ARRAY[model];
            ELSIF setting = 'nimbus_model_routes' THEN
                raw_old := old_item->>'value';
                raw_new := new_item->>'value';
                IF TG_OP = 'UPDATE' AND raw_old IS NOT DISTINCT FROM raw_new THEN
                    RETURN NULL;
                END IF;
                BEGIN
                    old_doc := CASE
                        WHEN raw_old IS NULL OR btrim(raw_old) = '' THEN '{}'::jsonb
                        ELSE raw_old::jsonb
                    END;
                    new_doc := CASE
                        WHEN raw_new IS NULL OR btrim(raw_new) = '' THEN '{}'::jsonb
                        ELSE raw_new::jsonb
                    END;
                    IF jsonb_typeof(old_doc) <> 'object' OR jsonb_typeof(new_doc) <> 'object' THEN
                        also_providers := true;
                    ELSE
                        SELECT COALESCE(array_agg(k ORDER BY k), ARRAY[]::text[])
                        INTO changed_models
                        FROM (
                            SELECT k FROM jsonb_object_keys(old_doc) AS k
                            UNION
                            SELECT k FROM jsonb_object_keys(new_doc) AS k
                        ) AS all_keys
                        WHERE (old_doc -> k) IS DISTINCT FROM (new_doc -> k);

                        SELECT COALESCE(
                            jsonb_agg(
                                DISTINCT jsonb_build_array(
                                    m_entry.key,
                                    eng->>'route_id',
                                    eng->>'api_key_id'
                                )
                                ORDER BY jsonb_build_array(
                                    m_entry.key,
                                    eng->>'route_id',
                                    eng->>'api_key_id'
                                )
                            ),
                            '[]'::jsonb
                        )
                        INTO old_pinned
                        FROM jsonb_each(old_doc) AS m_entry,
                             LATERAL jsonb_array_elements(
                                 CASE
                                     WHEN jsonb_typeof(m_entry.value->'engines') = 'array'
                                     THEN m_entry.value->'engines'
                                     ELSE '[]'::jsonb
                                 END
                             ) AS eng
                        WHERE COALESCE(eng->>'api_key_id', '') <> ''
                          AND NOT starts_with(eng->>'api_key_id', 'env:');

                        SELECT COALESCE(
                            jsonb_agg(
                                DISTINCT jsonb_build_array(
                                    m_entry.key,
                                    eng->>'route_id',
                                    eng->>'api_key_id'
                                )
                                ORDER BY jsonb_build_array(
                                    m_entry.key,
                                    eng->>'route_id',
                                    eng->>'api_key_id'
                                )
                            ),
                            '[]'::jsonb
                        )
                        INTO new_pinned
                        FROM jsonb_each(new_doc) AS m_entry,
                             LATERAL jsonb_array_elements(
                                 CASE
                                     WHEN jsonb_typeof(m_entry.value->'engines') = 'array'
                                     THEN m_entry.value->'engines'
                                     ELSE '[]'::jsonb
                                 END
                             ) AS eng
                        WHERE COALESCE(eng->>'api_key_id', '') <> ''
                          AND NOT starts_with(eng->>'api_key_id', 'env:');

                        also_providers := (old_pinned IS DISTINCT FROM new_pinned);
                    END IF;
                EXCEPTION WHEN others THEN
                    changed_models := ARRAY[]::text[];
                    also_providers := true;
                END;
            ELSIF setting IN (
                'routewise_budget_alpha',
                'routewise_latency_slo_sec',
                'routewise_probe_enabled',
                'routewise_probe_interval_sec'
            ) THEN
                changed_models := ARRAY['@routewise_defaults'];
            ELSIF starts_with(setting, 'model_routewise_setting:routewise_budget_alpha:')
               OR starts_with(setting, 'model_routewise_setting:routewise_latency_slo_sec:')
               OR starts_with(setting, 'model_routewise_setting:routewise_probe_enabled:')
               OR starts_with(setting, 'model_routewise_setting:routewise_probe_interval_sec:') THEN
                model := substring(setting FROM '^model_routewise_setting:[^:]+:(.+)$');
                IF model IS NULL OR model = '' THEN RETURN NULL; END IF;
                changed_models := ARRAY[model];
            ELSE RETURN NULL; END IF;
        ELSE
            model := COALESCE(item->>'model_id', '@providers');
            changed_models := ARRAY[model];
            IF TG_TABLE_NAME IN ('provider_route_candidates', 'provider_route_configs') THEN
                old_key := old_item->>'api_key_id';
                new_key := new_item->>'api_key_id';
                also_providers := (old_key IS DISTINCT FROM new_key) AND (
                    (COALESCE(old_key, '') <> '' AND NOT starts_with(old_key, 'env:'))
                    OR (COALESCE(new_key, '') <> '' AND NOT starts_with(new_key, 'env:'))
                );
            END IF;
        END IF;
        IF COALESCE(array_length(changed_models, 1), 0) = 0 AND NOT also_providers THEN
            RETURN NULL;
        END IF;
        INSERT INTO config_source_revisions AS r (source, epoch, revision, contracts)
        VALUES ('routing', substr(md5(random()::text || clock_timestamp()::text), 1, 16), 1, '{}'::jsonb)
        ON CONFLICT(source) DO UPDATE SET revision = r.revision + 1, updated_at = NOW()
        RETURNING revision INTO next_revision;
        FOREACH m IN ARRAY changed_models LOOP
            IF m IS NOT NULL AND m <> '' THEN
                INSERT INTO routing_config_revisions AS r (model_id, revision)
                VALUES (m, next_revision)
                ON CONFLICT (model_id) DO UPDATE SET revision = EXCLUDED.revision;
            END IF;
        END LOOP;
        IF also_providers THEN
            INSERT INTO routing_config_revisions AS r (model_id, revision)
            VALUES ('@providers', next_revision)
            ON CONFLICT (model_id) DO UPDATE SET revision = EXCLUDED.revision;
        END IF;
        RETURN NULL;
    END $$"""
    )
    op.execute(
        """DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'runtime_routing_changed'
                       AND tgrelid = 'model_visibility_overrides'::regclass) THEN
            CREATE TRIGGER runtime_routing_changed AFTER INSERT OR UPDATE OR DELETE
            ON model_visibility_overrides FOR EACH ROW EXECUTE FUNCTION routing_config_changed();
        END IF; END $$"""
    )


def downgrade() -> None:
    """Keep the backwards-compatible trigger function across rolling downgrades."""
