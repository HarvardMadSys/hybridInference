"""The Admin provider-routes app: a signed-in admin client, a compat adapter and an
on-demand-only route.

``admin_client`` is a fixture; ``tests/unit/serving/servers/routers/admin/conftest.py``
offers it to that directory, where a module's own ``admin_client`` still wins.

They lived in ``tests/unit/serving/servers/routers/admin/test_admin_provider_routes.py``, which other test modules imported. Imported from a
test module, the helpers loaded a second copy of it; from here there is one.
"""

from __future__ import annotations

import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from routing.routewise.router import RouteWiseRouter
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys
from serving.servers.deps import AppServices
from serving.servers.registry import _make_adapter
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import provider_routes

AUTH = {"Authorization": "Bearer test-admin"}


OPENROUTER_ENDPOINT_PAYLOAD = {
    "data": {
        "endpoints": [
            {
                "provider_name": "DeepInfra",
                "tag": "deepinfra/fp8",
                "pricing": {
                    "prompt": "0.00000015",
                    "completion": "0.00000115",
                    "input_cache_read": "0.00000003",
                },
            },
            {
                "provider_name": "Parasail",
                "tag": "parasail/fp8",
                "pricing": {
                    "prompt": "0.0000003",
                    "completion": "0.0000012",
                    "input_cache_read": "0.00000003",
                },
            },
            {
                "provider_name": "MiniMax",
                "tag": "minimax/fp8",
                "pricing": {
                    "prompt": "0.0000003",
                    "completion": "0.0000012",
                    "input_cache_read": "0.00000003",
                },
            },
            {
                "provider_name": "MiniMax",
                "tag": "minimax/highspeed",
                "pricing": {
                    "prompt": "0.0000006",
                    "completion": "0.0000024",
                    "input_cache_read": "0.00000006",
                },
            },
        ]
    }
}


def _compat_adapter(
    *,
    model_id: str = "minimax-fast",
    provider: str,
    endpoint_id: str,
    base_url: str,
    provider_model_id: str,
    provider_type: str = "on_demand",
    quota_pool: str | None = None,
    quota_source: dict | None = None,
    quota: dict | None = None,
    concurrency_pool: str | None = None,
    concurrency: dict | None = None,
):
    return OpenAICompatAdapter(
        ModelConfig(
            id=model_id,
            name=model_id,
            provider=provider,
            base_url=base_url,
            api_keys=[f"{provider}-env-key-1234567890"],
            provider_model_id=provider_model_id,
            endpoint_id=endpoint_id,
            provider_type=provider_type,
            route_metadata={"provider_type": provider_type},
            quota_pool=quota_pool,
            quota_source=quota_source,
            quota=quota,
            concurrency_pool=concurrency_pool,
            concurrency=concurrency,
        )
    )


def _openrouter_deepinfra_adapter():
    return _make_adapter(
        "openrouter[deepinfra]",
        {
            "id": "minimax-fast",
            "name": "minimax-fast",
            "provider": "openrouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": None,
            "api_keys": ["openrouter-env-key-1234567890"],
            "provider_model_id": "minimax/minimax-m2.5",
            "endpoint_id": "minimax-fast:openrouter[deepinfra]-api",
            "provider_type": "on_demand",
        },
    )


def _register_on_demand_only_route(route_executor, model_id: str = "on-demand-only") -> None:
    adapter = _compat_adapter(
        model_id=model_id,
        provider="openrouter",
        endpoint_id=f"{model_id}:openrouter-api",
        base_url="https://openrouter.ai/api/v1",
        provider_model_id="openai/gpt-oss-20b",
    )
    route_executor.register_route(model_id, [(adapter, 1.0)])


@pytest.fixture
async def admin_client(monkeypatch):
    dynamic_keys.reset()

    op_store = MagicMock()
    op_store.list_provider_route_configs_for_model = AsyncMock(return_value=[])
    op_store.list_all_provider_route_configs = AsyncMock(return_value=[])
    op_store.list_provider_route_candidates_for_model = AsyncMock(return_value=[])
    op_store.list_all_provider_route_candidates = AsyncMock(return_value=[])
    op_store.list_settings = AsyncMock(return_value=[])
    op_store.get_setting = AsyncMock(return_value=None)
    op_store.set_setting = AsyncMock()
    op_store.delete_setting = AsyncMock(return_value=True)
    op_store.get_model_visibility_override = AsyncMock(return_value=None)
    op_store.set_model_visibility_override = AsyncMock()
    op_store.delete_model_visibility_override = AsyncMock(return_value=True)
    op_store.get_model_concurrency_exemption = AsyncMock(return_value=None)
    op_store.set_model_concurrency_exemption = AsyncMock()
    op_store.delete_model_concurrency_exemption = AsyncMock(return_value=True)
    op_store.list_weight_overrides_for_model = AsyncMock(return_value=[])
    op_store.upsert_weight_override = AsyncMock()
    op_store.delete_weight_override = AsyncMock(return_value=True)
    # Capability overrides behave like the table: the sync after an edit reads
    # back what the edit wrote, as JSON text the way asyncpg returns JSONB.
    capability_rows: dict[tuple[str, str], dict] = {}

    async def upsert_capability_override(model_id, route_id, capabilities, updated_by):
        capability_rows[(model_id, route_id)] = {
            "model_id": model_id,
            "route_id": route_id,
            "capabilities": json.dumps(capabilities),
            "updated_by": updated_by,
        }

    async def delete_capability_override(model_id, route_id):
        return capability_rows.pop((model_id, route_id), None) is not None

    async def list_capability_overrides_for_model(model_id):
        return [row for (owner, _), row in sorted(capability_rows.items()) if owner == model_id]

    async def list_all_capability_overrides():
        return [row for _, row in sorted(capability_rows.items())]

    op_store.capability_rows = capability_rows
    op_store.list_route_capability_overrides_for_model = AsyncMock(
        side_effect=list_capability_overrides_for_model
    )
    op_store.list_all_route_capability_overrides = AsyncMock(
        side_effect=list_all_capability_overrides
    )
    op_store.upsert_route_capability_override = AsyncMock(side_effect=upsert_capability_override)
    op_store.delete_route_capability_override = AsyncMock(side_effect=delete_capability_override)
    op_store.upsert_provider_route_config = AsyncMock()
    op_store.delete_provider_route_config = AsyncMock(return_value=True)
    op_store.upsert_provider_route_candidate = AsyncMock()
    op_store.delete_provider_route_candidate = AsyncMock(return_value=True)
    op_store.delete_provider_route_candidate_with_config = AsyncMock(return_value=True)
    op_store.delete_runtime_model_state = AsyncMock(return_value=True)
    op_store.get_provider_key_full = AsyncMock(return_value=None)
    op_store.list_provider_keys = AsyncMock(return_value=[])

    async def list_provider_keys_full(provider, *, exclude_ids=None):
        # The row a test resolves by id is an active key of its provider, as
        # the table would list it; a test lists other active keys as before.
        listed = list(op_store.list_provider_keys_full.return_value)
        row = op_store.get_provider_key_full.return_value
        if isinstance(row, tuple) and row[0] == provider and row[1] not in listed:
            listed.append(row[1])
        return listed

    op_store.list_provider_keys_full = AsyncMock(
        return_value=[], side_effect=list_provider_keys_full
    )
    op_store.list_disabled_provider_env_key_hashes = AsyncMock(return_value=set())
    op_store.list_removed_provider_env_key_hashes = AsyncMock(return_value=set())
    # Tier reservations: none, read as the store reads them, so a route install
    # loads them rather than logging that it could not.
    op_store.list_provider_env_key_min_roles = AsyncMock(return_value={})
    op_store.list_provider_key_min_roles = AsyncMock(return_value={})
    # No custom provider's definition row unless a test gives one.
    op_store.get_provider_definition = AsyncMock(return_value=None)
    op_store.get_user_by_id = AsyncMock(return_value=None)
    op_store.create_audit_log = AsyncMock()

    route_executor = FixedRouter()
    chutes = _compat_adapter(
        provider="chutes",
        endpoint_id="minimax-fast:chutes-api",
        base_url="https://llm.chutes.ai/v1",
        provider_model_id="MiniMaxAI/MiniMax-M2.5-TEE",
        provider_type="quota",
        quota_pool="chutes-minimax-fast-daily",
        quota_source={
            "provider": "chutes",
            "usage_label": "Daily requests",
            "unit": "requests",
        },
        quota={"limit": 5000},
    )
    featherless = _compat_adapter(
        provider="featherless",
        endpoint_id="minimax-fast:featherless-api",
        base_url="https://api.featherless.ai/v1",
        provider_model_id="MiniMaxAI/MiniMax-M2.5",
        provider_type="concurrency",
        concurrency_pool="featherless-minimax-fast",
        concurrency={"limit": 1},
    )
    deepinfra = _openrouter_deepinfra_adapter()
    route_executor.register_route(
        "minimax-fast",
        [(chutes, 1.0), (featherless, 1.0), (deepinfra, 1.0)],
        aliases=["MiniMax-Fast"],
    )

    for provider, adapter in (
        ("chutes", chutes),
        ("featherless", featherless),
        ("openrouter", deepinfra),
    ):
        dynamic_keys.register_known_provider(provider)
        dynamic_keys.register_adapter_for_provider(provider, adapter)

    fake_routewise = MagicMock(spec=RouteWiseRouter)
    fake_routewise.refresh_route_table = MagicMock()
    fake_routewise.start = AsyncMock()
    fake_routewise.stop = AsyncMock()
    fake_routewise.quota_pools = {}
    registry = MagicMock()
    strategy_state = {"minimax-fast": "routewise"}
    router_cache = {}
    registry.get_router_name.side_effect = lambda model_id: strategy_state.get(
        model_id,
        "routewise",
    )
    registry.validate_router_strategy = MagicMock()

    def get_router(model_id):
        strategy = strategy_state.get(model_id, "routewise")
        expected = route_executor if strategy == "fixed" else fake_routewise
        if router_cache.get(model_id) is not expected:
            router_cache[model_id] = expected
        return router_cache[model_id]

    def prepare_router_strategy_change(model_id, strategy):
        previous_router = get_router(model_id)
        effective_strategy = strategy or "routewise"
        candidate = route_executor if effective_strategy == "fixed" else fake_routewise
        return SimpleNamespace(
            canonical_model_id=model_id,
            strategy=effective_strategy,
            previous_router=previous_router,
            router=candidate,
        )

    def commit_router_strategy_change(change):
        strategy_state[change.canonical_model_id] = change.strategy
        router_cache[change.canonical_model_id] = change.router
        return change.router

    def clear_router_override(model_id):
        strategy_state.pop(model_id, None)
        router_cache.pop(model_id, None)

    registry.get_router = MagicMock(side_effect=get_router)
    registry.prepare_router_strategy_change = MagicMock(side_effect=prepare_router_strategy_change)
    registry.commit_router_strategy_change = MagicMock(side_effect=commit_router_strategy_change)
    registry.clear_router_override = MagicMock(side_effect=clear_router_override)
    registry.refresh_route_tables = MagicMock(
        side_effect=fake_routewise.refresh_route_table,
    )
    registry.cached_routers.side_effect = lambda: list(router_cache.values())

    app = FastAPI()
    app.state.services = AppServices(
        router=route_executor,
        model_router_registry=registry,
        operational_store=op_store,
        db_pools=MagicMock(),
        log_store=MagicMock(),
    )
    app.include_router(admin_router.router)

    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setattr(
        "serving.servers.routers.admin.provider_routes.log_admin_action",
        AsyncMock(),
    )
    verify_mock = AsyncMock()
    monkeypatch.setattr(
        "serving.servers.routers.admin.provider_routes._verify_provider_route",
        verify_mock,
    )

    async def live_view(services, _op_store, _model_id):
        return services, None, None

    # A test can attach an in-memory configuration store, which has no database
    # to read a routing snapshot from. The PostgreSQL tests cover the snapshot.
    monkeypatch.setattr(provider_routes, "_committed_view", live_view)

    async def fake_openrouter_endpoint_payload(_model_id: str):
        return OPENROUTER_ENDPOINT_PAYLOAD

    monkeypatch.setattr(
        provider_routes,
        "_fetch_openrouter_endpoint_payload",
        fake_openrouter_endpoint_payload,
    )
    monkeypatch.setattr(
        provider_routes.socket,
        "getaddrinfo",
        lambda _host, port, **_kwargs: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                ("93.184.216.34", port or 443),
            )
        ],
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        client.app = app  # type: ignore[attr-defined]
        yield client, op_store, route_executor, fake_routewise, verify_mock

    dynamic_keys.reset()
