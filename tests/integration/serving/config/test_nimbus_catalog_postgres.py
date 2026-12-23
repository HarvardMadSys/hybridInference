"""Catalog edits and managed route overrides agree across independent writers."""

from __future__ import annotations

import json

import pytest

from serving.config import nimbus_catalog, nimbus_instances
from serving.config.app_config_store import AppConfigStore, ConfigRow
from serving.config.nimbus_instances import SETTING_KEY
from serving.nimbus_manager.contract import lease_path
from serving.routing_runtime.errors import RoutingRuntimeError
from tests.fixtures import migrations as mig
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON, nimbus_backup_setting

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


async def test_catalog_and_override_writes_refuse_mismatches_in_both_orders():
    engine, other = "http://localhost:8001", "http://localhost:8002"
    spec = {"engine_url": engine, "base_profile_json": NIMBUS_PROFILE_JSON}
    document = {"instances": {"gpu": spec}, "epoch": "0", "revision": 1}
    route = {
        "kind": "sglang",
        "deployment_type": "self_hosted",
        "admission": "nimbus",
        "admission_lease_socket": lease_path("gpu"),
        "base_url": engine + "/v1",
    }
    catalog = json.dumps({"models": [{"id": "one", "route": [route]}]})
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
        async with mig.connected(database) as conn:
            store = AppConfigStore(conn)
            await conn.execute(
                "INSERT INTO site_settings (key, value, value_type) VALUES ($1, $2, 'json')",
                SETTING_KEY,
                json.dumps(document),
            )
            await conn.execute(
                "INSERT INTO provider_route_configs "
                "(model_id, route_id, provider, base_url, provider_model_id, concurrency_limit) "
                "VALUES ('one', 'one:local-8001', 'sglang', $1, 'one', 42)",
                other + "/v1",
            )
            async with store.transaction() as tx:
                with pytest.raises(ValueError, match="Reset the conflicting provider override"):
                    await nimbus_catalog.validate_catalog_write(tx, catalog)
            await conn.execute(
                "UPDATE provider_route_configs SET base_url = $1 WHERE model_id = 'one'",
                engine + "/v1",
            )
            async with store.transaction() as tx:
                await nimbus_catalog.validate_catalog_write(tx, catalog)
                await tx.write([ConfigRow("MODEL_CATALOG", catalog)])
            async with store.transaction() as tx:
                with pytest.raises(RoutingRuntimeError) as exc:
                    await nimbus_catalog.validate_override(
                        tx, "one", "one:local-8001", other + "/v1", None
                    )
                assert exc.value.status_code == 409
                await nimbus_catalog.validate_override(
                    tx, "one", "one:local-8001", engine + "/v1", "gpu"
                )
                moved = {"instances": {"gpu": {"engine_url": other}}}
                with pytest.raises(RoutingRuntimeError) as exc:
                    await nimbus_catalog.validate_instance_change(tx, document, moved)
                assert exc.value.status_code == 409
            row = await conn.fetchrow(
                "SELECT base_url, concurrency_limit FROM provider_route_configs WHERE model_id = 'one'"
            )
            assert tuple(row) == (engine + "/v1", 42)
            assert (await store.fetch_all())["MODEL_CATALOG"].value == catalog


async def test_nimbus_revision_and_legacy_unlink_are_transactional(monkeypatch):
    from unittest.mock import AsyncMock

    from serving.config import nimbus_routes

    doc = {
        "instances": {
            "gpu": {
                "engine_url": "http://localhost:8001",
                "base_profile_json": NIMBUS_PROFILE_JSON,
                "enabled": False,
            }
        },
        "epoch": "0",
        "revision": 1,
    }
    route = {
        "kind": "sglang",
        "deployment_type": "self_hosted",
        "admission": "nimbus",
        "admission_lease_socket": lease_path("gpu"),
        "base_url": "http://localhost:8001/v1",
    }
    catalog = json.dumps({"models": [{"id": "one", "route": [route]}]})
    state = {"epoch": "0", "revision": 1, "instances": {"gpu": {"state": "stopped"}}}
    monkeypatch.setattr(nimbus_instances, "manager_state", AsyncMock(return_value=state))
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
        async with mig.connected(database) as conn:
            store = AppConfigStore(conn)
            await conn.execute(
                "INSERT INTO site_settings (key, value, value_type) VALUES ($1, $2, 'json')",
                SETTING_KEY,
                json.dumps(doc),
            )
            await store.write([ConfigRow("MODEL_CATALOG", catalog)])
            query = "SELECT revision FROM config_source_revisions WHERE source='routing'"
            before = await conn.fetchval(query)
            with pytest.raises(RuntimeError, match="rollback"):
                async with store.transaction() as tx:
                    await nimbus_routes.bump(conn, {"one", "two"})
                    await nimbus_catalog.validate_catalog_write(tx, "")
                    raise RuntimeError("rollback")
            assert await conn.fetchval(query) == before
            assert json.loads(await store.fetch_setting(SETTING_KEY)) == doc
            async with store.transaction() as tx:
                await nimbus_routes.bump(conn, set())
                await nimbus_routes.bump(conn, {"one", "two"})
                await nimbus_catalog.validate_catalog_write(tx, "")
                await tx.write([ConfigRow("MODEL_CATALOG", "{}")])
            assert await conn.fetchval(query) == before + 1
            rows = await conn.fetch(
                "SELECT model_id, revision FROM routing_config_revisions WHERE model_id IN ('one','two')"
            )
            assert {r["model_id"]: r["revision"] for r in rows} == {
                "one": before + 1,
                "two": before + 1,
            }
            assert json.loads(await store.fetch_setting(SETTING_KEY)) == {
                "instances": {},
                "revision": 2,
                "epoch": "0",
            }


async def test_restoring_runtime_binding_onto_an_embedding_model_rolls_back_catalog():
    model = {
        "id": "demo",
        "provider": "openai_compat",
        "base_url": "https://api.example.org/v1",
    }
    chat = json.dumps({"models": [model]})
    embedding = json.dumps({"models": [model | {"type": "embedding"}]})
    runtime = json.loads(nimbus_backup_setting("demo")["value"])
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
        async with mig.connected(database) as conn:
            store = AppConfigStore(conn)
            await store.write([ConfigRow("MODEL_CATALOG", chat)])
            with pytest.raises(RoutingRuntimeError, match="chat") as exc:
                async with store.transaction() as tx:
                    await tx.write([ConfigRow("MODEL_CATALOG", embedding)])
                    await nimbus_catalog.validate_runtime_write(
                        tx, runtime, {"instances": {}}, require_bound=True
                    )
            assert exc.value.status_code == 422
            assert (await store.fetch_all())["MODEL_CATALOG"].value == chat
