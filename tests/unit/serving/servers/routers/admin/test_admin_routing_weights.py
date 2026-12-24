"""Tests for admin route weight override endpoints."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.config import app_config
from serving.config.weight_overrides import WeightOverrideResolver
from serving.servers.deps import AppServices
from serving.servers.routers import admin as admin_router
from tests.fixtures.admin_routes import _compat_adapter
from tests.fixtures.app_config_store import RoutingConfigStore, with_empty_routing_reads


def _adapter(model_id: str, provider: str, endpoint_id: str):
    return _compat_adapter(
        model_id=model_id,
        provider=provider,
        endpoint_id=endpoint_id,
        base_url=f"http://{provider}.test",
        provider_model_id=model_id,
    )


def _row_by_endpoint(rows: list[dict], endpoint_id: str) -> dict:
    return next(row for row in rows if row["endpoint_id"] == endpoint_id)


@pytest.fixture
async def admin_client(monkeypatch):
    op_store = with_empty_routing_reads(MagicMock())
    op_store.list_all_weight_overrides = AsyncMock(return_value=[])
    op_store.upsert_weight_override = AsyncMock()
    op_store.delete_weight_override = AsyncMock(return_value=True)
    op_store.get_user_by_id = AsyncMock(return_value=None)
    op_store.create_audit_log = AsyncMock()

    router = FixedRouter()
    local = _adapter("public-model", "local", "public-model:local")
    remote = _adapter("public-model", "remote", "public-model:remote")
    router.register_route(
        "public-model",
        [(local, 1.0), (remote, 2.0)],
        aliases=["public-model-alias"],
    )
    slash = _adapter("provider/model", "remote", "provider/model:remote")
    router.register_route("provider/model", [(slash, 3.0)])
    disabled = _adapter("zero-model", "disabled", "zero-model:disabled")
    active = _adapter("zero-model", "active", "zero-model:active")
    router.register_route("zero-model", [(disabled, 0.0), (active, 1.0)])
    model_router_registry = ModelRouterRegistry(
        models_config={
            "public-model": {"router": "routewise"},
            "provider/model": {"router": "fixed"},
            "zero-model": {"router": "fixed"},
            "hybrid": {
                "router": "nimbus",
                "router_params": {"cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0}},
            },
        },
        default_router_name="fixed",
        shared_fixed_router=router,
    )

    app_config.attach(RoutingConfigStore(op_store, catalog_models=router.routes))
    app = FastAPI()
    resolver = WeightOverrideResolver(op_store)
    app.state.services = AppServices(
        router=router,
        model_router_registry=model_router_registry,
        operational_store=op_store,
        weight_override_resolver=resolver,
        db_pools=MagicMock(),
        log_store=MagicMock(),
    )
    app.include_router(admin_router.router)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setattr(
        "serving.servers.routers.admin.routing_weights.log_admin_action",
        AsyncMock(),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, op_store, resolver, model_router_registry


@pytest.mark.asyncio
async def test_auth_required(admin_client):
    client, _, _, _ = admin_client

    response = await client.get("/admin/routing/weights/public-model")

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_get_route_weights_returns_yaml_override_and_effective_weights(admin_client):
    client, op_store, _, model_router_registry = admin_client
    op_store.list_weight_overrides_for_model.return_value = [
        {"model_id": "public-model", "endpoint_id": "public-model:remote", "weight": 4.0}
    ]
    model_router_registry.get_router = MagicMock(
        side_effect=AssertionError("should not call get_router")
    )

    response = await client.get(
        "/admin/routing/weights/public-model",
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    rows = response.json()["routes"]
    local = _row_by_endpoint(rows, "public-model:local")
    remote = _row_by_endpoint(rows, "public-model:remote")
    assert local["yaml_weight"] == 1.0
    assert local["strategy"] == "routewise"
    assert local["override_weight"] is None
    assert local["effective_weight"] == 1.0
    assert remote["yaml_weight"] == 2.0
    assert remote["strategy"] == "routewise"
    assert remote["override_weight"] == 4.0
    assert remote["effective_weight"] == 4.0


@pytest.mark.asyncio
async def test_get_all_route_weights_returns_canonical_models_only(admin_client):
    client, op_store, _, _ = admin_client
    op_store.list_all_weight_overrides.return_value = [
        {"model_id": "public-model", "endpoint_id": "public-model:remote", "weight": 4.0}
    ]
    op_store.list_weight_overrides_for_model.reset_mock()

    response = await client.get(
        "/admin/routing/weights",
        headers={"Authorization": "Bearer test-admin"},
    )

    assert response.status_code == 200
    rows = response.json()["routes"]
    model_ids = {row["model_id"] for row in rows}
    remote = _row_by_endpoint(rows, "public-model:remote")
    slash = _row_by_endpoint(rows, "provider/model:remote")
    assert model_ids == {"public-model", "provider/model", "zero-model"}
    assert remote["strategy"] == "routewise"
    assert slash["strategy"] == "fixed"
    assert remote["override_weight"] == 4.0
    op_store.list_all_weight_overrides.assert_awaited_once_with()
    op_store.list_weight_overrides_for_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_ambiguous_weight_write_clears_sync_snapshot(admin_client):
    client, op_store, resolver, _model_router_registry = admin_client
    resolver.set_override("public-model", "public-model:remote", 9)
    op_store.upsert_weight_override.side_effect = RuntimeError("connection dropped after commit")

    with pytest.raises(RuntimeError, match="connection dropped after commit"):
        await client.put(
            "/admin/routing/weights/public-model/public-model:remote",
            json={"weight": 4.5},
            headers={"Authorization": "Bearer test-admin"},
        )

    assert resolver.get_snapshot_for_model("public-model") == {}


@pytest.mark.asyncio
async def test_put_rejects_negative_unknown_endpoint_and_all_zero(admin_client):
    client, op_store, _, _ = admin_client
    headers = {"Authorization": "Bearer test-admin"}

    negative = await client.put(
        "/admin/routing/weights/public-model/public-model:remote",
        json={"weight": -0.1},
        headers=headers,
    )
    assert negative.status_code == 400

    unknown_endpoint = await client.put(
        "/admin/routing/weights/public-model/does-not-exist",
        json={"weight": 1},
        headers=headers,
    )
    assert unknown_endpoint.status_code == 400

    zero_local = await client.put(
        "/admin/routing/weights/public-model/public-model:local",
        json={"weight": 0},
        headers=headers,
    )
    assert zero_local.status_code == 200
    op_store.list_weight_overrides_for_model.return_value = [
        {"model_id": "public-model", "endpoint_id": "public-model:local", "weight": 0.0}
    ]

    all_zero = await client.put(
        "/admin/routing/weights/public-model/public-model:remote",
        json={"weight": 0},
        headers=headers,
    )
    assert all_zero.status_code == 400
    assert all_zero.json()["detail"] == "cannot zero all routes for model"


@pytest.mark.asyncio
async def test_route_weight_rejects_a_non_finite_number(admin_client):
    """NaN passed both checks (its comparisons are all false) and was stored.

    The router selects only routes with a weight above 0, so a NaN weight took
    the route out of service as surely as 0, past the guard against zeroing them all.
    """
    client, op_store, _, _ = admin_client

    response = await client.put(
        "/admin/routing/weights/public-model/public-model:remote",
        content='{"weight": NaN}',
        headers={"Authorization": "Bearer test-admin", "Content-Type": "application/json"},
    )

    assert response.status_code == 400
    op_store.upsert_weight_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_model_and_alias_return_404(admin_client):
    client, _, _, _ = admin_client
    headers = {"Authorization": "Bearer test-admin"}

    unknown = await client.get("/admin/routing/weights/unknown", headers=headers)
    alias = await client.get("/admin/routing/weights/public-model-alias", headers=headers)

    assert unknown.status_code == 404
    assert alias.status_code == 404


@pytest.mark.asyncio
async def test_delete_route_weight_clears_override(admin_client):
    client, op_store, _, model_router_registry = admin_client
    op_store.list_weight_overrides_for_model.return_value = [
        {"model_id": "public-model", "endpoint_id": "public-model:remote", "weight": 4.0}
    ]

    async def _delete_override(_model_id: str, _endpoint_id: str) -> bool:
        op_store.list_weight_overrides_for_model.return_value = []
        return True

    op_store.delete_weight_override = AsyncMock(side_effect=_delete_override)
    model_router_registry.get_router = MagicMock(
        side_effect=AssertionError("should not call get_router")
    )

    services = client._transport.app.state.services
    try:
        response = await client.delete(
            "/admin/routing/weights/public-model/public-model:remote",
            headers={"Authorization": "Bearer test-admin"},
        )

        assert response.status_code == 200
        op_store.delete_weight_override.assert_awaited_once_with(
            "public-model", "public-model:remote"
        )
        row = response.json()
        assert row["endpoint_id"] == "public-model:remote"
        assert row["strategy"] == "routewise"
        assert row["override_weight"] is None
        assert row["effective_weight"] == 2.0
        bundle = services.live_routing_table.resolve("public-model")
        assert bundle is not None
        assert (
            bundle.route_table.weight_override_resolver.get_snapshot_for_model("public-model") == {}
        )
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()


def _lab_adapter(model_id: str, endpoint_id: str):
    adapter = _adapter(model_id, "lab", endpoint_id)
    adapter.config.route_metadata = {"lab_machine": "lab-a"}
    return adapter


@pytest.mark.asyncio
async def test_a_lab_route_does_not_count_toward_a_models_interactive_weight(admin_client):
    """A lab route serves batch work only, so it cannot keep a model servable.

    Counted, it let an administrator zero a model's last interactive route,
    after which every interactive request for the model failed with 503.
    """
    client, op_store, _, model_router_registry = admin_client
    router = model_router_registry.get_router("zero-model")
    router.register_route(
        "lab-model",
        [
            (_adapter("lab-model", "fasrc", "lab-model:fasrc"), 1.0),
            (_lab_adapter("lab-model", "lab-model:lab"), 1.0),
        ],
    )
    router.register_route(
        "parked-model",
        [
            (_adapter("parked-model", "fasrc", "parked-model:fasrc"), 0.0),
            (_lab_adapter("parked-model", "parked-model:lab"), 1.0),
        ],
    )
    router.register_route("lab-only", [(_lab_adapter("lab-only", "lab-only:lab"), 1.0)])
    headers = {"Authorization": "Bearer test-admin"}

    refused = await client.put(
        "/admin/routing/weights/lab-model/lab-model:fasrc", json={"weight": 0}, headers=headers
    )
    assert refused.status_code == 400
    assert refused.json()["detail"] == (
        "cannot zero all interactive routes for model: its lab routes serve batch work only"
    )
    op_store.upsert_weight_override.assert_not_awaited()

    # Clearing an override that kept the interactive route up is checked the same way.
    op_store.list_weight_overrides_for_model.return_value = [
        {"model_id": "parked-model", "endpoint_id": "parked-model:fasrc", "weight": 1.0}
    ]
    cleared = await client.delete(
        "/admin/routing/weights/parked-model/parked-model:fasrc", headers=headers
    )
    assert cleared.status_code == 400
    assert "interactive" in cleared.json()["detail"]
    op_store.delete_weight_override.assert_not_awaited()

    # A model whose routes are all lab routes keeps one with weight above 0.
    op_store.list_weight_overrides_for_model.return_value = []
    lab_only = await client.put(
        "/admin/routing/weights/lab-only/lab-only:lab", json={"weight": 0}, headers=headers
    )
    assert lab_only.status_code == 400
    assert lab_only.json()["detail"] == "cannot zero all routes for model"

    # The lab route itself may go to 0 while the interactive route serves.
    lab_zero = await client.put(
        "/admin/routing/weights/lab-model/lab-model:lab", json={"weight": 0}, headers=headers
    )
    assert lab_zero.status_code == 200
    op_store.upsert_weight_override.assert_awaited_once_with(
        "lab-model", "lab-model:lab", 0.0, "admin-token"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize("exclusion", ["disabled", "removed", "provider"])
async def test_zeroing_ignores_excluded_cloud_routes(admin_client, method, exclusion):
    """The local engine and lab route cannot replace the last available cloud route."""
    client, op_store, _, registry = admin_client
    router = registry.get_router("zero-model")
    model = "hybrid"
    local = _adapter(model, "sglang", "local")
    local.config.admission = "nimbus"
    local.config.deployment_type = "self_hosted"
    peer = _adapter(model, "remote", "peer")
    peer.config.route_metadata = {"route_id": "stable-peer"}
    primary = _adapter(model, "other", "primary")
    router.register_route(
        model, [(primary, 0.0), (peer, 1.0), (local, 1.0), (_lab_adapter(model, "lab"), 1.0)]
    )
    if exclusion == "provider":
        op_store.list_disabled_providers.return_value = [{"provider": "remote"}]
    else:
        state = {"disabled": exclusion == "disabled", "removed": exclusion == "removed"}
        op_store.list_provider_route_states_for_model.return_value = [
            {"model_id": model, "route_id": "stable-peer", **state}
        ]
    op_store.list_weight_overrides_for_model.return_value = [
        {"model_id": model, "endpoint_id": "primary", "weight": 1.0}
    ]
    path = f"/admin/routing/weights/{model}/primary"
    headers = {"Authorization": "Bearer test-admin"}
    body = {"weight": 0} if method == "PUT" else None
    refused = await client.request(method, path, json=body, headers=headers)
    assert refused.status_code == 400, refused.text
    assert refused.json()["detail"] == "cannot zero all cloud routes for Nimbus model"
    op_store.upsert_weight_override.assert_not_awaited()
    op_store.delete_weight_override.assert_not_awaited()

    op_store.list_disabled_providers.return_value = []
    op_store.list_provider_route_states_for_model.return_value = []
    allowed = await client.request(method, path, json=body, headers=headers)
    assert allowed.status_code == 200, allowed.text
