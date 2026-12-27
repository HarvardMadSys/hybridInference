"""Routes built from their stored rows, at start and in the routing refresh.

A stored route that cannot be built is left out with a warning and its row is
kept: what stops it can pass, and a deleted row is gone from every backend
process. A route saved on a private address keeps loading while
``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS`` is off, since the switch governs what
Admin accepts and probes. A cloud metadata address is refused everywhere.
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime
from typing import Any

import pytest

from serving.routing_runtime import specs as runtime_specs
from serving.servers.routers.admin import provider_routes
from tests.fixtures.admin_routes import AUTH, _compat_adapter

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 1, tzinfo=UTC)
CATALOG_URL = "https://llm.chutes.ai/v1"
#: A self-hosted engine on the lab's network.
PRIVATE_URL = "http://10.20.30.40:8000/v1"
#: The same engine by name, which the resolver may not answer for yet.
LAB_HOST = "gpu-box.lab.example"
NAMED_URL = f"http://{LAB_HOST}:8000/v1"
METADATA_URL = "http://169.254.169.254/v1"


@pytest.fixture
def private_networks_off(monkeypatch):
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")


@pytest.fixture(params=["route_metadata", "model_id"])
def prefixed_route(request, admin_client) -> tuple[str, str]:
    """A catalog route whose id starts with ``route-``, either way one can: (model, route id).

    Start used to delete the stored edit of such a route whenever it could not
    build it.
    """
    _client, _op_store, route_executor, _fake_routewise, _verify_mock = admin_client
    if request.param == "route_metadata":
        # An operator's ``route_metadata.route_id``.
        chutes = route_executor.routes["minimax-fast"].raw_adapters[0][0]
        chutes.config.route_metadata["route_id"] = "route-chutes"
        return "minimax-fast", "route-chutes"
    # A catalog model whose id starts with ``route-``, and so every route id of it.
    adapter = _compat_adapter(
        model_id="route-planner",
        provider="chutes",
        endpoint_id="route-planner:chutes-api",
        base_url=CATALOG_URL,
        provider_model_id="vendor/route-planner",
    )
    route_executor.register_route("route-planner", [(adapter, 1.0)])
    return "route-planner", "route-planner:chutes-api"


def _resolver(*unresolved: str):
    """``getaddrinfo`` that fails for *unresolved* hosts and answers with the lab address."""

    def getaddrinfo(host, port, *_args, **_kwargs):
        if host in unresolved:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", port or 443))]

    return getaddrinfo


def _edit(model_id: str, route_id: str, base_url: str) -> dict[str, Any]:
    """A saved edit of a Chutes catalog route: the same provider, served from *base_url*."""
    return {
        "model_id": model_id,
        "route_id": route_id,
        "provider": "chutes",
        "openrouter_sort": None,
        "base_url": base_url,
        "api_key_id": None,
        "provider_model_id": "vendor/self-hosted",
        "quota_limit": None,
        "concurrency_limit": None,
        "deployment_type": "self_hosted",
        "updated_at": NOW,
        "updated_by": "seed-admin",
    }


def _runtime_row(model_id: str, route_id: str, base_url: str) -> dict[str, Any]:
    """A stored runtime route of *model_id*, as Admin saves an added route or a new model."""
    return {
        "model_id": model_id,
        "route_id": route_id,
        "route_type": "on_demand",
        "provider": "chutes",
        "openrouter_sort": None,
        "base_url": base_url,
        "api_key_id": None,
        "provider_model_id": "Qwen/Qwen3-8B",
        "quota_limit": None,
        "concurrency_limit": None,
        "weight": 1.0,
        "deployment_type": "self_hosted",
        # JSONB as asyncpg returns it: text.
        "pricing": json.dumps({"prompt": "0", "completion": "0"}),
        "capabilities": None,
        "updated_at": NOW,
        "updated_by": "seed-admin",
    }


def _served_url(services, model_id: str, route_id: str) -> str | None:
    """The Base URL *route_id* of *model_id* serves, or None when it is not published."""
    bundle = services.live_routing_table.resolve(model_id)
    route = bundle.route if bundle is not None else services.router.routes.get(model_id)
    for adapter, _weight, endpoint_id in route.raw_adapters if route is not None else []:
        if provider_routes._route_id_for_entry(adapter, endpoint_id) == route_id:
            return str(adapter.config.base_url)
    return None


async def _refresh(
    services,
    op_store,
    model_id: str,
    *,
    candidates: list[dict[str, Any]] | None = None,
    configs: list[dict[str, Any]] | None = None,
    settings: list[dict[str, Any]] | None = None,
) -> None:
    """Bring *model_id* to its stored rows, as the routing refresh does for a changed model."""
    if candidates is not None:
        op_store.list_provider_route_candidates_for_model.return_value = list(candidates)
        op_store.list_all_provider_route_candidates.return_value = list(candidates)
    if configs is not None:
        op_store.list_provider_route_configs_for_model.return_value = list(configs)
        op_store.list_all_provider_route_configs.return_value = list(configs)
    if settings is not None:
        op_store.list_settings.return_value = list(settings)
    await services.routing_reconciler.reconcile_model(model_id, op_store=op_store)


# --- an edit start cannot build keeps its row ---------------------------------------


async def test_start_keeps_an_edit_whose_host_does_not_resolve_and_the_refresh_applies_it(
    admin_client, prefixed_route, monkeypatch
):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    model_id, route_id = prefixed_route
    edit = _edit(model_id, route_id, NAMED_URL)
    op_store.list_all_provider_route_configs.return_value = [edit]
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolver(LAB_HOST))

    await services.routing_reconciler.reconcile_all(op_store=op_store, is_cold_start=True)

    # Left out: the route serves its catalog target, and the row stays.
    assert _served_url(services, model_id, route_id) == CATALOG_URL
    op_store.delete_provider_route_config.assert_not_awaited()

    # The refresh meets the same passing fault and raises, so the model is
    # retried at the next refresh and serves what it served meanwhile.
    with pytest.raises(provider_routes.RoutesNotResolvedError):
        await _refresh(services, op_store, model_id, candidates=[], configs=[edit])
    assert _served_url(services, model_id, route_id) == CATALOG_URL

    # A minute on, the name resolves, and the refresh looks it up again and
    # applies the edit it kept.
    monkeypatch.setattr(runtime_specs, "_UNRESOLVED_HOST_RETRY_SEC", 0.0)
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolver())
    await _refresh(services, op_store, model_id, candidates=[], configs=[edit])

    assert _served_url(services, model_id, route_id) == NAMED_URL
    op_store.delete_provider_route_config.assert_not_awaited()


async def test_a_stored_route_on_a_metadata_address_is_left_out_but_kept(
    admin_client, prefixed_route
):
    """Never served, at start or in the refresh, and never deleted for it either."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    model_id, route_id = prefixed_route
    edit = _edit(model_id, route_id, METADATA_URL)
    added = _runtime_row(model_id, f"{model_id}:metadata", METADATA_URL)
    op_store.list_all_provider_route_candidates.return_value = [added]
    op_store.list_all_provider_route_configs.return_value = [edit]

    await services.routing_reconciler.reconcile_all(op_store=op_store, is_cold_start=True)

    assert _served_url(services, model_id, route_id) == CATALOG_URL
    assert _served_url(services, model_id, added["route_id"]) is None
    op_store.delete_provider_route_config.assert_not_awaited()

    await _refresh(services, op_store, model_id, candidates=[added], configs=[edit])

    assert _served_url(services, model_id, route_id) == CATALOG_URL
    assert _served_url(services, model_id, added["route_id"]) is None
    op_store.delete_provider_route_config.assert_not_awaited()
    op_store.delete_provider_route_candidate.assert_not_awaited()


async def test_start_still_removes_an_edit_stored_under_a_runtime_routes_id(admin_client):
    """Nothing can apply it: runtime routes refuse edits, and deleting one deletes it too."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    added = _runtime_row("minimax-fast", "minimax-fast:lab-gpu", "https://gpu.example/v1")
    op_store.list_all_provider_route_candidates.return_value = [added]
    op_store.list_all_provider_route_configs.return_value = [
        _edit("minimax-fast", added["route_id"], "https://other.example/v1")
    ]

    await services.routing_reconciler.reconcile_all(op_store=op_store, is_cold_start=True)

    assert _served_url(services, "minimax-fast", added["route_id"]) == added["base_url"]


# --- ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0 and routes saved before ------------------


async def test_start_applies_a_private_edit_saved_before_private_networks_were_switched_off(
    admin_client, prefixed_route, private_networks_off
):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    model_id, route_id = prefixed_route
    op_store.list_all_provider_route_configs.return_value = [_edit(model_id, route_id, PRIVATE_URL)]

    await services.routing_reconciler.reconcile_all(op_store=op_store, is_cold_start=True)

    assert _served_url(services, model_id, route_id) == PRIVATE_URL
    op_store.delete_provider_route_config.assert_not_awaited()


async def test_start_restores_runtime_routes_on_private_addresses_with_the_switch_off(
    admin_client, private_networks_off
):
    """A route added to a catalog model, and a model created in Admin."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    added = _runtime_row("minimax-fast", "minimax-fast:lab-gpu", PRIVATE_URL)
    created = _runtime_row("lab-qwen", "lab-qwen:lab-gpu", PRIVATE_URL)
    op_store.list_all_provider_route_candidates.return_value = [added, created]
    op_store.list_settings.return_value = [
        {"key": "model_required_role:lab-qwen", "value": "admin"},
        {"key": "model_router_strategy:lab-qwen", "value": "fixed"},
    ]

    await services.routing_reconciler.reconcile_all(op_store=op_store, is_cold_start=True)

    assert _served_url(services, "minimax-fast", added["route_id"]) == PRIVATE_URL
    assert _served_url(services, "lab-qwen", created["route_id"]) == PRIVATE_URL
    op_store.delete_runtime_model_state.assert_not_awaited()


async def test_the_refresh_builds_private_routes_saved_before_the_switch_went_off(
    admin_client, prefixed_route, private_networks_off
):
    """A process that does not serve them yet builds them from their rows in its refresh."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    services = client.app.state.services
    model_id, route_id = prefixed_route
    edit = _edit(model_id, route_id, PRIVATE_URL)
    added = _runtime_row(model_id, f"{model_id}:lab-gpu", PRIVATE_URL)
    created = _runtime_row("lab-qwen", "lab-qwen:lab-gpu", PRIVATE_URL)

    await _refresh(services, op_store, model_id, candidates=[added], configs=[edit])
    await _refresh(
        services,
        op_store,
        "lab-qwen",
        candidates=[created],
        configs=[],
        settings=[
            {"key": "model_router_strategy:lab-qwen", "value": "fixed"},
            {"key": "model_required_role:lab-qwen", "value": "admin"},
        ],
    )

    assert _served_url(services, model_id, route_id) == PRIVATE_URL
    assert _served_url(services, model_id, added["route_id"]) == PRIVATE_URL
    assert _served_url(services, "lab-qwen", created["route_id"]) == PRIVATE_URL
    op_store.delete_provider_route_config.assert_not_awaited()


async def test_admin_still_refuses_a_new_private_address_with_the_switch_off(
    admin_client, private_networks_off
):
    """The stored routes above load; a route an administrator adds now is refused."""
    client, op_store, route_executor, _fake_routewise, verify_mock = admin_client

    response = await client.post(
        "/admin/routing/provider-route-candidates/minimax-fast",
        json={
            "capabilities": {
                "context_length": 32768,
                "max_output_length": 8192,
                "input_modalities": ["text"],
                "supports_tools": False,
            },
            "route_type": "on_demand",
            "upstream_provider": "chutes",
            "base_url": PRIVATE_URL,
            "provider_model_id": "Qwen/Qwen3-8B",
        },
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert "ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS" in response.json()["detail"]
    verify_mock.assert_not_awaited()
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    assert all(
        str(adapter.config.base_url) != PRIVATE_URL
        for adapter, _weight, _endpoint_id in route_executor.routes["minimax-fast"].raw_adapters
    )
