"""Managed admission cannot change route identity, addresses or disabled state."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from llm_nimbus.manager.contract import lease_path

from routing.endpoints import route_id_for_adapter
from routing.routers import FixedRouter
from serving.adapters import dynamic_keys
from serving.config import app_config, nimbus_catalog as catalog, nimbus_instances
from serving.config.app_config_store import ConfigRow
from serving.config.nimbus_instances import SETTING_KEY
from serving.config.route_states import RouteState, RouteStateResolver
from serving.routing_runtime.errors import RoutingRuntimeError
from serving.servers.registry import register_from_models_document
from serving.servers.routers.admin import provider_routes
from tests.fixtures.app_config_store import FakeAppConfigStore
from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON


def _catalog():
    return {
        "models": [
            {
                "id": "demo",
                "name": "Demo",
                "provider": "sglang",
                "route": [
                    {
                        "kind": "sglang",
                        "base_url": "http://127.0.0.1:8001/v1",
                        "deployment_type": "self_hosted",
                        "admission": "nimbus",
                        "admission_lease_socket": lease_path("managed"),
                    },
                    {
                        "kind": "sglang",
                        "base_url": "http://127.0.0.1:8003/v1",
                        "deployment_type": "self_hosted",
                        "admission": "nimbus",
                        "admission_lease_socket": "/run/external.sock",
                    },
                ],
            }
        ]
    }


def _document(port=8001):
    spec = {"engine_url": f"http://127.0.0.1:{port}", "base_profile_json": NIMBUS_PROFILE_JSON}
    return {"instances": {"managed": spec}, "epoch": "0", "revision": 1}


@pytest.fixture(autouse=True)
def _isolate_configuration(monkeypatch):
    monkeypatch.delenv("MODEL_CATALOG", raising=False)
    app_config.reset_state()
    dynamic_keys.reset()
    yield
    app_config.reset_state()
    dynamic_keys.reset()


class Store(FakeAppConfigStore):
    def __init__(self):
        super().__init__()
        self.conn = AsyncMock()
        self.conn.fetch.return_value = []

    @asynccontextmanager
    async def connection(self):
        yield self.conn


async def test_catalog_save_checks_managed_destination_and_keeps_external_routes():
    store = Store()
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    raw = json.dumps(_catalog())
    for value in (None, json.dumps(_document(8002))):
        store.site_settings[SETTING_KEY] = value
        with pytest.raises(app_config.ConfigUpdateError) as exc:
            await app_config.update({"MODEL_CATALOG": raw}, updated_by="admin")
        assert exc.value.status_code == 422
        assert "MODEL_CATALOG" not in store.rows
    store.site_settings[SETTING_KEY] = json.dumps(_document())
    await app_config.update({"MODEL_CATALOG": raw}, updated_by="admin")
    assert catalog.socket_models() == {
        lease_path("managed"): ["demo"],
        "/run/external.sock": ["demo"],
    }


@pytest.mark.parametrize("route_id", ["demo:local-8001", "stable"])
async def test_save_and_restore_refuse_the_same_conflicting_override(route_id):
    store = Store()
    raw = _catalog()
    if route_id == "stable":
        raw["models"][0]["route"][0]["route_metadata"] = {"route_id": route_id}
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    store.site_settings[SETTING_KEY] = json.dumps(_document())
    url = "http://127.0.0.1:8002/v1"
    row = {"model_id": "demo", "route_id": route_id, "base_url": url, "candidate": False}
    store.conn.fetch.return_value = [row]
    with pytest.raises(app_config.ConfigUpdateError) as exc:
        await app_config.update({"MODEL_CATALOG": json.dumps(raw)}, updated_by="admin")
    assert exc.value.status_code == 422
    assert "Reset the conflicting provider override" in exc.value.detail
    assert "MODEL_CATALOG" not in store.rows
    row["base_url"] = raw["models"][0]["route"][0]["base_url"]
    await app_config.update({"MODEL_CATALOG": json.dumps(raw)}, updated_by="admin")
    await catalog.validate_restored_bindings(
        store, _document(), {("demo", route_id): row["base_url"]}
    )
    with pytest.raises(RoutingRuntimeError) as exc:
        await catalog.validate_restored_bindings(store, _document(), {("demo", route_id): url})
    assert exc.value.status_code == 422


async def test_inherited_model_url_is_the_same_for_registration_save_and_overrides():
    raw = _catalog()
    model = raw["models"][0]
    model["base_url"] = model["route"][0].pop("base_url")
    router = FixedRouter()
    register_from_models_document(router, raw)
    adapter = router.routes["demo"].adapters[0][0]
    assert adapter.config.base_url == model["base_url"]
    catalog.validate_bindings(raw, _document())
    store = FakeAppConfigStore([ConfigRow("MODEL_CATALOG", json.dumps(raw))])
    await catalog.validate_override(
        store, "demo", route_id_for_adapter(adapter), model["base_url"], "managed"
    )
    assert "base_url" not in model["route"][0]
    route_id = route_id_for_adapter(adapter)
    assert await catalog.matches_managed_override(
        store, "demo", route_id, model["base_url"] + "/", "managed"
    )
    assert not await catalog.matches_managed_override(
        store, "demo", route_id, model["base_url"], "other"
    )


async def test_cannot_delete_or_move_an_instance_until_unlinked():
    store = FakeAppConfigStore([ConfigRow("MODEL_CATALOG", json.dumps(_catalog()))])
    for after in ({"instances": {}}, _document(8002)):
        with pytest.raises(RoutingRuntimeError) as exc:
            await catalog.validate_instance_change(store, _document(), after)
        assert exc.value.status_code == 409
        await catalog.validate_instance_change(FakeAppConfigStore(), _document(), after)
    with pytest.raises(RoutingRuntimeError) as exc:
        await catalog.validate_restored_bindings(store, _document(8002))
    assert exc.value.status_code == 422
    updated = _document()
    updated["instances"]["managed"]["policy"] = "eager"
    await catalog.validate_instance_change(store, _document(), updated)
    assert not store.writes


def test_repeated_managed_binding_needs_distinct_route_ids():
    raw = _catalog()
    routes = raw["models"][0]["route"]
    routes.append(dict(routes[0]))
    with pytest.raises(ValueError, match="distinct route IDs"):
        catalog.validate_bindings(raw, _document())
    routes[-1]["route_metadata"] = {"route_id": "other"}
    catalog.validate_bindings(raw, _document())


@pytest.mark.parametrize("state", [RouteState(disabled=True), RouteState(removed=True)])
@pytest.mark.parametrize("explicit", [True, False])
def test_external_to_managed_preserves_admin_exclusions(state, explicit):
    raw = _catalog()
    engine = raw["models"][0]["route"][0]
    if explicit:
        engine["route_metadata"] = {"route_id": "stable"}
    resolver = RouteStateResolver(None)
    route_id = "stable" if explicit else "demo:local-8001"
    resolver.set_state("demo", route_id, state)
    for socket in ("/run/old.sock", lease_path("managed")):
        engine["admission_lease_socket"] = socket
        router = FixedRouter(route_state_resolver=resolver)
        register_from_models_document(router, raw)
        adapter = router.routes["demo"].adapters[0][0]
        assert route_id_for_adapter(adapter) == route_id
        assert adapter.config.endpoint_id == "demo:local-8001"
        assert router.describe_route_weights()[0]["effective_weight"] == 0


async def test_worker_with_stale_catalog_never_follows_a_reused_instance():
    from serving.config import nimbus_instances
    from serving.servers.deps import AppServices

    router = FixedRouter()
    register_from_models_document(router, _catalog())
    store = SimpleNamespace(
        get_setting=AsyncMock(
            side_effect=lambda key: (
                {"value": json.dumps(_document(8002))}
                if key == nimbus_instances.SETTING_KEY
                else None
            )
        ),
    )
    services = AppServices(router=router, model_router_registry=None, operational_store=store)
    original = router.routes["demo"].adapters[0][0]
    with pytest.raises(HTTPException) as exc:
        await provider_routes._prepare_route_update(
            services,
            store,
            model_id="demo",
            route_id=route_id_for_adapter(original),
            upstream_provider="sglang",
            openrouter_sort=None,
            base_url=original.config.base_url,
            api_key_id=None,
        )
    assert exc.value.status_code == 422
    await services.routing_reconciler.reconcile_model("demo", op_store=store)
    assert router.routes["demo"].adapters[0][0] is original
    assert original.config.base_url == "http://127.0.0.1:8001/v1"


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "embedding"},
        {"model_type": "embedding"},
        {"type": "embedding", "model_type": "chat"},
        {"type": "chat", "model_type": "embedding"},
    ],
)
async def test_runtime_binding_requires_chat_on_catalog_save(fields):
    from serving.config import nimbus_routes
    from tests.fixtures.nimbus import nimbus_backup_setting

    store = Store()
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    model = {
        "id": "demo",
        "name": "Demo",
        "provider": "openai_compat",
        "base_url": "https://api.example.org/v1",
    }
    raw = json.dumps({"models": [model]})
    await app_config.update({"MODEL_CATALOG": raw}, updated_by="admin")
    store.site_settings[nimbus_routes.SETTING_KEY] = nimbus_backup_setting("demo")["value"]
    with pytest.raises(app_config.ConfigUpdateError, match="chat") as exc:
        await app_config.update(
            {"MODEL_CATALOG": json.dumps({"models": [model | fields]})}, updated_by="admin"
        )
    assert exc.value.status_code == 422
    assert store.rows["MODEL_CATALOG"].value == raw


async def test_runtime_reference_blocks_catalog_rename_reset_and_direct_route():
    from serving.config import nimbus_routes
    from tests.fixtures.nimbus import nimbus_backup_setting

    store = Store()
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    route = {
        "kind": "openai_compat",
        "base_url": "https://api.example.org/v1",
        "deployment_type": "provider_api",
    }
    model = {"id": "demo", "provider": "openai_compat", "route": [route]}
    raw = json.dumps({"models": [model]})
    await app_config.update({"MODEL_CATALOG": raw}, updated_by="admin")
    store.site_settings[nimbus_routes.SETTING_KEY] = nimbus_backup_setting("demo")["value"]
    await catalog.validate_catalog_write(store, raw)
    with pytest.raises(app_config.ConfigUpdateError, match="Remove the Nimbus"):
        await app_config.delete("MODEL_CATALOG", updated_by="admin")
    assert store.rows["MODEL_CATALOG"].value == raw
    with pytest.raises(ValueError, match="Remove the Nimbus"):
        await catalog.validate_catalog_write(store, json.dumps({"models": [model | {"id": "new"}]}))
    other = {"id": "other", "base_url": "http://127.0.0.1:30000/other", "route": [{}]}
    with pytest.raises(ValueError, match="conflicts"):
        await catalog.validate_catalog_write(store, json.dumps({"models": [model, other]}))
    with pytest.raises(RoutingRuntimeError) as exc:
        await catalog.validate_override(store, "other", "direct", other["base_url"], None)
    assert exc.value.status_code == 409


async def test_legacy_catalog_unlink_requires_a_confirmed_stop(monkeypatch):
    store = Store()
    store.rows["MODEL_CATALOG"] = ConfigRow("MODEL_CATALOG", json.dumps(_catalog()))
    doc = _document()
    doc["instances"]["managed"]["enabled"] = False
    store.site_settings[SETTING_KEY] = json.dumps(doc)
    monkeypatch.setattr(nimbus_instances, "manager_state", AsyncMock(return_value=None))
    with pytest.raises(app_config.ConfigUpdateError) as exc:
        await catalog.validate_catalog_write(store, "")
    assert exc.value.status_code == 409
    store.conn.execute.assert_not_awaited()


async def test_runtime_only_model_needs_cloud_candidate_and_compatible_markers():
    from tests.fixtures.nimbus import nimbus_backup_setting

    store = Store()
    candidate = {
        "model_id": "chat",
        "route_id": "cloud",
        "base_url": "https://example.org/v1",
        "candidate": True,
        "deployment_type": "provider_api",
    }
    settings = [
        {"key": "model_required_role:chat", "value": "free"},
        {"key": "model_router_strategy:chat", "value": "fixed"},
    ]
    data = json.loads(nimbus_backup_setting()["value"])
    doc = {"instances": {}}
    store.conn.fetch.side_effect = [[candidate], settings]
    await catalog.validate_runtime_write(store, data, doc)
    for rows, markers in (([], settings), ([candidate], settings[:1]), ([candidate], settings[1:])):
        store.conn.fetch.side_effect = [rows, markers]
        with pytest.raises(RoutingRuntimeError) as exc:
            await catalog.validate_runtime_write(store, data, doc)
        assert exc.value.status_code == 422
    for is_candidate in (True, False):
        other = candidate | {
            "model_id": "other",
            "base_url": "http://127.0.0.1:30000",
            "candidate": is_candidate,
        }
        store.conn.fetch.side_effect = [[candidate, other]]
        with pytest.raises(RoutingRuntimeError, match="conflicts"):
            await catalog.validate_runtime_write(store, data, doc)
    with pytest.raises(RoutingRuntimeError, match="unbound"):
        await catalog.validate_runtime_write(store, {}, _document(), require_bound=True)
    data["chat"]["engines"][0]["api_key_id"] = "missing"
    store.conn.fetch.side_effect = [[candidate], []]
    with pytest.raises(RoutingRuntimeError, match="unknown SGLang API key"):
        await catalog.validate_runtime_write(store, data, doc)
    aliased = {"models": [{"id": "other", "aliases": ["chat"]}]}
    store.rows["MODEL_CATALOG"] = ConfigRow("MODEL_CATALOG", json.dumps(aliased))
    with pytest.raises(RoutingRuntimeError, match="canonical"):
        await catalog.validate_runtime_write(store, data, doc)


async def test_referenced_url_cannot_move_cloud_route_to_local_engine():
    from serving.config import nimbus_routes
    from tests.fixtures.nimbus import nimbus_backup_setting

    store = Store()
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    model = {"id": "demo", "provider": "openai_compat", "base_url": "${TEST_CLOUD_URL}"}
    await app_config.update(
        {
            "MODEL_CATALOG": json.dumps({"models": [model]}),
            "TEST_CLOUD_URL": "https://example.org/v1",
        },
        updated_by="admin",
    )
    store.site_settings[nimbus_routes.SETTING_KEY] = nimbus_backup_setting("demo")["value"]
    with pytest.raises(app_config.ConfigUpdateError, match="conflicts"):
        await app_config.update({"TEST_CLOUD_URL": "http://127.0.0.1:30000/v1"}, updated_by="admin")
    assert store.rows["TEST_CLOUD_URL"].value == "https://example.org/v1"


async def test_legacy_managed_engine_cannot_be_reached_by_direct_catalog_route():
    store = Store()
    store.site_settings[SETTING_KEY] = json.dumps(_document())
    data = _catalog()
    data["models"].append({"id": "other", "base_url": "http://127.0.0.1:8001/v1"})
    with pytest.raises(ValueError, match="bypass"):
        await catalog.validate_catalog_write(store, json.dumps(data))
