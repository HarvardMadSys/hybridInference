"""Ordinary route writes are serialized with Nimbus binding and cannot bypass it."""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

from serving.config import nimbus_instances, nimbus_routes
from serving.config.app_config_store import AppConfigStore, ConfigRow
from serving.nimbus_manager.contract import lease_path
from serving.storage.pools import SingleConnectionPool
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import migrations as mig
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON, nimbus_backup_setting

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

CLOUD = {
    "model_id": "chat",
    "route_id": "chat:cloud",
    "provider": "openrouter",
    "openrouter_sort": None,
    "base_url": "https://openrouter.ai/api/v1",
    "provider_model_id": "org/model",
    "api_key_id": None,
    "quota_limit": None,
    "concurrency_limit": None,
    "updated_by": "admin",
}
CANDIDATE = {"route_type": "on_demand", "weight": 1, "pricing": None, "capabilities": None}
GPU = {"engine_url": "http://gpu.example", "base_profile_json": NIMBUS_PROFILE_JSON}
DOCUMENT = json.dumps({"instances": {"gpu": GPU}, "epoch": "0", "revision": 1})


@pytest_asyncio.fixture
async def connections():
    async with mig.scratch_database() as database:
        await mig.upgrade(database)
        async with mig.connected(database) as owner, mig.connected(database) as writer:
            yield owner, writer, PostgresOperationalStore(SingleConnectionPool(writer))


async def test_runtime_model_delete_waits_for_concurrent_binding(connections):
    owner, writer, store = connections
    await store.upsert_provider_route_candidate(**CLOUD, **CANDIDATE)
    # The deleting worker starts before the binding is visible to it.
    async with AppConfigStore(owner).transaction():
        await store.on_connection(owner).set_setting(**nimbus_backup_setting(), updated_by="admin")
        deletion = asyncio.create_task(store.delete_runtime_model_state("chat", ()))
        async with asyncio.timeout(5):
            while not await owner.fetchval(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))", writer.get_server_pid()
            ):
                assert not deletion.done()
                await asyncio.sleep(0.01)
    with pytest.raises(nimbus_routes.NimbusRouteConflict, match="Remove"):
        await deletion
    assert await store.list_provider_route_candidates_for_model("chat")


async def test_ordinary_routes_cannot_claim_nimbus_target(connections):
    _, _, store = connections
    await store.upsert_provider_route_candidate(**CLOUD, **CANDIDATE)
    (cloud,) = await store.list_provider_route_candidates_for_model("chat")
    setting = nimbus_backup_setting()
    await store.set_setting(**setting, updated_by="admin")
    await store.set_setting(nimbus_instances.SETTING_KEY, DOCUMENT, "json", "admin")
    # Unbound managed instances and external engines are both reserved across
    # models, URL paths, case, schemes and implicit ports.
    for address in ("http://GPU.EXAMPLE.:80/v1", "https://127.0.0.1:30000/alternate"):
        bypass = dict(CLOUD, base_url=address, model_id="other")
        with pytest.raises(nimbus_routes.NimbusRouteConflict, match="bypass"):
            await store.upsert_provider_route_candidate(**bypass, **CANDIDATE)
        with pytest.raises(nimbus_routes.NimbusRouteConflict, match="bypass"):
            await store.upsert_provider_route_config(**bypass)
        with pytest.raises(nimbus_routes.NimbusRouteConflict, match="bypass"):
            await store.update_provider_route_candidate(
                **dict(CLOUD, base_url=address),
                expected_updated_at=cloud["updated_at"],
                pricing=None,
                deployment_type="provider_api",
                endpoint_id=None,
                previous_endpoint_id="chat:cloud",
            )
    engine = nimbus_routes.decode(setting["value"])["chat"]["engines"][0]
    with pytest.raises(nimbus_routes.NimbusRouteConflict):
        await store.upsert_provider_route_candidate(
            **dict(CLOUD, route_id=engine["route_id"]), **CANDIDATE
        )
    assert await store.list_provider_route_candidates_for_model("chat") == [cloud]
    assert not await store.list_provider_route_candidates_for_model("other")
    assert not await store.list_provider_route_configs_for_model("other")
    await store.upsert_provider_route_config(**dict(CLOUD, base_url="http://gpu.example:8080/v1"))


async def test_legacy_managed_override_requires_same_catalog_target(connections):
    owner, _, store = connections
    await store.set_setting(nimbus_instances.SETTING_KEY, DOCUMENT, "json", "admin")
    route = {
        "kind": "sglang",
        "deployment_type": "self_hosted",
        "admission": "nimbus",
        "admission_lease_socket": lease_path("gpu"),
        "base_url": GPU["engine_url"] + "/v1",
        "route_metadata": {"route_id": "chat:local"},
    }
    catalog = json.dumps({"models": [{"id": "chat", "route": [route]}]})
    async with AppConfigStore(owner).transaction() as tx:
        await tx.write([ConfigRow("MODEL_CATALOG", catalog)])
    override = dict(CLOUD, route_id="chat:local", provider="sglang", base_url=route["base_url"])
    await store.upsert_provider_route_config(**override)
    with pytest.raises(nimbus_routes.NimbusRouteConflict):
        await store.upsert_provider_route_candidate(**override, **CANDIDATE)
    for change in (
        {"model_id": "other"},
        {"route_id": "other"},
        {"base_url": route["base_url"] + "/x"},
    ):
        with pytest.raises(nimbus_routes.NimbusRouteConflict):
            await store.upsert_provider_route_config(**(override | change))
