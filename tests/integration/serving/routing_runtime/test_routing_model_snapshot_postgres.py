"""PostgreSQL parity tests for RoutingModelSnapshot and StrategySnapshot."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from serving.config import nimbus_routes
from serving.config.app_config_store import AppConfigStore
from serving.routing_runtime.errors import RoutingConflictError
from serving.routing_runtime.snapshot import RoutingModelSnapshot
from serving.servers.routers.admin.strategy_snapshot import StrategySnapshot
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig, postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


async def test_routing_model_snapshot_and_strategy_snapshot_share_optimistic_lock_semantics():
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
        pool = await postgres.create_pool(database=database, min_size=1, max_size=4)
        try:
            config_store = AppConfigStore(pool)
            op_store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)

            await op_store.set_setting("model_router_strategy:m1", "fixed", "string", None)
            await op_store.set_setting("model_required_role:m1", "admin", "string", None)
            await op_store.upsert_weight_override("m1", "m1:ep-1", 3.0, "admin")

            raw = await RoutingModelSnapshot.read(config_store, op_store, "m1")
            wrapped = await StrategySnapshot.read(config_store, op_store, "m1")

            assert isinstance(wrapped, RoutingModelSnapshot)
            assert raw.version == wrapped.version
            assert raw.scope == wrapped.scope
            assert raw.settings == wrapped.settings
            assert raw.weights._store is None
            assert raw.states._store is None
            assert raw.providers._store is None
            assert wrapped.weights._store is None
            assert raw.weights.get_snapshot_for_model("m1") == {"m1:ep-1": 3.0}
            assert wrapped.weights.get_snapshot_for_model("m1") == {"m1:ep-1": 3.0}

            # Advancing an unrelated model does not conflict with m1's snapshot.
            async with config_store.transaction() as tx, tx.connection() as conn:
                await nimbus_routes.bump(conn, {"other-model"})
            async with config_store.transaction() as tx, tx.connection() as conn:
                await raw.lock_for_write(conn)
                await wrapped.lock_for_write(conn)

            # Advancing m1 itself conflicts in both RoutingModelSnapshot (409) and StrategySnapshot (HTTP 409).
            async with config_store.transaction() as tx, tx.connection() as conn:
                await nimbus_routes.bump(conn, {"m1"})
            async with config_store.transaction() as tx, tx.connection() as conn:
                with pytest.raises(RoutingConflictError, match="Routing changed") as raw_exc:
                    await raw.lock_for_write(conn)
                assert raw_exc.value.status_code == 409
                with pytest.raises(HTTPException, match="Routing changed") as http_exc:
                    await wrapped.lock_for_write(conn)
                assert http_exc.value.status_code == 409

            # Re-reading after the commit succeeds; advancing @providers also conflicts.
            fresh_raw = await RoutingModelSnapshot.read(config_store, op_store, "m1")
            fresh_wrapped = await StrategySnapshot.read(config_store, op_store, "m1")
            await op_store.upsert_provider_definition(
                provider="gpu-snap",
                display_name="GPU Snap",
                adapter_kind="openai_compat",
                default_base_url="http://127.0.0.1:9123/v1",
                created_by=None,
                serves_without_key=True,
            )
            async with config_store.transaction() as tx, tx.connection() as conn:
                with pytest.raises(RoutingConflictError) as raw_exc:
                    await fresh_raw.lock_for_write(conn)
                assert raw_exc.value.status_code == 409
                with pytest.raises(HTTPException) as http_exc:
                    await fresh_wrapped.lock_for_write(conn)
                assert http_exc.value.status_code == 409
        finally:
            await pool.close()
