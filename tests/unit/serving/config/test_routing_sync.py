"""Routing refresh: scoped to what changed, keeps what matches, isolates failures per model.

The first tests drive :class:`RoutingSynchronizer` against stand-ins for its
collaborators. The rest drive it against a real route table, model router
registry and key registry, with the routing tables in memory, the way a
backend process meets the Admin edits another process made.
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter, OffloadPolicy
from routing.routewise.router import RouteWiseRouter
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys, provider_registry
from serving.config import app_config, live, revisions
from serving.config.batch_routes import BatchRouteResolver
from serving.config.disabled_providers import DisabledProviderResolver
from serving.config.offload_routes import encode_offload_policy, offload_route_setting_key
from serving.config.route_states import RouteState, RouteStateResolver
from serving.config.routing_sync import RoutingSynchronizer
from serving.config.weight_overrides import WeightOverrideResolver
from serving.routing_runtime import (
    provider_specs as runtime_provider_specs,
    specs as runtime_specs,
)
from serving.routing_runtime.fence import RoutingSecurityGate
from serving.servers.deps import AppServices
from serving.servers.routers.admin import provider_routes
from serving.servers.routewise_compat import EnvelopeNotCalibratedError
from serving.storage.base import ProviderDefinitionRow
from tests.fixtures.application_documents import seed_models
from tests.fixtures.model_catalog import register_models_file
from tests.fixtures.provider_key_states import ProviderKeyStates

PROVIDERS = "@providers"


class Context:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *args):
        return False


def _snapshot_connection(revisions_by_model, *, epoch="same", revision=2):
    conn = SimpleNamespace(
        fetch=AsyncMock(
            return_value=[
                {"model_id": model_id, "revision": value}
                for model_id, value in revisions_by_model.items()
            ]
        ),
        fetchrow=AsyncMock(return_value={"epoch": epoch, "revision": revision, "contracts": {}}),
        fetchval=AsyncMock(side_effect=lambda _sql, model_id: revisions_by_model.get(model_id)),
    )
    conn.transaction = lambda **kw: Context(conn)
    return conn


def _stub_steps(monkeypatch):
    keys = AsyncMock()
    providers = AsyncMock()
    monkeypatch.setattr(dynamic_keys, "reconcile_db_keys", keys)
    monkeypatch.setattr(provider_registry, "apply_provider_definitions_at_boot", providers)
    monkeypatch.setattr(runtime_provider_specs, "configured_provider_specs", lambda: {})
    return keys, providers


def _stub_reconciler(reconcile):
    return SimpleNamespace(
        security_gate=RoutingSecurityGate(),
        canonical_model_id=lambda model_id: model_id,
        reconcile_model=reconcile,
        live_table=SimpleNamespace(all_bundles=lambda: {}),
        catalog_seeds={},
    )


async def test_refresh_only_reconciles_changed_models_and_retries_failure(monkeypatch):
    conn = _snapshot_connection({"one": 2, "two": 1})
    pool = SimpleNamespace(acquire=lambda: Context(conn))
    op_store = SimpleNamespace(on_connection=lambda _: "snapshot")
    reconcile = AsyncMock(side_effect=RuntimeError("transient"))
    services = SimpleNamespace(
        operational_store=op_store,
        model_router_transition_locks={},
        routing_reconciler=_stub_reconciler(reconcile),
    )
    reporter = Mock()
    monkeypatch.setattr(live.COORDINATOR, "reporter", reporter)
    keys, providers = _stub_steps(monkeypatch)
    steps = Mock()
    steps.attach_mock(reconcile, "model")
    steps.attach_mock(keys, "credentials")
    sync = RoutingSynchronizer(
        services,
        pool,
        applied={"one": 1, "two": 1},
        version=revisions.SourceVersion("same", 1),
        reload_exclusions=AsyncMock(),
    )
    mark = dynamic_keys.keyless_registration_mark()
    await sync.refresh()
    assert sync.state == "failed" and sync.applied == {"one": 1, "two": 1}
    assert reporter.set_group.call_args.args[1]["error_keys"] == ["one"]
    reconcile.assert_awaited_once_with("one", op_store=op_store)
    # A model that cannot be applied does not hold the credential state back.
    keys.assert_awaited_once_with(op_store, keyless_registered_by=mark)
    providers.assert_not_awaited()
    reconcile.side_effect = None
    await sync.refresh()
    assert sync.state == "applied" and sync.applied["one"] == 2
    assert sync.version.revision == 2
    assert reconcile.await_count == 2
    assert [call[0] for call in steps.mock_calls[-2:]] == ["model", "credentials"]
    assert reporter.set_group.call_args.args[1]["error_keys"] == []
    await sync.refresh()
    assert reconcile.await_count == 2


async def test_credentials_judge_only_keyless_routes_registered_before_the_snapshot(monkeypatch):
    """A key-less route saved as the snapshot is taken may be of a provider it does not show."""
    conn = _snapshot_connection({"one": 2})
    read_version = conn.fetchrow
    saved_meanwhile = []

    async def first_read(*args):
        # The Connect GPU server dialog saves a model here as the snapshot is taken.
        route = SimpleNamespace(_key_pool=None, config=SimpleNamespace(api_key=None))
        dynamic_keys.register_adapter_for_provider("gpu-box", route, serves_without_key=True)
        saved_meanwhile.append(dynamic_keys.keyless_registration_mark())
        return await read_version(*args)

    conn.fetchrow = AsyncMock(side_effect=first_read)
    pool = SimpleNamespace(acquire=lambda: Context(conn))
    op_store = SimpleNamespace(on_connection=lambda _: "snapshot")
    reconcile = AsyncMock()
    services = SimpleNamespace(
        operational_store=op_store,
        model_router_transition_locks={},
        routing_reconciler=_stub_reconciler(reconcile),
    )
    monkeypatch.setattr(live.COORDINATOR, "reporter", Mock())
    keys, _providers = _stub_steps(monkeypatch)
    sync = RoutingSynchronizer(
        services,
        pool,
        applied={"one": 1},
        version=revisions.SourceVersion("same", 1),
        reload_exclusions=AsyncMock(),
    )
    before = dynamic_keys.keyless_registration_mark()

    try:
        await sync.refresh()
    finally:
        dynamic_keys.reset()

    keys.assert_awaited_once_with(op_store, keyless_registered_by=before)
    assert saved_meanwhile == [before + 1]


async def test_new_epoch_reconciles_equal_counters_and_models_removed_by_restore(monkeypatch):
    conn = _snapshot_connection({"one": 1}, epoch="restored", revision=1)
    reconcile = AsyncMock()
    services = SimpleNamespace(
        router=SimpleNamespace(routes={"one": object(), "removed": object()}),
        operational_store=Store(Database()),
        model_router_transition_locks={},
        routing_reconciler=_stub_reconciler(reconcile),
    )
    monkeypatch.setattr(live.COORDINATOR, "reporter", Mock())
    _keys, providers = _stub_steps(monkeypatch)
    sync = RoutingSynchronizer(
        services,
        SimpleNamespace(acquire=lambda: Context(conn)),
        applied={"one": 1},
        version=revisions.SourceVersion("original", 1),
        reload_exclusions=AsyncMock(),
    )
    await sync.refresh()
    assert sync.state == "applied" and sync.version.epoch == "restored"
    providers.assert_awaited_once()
    assert [call.args[0] for call in reconcile.await_args_list] == ["one", "removed"]


async def test_missing_source_version_is_not_acknowledged(monkeypatch):
    conn = SimpleNamespace(fetchrow=AsyncMock(return_value=None))
    conn.transaction = lambda **kw: Context(conn)
    monkeypatch.setattr(live.COORDINATOR, "reporter", Mock())
    services = SimpleNamespace(routing_reconciler=_stub_reconciler(AsyncMock()))
    sync = RoutingSynchronizer(services, SimpleNamespace(acquire=lambda: Context(conn)))
    assert not await sync.refresh(model_id="one")
    assert sync.state == "failed" and sync.version is None


async def test_housekeeping_retries_late_removals_and_catalog_retirement():
    """Late removals wait for route states that were read, and run once they succeed."""
    states = SimpleNamespace(
        ready=False, load_all=AsyncMock(side_effect=[RuntimeError("database unavailable"), True])
    )
    removals = AsyncMock(side_effect=[RuntimeError("route table busy"), None])
    retire = AsyncMock(side_effect=[RuntimeError("catalog unreadable"), None, None, None])
    services = SimpleNamespace(route_state_resolver=states)
    sync = RoutingSynchronizer(
        services, None, late_route_removals=removals, retire_catalog_models=retire
    )

    await sync._run_periodic_housekeeping(changed=False)
    removals.assert_not_awaited()  # never on a guessed (empty) snapshot

    for _ in range(3):
        states.ready = True
        await sync._run_periodic_housekeeping(changed=False)

    assert removals.await_count == 2  # the failed pass is retried, a completed one is not
    assert [call.args for call in retire.await_args_list] == [(services,)] * 4


async def test_housekeeping_reports_zeroed_routes_only_after_a_change():
    router, report = object(), Mock()
    sync = RoutingSynchronizer(
        SimpleNamespace(router=router), None, report_weight_divergence=report
    )

    await sync._run_periodic_housekeeping(changed=False)
    report.assert_not_called()

    await sync._run_periodic_housekeeping(changed=True)
    report.assert_called_once_with(router)


async def test_unconfigured_reconciler_fails_explicitly_without_delaying_revocation(monkeypatch):
    conn = _snapshot_connection({"one": 2})
    pool = SimpleNamespace(acquire=lambda: Context(conn))
    reconcile = AsyncMock(side_effect=RuntimeError("reconciler failed"))
    services = SimpleNamespace(
        operational_store=SimpleNamespace(on_connection=lambda _: "snapshot"),
        model_router_transition_locks={},
        routing_reconciler=_stub_reconciler(reconcile),
    )
    monkeypatch.setattr(live.COORDINATOR, "reporter", Mock())
    keys, _providers = _stub_steps(monkeypatch)
    sync = RoutingSynchronizer(
        services,
        pool,
        applied={"one": 1},
        version=revisions.SourceVersion("same", 1),
        reload_exclusions=AsyncMock(),
    )
    assert not await sync.refresh(model_id="one")
    assert sync.state == "failed"
    assert sync.failed == {"one"}
    # Model reconcile failure must never delay or skip credential revocation.
    keys.assert_awaited_once()


# --- A backend process against the routing tables -------------------------------------

PRICING = {"prompt": "0", "completion": "0"}
_UPDATED = datetime(2026, 11, 1, tzinfo=UTC)
CATALOG = (("cfg-model", 7001), ("rw-config", 7101), ("z-model", 7201))


class Database:
    """The routing tables and their change counters."""

    def __init__(self) -> None:
        self.candidates: dict[tuple[str, str], dict] = {}
        self.configs: dict[tuple[str, str], dict] = {}
        self.capabilities: dict[tuple[str, str], dict] = {}
        self.settings: dict[str, str] = {}
        # key id -> (provider, raw key, status)
        self.keys: dict[str, tuple[str, str, str]] = {}
        self.definitions: dict[str, ProviderDefinitionRow] = {}
        self.revisions: dict[str, int] = {}
        self.revision = 0
        # Counters committed after a refresh's snapshot was taken.
        self.ahead: dict[str, int] = {}
        # Called on every read, to look at the live table mid-reconcile.
        self.on_read = None

    def bump(self, *model_ids: str) -> None:
        for model_id in model_ids:
            self.revision += 1
            self.revisions[model_id] = self.revision

    def put_candidate(self, model_id: str, port: int, **fields) -> None:
        route_id = f"{model_id}:local-{port}"
        row = {
            "model_id": model_id,
            "route_id": route_id,
            "route_type": "on_demand",
            "provider": "chutes",
            "openrouter_sort": None,
            "base_url": f"http://127.0.0.1:{port}/v1",
            "api_key_id": None,
            "provider_model_id": "upstream/model",
            "quota_limit": None,
            "concurrency_limit": None,
            "weight": 1.0,
            "pricing": json.dumps(PRICING),
            "capabilities": None,
            "deployment_type": None,
            "endpoint_id": None,
            "updated_at": _UPDATED,
            "updated_by": "admin",
        }
        row.update(fields)
        self.candidates[(model_id, route_id)] = row
        self.bump(model_id)

    def put_runtime_model(self, model_id: str, strategy: str = "routewise") -> None:
        self.settings[f"model_router_strategy:{model_id}"] = strategy
        self.settings[f"model_required_role:{model_id}"] = "admin"
        self.bump(model_id)

    def put_config(self, model_id: str, route_id: str, port: int, **fields) -> None:
        row = {
            "model_id": model_id,
            "route_id": route_id,
            "provider": "chutes",
            "openrouter_sort": None,
            "base_url": f"http://127.0.0.1:{port}/v1",
            "api_key_id": None,
            "provider_model_id": "upstream/model",
            "quota_limit": None,
            "concurrency_limit": None,
            "deployment_type": None,
            "updated_at": _UPDATED,
            "updated_by": "admin",
        }
        row.update(fields)
        self.configs[(model_id, route_id)] = row
        self.bump(model_id)


class Store(ProviderKeyStates):
    """An operational store over :class:`Database`, as a refresh's snapshot connection."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def on_connection(self, _conn):
        return self

    def _read(self) -> None:
        if self.db.on_read is not None:
            self.db.on_read()

    async def list_all_provider_route_candidates(self):
        self._read()
        return [dict(row) for row in self.db.candidates.values()]

    async def list_provider_route_candidates_for_model(self, model_id):
        self._read()
        return [dict(row) for (owner, _), row in self.db.candidates.items() if owner == model_id]

    async def list_all_provider_route_configs(self):
        self._read()
        return [dict(row) for row in self.db.configs.values()]

    async def list_provider_route_configs_for_model(self, model_id):
        self._read()
        return [dict(row) for (owner, _), row in self.db.configs.items() if owner == model_id]

    async def list_all_route_capability_overrides(self):
        return [dict(row) for row in self.db.capabilities.values()]

    async def list_route_capability_overrides_for_model(self, model_id):
        return [dict(row) for (owner, _), row in self.db.capabilities.items() if owner == model_id]

    async def list_weight_overrides_for_model(self, _model_id):
        return []

    async def list_provider_route_states_for_model(self, _model_id):
        return []

    async def list_disabled_providers(self):
        return []

    async def get_model_visibility_override(self, _model_id):
        return None

    async def list_settings(self):
        self._read()
        return [{"key": key, "value": value} for key, value in self.db.settings.items()]

    async def get_setting(self, key):
        self._read()
        value = self.db.settings.get(key)
        return None if value is None else {"key": key, "value": value}

    async def delete_runtime_model_state(self, *_args, **_kwargs):
        return True

    async def delete_provider_route_config(self, model_id, route_id):
        # The row goes from every process: the trigger moves the model's counter.
        deleted = self.db.configs.pop((model_id, route_id), None) is not None
        if deleted:
            self.db.bump(model_id)
        return deleted

    async def get_provider_key_full(self, key_id):
        self._read()
        row = self.db.keys.get(key_id)
        return None if row is None else (row[0], row[1])

    async def list_provider_keys_full(self, provider, *, exclude_ids=None):
        self._read()
        excluded = exclude_ids or set()
        return [
            raw
            for key_id, (owner, raw, status) in self.db.keys.items()
            if owner == provider and status == "active" and key_id not in excluded
        ]

    async def list_disabled_provider_env_key_hashes(self, provider):
        return set()

    async def list_removed_provider_env_key_hashes(self, provider):
        return set()

    async def list_provider_env_key_min_roles(self, provider):
        self._read()
        return {}

    async def list_provider_key_min_roles(self, provider, *, exclude_ids=None):
        return {}

    async def list_provider_keys(self, provider):
        return [
            key_id for key_id, (owner, _raw, _status) in self.db.keys.items() if owner == provider
        ]

    async def list_provider_definitions(self):
        return list(self.db.definitions.values())

    async def get_provider_definition(self, provider):
        return self.db.definitions.get(provider)


class Connection:
    def __init__(self, db: Database) -> None:
        self.db = db

    def transaction(self, **_kwargs):
        return Context(self)

    async def fetchrow(self, _sql, _source):
        return {"epoch": "epoch", "revision": self.db.revision, "contracts": {}}

    async def fetch(self, sql, wanted=None):
        if "site_settings" in sql:
            settings = self.db.settings.items()
            return [{"key": key, "value": value} for key, value in settings if key in wanted]
        return [
            {"model_id": key, "revision": value}
            for key, value in self.db.revisions.items()
            if wanted is None or key in wanted
        ]

    async def fetchval(self, _sql, model_id):
        return self.db.ahead.get(model_id, self.db.revisions.get(model_id))


class Pool:
    """The database's connections, for the refresh and, as a config store, for a model's read."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def acquire(self):
        return Context(Connection(self.db))

    connection = acquire


@pytest.fixture
async def world(monkeypatch):
    """One backend process: its route table, router registry and key registry."""
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)
    monkeypatch.setattr(runtime_provider_specs, "configured_provider_specs", lambda: {})
    monkeypatch.setattr(live.COORDINATOR, "reporter", Mock())
    db = Database()
    app_config.attach(Pool(db))
    router = FixedRouter()
    dynamic_keys.register_known_provider("chutes")
    for model_id, port in CATALOG:
        adapter = OpenAICompatAdapter(
            ModelConfig(
                id=model_id,
                name=model_id,
                provider="chutes",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_keys=["chutes-env-key-1234567890"],
                provider_model_id="upstream/model",
                endpoint_id=f"{model_id}:local-{port}",
            )
        )
        router.register_route(model_id, [(adapter, 1.0)])
        dynamic_keys.register_adapter_for_provider("chutes", adapter)
    registry = ModelRouterRegistry(
        models_config={model_id: {"router": "fixed"} for model_id, _port in CATALOG},
        shared_fixed_router=router,
    )
    services = AppServices(router=router, model_router_registry=registry)
    services.operational_store = Store(db)
    yield SimpleNamespace(db=db, services=services, registry=registry, router=router)
    services.live_routing_table.retire_idle_routers_for_shutdown(
        extra_routers=services.managed_routers,
    )
    await services.live_routing_table.await_drain_tasks()
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)


async def _restore(world) -> None:
    """Restore the stored state as bootstrap does."""
    services, store = world.services, world.services.operational_store
    specs = runtime_provider_specs.configured_provider_specs()
    await provider_registry.apply_provider_definitions_at_boot(
        store,
        reserved_providers=runtime_provider_specs.config_managed_provider_names(specs),
        config_label_providers=runtime_provider_specs.config_route_provider_labels(specs),
    )
    await services.routing_reconciler.reconcile_all(
        op_store=store,
        start_managed=True,
        is_cold_start=True,
    )


async def _boot(world) -> RoutingSynchronizer:
    """Restore the stored state as bootstrap does, then start the synchronizer."""
    await _restore(world)
    sync = RoutingSynchronizer(world.services, Pool(world.db))
    await sync.start()
    await sync.stop()
    return sync


def _live_bundle(world, model_id: str):
    return world.services.live_routing_table.resolve(model_id)


def _live_router(world, model_id: str):
    bundle = _live_bundle(world, model_id)
    return bundle.router if bundle is not None else None


def _live_strategy(world, model_id: str) -> str | None:
    bundle = _live_bundle(world, model_id)
    return bundle.strategy if bundle is not None else None


def _has_live_model(world, model_id: str) -> bool:
    return _live_bundle(world, model_id) is not None


def _adapters(world, model_id: str) -> list:
    table = world.services.live_routing_table
    bundle = table.resolve(model_id)
    if bundle is not None and bundle.route is not None:
        return [adapter for adapter, _weight, _endpoint_id in bundle.route.raw_adapters]
    if table.has_published_history or table.is_model_retired(model_id):
        raise KeyError(model_id)
    return [
        adapter for adapter, _weight, _endpoint_id in world.router.routes[model_id].raw_adapters
    ]


def _urls(world, model_id: str) -> list[str]:
    return [str(adapter.config.base_url) for adapter in _adapters(world, model_id)]


def _keys(adapter) -> list[str]:
    pool = adapter._key_pool
    return [] if pool is None else pool.snapshot_keys()


async def test_boot_and_edits_keep_unchanged_routers_and_routes(world):
    db = world.db
    db.keys["k1"] = ("chutes", "chutes-db-key-1234567890", "active")
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001, api_key_id="k1")
    db.put_candidate("rt-model", 8002, api_key_id="k1")
    db.settings["model_router_strategy:rw-config"] = "routewise"
    db.bump("rw-config")

    sync = await _boot(world)
    runtime_router = _live_router(world, "rt-model")
    config_router = _live_router(world, "rw-config")
    assert isinstance(runtime_router, RouteWiseRouter)
    assert isinstance(config_router, RouteWiseRouter)
    # Checking what boot restored against the store keeps the warm routers.
    assert sync.state == "applied"
    assert _live_router(world, "rt-model") is runtime_router
    booted = _adapters(world, "rt-model")

    # Another process edits one route: only that route is rebuilt.
    db.put_candidate("rt-model", 8002, api_key_id="k1", provider_model_id="upstream/other")
    # And overrides a capability of the other model: its router stays.
    db.capabilities[("rw-config", "rw-config:local-7101")] = {
        "model_id": "rw-config",
        "route_id": "rw-config:local-7101",
        "capabilities": json.dumps(
            {
                "context_length": 12345,
                "max_output_length": 1024,
                "input_modalities": ["text"],
                "supports_tools": False,
            }
        ),
    }
    db.bump("rw-config")
    await sync.refresh()

    assert sync.state == "applied"
    edited_runtime_router = _live_router(world, "rt-model")
    edited_config_router = _live_router(world, "rw-config")
    assert edited_runtime_router.runtime_state is runtime_router.runtime_state
    assert edited_config_router.runtime_state is config_router.runtime_state
    edited = _adapters(world, "rt-model")
    assert edited[0] is booted[0]
    assert edited[1] is not booted[1]
    assert edited[1].config.provider_model_id == "upstream/other"
    assert _adapters(world, "rw-config")[0].config.context_length == 12345
    assert edited_runtime_router._lifecycle_started and edited_config_router._lifecycle_started

    # The process that made the edits reads its own counters back: nothing moves.
    db.bump("rt-model", "rw-config")
    await sync.refresh()
    assert _live_router(world, "rt-model") is edited_runtime_router
    assert _live_router(world, "rw-config") is edited_config_router
    assert _adapters(world, "rt-model") == edited


async def test_a_weight_change_elsewhere_leaves_the_live_limits_of_an_edited_model(world):
    """The router start built is retired, but shares its state with the live one."""
    db, services = world.db, world.services
    config = world.router.routes["rw-config"].adapters[0][0].config
    config.provider_type = "concurrency"
    config.concurrency = {"limit": 2}
    config.concurrency_pool = "gpu"
    world.registry._configs["rw-config"]["router"] = "routewise"
    boot_router = world.registry.get_router("rw-config")
    services.operational_store.list_all_weight_overrides = AsyncMock(return_value=[])
    services.weight_override_resolver = WeightOverrideResolver(services.operational_store)
    sync = await _boot(world)

    db.put_config("rw-config", "rw-config:local-7101", 7102, concurrency_limit=8)
    assert await sync.refresh()
    live_router = _live_router(world, "rw-config")
    assert live_router is not boot_router
    state = live_router.runtime_state
    profiles = dict(state.latency_profiles)
    assert state.concurrency_pools["gpu"].limit == 8

    # Another process changes the weight of a model unrelated to it.
    services.operational_store.list_all_weight_overrides.return_value = [
        {"model_id": "z-model", "endpoint_id": "z-model:local-7201", "weight": 0.5}
    ]
    db.bump("z-model")
    assert await sync.refresh()

    assert _live_router(world, "rw-config") is live_router
    assert state.concurrency_pools["gpu"].limit == 8
    assert state.latency_profiles == profiles


async def test_a_provider_disabled_elsewhere_leaves_the_routewise_candidates(world, monkeypatch):
    db, store = world.db, world.services.operational_store
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _names_resolve_publicly)
    dynamic_keys.register_known_provider("zai")
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001)
    db.put_candidate("rt-model", 8002, provider="zai", base_url="https://api.z.ai/api/paas/v4")
    db.keys["k1"] = ("chutes", "chutes-db-key-1234567890", "active")
    db.keys["k2"] = ("zai", "zai-db-key-1234567890", "active")
    sync = await _boot(world)

    def providers() -> set[str]:
        candidates = _live_router(world, "rt-model").route_candidates["rt-model"]
        return {candidate.adapter.config.provider for candidate in candidates}

    assert providers() == {"chutes", "zai"}
    for disabled, left in (([{"provider": "zai"}], {"chutes"}), ([], {"chutes", "zai"})):
        store.list_disabled_providers = AsyncMock(return_value=disabled)
        db.bump(PROVIDERS)
        assert await sync.refresh()
        assert providers() == left


async def test_a_stored_conflict_is_reported_as_a_failure_until_it_is_fixed(world, caplog):
    """Two stored settings that contradict each other do not resolve by waiting."""
    db = world.db
    sync = await _boot(world)
    db.settings[offload_route_setting_key("cfg-model")] = encode_offload_policy(
        OffloadPolicy(route_id="cfg-model:offload", wait_seconds=2.0)
    )
    db.settings["model_router_strategy:cfg-model"] = "routewise"
    db.bump("cfg-model")

    assert not await sync.refresh()

    assert sync.state == "failed" and sync.failed == {"cfg-model"} and not sync.deferred
    assert live.COORDINATOR.reporter.set_group.call_args.args[1]["error_keys"] == ["cfg-model"]
    assert "cannot switch to routewise while an offload route is set" in caplog.text

    del db.settings[offload_route_setting_key("cfg-model")]
    db.bump("cfg-model")
    assert await sync.refresh()
    assert sync.state == "applied" and _live_strategy(world, "cfg-model") == "routewise"


@pytest.mark.parametrize(
    ("upstream_id", "status", "retried"),
    [("vendor/gone", 404, False), ("no-vendor", 200, False), ("vendor/model", 503, True)],
)
async def test_a_price_lookup_is_repeated_only_while_it_can_succeed(
    world, monkeypatch, upstream_id, status, retried
):
    """A model OpenRouter does not list is not rebuilt by every refresh."""
    response = SimpleNamespace(
        status=status, reason="", text=AsyncMock(return_value=""), json=AsyncMock(return_value={})
    )
    session = SimpleNamespace(get=Mock(return_value=Context(response)))
    monkeypatch.setattr(
        runtime_specs.aiohttp, "ClientSession", lambda *_args, **_kwargs: Context(session)
    )
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _names_resolve_publicly)
    world.db.keys["k1"] = ("openrouter", "openrouter-db-key-1234567890", "active")
    world.db.put_runtime_model("rt-model", "fixed")
    world.db.put_candidate(
        "rt-model",
        8001,
        provider="openrouter[deepinfra]",
        base_url="https://openrouter.ai/api/v1",
        provider_model_id=upstream_id,
        api_key_id="k1",
    )
    sync = await _boot(world)
    assert _has_live_model(world, "rt-model")
    await sync.refresh()

    reconcile = AsyncMock(wraps=world.services.routing_reconciler.reconcile_model)
    monkeypatch.setattr(world.services.routing_reconciler, "reconcile_model", reconcile)
    assert await sync.refresh()

    assert reconcile.await_count == int(retried)


async def test_a_route_pinning_a_deleted_key_stalls_neither_models_nor_revocation(world):
    db = world.db
    db.keys["k1"] = ("chutes", "chutes-deleted-key-1234567890", "active")
    db.keys["k2"] = ("chutes", "chutes-second-key-1234567890", "active")
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001, api_key_id="k1")
    sync = await _boot(world)
    pinned = _adapters(world, "rt-model")[0]

    # The key the route pins is deleted, which the Admin API allows, and the
    # model is edited: a route is added to it. Another model changes as well.
    del db.keys["k1"]
    db.bump(PROVIDERS)
    db.put_candidate("rt-model", 8002, api_key_id="k2")
    db.put_candidate("z-model", 8201, api_key_id="k2")
    await sync.refresh()

    assert sync.state == "applied"
    assert _adapters(world, "rt-model")[0] is pinned
    assert _keys(pinned) == []
    assert _urls(world, "rt-model")[1] == "http://127.0.0.1:8002/v1"
    assert _urls(world, "z-model") == ["http://127.0.0.1:7201/v1", "http://127.0.0.1:8201/v1"]

    # A key disabled afterwards leaves every pool that held it.
    db.keys["k2"] = ("chutes", "chutes-second-key-1234567890", "disabled")
    db.bump(PROVIDERS)
    await sync.refresh()
    assert sync.state == "applied"
    for adapter in [*_adapters(world, "rt-model"), *_adapters(world, "z-model")]:
        assert "chutes-second-key-1234567890" not in _keys(adapter)


async def test_a_restarted_process_serves_what_builds_and_applies_revocations(world):
    db = world.db
    db.keys["k2"] = ("chutes", "chutes-second-key-1234567890", "active")
    db.put_runtime_model("rt-model")
    # The first route pins a key deleted before this process started.
    db.put_candidate("rt-model", 8001, api_key_id="k1")
    db.put_candidate("rt-model", 8002, api_key_id="k2")
    db.put_candidate("z-model", 8201, api_key_id="k2")

    sync = await _boot(world)

    assert sync.state == "applied"
    assert _urls(world, "rt-model") == ["http://127.0.0.1:8002/v1"]
    assert _urls(world, "z-model")[-1] == "http://127.0.0.1:8201/v1"
    db.keys["k2"] = ("chutes", "chutes-second-key-1234567890", "disabled")
    db.bump(PROVIDERS)
    await sync.refresh()
    assert sync.state == "applied"
    assert _keys(_adapters(world, "z-model")[-1]) == []
    assert _keys(_adapters(world, "rt-model")[0]) == []


async def test_routes_pinning_a_disabled_key_are_restored_without_serving_it(world):
    db = world.db
    db.keys["k2"] = ("chutes", "chutes-second-key-1234567890", "disabled")
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001)
    db.put_candidate("rt-model", 8002, api_key_id="k2")
    db.put_config("cfg-model", "cfg-model:local-7001", 7002, api_key_id="k2")

    # As restored at boot: every route is in place, none serves the disabled key,
    # and the override keeps its own target rather than the one it replaced.
    await _restore(world)
    assert _urls(world, "rt-model") == ["http://127.0.0.1:8001/v1", "http://127.0.0.1:8002/v1"]
    assert _urls(world, "cfg-model") == ["http://127.0.0.1:7002/v1"]
    assert _keys(_adapters(world, "rt-model")[1]) == []
    assert _keys(_adapters(world, "cfg-model")[0]) == []
    sync = RoutingSynchronizer(world.services, Pool(db))
    await sync.refresh()
    assert sync.state == "applied"
    assert _keys(_adapters(world, "rt-model")[1]) == []

    # Enabled again, the key returns to the routes bound to it.
    db.keys["k2"] = ("chutes", "chutes-second-key-1234567890", "active")
    db.bump(PROVIDERS)
    await sync.refresh()

    assert sync.state == "applied"
    assert _keys(_adapters(world, "rt-model")[1]) == ["chutes-second-key-1234567890"]
    assert _keys(_adapters(world, "cfg-model")[0]) == ["chutes-second-key-1234567890"]


async def test_a_failure_that_can_pass_keeps_the_model_serving_and_is_retried(world, monkeypatch):
    db = world.db
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001)
    sync = await _boot(world)
    runtime_router = _live_router(world, "rt-model")
    serving = _adapters(world, "rt-model")

    # The route moves to a host that does not resolve yet; another model changes too.
    db.put_candidate("rt-model", 8001, base_url="http://upstream.example:8001/v1")
    db.put_candidate("z-model", 8201)

    def unresolved(*_args, **_kwargs):
        raise socket.gaierror("temporary failure in name resolution")

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", unresolved)
    await sync.refresh()

    assert _has_live_model(world, "rt-model")
    assert _adapters(world, "rt-model") == serving
    assert _live_router(world, "rt-model") is runtime_router
    assert _urls(world, "z-model")[-1] == "http://127.0.0.1:8201/v1"
    assert sync.state == "failed" and sync.failed == {"rt-model"}

    # A minute on, the name resolves, and the refresh looks it up again.
    monkeypatch.setattr(runtime_specs, "_UNRESOLVED_HOST_RETRY_SEC", 0.0)
    monkeypatch.setattr(
        provider_routes.socket,
        "getaddrinfo",
        lambda _host, port, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    await sync.refresh()
    assert sync.state == "applied" and sync.failed == set()
    assert _urls(world, "rt-model") == ["http://upstream.example:8001/v1"]
    assert _live_router(world, "rt-model").runtime_state is runtime_router.runtime_state


async def test_an_override_start_cannot_build_keeps_its_row_and_is_applied_once_it_builds(
    world, monkeypatch
):
    """Even under a ``route-`` id, for which start used to delete the row."""
    db = world.db
    route_id = "route-cfg"
    _adapters(world, "cfg-model")[0].config.route_metadata["route_id"] = route_id
    db.put_config("cfg-model", route_id, 7002, base_url="http://gpu-box.lab.example:7002/v1")
    baseline = _adapters(world, "cfg-model")

    def unresolved(*_args, **_kwargs):
        raise socket.gaierror("temporary failure in name resolution")

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", unresolved)
    sync = await _boot(world)

    # Start and the refresh it runs leave the override out and keep its row:
    # the route serves its models.yaml target, and the model is retried.
    assert ("cfg-model", route_id) in db.configs
    assert _adapters(world, "cfg-model") == baseline
    assert sync.state == "failed" and sync.failed == {"cfg-model"}

    # A minute on, the name resolves, and the refresh looks it up again.
    monkeypatch.setattr(runtime_specs, "_UNRESOLVED_HOST_RETRY_SEC", 0.0)
    monkeypatch.setattr(
        provider_routes.socket,
        "getaddrinfo",
        lambda _host, port, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )
    await sync.refresh()

    assert sync.state == "applied" and sync.failed == set()
    assert _urls(world, "cfg-model") == ["http://gpu-box.lab.example:7002/v1"]


def _names_do_not_resolve(_host, _port, **_kwargs):
    raise socket.gaierror("temporary failure in name resolution")


def _names_resolve_publicly(_host, port, **_kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


async def test_what_start_left_out_is_retried_for_models_with_no_revision_counter(
    world, monkeypatch
):
    """Rows saved before the counters existed have none, and nothing moves one."""
    db = world.db
    db.put_config(
        "cfg-model", "cfg-model:local-7001", 7002, base_url="http://gpu-box.example:7002/v1"
    )
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001, base_url="http://gpu-box.example:8001/v1")
    db.revisions.clear()
    baseline = _adapters(world, "cfg-model")
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _names_do_not_resolve)

    sync = await _boot(world)

    assert _adapters(world, "cfg-model") == baseline
    assert not _has_live_model(world, "rt-model")
    assert sync.state == "failed" and sync.failed == {"cfg-model", "rt-model"}

    # A minute on, the name resolves, and the refresh looks it up again.
    monkeypatch.setattr(runtime_specs, "_UNRESOLVED_HOST_RETRY_SEC", 0.0)
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _names_resolve_publicly)
    await sync.refresh()

    assert sync.state == "applied" and sync.failed == set()
    assert _urls(world, "cfg-model") == ["http://gpu-box.example:7002/v1"]
    assert _urls(world, "rt-model") == ["http://gpu-box.example:8001/v1"]


async def test_a_route_whose_host_does_not_resolve_holds_back_only_itself(
    world, monkeypatch, caplog
):
    """It serves what it served; the rest of its model applies, and the model is retried.

    Its failure is logged with a traceback once, then in one line per refresh.
    """
    db = world.db
    route_id = "cfg-model:local-7001"
    db.put_config("cfg-model", route_id, 7002)
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001)
    sync = await _boot(world)
    [edit_served] = _adapters(world, "cfg-model")
    [runtime_served] = _adapters(world, "rt-model")

    # Elsewhere, each model's route moves to a host this process cannot
    # resolve yet, and each model gets a new route.
    db.put_config("cfg-model", route_id, 7003, base_url="http://gpu-box.example:7003/v1")
    db.put_candidate("cfg-model", 7101)
    db.put_candidate("rt-model", 8001, base_url="http://gpu-box.example:8001/v1")
    db.put_candidate("rt-model", 8002)
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _names_do_not_resolve)
    caplog.set_level("WARNING", logger="serving.config.routing_sync")

    await sync.refresh()
    await sync.refresh()

    assert _adapters(world, "cfg-model")[0] is edit_served
    assert _urls(world, "cfg-model") == ["http://127.0.0.1:7002/v1", "http://127.0.0.1:7101/v1"]
    assert _adapters(world, "rt-model")[0] is runtime_served
    assert _urls(world, "rt-model") == ["http://127.0.0.1:8001/v1", "http://127.0.0.1:8002/v1"]
    assert sync.state == "failed" and sync.failed == {"cfg-model", "rt-model"}
    logged = [
        (record.getMessage().split(" could")[0], record.exc_info is not None)
        for record in caplog.records
        if record.name == "serving.config.routing_sync"
    ]
    assert sorted(logged) == [
        ("Routing configuration for model=cfg-model", True),
        ("Routing configuration for model=cfg-model still", False),
        ("Routing configuration for model=rt-model", True),
        ("Routing configuration for model=rt-model still", False),
    ]

    # A minute on, the name resolves, and the refresh looks it up again.
    monkeypatch.setattr(runtime_specs, "_UNRESOLVED_HOST_RETRY_SEC", 0.0)
    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", _names_resolve_publicly)
    await sync.refresh()

    assert sync.state == "applied" and sync.failed == set()
    assert _urls(world, "cfg-model") == [
        "http://gpu-box.example:7003/v1",
        "http://127.0.0.1:7101/v1",
    ]
    assert _urls(world, "rt-model") == [
        "http://gpu-box.example:8001/v1",
        "http://127.0.0.1:8002/v1",
    ]


async def test_routes_saved_before_private_networks_went_off_survive_edits_made_elsewhere(
    world, monkeypatch
):
    """``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS`` governs what Admin accepts, not stored routes.

    With the switch off, Admin still takes a runtime route edit that keeps the
    route's target, such as a new limit or deployment type, and checks nothing
    against the upstream. Every other process rebuilds the route from its row,
    and checks every model again when a key is added.
    """
    db = world.db
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001)
    db.put_candidate("rt-model", 8002, route_type="concurrency", concurrency_limit=4)
    db.put_candidate("z-model", 8201)
    db.put_config("cfg-model", "cfg-model:local-7001", 7002)
    sync = await _boot(world)
    assert _urls(world, "rt-model") == ["http://127.0.0.1:8001/v1", "http://127.0.0.1:8002/v1"]
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")

    db.put_candidate("rt-model", 8002, route_type="concurrency", concurrency_limit=8)
    db.put_candidate("z-model", 8201, deployment_type="provider_api")
    db.keys["k1"] = ("chutes", "chutes-db-key-1234567890", "active")
    db.bump(PROVIDERS)
    await sync.refresh()

    assert sync.state == "applied"
    assert _urls(world, "rt-model") == ["http://127.0.0.1:8001/v1", "http://127.0.0.1:8002/v1"]
    assert provider_routes._concurrency_limit_for_adapter(_adapters(world, "rt-model")[1]) == 8
    assert _urls(world, "z-model")[-1] == "http://127.0.0.1:8201/v1"
    assert _adapters(world, "z-model")[-1].config.deployment_type == "provider_api"
    assert _urls(world, "cfg-model") == ["http://127.0.0.1:7002/v1"]


async def test_an_override_change_never_publishes_the_upstream_it_replaced(world):
    db = world.db
    route_id = "cfg-model:local-7001"
    db.put_config("cfg-model", route_id, 7002)
    sync = await _boot(world)
    assert _urls(world, "cfg-model") == ["http://127.0.0.1:7002/v1"]

    views: list[list[str]] = []
    db.on_read = lambda: views.append(_urls(world, "cfg-model"))
    db.put_config("cfg-model", route_id, 7003)
    await sync.refresh()

    assert sync.state == "applied"
    assert _urls(world, "cfg-model") == ["http://127.0.0.1:7003/v1"]
    # The models.yaml upstream the override replaced is never selectable meanwhile.
    assert views
    assert all("http://127.0.0.1:7001/v1" not in view for view in views)


async def test_a_router_that_does_not_start_is_not_reported_applied(world, monkeypatch):
    sync = await _boot(world)
    fixed = _live_router(world, "cfg-model")

    async def uncalibrated(self):
        raise EnvelopeNotCalibratedError("envelope not calibrated")

    monkeypatch.setattr(RouteWiseRouter, "start", uncalibrated)
    world.db.settings["model_router_strategy:cfg-model"] = "routewise"
    world.db.bump("cfg-model")
    await sync.refresh()

    assert sync.state == "failed" and sync.failed == {"cfg-model"}
    assert _live_strategy(world, "cfg-model") == "fixed"
    assert _live_router(world, "cfg-model") is fixed


async def test_an_edit_committed_after_the_snapshot_is_left_to_the_next_refresh(world):
    db = world.db
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001)
    sync = await _boot(world)
    serving = _adapters(world, "rt-model")

    # The snapshot holds an older row than the edit this process has already
    # installed, which committed after the snapshot was taken.
    db.put_candidate("rt-model", 8001, provider_model_id="upstream/older")
    db.ahead["rt-model"] = db.revision + 1
    assert not await sync.refresh(model_id="rt-model")
    assert await sync.refresh(model_id="cfg-model")

    assert _adapters(world, "rt-model") == serving
    assert sync.state == "applying" and "rt-model" not in sync.failed


@pytest.mark.parametrize("when", ["at-the-snapshot", "during-the-builds"])
async def test_a_key_disabled_here_during_a_refresh_is_left_to_the_next_one(
    world, monkeypatch, when
):
    """The refresh read the key as active, and must neither restore it nor call that applied."""
    db = world.db
    key = "chutes-shared-key-1234567890"
    db.keys["k1"] = ("chutes", key, "active")
    sync = await _boot(world)
    route = _adapters(world, "rw-config")[0]
    assert key in _keys(route)
    shown = dict(db.keys)

    def disable() -> None:
        if db.keys["k1"][2] == "disabled":
            return  # Only the first time: a later change would hide a mark taken too late.
        db.keys["k1"] = ("chutes", key, "disabled")
        dynamic_keys.remove_key_from_pools("chutes", key)

    # The refresh's snapshot connection goes on showing the key as it was.
    snapshot = Store(SimpleNamespace(**{**vars(db), "keys": shown, "on_read": None}))
    fetchrow = Connection.fetchrow
    build = world.services.routing_reconciler.reconcile_model

    async def first_read(self, *args):
        row = await fetchrow(self, *args)
        disable()
        return row

    async def building(*args, **kwargs):
        disable()
        return await build(*args, **kwargs)

    db.bump(PROVIDERS)
    with monkeypatch.context() as patched:
        patched.setattr(world.services.operational_store, "on_connection", lambda _conn: snapshot)
        if when == "at-the-snapshot":
            patched.setattr(Connection, "fetchrow", first_read)
        else:
            patched.setattr(world.services.routing_reconciler, "reconcile_model", building)
        assert not await sync.refresh()

    assert key not in _keys(route)
    assert PROVIDERS in sync.deferred and sync.state == "applying"

    assert await sync.refresh()
    assert sync.state == "applied" and key not in _keys(route)


async def test_deletions_and_resets_made_elsewhere_are_applied(world):
    db = world.db
    db.put_runtime_model("rt-model")
    db.put_candidate("rt-model", 8001)
    db.put_config("cfg-model", "cfg-model:local-7001", 7002)
    db.settings["model_router_strategy:rw-config"] = "routewise"
    db.bump("rw-config")
    baseline = _adapters(world, "cfg-model")
    sync = await _boot(world)
    runtime_router = _live_router(world, "rt-model")
    override_router = _live_router(world, "rw-config")
    assert _urls(world, "cfg-model") == ["http://127.0.0.1:7002/v1"]

    # Another process deletes the runtime model, resets the route override and
    # returns the other model to its configured router.
    del db.candidates[("rt-model", "rt-model:local-8001")]
    del db.settings["model_required_role:rt-model"]
    del db.settings["model_router_strategy:rt-model"]
    db.bump("rt-model")
    del db.configs[("cfg-model", "cfg-model:local-7001")]
    db.bump("cfg-model")
    del db.settings["model_router_strategy:rw-config"]
    db.bump("rw-config")
    await sync.refresh()

    assert sync.state == "applied"
    assert not _has_live_model(world, "rt-model")
    assert not runtime_router._lifecycle_started
    assert _adapters(world, "cfg-model") == baseline
    assert _live_strategy(world, "rw-config") == "fixed"
    assert isinstance(_live_router(world, "rw-config"), FixedRouter)
    assert not override_router._lifecycle_started


# --- Custom providers another process deletes -----------------------------------------

GPU_BOX = "gpu-box"

# The model catalog's providers as bootstrap and the refresh read them; the
# world fixture replaces this reading with an empty catalog.
_catalog_provider_specs = runtime_provider_specs.configured_provider_specs

# A model catalog route that draws on gpu-box's key pool. The registry pools a
# catalog route's keys under the provider its route_metadata.key_provider names;
# a route only labelled with a provider's name (provider:) pools under its kind.
_BOX_CATALOG = """
models:
  - id: box-model
    route:
      - kind: openai_compat
        base_url: http://127.0.0.1:9001/v1
        api_key: ${GPU_BOX_CATALOG_KEY}
        route_metadata:
          key_provider: gpu-box
"""


def _definition(provider: str = GPU_BOX, *, serves_without_key: bool = False):
    return ProviderDefinitionRow(
        provider=provider,
        display_name="GPU box",
        adapter_kind="openai_compat",
        default_base_url="http://127.0.0.1:9001/v1",
        status="active",
        created_at=_UPDATED,
        updated_at=_UPDATED,
        serves_without_key=serves_without_key,
    )


@pytest.mark.parametrize("keyed", [True, False], ids=["with-key", "without-key"])
async def test_a_provider_deleted_with_its_last_route_is_forgotten_by_one_refresh(world, keyed):
    """Another process deletes a custom provider's last route, then the provider.

    This process sees both in one snapshot. The definition is applied first,
    while the route still holds the provider; once the route has gone, the
    provider is no longer known either, as after a restart.
    """
    db = world.db
    db.definitions[GPU_BOX] = _definition(serves_without_key=not keyed)
    if keyed:
        db.keys["k-gpu"] = (GPU_BOX, "gpu-box-db-key-1234567890", "active")
    db.bump(PROVIDERS)
    db.put_runtime_model("gpu-model", "fixed")
    db.put_candidate("gpu-model", 9001, provider=GPU_BOX)
    sync = await _boot(world)
    assert _urls(world, "gpu-model") == ["http://127.0.0.1:9001/v1"]
    assert GPU_BOX in dynamic_keys.get_known_providers()

    del db.candidates[("gpu-model", "gpu-model:local-9001")]
    del db.settings["model_router_strategy:gpu-model"]
    del db.settings["model_required_role:gpu-model"]
    db.bump("gpu-model")
    del db.definitions[GPU_BOX]
    db.keys.pop("k-gpu", None)
    db.bump(PROVIDERS)
    await sync.refresh()

    assert sync.state == "applied"
    assert not _has_live_model(world, "gpu-model")
    # Not known: the Keys tab no longer lists it, and it can be added again
    # under its name. A built-in provider stays.
    assert GPU_BOX not in dynamic_keys.get_known_providers()
    assert "chutes" in dynamic_keys.get_known_providers()
    # Added again on another process, it is loaded here for a route saved to
    # it before the next refresh, rather than read as a provider of no kind.
    db.definitions[GPU_BOX] = _definition(serves_without_key=True)
    await provider_routes._load_unsynced_provider(world.services.operational_store, GPU_BOX)
    assert provider_routes._target_for_provider(GPU_BOX).kind == "openai_compat"


async def test_a_provider_a_catalog_route_pools_keys_under_stays_known_without_its_definition(
    world, monkeypatch, tmp_path, caplog
):
    """A catalog route whose ``route_metadata.key_provider`` names a custom provider.

    The registry pools that route's keys under the provider, which keeps the
    provider known; it does so for a catalog route only when the route's
    ``route_metadata`` names the provider, not for a route merely labelled
    with its name. Once another process deletes the provider and its key, the
    route keeps serving on its own key and the provider stays known, as the
    catalog registers it after a restart. The deleted key leaves the route.
    """
    catalog_file = tmp_path / "models.yaml"
    catalog_file.write_text(_BOX_CATALOG)
    monkeypatch.setenv("GPU_BOX_CATALOG_KEY", "gpu-box-catalog-key-1234567890")
    seed_models(monkeypatch, catalog_file)
    # A name only a route's route_metadata names is not reserved: gpu-box loads.
    monkeypatch.setattr(
        runtime_provider_specs, "configured_provider_specs", _catalog_provider_specs
    )
    register_models_file(world.router, catalog_file)
    catalog = _adapters(world, "box-model")[0]
    db = world.db
    db.definitions[GPU_BOX] = _definition()
    db.keys["k-gpu"] = (GPU_BOX, "gpu-box-db-key-1234567890", "active")
    db.bump(PROVIDERS)
    sync = await _boot(world)
    assert provider_registry.get_provider_definition(GPU_BOX) is not None
    assert _keys(catalog) == ["gpu-box-catalog-key-1234567890", "gpu-box-db-key-1234567890"]

    del db.definitions[GPU_BOX]
    del db.keys["k-gpu"]
    db.bump(PROVIDERS)
    with caplog.at_level("INFO", logger="serving.config.routing_sync"):
        await sync.refresh()

    assert sync.state == "applied"
    assert provider_registry.get_provider_definition(GPU_BOX) is None
    assert GPU_BOX in dynamic_keys.get_known_providers()
    assert _urls(world, "box-model") == ["http://127.0.0.1:9001/v1"]
    assert _keys(catalog) == ["gpu-box-catalog-key-1234567890"]
    assert f"Provider {GPU_BOX} was removed, but a route" in caplog.text


@pytest.mark.parametrize("meanwhile", ["nothing", "added again"])
async def test_a_provider_a_model_still_uses_is_forgotten_once_that_model_applies(
    world, monkeypatch, meanwhile
):
    """The provider and its model's last route go in one snapshot, but the model cannot apply.

    It still serves the route, so the provider stays known; the refresh that
    applies the model forgets it, unless it has been added again meanwhile.
    """
    db = world.db
    db.definitions[GPU_BOX] = _definition(serves_without_key=True)
    db.bump(PROVIDERS)
    db.put_runtime_model("gpu-model", "fixed")
    db.put_candidate("gpu-model", 9001, provider=GPU_BOX)
    sync = await _boot(world)
    del db.candidates[("gpu-model", "gpu-model:local-9001")]
    del db.settings["model_router_strategy:gpu-model"]
    del db.settings["model_required_role:gpu-model"]
    db.bump("gpu-model")
    del db.definitions[GPU_BOX]
    db.bump(PROVIDERS)
    reconcile = world.services.routing_reconciler.reconcile_model

    async def unavailable(model_id, *args, **kwargs):
        if model_id == "gpu-model":
            raise RuntimeError("router did not stop")
        return await reconcile(model_id, *args, **kwargs)

    monkeypatch.setattr(world.services.routing_reconciler, "reconcile_model", unavailable)
    await sync.refresh()
    assert sync.failed == {"gpu-model"}
    assert _urls(world, "gpu-model") == ["http://127.0.0.1:9001/v1"]
    assert GPU_BOX in dynamic_keys.get_known_providers()

    if meanwhile == "added again":
        db.definitions[GPU_BOX] = _definition(serves_without_key=True)
        db.bump(PROVIDERS)
    monkeypatch.setattr(world.services.routing_reconciler, "reconcile_model", reconcile)
    await sync.refresh()

    assert sync.state == "applied"
    assert not _has_live_model(world, "gpu-model")
    if meanwhile == "added again":
        assert provider_registry.get_provider_definition(GPU_BOX) is not None
        assert GPU_BOX in dynamic_keys.get_known_providers()
    else:
        assert GPU_BOX not in dynamic_keys.get_known_providers()
    assert sync.undefined_providers == set()


async def test_a_provider_that_cannot_be_unregistered_holds_back_no_revocation(
    world, monkeypatch, caplog
):
    """Unregistering a removed provider raises: the credentials still apply, then it is retried.

    The credentials go last whatever failed before them, so a key revoked in
    the same snapshot still leaves every pool. The refresh reports the
    providers not applied, and the next one unregisters the provider.
    """
    db = world.db
    db.definitions[GPU_BOX] = _definition(serves_without_key=True)
    db.keys["k1"] = ("chutes", "chutes-db-key-1234567890", "active")
    db.bump(PROVIDERS)
    db.put_runtime_model("gpu-model", "fixed")
    db.put_candidate("gpu-model", 9001, provider=GPU_BOX)
    sync = await _boot(world)
    chutes = _adapters(world, "z-model")[0]
    assert "chutes-db-key-1234567890" in _keys(chutes)

    del db.candidates[("gpu-model", "gpu-model:local-9001")]
    del db.settings["model_router_strategy:gpu-model"]
    del db.settings["model_required_role:gpu-model"]
    db.bump("gpu-model")
    del db.definitions[GPU_BOX]
    del db.keys["k1"]
    db.bump(PROVIDERS)
    # From the end of the definitions step on, unregistering a provider raises.
    apply_definitions = provider_registry.apply_provider_definitions_at_boot
    unregister = dynamic_keys.unregister_known_provider

    def unavailable(_provider):
        raise RuntimeError("key registry unavailable")

    async def then_unregistering_raises(*args, **kwargs):
        await apply_definitions(*args, **kwargs)
        monkeypatch.setattr(dynamic_keys, "unregister_known_provider", unavailable)

    monkeypatch.setattr(
        provider_registry, "apply_provider_definitions_at_boot", then_unregistering_raises
    )
    with caplog.at_level("WARNING", logger="serving.config.routing_sync"):
        await sync.refresh()

    assert "chutes-db-key-1234567890" not in _keys(chutes)
    assert not _has_live_model(world, "gpu-model")
    assert GPU_BOX in dynamic_keys.get_known_providers()
    assert sync.state == "failed"
    assert sync.failed == {PROVIDERS}
    assert "Removed providers could not be unregistered" in caplog.text

    monkeypatch.setattr(provider_registry, "apply_provider_definitions_at_boot", apply_definitions)
    monkeypatch.setattr(dynamic_keys, "unregister_known_provider", unregister)
    await sync.refresh()

    assert sync.state == "applied"
    assert GPU_BOX not in dynamic_keys.get_known_providers()
    assert sync.undefined_providers == set()


def _state_row(model_id: str, route_id: str) -> dict:
    return {"model_id": model_id, "route_id": route_id, "disabled": False, "removed": True}


def _batch_row(model_id: str, route_id: str, *, allowed: bool) -> dict:
    return {"model_id": model_id, "route_id": route_id, "batch_allowed": allowed}


REMOVED = RouteState(removed=True)

#: Per resolver: its store's list method, the rows before and after another
#: process changed one item and this process another, this process's write to
#: its snapshot, and what both leave in force.
OVERLAPPING_WRITES = [
    pytest.param(
        DisabledProviderResolver,
        "list_disabled_providers",
        [{"provider": "theirs"}],
        [{"provider": "ours"}],
        lambda resolver: resolver.set_disabled("ours"),
        lambda resolver: (resolver.is_disabled("ours"), resolver.is_disabled("theirs")),
        (True, False),
        id="provider-disabled",
    ),
    pytest.param(
        DisabledProviderResolver,
        "list_disabled_providers",
        [{"provider": "ours"}],
        [{"provider": "theirs"}],
        lambda resolver: resolver.clear_disabled("ours"),
        lambda resolver: (resolver.is_disabled("ours"), resolver.is_disabled("theirs")),
        (False, True),
        id="provider-enabled",
    ),
    pytest.param(
        RouteStateResolver,
        "list_all_provider_route_states",
        [_state_row("y", "r")],
        [_state_row("x", "r")],
        lambda resolver: resolver.set_state("x", "r", REMOVED),
        lambda resolver: resolver.removed_routes(),
        [("x", "r")],
        id="route-removed",
    ),
    pytest.param(
        RouteStateResolver,
        "list_all_provider_route_states",
        [_state_row("x", "r")],
        [_state_row("y", "r")],
        lambda resolver: resolver.clear_model("x"),
        lambda resolver: resolver.removed_routes(),
        [("y", "r")],
        id="route-states-cleared",
    ),
    pytest.param(
        BatchRouteResolver,
        "list_all_provider_route_batch_policies",
        [_batch_row("y", "r", allowed=True)],
        [_batch_row("x", "r", allowed=False)],
        lambda resolver: resolver.set_choice("x", "r", False),
        lambda resolver: (resolver.choice("x", "r"), resolver.choice("y", "r")),
        (False, None),
        id="batch-choice",
    ),
    pytest.param(
        BatchRouteResolver,
        "list_all_provider_route_batch_policies",
        [_batch_row("x", "r", allowed=True)],
        [_batch_row("y", "r", allowed=False)],
        lambda resolver: resolver.clear_model("x"),
        lambda resolver: (resolver.choice("x", "r"), resolver.choice("y", "r")),
        (None, False),
        id="batch-choices-cleared",
    ),
]


@pytest.mark.parametrize(
    ("resolver_type", "list_method", "before", "after", "write", "in_force", "expected"),
    OVERLAPPING_WRITES,
)
async def test_a_reload_overlapping_a_local_write_applies_both_changes(
    resolver_type, list_method, before, after, write, in_force, expected
):
    """The local write stays, and a change made elsewhere is not left out until a later poll."""
    store = SimpleNamespace(**{list_method: AsyncMock(return_value=before)})
    resolver = resolver_type(store)
    await resolver.load_all()

    async def overlapped_read():
        if store_reads.await_count == 1:
            write(resolver)
            return before
        return after

    store_reads = AsyncMock(side_effect=overlapped_read)
    setattr(store, list_method, store_reads)

    assert await resolver.load_all() is True
    assert store_reads.await_count == 2
    assert in_force(resolver) == expected


@pytest.mark.parametrize(
    ("resolver_type", "list_method", "before", "after", "write", "in_force", "expected"),
    OVERLAPPING_WRITES,
)
async def test_a_reload_local_writes_keep_overlapping_fails_rather_than_report_no_change(
    resolver_type, list_method, before, after, write, in_force, expected
):
    async def overlapped_read():
        write(resolver)
        return before

    resolver = resolver_type(SimpleNamespace(**{list_method: overlapped_read}))
    with pytest.raises(RuntimeError, match="local writes"):
        await resolver.load_all()
    assert resolver_type is DisabledProviderResolver or resolver.ready


@pytest.mark.parametrize("overlaps", [1, None], ids=["one-local-write", "never-settles"])
async def test_a_refresh_applies_a_model_only_with_the_route_states_it_was_changed_with(
    monkeypatch, overlaps
):
    """Another process restores route r of "one" while this one keeps writing "two"."""
    states = RouteStateResolver(
        SimpleNamespace(
            list_all_provider_route_states=AsyncMock(return_value=[_state_row("one", "r")])
        )
    )
    await states.load_all()

    async def restored_elsewhere():
        if overlaps is None or reads.await_count <= overlaps:
            states.set_state("two", "r", REMOVED)
        return [_state_row("two", "r")]

    reads = AsyncMock(side_effect=restored_elsewhere)
    states._store.list_all_provider_route_states = reads
    reconciled_with = []

    async def reconcile(*_args, **_kwargs):
        reconciled_with.append(states.removed_routes())

    services = SimpleNamespace(
        operational_store=SimpleNamespace(on_connection=lambda _: "snapshot"),
        model_router_transition_locks={},
        route_state_resolver=states,
        routing_reconciler=_stub_reconciler(reconcile),
    )

    monkeypatch.setattr(live.COORDINATOR, "reporter", Mock())
    _stub_steps(monkeypatch)
    conn = _snapshot_connection({"one": 2})
    sync = RoutingSynchronizer(
        services,
        SimpleNamespace(acquire=lambda: Context(conn)),
        applied={"one": 1},
        version=revisions.SourceVersion("same", 1),
    )

    await sync.refresh()
    if overlaps is None:
        assert (sync.state, sync.applied, reconciled_with) == ("failed", {"one": 1}, [])
        overlaps = 0
        await sync.refresh()
    assert (sync.state, sync.applied["one"]) == ("applied", 2)
    assert reconciled_with == [[("two", "r")]]
