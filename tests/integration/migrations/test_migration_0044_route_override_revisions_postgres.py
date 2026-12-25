"""Check that every change to an effective route participates in the routing revision."""

from __future__ import annotations

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


async def test_route_overrides_advance_the_model_or_shared_provider_revision():
    """Each row edit advances both the source and the affected scope exactly once."""
    async with mig.migrated_database("0043_keyless_providers") as database:
        version = "0044_route_override_revisions"
        await mig.upgrade(database, version)
        # A rollback keeps the triggers. Upgrading again must install each only once.
        await mig.downgrade(database, "0043_keyless_providers")
        await mig.upgrade(database, version)
        async with mig.connected(database) as conn:
            source = "SELECT revision FROM config_source_revisions WHERE source = 'routing'"
            scope = "SELECT revision FROM routing_config_revisions WHERE model_id = $1"
            revision = await conn.fetchval(source)
            for key, statement in (
                (
                    "one",
                    "INSERT INTO provider_weight_overrides(model_id, endpoint_id, weight) "
                    "VALUES ('one', 'a', 1)",
                ),
                ("one", "UPDATE provider_weight_overrides SET weight = 0.01"),
                ("one", "DELETE FROM provider_weight_overrides"),
                (
                    "two",
                    "INSERT INTO provider_route_states(model_id, route_id) VALUES ('two', 'b')",
                ),
                ("two", "UPDATE provider_route_states SET disabled = TRUE"),
                ("two", "DELETE FROM provider_route_states"),
                (
                    "org:three",
                    "INSERT INTO site_settings(key,value,value_type) "
                    "VALUES ('model_offload_route:org:three', '{}', 'json')",
                ),
                (
                    "org:three",
                    "DELETE FROM site_settings WHERE key='model_offload_route:org:three'",
                ),
                ("@providers", "INSERT INTO disabled_providers(provider) VALUES ('acme')"),
                ("@providers", "UPDATE disabled_providers SET updated_by = 'admin'"),
                ("@providers", "DELETE FROM disabled_providers"),
            ):
                await conn.execute(statement)
                revision += 1
                assert await conn.fetchval(source) == revision, statement
                assert await conn.fetchval(scope, key) == revision, statement
