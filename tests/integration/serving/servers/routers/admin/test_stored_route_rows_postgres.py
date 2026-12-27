"""A stored route edit start cannot build keeps its row, against the real tables.

Deleting a ``provider_route_configs`` row takes the edit out of every backend
process: the routing revision trigger moves the model's counter, and each
process's routing refresh reverts the route. Start used to delete the row
whenever it could not build the edit and the route's id started ``route-``.
"""

from __future__ import annotations

import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys, provider_registry
from serving.config import app_config, live
from serving.config.app_config_store import AppConfigStore
from serving.config.routing_sync import RoutingSynchronizer
from serving.routing_runtime import provider_specs as runtime_provider_specs
from serving.servers.deps import AppServices
from serving.servers.routers.admin import provider_routes
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest, pytest.mark.asyncio]

CATALOG_URL = "https://upstream.example/v1"
LAB_HOST = "gpu-box.lab.example"


class OneModel:
    """The store as one model's rows: start meets no other test's rows."""

    def __init__(self, store: PostgresOperationalStore, model_id: str) -> None:
        self._store = store
        self._model_id = model_id

    def __getattr__(self, name):
        return getattr(self._store, name)

    def on_connection(self, conn):
        return OneModel(self._store.on_connection(conn), self._model_id)

    async def list_all_provider_route_configs(self):
        return await self._store.list_provider_route_configs_for_model(self._model_id)

    async def list_all_provider_route_candidates(self):
        return await self._store.list_provider_route_candidates_for_model(self._model_id)

    async def list_all_route_capability_overrides(self):
        return await self._store.list_route_capability_overrides_for_model(self._model_id)


_REAL_GETADDRINFO = socket.getaddrinfo


def _resolver(*unresolved: str):
    """Resolve the routes' ``.example`` hosts to a public address, or fail for *unresolved*.

    Every other name resolves as usual: the database's host may be a name (it
    is ``localhost`` in CI), and the pool opens new connections during a test.
    """

    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else str(host)
        if not name.rstrip(".").lower().endswith(".example"):
            return _REAL_GETADDRINFO(host, port, *args, **kwargs)
        if host in unresolved:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]

    return getaddrinfo


@pytest.fixture
async def gateway():
    """A catalog model whose route ids all start ``route-``, and a backend process to serve it."""
    pool = await postgres.create_pool(min_size=1, max_size=2)
    app_config.attach(AppConfigStore(pool))
    store = PostgresOperationalStore(pool)
    model_id = f"route-itest-{uuid4().hex[:12]}"
    route_id = f"{model_id}:chutes-api"

    def process() -> AppServices:
        dynamic_keys.reset()
        dynamic_keys.register_known_provider("chutes")
        adapter = OpenAICompatAdapter(
            ModelConfig(
                id=model_id,
                name=model_id,
                provider="chutes",
                base_url=CATALOG_URL,
                api_keys=["chutes-env-key-1234567890"],
                provider_model_id="upstream/model",
                endpoint_id=route_id,
            )
        )
        router = FixedRouter()
        router.register_route(model_id, [(adapter, 1.0)])
        dynamic_keys.register_adapter_for_provider("chutes", adapter)
        registry = ModelRouterRegistry(
            models_config={model_id: {"router": "fixed"}}, shared_fixed_router=router
        )
        services = AppServices(router=router, model_router_registry=registry)
        services.operational_store = OneModel(store, model_id)
        return services

    async def save_edit(base_url: str) -> None:
        await store.upsert_provider_route_config(
            model_id,
            route_id,
            "chutes",
            None,
            base_url,
            None,
            "lab/served-model",
            None,
            None,
            "seed-admin",
            deployment_type="self_hosted",
        )

    async def revision() -> int | None:
        async with pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT revision FROM routing_config_revisions WHERE model_id = $1", model_id
            )

    async def stored_urls() -> list[str]:
        rows = await store.list_provider_route_configs_for_model(model_id)
        return [str(row["base_url"]) for row in rows]

    async def drop_revision() -> None:
        """Leave the model without a counter, as rows saved before the counters were."""
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM routing_config_revisions WHERE model_id = $1", model_id)

    try:
        yield SimpleNamespace(
            model_id=model_id,
            route_id=route_id,
            pool=pool,
            process=process,
            save_edit=save_edit,
            revision=revision,
            stored_urls=stored_urls,
            drop_revision=drop_revision,
        )
    finally:
        try:
            await store.delete_provider_route_config(model_id, route_id)
            async with pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM routing_config_revisions WHERE model_id = $1", model_id
                )
        finally:
            await pool.close()
            dynamic_keys.reset()


def _served_url(services, model_id: str) -> str:
    bundle = services.live_routing_table.resolve(model_id)
    assert bundle is not None and bundle.route is not None
    [(adapter, _weight, _endpoint_id)] = bundle.route.raw_adapters
    return str(adapter.config.base_url)


async def _refresh(services, model_id: str) -> None:
    """Rebuild the model from its stored rows, as the routing refresh of a process does."""
    await services.routing_reconciler.reconcile_model(
        model_id,
        op_store=services.operational_store,
    )


async def test_start_keeps_an_edit_whose_host_does_not_resolve(gateway, monkeypatch):
    from serving.routing_runtime import specs as runtime_specs

    lab_url = f"http://{LAB_HOST}:8000/v1"
    await gateway.save_edit(lab_url)
    saved_revision = await gateway.revision()
    assert saved_revision is not None
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolver(LAB_HOST))
    services = gateway.process()

    await services.routing_reconciler.reconcile_all(
        op_store=services.operational_store,
        is_cold_start=True,
    )

    # Left out and kept: no other process sees a change, and none reverts the route.
    assert _served_url(services, gateway.model_id) == CATALOG_URL
    assert await gateway.stored_urls() == [lab_url]
    assert await gateway.revision() == saved_revision
    # The refresh meets the same fault and raises, so it tries again next time.
    with pytest.raises(provider_routes.RoutesNotResolvedError):
        await _refresh(services, gateway.model_id)
    assert _served_url(services, gateway.model_id) == CATALOG_URL

    # A minute on, the name resolves, and the refresh looks it up again.
    monkeypatch.setattr(runtime_specs, "_UNRESOLVED_HOST_RETRY_SEC", 0.0)
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolver())
    await _refresh(services, gateway.model_id)

    assert _served_url(services, gateway.model_id) == lab_url
    assert await gateway.stored_urls() == [lab_url]


async def test_the_refresh_retries_what_start_left_out_with_no_revision_counter(
    gateway, monkeypatch
):
    """Nothing moves a counter for rows saved before the counters existed."""
    from serving.routing_runtime import specs as runtime_specs

    lab_url = f"http://{LAB_HOST}:8000/v1"
    await gateway.save_edit(lab_url)
    await gateway.drop_revision()
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolver(LAB_HOST))
    # This process's provider definitions and status report are not under test.
    monkeypatch.setattr(runtime_provider_specs, "configured_provider_specs", lambda: {})
    monkeypatch.setattr(provider_registry, "apply_provider_definitions_at_boot", AsyncMock())
    monkeypatch.setattr(live.COORDINATOR, "reporter", Mock())
    services = gateway.process()
    await services.routing_reconciler.reconcile_all(
        op_store=services.operational_store,
        is_cold_start=True,
    )
    sync = RoutingSynchronizer(services, gateway.pool)

    await sync.refresh()

    assert _served_url(services, gateway.model_id) == CATALOG_URL
    assert gateway.model_id in sync.failed

    # A minute on, the name resolves, and the refresh looks it up again.
    monkeypatch.setattr(runtime_specs, "_UNRESOLVED_HOST_RETRY_SEC", 0.0)
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _resolver())
    await sync.refresh()

    assert _served_url(services, gateway.model_id) == lab_url
    assert gateway.model_id not in sync.failed
    assert await gateway.revision() is None


async def test_a_private_edit_saved_before_the_switch_went_off_loads_and_is_kept(
    gateway, monkeypatch
):
    """``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0`` governs what Admin accepts."""
    private_url = "http://10.20.30.40:8000/v1"
    await gateway.save_edit(private_url)
    saved_revision = await gateway.revision()
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")
    started = gateway.process()

    await started.routing_reconciler.reconcile_all(
        op_store=started.operational_store,
        is_cold_start=True,
    )

    assert _served_url(started, gateway.model_id) == private_url
    assert await gateway.stored_urls() == [private_url]
    assert await gateway.revision() == saved_revision

    # Another process builds it from the row in its routing refresh.
    refreshed = gateway.process()
    await _refresh(refreshed, gateway.model_id)

    assert _served_url(refreshed, gateway.model_id) == private_url


async def test_a_metadata_edit_is_never_served_and_its_row_is_kept(gateway, monkeypatch):
    metadata_url = "http://169.254.169.254/v1"
    await gateway.save_edit(metadata_url)
    saved_revision = await gateway.revision()
    services = gateway.process()

    await services.routing_reconciler.reconcile_all(
        op_store=services.operational_store,
        is_cold_start=True,
    )
    await _refresh(services, gateway.model_id)

    assert _served_url(services, gateway.model_id) == CATALOG_URL
    assert await gateway.stored_urls() == [metadata_url]
    assert await gateway.revision() == saved_revision
