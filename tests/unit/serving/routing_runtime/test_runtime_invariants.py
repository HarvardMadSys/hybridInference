"""Runtime invariant and P2 regression tests for PR 2 unified atomic routing publication."""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from routing.config import Deployment, RoutingConfig, RoutingParameter
from routing.endpoint_health import EndpointHealthRegistry
from routing.manager import RoutingManager
from routing.routewise.hedging import HedgedAdapter
from routing.routewise.router import RouteWiseRouter
from serving.adapters import ModelConfig, dynamic_keys, provider_registry
from serving.adapters.provider_registry import RuntimeProviderDefinition
from serving.adapters.upstream_limiter import EngineDeclined
from serving.audit import AuditActor
from serving.config import app_config
from serving.config.route_states import RouteState, RouteStateResolver
from serving.config.routing_sync import RoutingSynchronizer
from serving.config.settings import get_settings
from serving.config.weight_overrides import WeightOverrideResolver
from serving.routing_runtime import specs as runtime_specs
from serving.routing_runtime.errors import EpochChangedError, RoutingConflictError
from serving.routing_runtime.snapshot import PROVIDERS_SCOPE
from serving.schemas_admin import UpdateProviderRouteStateRequest
from serving.servers.routers.admin import provider_routes
from serving.servers.routers.completions import ChatStream
from tests.fixtures.app_config_store import RoutingConfigStore
from tests.fixtures.routing_runtime import (
    CHAT_PATH,
    KEY,
    MESSAGES_PATH,
    MODEL_ID,
    PRICING,
    ControlledAdapter,
    FakeConfigStore,
    FakeSyncPool,
    InMemoryVersionedRoutingDB,
    activate_nimbus,
    chat_request,
    completions_client,
    make_catalog_endpoint,
    make_default_world,
    seed_cloud_candidate,
)


@pytest.fixture(autouse=True)
def _clean_registries(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.delenv("API_KEY", raising=False)
    get_settings.cache_clear()
    runtime_specs._reset_unresolved_host_state()
    monkeypatch.setattr("serving.servers.auth.is_user_auth_enabled", lambda: False)
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)
    monkeypatch.setattr(app_config, "attached_store", lambda: None)
    yield
    runtime_specs._reset_unresolved_host_state()
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)
    get_settings.cache_clear()


@pytest.mark.parametrize("local_fraction", [0.0, 1.0])
def test_boot_weights_preserve_routing_manager_and_raw_catalog(local_fraction: float) -> None:
    services, _, _, rec = make_default_world()
    local = make_catalog_endpoint("local", 9101)
    remote = make_catalog_endpoint("remote", 9102)
    router = services.router
    router.register_route(MODEL_ID, [(local, 0.5), (remote, 0.5)], aliases=["alias"])
    manager = RoutingManager(router)
    manager.load_config(
        RoutingConfig(
            routing_parameter=RoutingParameter(local_fraction=local_fraction),
            local_deployment=[Deployment(endpoint=local.config.base_url, models=[MODEL_ID])],
            remote_deployment=[Deployment(endpoint=remote.config.base_url, models=[MODEL_ID])],
        )
    )
    assert manager.apply() == 1
    expected = [(local if local_fraction else remote, 1.0)]
    assert router.eligible_adapters(MODEL_ID) == expected
    original = router.routes[MODEL_ID]

    rec.seed_from_services()

    bundle = rec.live_table.resolve(MODEL_ID)
    assert bundle is not None
    assert bundle.route.adapters is not original.adapters
    assert bundle.route.raw_adapters is not original.raw_adapters
    assert bundle.route_table.eligible_adapters(MODEL_ID) == expected
    assert router.eligible_adapters("alias") == expected
    assert [w for _, w, _ in bundle.route.raw_adapters] == [0.5, 0.5]
    assert [r.yaml_weight for r in rec.catalog_seeds[MODEL_ID].routes] == [0.5, 0.5]


@pytest.mark.asyncio
async def test_startup_fence_fails_closed_until_authoritative_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services, _db, store, rec = make_default_world()
    cloud = make_catalog_endpoint("cloud", 9101)
    services.router.register_route(MODEL_ID, [(cloud, 1.0)])
    rec.seed_from_services()

    orig_read = rec.read_snapshot

    async def failing_read(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("transient db outage during cold start")

    monkeypatch.setattr(rec, "read_snapshot", failing_read)
    failed = await rec.reconcile_all(op_store=store, start_managed=False, is_cold_start=True)
    assert MODEL_ID in failed
    assert MODEL_ID in services.routing_retry_models
    assert rec.security_gate.transition_block_for(MODEL_ID) is not None

    async with completions_client(services) as client:
        fenced_resp = await client.post(CHAT_PATH, json=chat_request())
    assert (fenced_resp.status_code, cloud.chat_calls) == (503, 0)

    monkeypatch.setattr(rec, "read_snapshot", orig_read)
    published = await rec.reconcile_model(MODEL_ID)
    assert published is not None
    assert rec.security_gate.transition_block_for(MODEL_ID) is None

    async with completions_client(services) as client:
        ok_resp = await client.post(CHAT_PATH, json=chat_request())
    assert (ok_resp.status_code, cloud.chat_calls) == (200, 1)


async def _start(
    services: Any, db: InMemoryVersionedRoutingDB, store: Any, rec: Any
) -> RoutingSynchronizer:
    """Restore the stored rows and check them once, as a process does before it serves."""
    await rec.reconcile_all(op_store=store, start_managed=True, is_cold_start=True)
    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    await sync.refresh()
    return sync


def _catalog_plan(name: str, port: int) -> ControlledAdapter:
    return ControlledAdapter(
        ModelConfig(
            name=MODEL_ID,
            id=MODEL_ID,
            endpoint_id=name,
            provider="chutes",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key=KEY,
            deployment_type="provider_api",
            pricing=PRICING,
            provider_type="concurrency",
            concurrency={"limit": 4},
        )
    )


def _stored_address(route_id: str, port: int) -> dict[str, Any]:
    return {
        "model_id": MODEL_ID,
        "route_id": route_id,
        "provider": "chutes",
        "base_url": f"http://127.0.0.1:{port}/v1",
        "api_key_id": "k-cloud",
        "provider_model_id": "upstream/qwen3",
    }


def _calls(adapter: Any) -> int:
    return adapter.chat_calls + adapter.stream_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_row", ["host", "strategy"])
async def test_a_row_that_cannot_be_applied_leaves_the_model_serving_with_the_others(
    monkeypatch: pytest.MonkeyPatch, bad_row: str
) -> None:
    """The first request after a start is served, and every other stored row holds for it."""
    services, db, store, rec = make_default_world()
    strategy_key = f"model_router_strategy:{MODEL_ID}"
    del db.settings[strategy_key]
    moved = make_catalog_endpoint("moved", 9101)
    disabled = make_catalog_endpoint("disabled", 9102)
    zeroed = make_catalog_endpoint("zeroed", 9103)
    excluded = make_catalog_endpoint("excluded", 9104)
    excluded.config.provider = "excluded-cloud"
    routes = [moved, disabled, zeroed, excluded]

    if bad_row == "host":
        # A route added in Admin; its name does not resolve while the process starts.
        # Nor does the new one of a route that was moved and given a weight of zero.
        seed_cloud_candidate(db, route_id="added", base_url="http://gpu-box.invalid:9201/v1")
        parked = make_catalog_endpoint("parked", 9106)
        routes.append(parked)
        db.configs[(MODEL_ID, "parked")] = {
            **_stored_address("parked", 9302),
            "base_url": "http://gpu-box.invalid:9302/v1",
        }
        db.weights[(MODEL_ID, f"{MODEL_ID}:chutes-api")] = 0.0
        lookup = socket.getaddrinfo

        def no_gpu_box(host: str, *args: Any, **kwargs: Any) -> Any:
            if host == "gpu-box.invalid":
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            return lookup(host, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", no_gpu_box)
    else:
        # Switched to fixed in Admin; the catalog has a plan route since.
        services.model_router_registry._configs[MODEL_ID] = {"router": "routewise"}
        db.settings[strategy_key] = "fixed"
        plan = _catalog_plan("plan", 9105)
        db.route_states[(MODEL_ID, "plan")] = (True, False)
        routes.append(plan)
    services.router.register_route(MODEL_ID, [(adapter, 1.0) for adapter in routes])

    db.configs[(MODEL_ID, "moved")] = _stored_address("moved", 9301)
    db.route_states[(MODEL_ID, "disabled")] = (True, False)
    db.weights[(MODEL_ID, "zeroed")] = 0.0
    db.disabled_providers.add("excluded-cloud")
    db.visibility_overrides[MODEL_ID] = "internal"
    db.bump(MODEL_ID)
    rec.seed_from_services()

    sync = await _start(services, db, store, rec)
    try:
        async with completions_client(services, role="free") as client:
            assert (await client.post(CHAT_PATH, json=chat_request())).status_code != 200
        bundle = rec.live_table.resolve(MODEL_ID)
        assert bundle is not None
        now_at = next(ep.adapter for ep in bundle.endpoints if ep.spec.route_id == "moved")
        assert now_at.config.base_url == "http://127.0.0.1:9301/v1"
        assert _calls(now_at) == 0
        assert bundle.route_table.eligible_adapters(MODEL_ID) == [(now_at, 1.0)]

        async with completions_client(services, role="internal") as client:
            answers = [
                (await client.post(CHAT_PATH, json=chat_request())).status_code for _ in range(8)
            ]
        assert answers == [200] * 8
        assert _calls(now_at) == 8
        assert [_calls(adapter) for adapter in routes] == [0] * len(routes)

        if bad_row == "host":
            # Given its weight back, the moved route has its catalog address stand in.
            del db.weights[(MODEL_ID, f"{MODEL_ID}:chutes-api")]
            db.bump(MODEL_ID)
            await sync.refresh()
            bundle = rec.live_table.resolve(MODEL_ID)
            assert (parked, 1.0) in bundle.route_table.eligible_adapters(MODEL_ID)
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()


@pytest.mark.asyncio
async def test_a_nimbus_model_keeps_its_policy_when_its_stored_strategy_does_not_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model runs on its configured strategy, so the gate holds that one's cloud limit."""

    async def decline(*_args: Any) -> Any:
        raise EngineDeclined("declined_at_cutoff", ttft_left_ms=420.0, engine_request_id="r1")

    async def decline_stream(*_args: Any) -> Any:
        raise EngineDeclined("declined_at_cutoff", ttft_left_ms=420.0, engine_request_id="r1")
        yield

    services, db, store, rec = make_default_world()
    services.model_router_registry._configs[MODEL_ID] = {
        "router": "nimbus",
        "router_params": {
            "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0.04},
            "cloud_max_input_tokens": 1,
            "routewise": {},
        },
    }
    engine = ControlledAdapter(
        ModelConfig(
            name=MODEL_ID,
            id=MODEL_ID,
            endpoint_id="engine",
            provider="sglang",
            base_url="http://127.0.0.1:30000/v1",
            deployment_type="self_hosted",
            admission="nimbus",
            admission_lease_socket="/tmp/nimbus-start.sock",
            pricing=PRICING,
        ),
        on_chat=decline,
        on_stream=decline_stream,
    )
    plan = _catalog_plan("plan", 9101)
    services.router.register_route(MODEL_ID, [(engine, 1.0), (plan, 1.0)])
    rec.seed_from_services()

    await _start(services, db, store, rec)
    try:
        policy = rec.security_gate.policy_for(MODEL_ID)
        assert policy is not None
        assert (policy.nimbus_active, policy.cloud_max_input_tokens) == (True, 1)
        async with completions_client(services) as client:
            assert (await client.post(CHAT_PATH, json=chat_request())).status_code != 200
        # The engine was asked and declined; the prompt is over the limit for the cloud.
        assert (_calls(engine), _calls(plan)) == (1, 0)

        # Admin judges an edit by the same strategy: Nimbus keeps a cloud route.
        monkeypatch.setattr(app_config, "attached_store", lambda: FakeConfigStore(db))
        view, strategy, _snapshot = await provider_routes._committed_view(services, store, MODEL_ID)
        assert strategy == "nimbus"
        with pytest.raises(HTTPException, match="Keep at least one enabled cloud route"):
            provider_routes._ensure_not_last_usable_route(
                view,
                MODEL_ID,
                view.router.routes[MODEL_ID],
                "plan",
                "disable",
                strategy=strategy,
            )
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()


@pytest.mark.asyncio
async def test_a_failed_provider_step_at_start_holds_back_published_models_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the provider keys and switches, no model's stored policy is complete."""
    services, db, store, rec = make_default_world()
    cloud = make_catalog_endpoint("cloud", 9101)
    services.router.register_route(MODEL_ID, [(cloud, 1.0)])
    rec.seed_from_services()
    monkeypatch.setattr(
        store, "list_provider_definitions", AsyncMock(side_effect=ConnectionError("reset"))
    )

    failed = await rec.reconcile_all(op_store=store, start_managed=False, is_cold_start=True)
    assert PROVIDERS_SCOPE in failed
    assert rec.security_gate.policy_for(MODEL_ID).epoch is not None
    async with completions_client(services) as client:
        assert (await client.post(CHAT_PATH, json=chat_request())).status_code == 503
        assert cloud.chat_calls == 0

        monkeypatch.undo()
        monkeypatch.setattr(app_config, "attached_store", lambda: None)
        assert await RoutingSynchronizer(services, FakeSyncPool(db)).refresh() is True
        assert (await client.post(CHAT_PATH, json=chat_request())).status_code == 200


@pytest.mark.asyncio
async def test_admin_can_edit_a_model_whose_stored_strategy_does_not_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stale row blocks no edit, while a strategy the routes do not allow stays refused."""
    services, db, store, rec = make_default_world()
    services.model_router_registry._configs[MODEL_ID] = {"router": "routewise"}
    cloud, plan = make_catalog_endpoint("cloud", 9101), _catalog_plan("plan", 9102)
    services.router.register_route(MODEL_ID, [(cloud, 1.0), (plan, 1.0)])
    rec.seed_from_services()
    await _start(services, db, store, rec)
    services.route_state_resolver = RouteStateResolver(store)
    await services.route_state_resolver.load_all()
    monkeypatch.setattr(provider_routes, "log_admin_action", AsyncMock())
    config_store = RoutingConfigStore(store)
    monkeypatch.setattr(app_config, "attached_store", lambda: config_store)

    snapshot = await provider_routes.StrategySnapshot.read(config_store, store, MODEL_ID)
    assert snapshot.settings[f"model_router_strategy:{MODEL_ID}"] == "fixed"
    view, created = await provider_routes._strategy_view(services, store, snapshot)
    rec._discard_unused_adapters(created)
    assert {adapter for adapter, _w in view.router.routes[MODEL_ID].adapters} == {cloud, plan}

    admin = {
        "admin_id": "admin-1",
        "actor": AuditActor(type="admin", id="admin-1"),
        "services": services,
        "op_store": store,
    }
    try:
        await provider_routes.update_provider_route_state(
            f"{MODEL_ID}/plan", UpdateProviderRouteStateRequest(disabled=True), **admin
        )
        assert db.route_states[(MODEL_ID, "plan")] == (True, False)
        async with completions_client(services) as client:
            assert (await client.post(CHAT_PATH, json=chat_request())).status_code == 200
        assert (_calls(cloud), _calls(plan)) == (1, 0)

        with pytest.raises(HTTPException) as refused:
            await provider_routes.update_provider_route_strategy(
                MODEL_ID, SimpleNamespace(strategy="fixed"), **admin
            )
        assert refused.value.status_code == 422
    finally:
        for managed in list(services.managed_routers):
            await managed.stop()


@pytest.mark.asyncio
async def test_epoch_changed_during_build_discards_and_converges_next_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:v1", port=9101)
    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    assert await sync.refresh() is True
    v1_bundle = rec.live_table.resolve(MODEL_ID)
    assert v1_bundle is not None

    # Bump model and start a refresh paused before check_stamp_fresh.
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:v2", port=9102)
    db.bump(MODEL_ID)

    entered, resume = asyncio.Event(), asyncio.Event()
    orig_check = rec.check_stamp_fresh

    async def paused_check(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
        entered.set()
        await asyncio.wait_for(resume.wait(), 5)
        return await orig_check(*args, **kwargs)

    monkeypatch.setattr(rec, "check_stamp_fresh", paused_check)
    refresh_task = asyncio.create_task(sync.refresh())
    await asyncio.wait_for(entered.wait(), 3)

    # Simulate backup restore rotating epoch and replacing routes.
    db.candidates.pop((MODEL_ID, f"{MODEL_ID}:v2"), None)
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:restored", port=9103)
    db.rotate_epoch("fedcba9876543210")
    db.revisions[MODEL_ID] = 1
    resume.set()

    # The interrupted refresh sees EpochChangedError, defers the model, and keeps v1 intact.
    assert await asyncio.wait_for(refresh_task, 5) is False
    assert MODEL_ID in sync.deferred
    assert rec.live_table.resolve(MODEL_ID) is v1_bundle

    # Next refresh detects the new epoch and publishes the restored bundle.
    monkeypatch.setattr(rec, "check_stamp_fresh", orig_check)
    assert await sync.refresh() is True
    restored = rec.live_table.resolve(MODEL_ID)
    assert restored is not None
    assert restored.stamp.epoch == "fedcba9876543210"
    assert {ep.spec.route_id for ep in restored.endpoints} == {
        f"{MODEL_ID}:v1",
        f"{MODEL_ID}:restored",
    }


@pytest.mark.asyncio
async def test_nimbus_local_dns_failure_keeps_cloud_under_cap_and_marks_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    await rec.reconcile_model(MODEL_ID)

    orig_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "local-nimbus.invalid":
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return orig_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    bundle = await activate_nimbus(
        db,
        rec,
        cloud_max_input_tokens=10,
        engine_base_url="http://local-nimbus.invalid:30000/v1",
        raise_on_unresolved=False,
    )
    assert bundle.nimbus_local_pending is True
    assert MODEL_ID in services.routing_retry_models
    cloud_adapter = next(ep.adapter for ep in bundle.endpoints if ep.spec.origin != "nimbus_local")

    async with completions_client(services) as client:
        short_resp = await client.post(
            CHAT_PATH,
            json={"model": MODEL_ID, "messages": [{"role": "user", "content": "hi"}]},
        )
        big_resp = await client.post(CHAT_PATH, json=chat_request())

    assert short_resp.status_code == 200
    assert cloud_adapter.chat_calls == 1
    assert big_resp.status_code == 503
    assert cloud_adapter.chat_calls == 1


@pytest.mark.asyncio
async def test_non_nimbus_dns_failure_preserves_live_bundle_and_marks_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    healthy = await rec.reconcile_model(MODEL_ID)
    assert healthy is not None
    healthy_adapter = healthy.endpoints[0].adapter

    orig_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "broken-upstream.invalid":
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return orig_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    # Point the same route to a transiently unresolvable host and reconcile non-strict.
    seed_cloud_candidate(
        db,
        route_id=f"{MODEL_ID}:cloud-9101",
        base_url="http://broken-upstream.invalid:9101/v1",
    )
    db.bump(MODEL_ID)

    preserved = await rec.reconcile_model(MODEL_ID, raise_on_unresolved=False)
    assert preserved is not None
    assert MODEL_ID in services.routing_retry_models
    assert preserved.endpoints[0].adapter is healthy_adapter

    async with completions_client(services) as client:
        resp = await client.post(CHAT_PATH, json=chat_request())
    assert (resp.status_code, healthy_adapter.chat_calls) == (200, 1)


@pytest.mark.asyncio
async def test_disabled_local_sglang_provider_enforces_nimbus_cloud_cap() -> None:
    services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    await rec.reconcile_model(MODEL_ID)

    db.disabled_providers.add("sglang")
    db.bump(PROVIDERS_SCOPE)
    bundle = await activate_nimbus(db, rec, cloud_max_input_tokens=1)
    cloud = next(ep.adapter for ep in bundle.endpoints if ep.spec.origin != "nimbus_local")
    local = next(ep.adapter for ep in bundle.endpoints if ep.spec.origin == "nimbus_local")

    async with completions_client(services) as client:
        resp = await client.post(CHAT_PATH, json=chat_request())
    assert resp.status_code == 503
    assert cloud.chat_calls == 0
    assert local.chat_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("switched_off", "answer"), [("vllm", (200, 1)), ("local-b", (503, 0))])
async def test_a_route_labelled_apart_from_its_kind_has_a_switch_of_its_own(
    switched_off: str, answer: tuple[int, int]
) -> None:
    services, db, store, rec = make_default_world()
    box = make_catalog_endpoint("box", 9101)
    box.config.provider = "local-b"
    box.config.route_metadata = {"key_provider": "vllm", "upstream_provider": "vllm"}
    services.router.register_route(MODEL_ID, [(box, 1.0)])
    rec.seed_from_services()
    db.disabled_providers.add(switched_off)
    db.bump(PROVIDERS_SCOPE)
    await rec.reconcile_all(op_store=store, start_managed=False)

    async with completions_client(services) as client:
        response = await client.post(CHAT_PATH, json=chat_request())
    assert (response.status_code, box.chat_calls) == answer


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["conflict", "epoch"])
async def test_stale_build_and_epoch_change_preserve_revoked_key_and_newer_fence(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _services, db, store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101, api_key_id=None)
    initial = await rec.reconcile_model(MODEL_ID)
    assert initial is not None
    await dynamic_keys.reconcile_db_keys(store)
    cloud = initial.endpoints[0].adapter
    assert cloud._key_pool.size("free") == 1

    entered, resume = asyncio.Event(), asyncio.Event()
    orig_check = rec.check_stamp_fresh

    async def paused_check(*args: Any, **kwargs: Any) -> tuple[bool, bool]:
        entered.set()
        await asyncio.wait_for(resume.wait(), 5)
        return await orig_check(*args, **kwargs)

    monkeypatch.setattr(rec, "check_stamp_fresh", paused_check)
    stale_task = asyncio.create_task(rec.reconcile_model(MODEL_ID, max_retries=1))
    await asyncio.wait_for(entered.wait(), 3)

    # Concurrently revoke the key and tighten visibility to admin.
    db.keys["k-cloud"] = ("chutes", KEY, "disabled", "free")
    db.bump(PROVIDERS_SCOPE)
    db.visibility_overrides[MODEL_ID] = "admin"
    if mode == "epoch":
        db.rotate_epoch("aaaaaaaaaaaaaaaa")
    else:
        db.bump(MODEL_ID)
    await dynamic_keys.reconcile_db_keys(store)
    rec.security_gate.observe_snapshot(db.snapshot_for(MODEL_ID))
    assert cloud._key_pool.size("free") == 0
    assert rec.security_gate.transition_block_for(MODEL_ID) is not None

    resume.set()
    expected_exc = EpochChangedError if mode == "epoch" else RoutingConflictError
    with pytest.raises(expected_exc):
        await asyncio.wait_for(stale_task, 5)

    # Revoked key was NOT resurrected and the newer transition fence stays active.
    assert cloud._key_pool.size("free") == 0
    assert rec.security_gate.transition_block_for(MODEL_ID) is not None
    policy = rec.security_gate.policy_for(MODEL_ID)
    assert policy is not None and policy.required_role == "admin"


@pytest.mark.asyncio
async def test_chat_and_messages_sse_draining_and_exclusive_adapter_close() -> None:
    stream_started = asyncio.Event()
    started_count = 0
    release_streams = asyncio.Event()

    async def gated_stream(adapter: ControlledAdapter, _messages: Any, _params: Any):
        nonlocal started_count
        first = {
            "id": f"chatcmpl-{adapter.config.endpoint_id}",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": adapter.config.id,
            "choices": [{"index": 0, "delta": {"content": "hello "}, "finish_reason": None}],
        }
        yield first
        started_count += 1
        if started_count >= 2:
            stream_started.set()
        await asyncio.wait_for(release_streams.wait(), 5)
        second = {
            "id": f"chatcmpl-{adapter.config.endpoint_id}",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": adapter.config.id,
            "choices": [{"index": 0, "delta": {"content": "world"}, "finish_reason": None}],
        }
        yield second
        done = {
            "id": f"chatcmpl-{adapter.config.endpoint_id}",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": adapter.config.id,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        }
        yield done
        yield "data: [DONE]\n\n"

    created_adapters: list[ControlledAdapter] = []

    def factory(_kind: str, cfg: Any) -> ControlledAdapter:
        use_gate = "9110" in str(cfg.get("base_url") if isinstance(cfg, dict) else cfg.base_url)
        adapter = ControlledAdapter(cfg, on_stream=gated_stream if use_gate else None)
        created_adapters.append(adapter)
        return adapter

    services, db, _store, rec = make_default_world(adapter_factory=factory)
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:v10", port=9110)
    v10 = await rec.reconcile_model(MODEL_ID)
    assert v10 is not None
    v10_adapter = v10.endpoints[0].adapter

    async def read_chat_sse(client: Any) -> tuple[int, str]:
        async with client.stream(
            "POST",
            CHAT_PATH,
            json={
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
        ) as resp:
            body = (await resp.aread()).decode("utf-8")
            return resp.status_code, body

    async def read_messages_sse(client: Any) -> tuple[int, str]:
        async with client.stream(
            "POST",
            MESSAGES_PATH,
            json={
                "model": MODEL_ID,
                "max_tokens": 32,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        ) as resp:
            body = (await resp.aread()).decode("utf-8")
            return resp.status_code, body

    async with completions_client(services, include_messages=True) as client:
        chat_task = asyncio.create_task(read_chat_sse(client))
        msg_task = asyncio.create_task(read_messages_sse(client))
        await asyncio.wait_for(stream_started.wait(), 5)
        assert v10.active_leases == 2

        # Replace v10 with v11 pointing to a distinct exclusive adapter on port 9111.
        db.candidates.pop((MODEL_ID, f"{MODEL_ID}:v10"))
        seed_cloud_candidate(db, route_id=f"{MODEL_ID}:v11", port=9111)
        db.bump(MODEL_ID)
        v11 = await rec.reconcile_model(MODEL_ID)
        assert v11 is not None and v11 is not v10
        v11_adapter = v11.endpoints[0].adapter
        assert v11_adapter is not v10_adapter

        # While v10 streams are draining, v10 is retired (not drained) and NOT closed yet.
        assert v10.retired is True
        assert v10.drained is False
        assert v10.active_leases == 2
        assert v10_adapter.aclose_calls == 0

        # New traffic immediately routes to v11.
        new_resp = await client.post(CHAT_PATH, json=chat_request())
        assert new_resp.status_code == 200
        assert v11_adapter.chat_calls == 1

        # Unblock both v10 streams and verify clean completion + single close.
        release_streams.set()
        (chat_status, chat_body), (msg_status, msg_body) = await asyncio.gather(
            asyncio.wait_for(chat_task, 5),
            asyncio.wait_for(msg_task, 5),
        )

    assert chat_status == 200
    assert "hello " in chat_body and "world" in chat_body and "[DONE]" in chat_body
    assert msg_status == 200
    assert "message_stop" in msg_body and "world" in msg_body

    # Yield to allow scheduled aclose() task to run.
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert v10.active_leases == 0
    assert v10.drained is True
    assert v10_adapter.aclose_calls == 1
    assert v11_adapter.aclose_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("authorized", [False, True])
async def test_reserved_hybrid_model_keeps_application_role_exemption(
    monkeypatch: pytest.MonkeyPatch, stream: bool, authorized: bool
) -> None:
    from routing.hybrid import HybridRouter
    from serving import reserved_models
    from serving.servers.hybrid_composition import HybridFixedRouterFactory
    from serving.utils import context as req_ctx

    services, db, _store, rec = make_default_world()
    registry = services.model_router_registry
    registry._configs[MODEL_ID] = {"router": "fixed", "router_params": {"hybrid_composition": True}}
    local = f"{MODEL_ID}:local"
    registry.set_hybrid_router_factory(
        HybridFixedRouterFactory(
            registry=registry,
            health_registry=services.router.endpoint_health_registry,
            local_scope={local},
        )
    )
    seed_cloud_candidate(db, route_id=local, port=9110)
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud", port=9111)
    db.settings[f"model_required_role:{MODEL_ID}"] = "pro"
    bundle = await rec.reconcile_model(MODEL_ID)
    assert bundle is not None and isinstance(bundle.router, HybridRouter)
    monkeypatch.setattr(
        reserved_models, "reserved_models", lambda: {MODEL_ID: frozenset({"example"})}
    )
    application = "example" if authorized else "other"
    async with completions_client(services, role="free", application=application) as client:
        with req_ctx.push(**{req_ctx.USER_ROLE: "free"}):
            response = await client.post(CHAT_PATH, json=chat_request(stream=stream))

    assert response.status_code == (200 if authorized else 404), response.text
    assert sum(e.adapter.chat_calls + e.adapter.stream_calls for e in bundle.endpoints) == int(
        authorized
    )
    assert bundle.active_leases == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_text_completion_refusal_releases_published_bundle(stream: bool) -> None:
    services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:chat-only", port=9101)
    bundle = await rec.reconcile_model(MODEL_ID)
    assert bundle is not None

    async with completions_client(services) as client:
        response = await client.post(
            "/v1/completions", json={"model": MODEL_ID, "prompt": "hi", "stream": stream}
        )

    assert response.status_code == 400
    assert "does not support /v1/completions" in response.text
    assert bundle.active_leases == 0
    adapter = bundle.endpoints[0].adapter
    assert adapter.chat_calls == adapter.stream_calls == 0


@pytest.mark.asyncio
async def test_completion_only_catalog_survives_refresh_and_refuses_chat() -> None:
    services, _db, _store, rec = make_default_world()
    engine = make_catalog_endpoint("base", 9101)
    engine.registered_kind = "vllm"
    engine.config.model_type = "completion"
    services.router.register_route(MODEL_ID, [(engine, 1.0)])
    rec.seed_from_services()
    bundle = await rec.reconcile_model(MODEL_ID)
    assert bundle is not None
    async with completions_client(services, include_messages=True) as client:
        for path in (CHAT_PATH, MESSAGES_PATH):
            response = await client.post(path, json={**chat_request(), "max_tokens": 8})
            assert response.status_code == 400, response.text
            assert "v1/completions" in response.text
            assert bundle.active_leases == 0
        assert engine.chat_calls == 0
        response = await client.post("/v1/completions", json={"model": MODEL_ID, "prompt": "hi"})
        assert response.status_code == 200, response.text
        assert response.json()["object"] == "text_completion"
        assert bundle.active_leases == 0


@pytest.mark.asyncio
async def test_paused_text_batch_releases_bundle_beside_chat_route() -> None:
    from serving.batch.dispatch import dispatch_item
    from serving.config.batch_routes import BatchRouteResolver
    from serving.config.lab_machines import LabMachine, LabMachineResolver, LabMachinesDocument

    services, _db, _store, rec = make_default_world()
    chat = make_catalog_endpoint("chat", 9101)
    lab = make_catalog_endpoint("lab", 9102)
    lab.registered_kind = "vllm"
    lab.config.route_metadata = {"lab_machine": "lab-a"}
    switches = LabMachineResolver(store=None)
    switches.set_document(
        LabMachinesDocument(enabled=False, machines={"lab-a": LabMachine(enabled=True)})
    )
    services.router.batch_route_resolver = BatchRouteResolver(store=None, lab_machines=switches)
    services.router.batch_route_resolver.set_choice(MODEL_ID, "chat", True)
    services.router.register_route(MODEL_ID, [(chat, 1.0), (lab, 1.0)])
    rec.seed_from_services()
    bundle = await rec.reconcile_model(MODEL_ID)
    assert bundle is not None
    result = await dispatch_item(
        app=SimpleNamespace(state=SimpleNamespace(services=services)),
        services=services,
        user_ctx={"user_id": "owner", "role": "internal", "authenticated": True},
        body={"model": MODEL_ID, "prompt": "hi"},
        batch_id="b",
        target="completions",
        item_id=1,
        attempt=1,
    )
    assert result.paused and result.retryable, result
    assert chat.chat_calls == lab.chat_calls == 0
    assert bundle.active_leases == 0


@pytest.mark.asyncio
async def test_chat_stream_session_stream_cancellation_releases_bundle_lease() -> None:
    _services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    bundle = await rec.reconcile_model(MODEL_ID)
    assert bundle is not None
    lease = bundle.acquire_lease()
    assert bundle.active_leases == 1

    async def fake_session_stream(_chunks: Any):
        yield "data: first\n\n"
        await asyncio.sleep(60)

    session = SimpleNamespace(stream=fake_session_stream)
    chat_stream = ChatStream(
        session=session,  # type: ignore[arg-type]
        adapter_chunks=None,
        buffered=True,
        request_id="req-cancel",
        model=MODEL_ID,
        request_headers={},
        provider_header=None,
        bundle_lease=lease,
    )

    gen = chat_stream.session_stream()
    first = await gen.__anext__()
    assert first == "data: first\n\n"
    assert bundle.active_leases == 1
    await gen.aclose()
    assert bundle.active_leases == 0


@pytest.mark.asyncio
async def test_routewise_losing_hedge_leg_releases_forked_lease() -> None:
    primary_allow_close = asyncio.Event()
    primary_closing = asyncio.Event()
    primary_released = False

    async def slow_primary_stream(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        try:
            await asyncio.sleep(60)
            yield "data: [DONE]\n\n"
        finally:
            primary_closing.set()
            await asyncio.wait_for(primary_allow_close.wait(), 5)

    async def fast_backup_stream(_adapter: ControlledAdapter, _messages: Any, _params: Any):
        chunk = {
            "id": "chatcmpl-backup",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL_ID,
            "choices": [{"index": 0, "delta": {"content": "backup-won"}, "finish_reason": None}],
        }
        yield chunk
        yield "data: [DONE]\n\n"

    _services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:v1", port=9101)
    bundle = await rec.reconcile_model(MODEL_ID)
    assert bundle is not None

    primary = make_catalog_endpoint("primary", 9120)
    primary._on_stream = slow_primary_stream
    backup = make_catalog_endpoint("backup", 9121)
    backup._on_stream = fast_backup_stream

    def release_primary() -> None:
        nonlocal primary_released
        primary_released = True

    hedged = HedgedAdapter(
        primary=primary,
        backup=backup,
        hedge_threshold_sec=0.01,
        event_sink=EndpointHealthRegistry(),
        primary_release_handoff=lambda: release_primary,
        fork_bundle_lease=bundle.try_fork_inflight_lease,
    )

    main_lease = bundle.acquire_lease()
    chunks = [
        item async for item in hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]
    assert hedged.backup_won is True
    assert any(
        choice["delta"].get("content") == "backup-won"
        for chunk in chunks
        if isinstance(chunk, dict)
        for choice in chunk["choices"]
    )

    # Retire the bundle and release the caller's main lease while primary cleanup is still closing.
    bundle.mark_retired()
    main_lease.release()
    await asyncio.wait_for(primary_closing.wait(), 3)
    assert bundle.active_leases == 1
    assert bundle.drained is False

    # Allow losing primary generator to finish closing -> forked lease releases and bundle drains.
    primary_allow_close.set()
    if hedged._stream_primary_cleanup_task is not None:
        await asyncio.wait_for(hedged._stream_primary_cleanup_task, 5)
    assert primary_released is True
    assert bundle.active_leases == 0
    assert bundle.drained is True


@pytest.mark.asyncio
async def test_same_model_cross_version_inflight_counters_stay_continuous() -> None:
    services, db, _store, rec = make_default_world()
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "routewise"
    seed_cloud_candidate(
        db,
        route_id=f"{MODEL_ID}:conc-1",
        port=9131,
        route_type="concurrency",
        concurrency_limit=2,
    )
    db.bump(MODEL_ID)
    v10 = await rec.reconcile_model(MODEL_ID, start_managed=False)
    assert v10 is not None and isinstance(v10.router, RouteWiseRouter)

    # Take an in-flight concurrency reservation on v10 and a prefill-load lease on shared router.
    v10_state = v10.router.runtime_state
    assert len(v10_state.concurrency_pools) == 1
    pool_id, pool = next(iter(v10_state.concurrency_pools.items()))
    assert pool.try_acquire() is True
    assert pool.active == 1
    prefill_lease = services.router.prefill_load.acquire(f"{MODEL_ID}:conc-1", 512)
    try:
        # Publish v11 adding a second candidate -> runtime_state and prefill_load stay continuous.
        seed_cloud_candidate(
            db,
            route_id=f"{MODEL_ID}:ondemand-2",
            port=9132,
            route_type="on_demand",
        )
        db.bump(MODEL_ID)
        v11 = await rec.reconcile_model(MODEL_ID, start_managed=False)
        assert v11 is not None and isinstance(v11.router, RouteWiseRouter)
        assert v11.router is not v10.router
        assert v11.router.runtime_state is v10_state
        assert v11.router.runtime_state.concurrency_pools[pool_id] is pool
        assert v11.router.runtime_state.concurrency_pools[pool_id].active == 1
        assert services.router.prefill_load.backlog(f"{MODEL_ID}:conc-1") == 512
    finally:
        pool.release()
        services.router.prefill_load.release(prefill_lease)
    assert pool.active == 0
    assert services.router.prefill_load.backlog(f"{MODEL_ID}:conc-1") == 0

    # Fixed bundle swaps also preserve shared PrefillLoadTracker across versions.
    db.settings[f"model_router_strategy:{MODEL_ID}"] = "fixed"
    db.bump(MODEL_ID)
    fixed_v1 = await rec.reconcile_model(MODEL_ID, start_managed=False)
    assert fixed_v1 is not None
    fixed_lease = fixed_v1.router.prefill_load.acquire(f"{MODEL_ID}:ondemand-2", 256)
    try:
        db.weights[(MODEL_ID, f"{MODEL_ID}:ondemand-2")] = 3.0
        db.bump(MODEL_ID)
        fixed_v2 = await rec.reconcile_model(MODEL_ID, start_managed=False)
        assert fixed_v2 is not None and fixed_v2 is not fixed_v1
        assert fixed_v2.router.prefill_load is fixed_v1.router.prefill_load
        assert fixed_v2.router.prefill_load.backlog(f"{MODEL_ID}:ondemand-2") == 256
    finally:
        fixed_v1.router.prefill_load.release(fixed_lease)
    assert services.router.prefill_load.backlog(f"{MODEL_ID}:ondemand-2") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [20, 2], ids=["raised", "lowered"])
async def test_a_replaced_boot_router_does_not_restore_its_concurrency_limit(limit: int) -> None:
    """A refresh for another model reaches the boot router, which no longer owns the pools."""
    services, db, store, rec = make_default_world()
    db.settings.clear()
    registry = services.model_router_registry
    registry._configs[MODEL_ID] = {"router": "routewise"}
    plan = _catalog_plan("plan", 9102)
    # A named pool keeps its id when the route is edited in Admin.
    plan.config.concurrency_pool = "shared-plan"
    services.router.register_route(
        MODEL_ID, [(make_catalog_endpoint("api", 9101), 1.0), (plan, 1.0)]
    )
    services.router.register_route(
        "other", [(make_catalog_endpoint("other-a", 9201, model_id="other"), 1.0)]
    )
    boot_router = registry.get_router(MODEL_ID)
    services.weight_override_resolver = WeightOverrideResolver(store)
    services.router.weight_override_resolver = services.weight_override_resolver
    rec.seed_from_services()
    sync = await _start(services, db, store, rec)

    db.configs[(MODEL_ID, "plan")] = {
        **_stored_address("plan", 9102),
        "route_type": "concurrency",
        "quota_limit": None,
        "concurrency_limit": limit,
        "weight": 1.0,
    }
    db.bump(MODEL_ID)
    await sync.refresh()

    live_router = rec.live_table.resolve(MODEL_ID).router
    assert live_router is not boot_router
    assert live_router.runtime_state is boot_router.runtime_state
    (pool_id,) = live_router.concurrency_pools
    assert pool_id in boot_router.concurrency_pools
    pool = live_router._resolve_concurrency_pool(pool_id)
    assert pool.limit == limit

    db.weights[("other", "other-a")] = 0.3
    db.bump("other")
    await sync.refresh()

    assert rec.live_table.resolve(MODEL_ID).router is live_router
    assert live_router._resolve_concurrency_pool(pool_id) is pool
    assert pool.limit == limit
    await rec.live_table.await_drain_tasks()


@pytest.mark.asyncio
async def test_p2_8_routing_retry_models_retried_without_db_revision_bump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services, db, _store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    assert await sync.refresh() is True

    reconciled: list[str] = []
    orig_reconcile = rec.reconcile_model

    async def spy_reconcile(model_id: str, **kwargs: Any) -> Any:
        reconciled.append(model_id)
        return await orig_reconcile(model_id, **kwargs)

    monkeypatch.setattr(rec, "reconcile_model", spy_reconcile)
    # Mark model for retry without advancing any DB revision.
    services.routing_retry_models.add(MODEL_ID)
    assert await sync.refresh() is True
    assert MODEL_ID in reconciled
    assert MODEL_ID not in services.routing_retry_models


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent_bump", [True, False])
async def test_p2_9_update_provider_route_state_tx_compensation_owned_revision(
    monkeypatch: pytest.MonkeyPatch,
    concurrent_bump: bool,
) -> None:
    services, db, store, rec = make_default_world()
    r1 = f"{MODEL_ID}:r1"
    r2 = f"{MODEL_ID}:r2"
    seed_cloud_candidate(db, route_id=r1, port=9101)
    seed_cloud_candidate(db, route_id=r2, port=9102)
    await rec.reconcile_model(MODEL_ID)
    services.route_state_resolver = RouteStateResolver(store)
    await services.route_state_resolver.load_all()

    class _TxConn:
        async def fetchrow(self, _sql: str, _src: str) -> dict[str, Any]:
            return {"epoch": db.epoch, "revision": db.revision, "contracts": {}}

        async def fetchval(self, _sql: str, mid: str) -> int | None:
            return db.revisions.get(mid)

        async def execute(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    class _FakeTx:
        @asynccontextmanager
        async def connection(self):
            yield _TxConn()

    class _FakeConfigStore:
        @asynccontextmanager
        async def transaction(self):
            yield _FakeTx()

        @asynccontextmanager
        async def connection(self):
            yield _TxConn()

    config_store = _FakeConfigStore()
    monkeypatch.setattr(app_config, "attached_store", lambda: config_store)
    monkeypatch.setattr(provider_routes, "log_admin_action", AsyncMock())

    # Simulate enabling r1 from initially disabled state (skips StrategySnapshot read,
    # uses tx compensation branch with owned revision check).
    db.route_states[(MODEL_ID, r1)] = (True, False)
    services.route_state_resolver.set_state(MODEL_ID, r1, RouteState(disabled=True))
    await rec.reconcile_model(MODEL_ID)

    async def failing_reconcile(*_args: Any, **_kwargs: Any) -> None:
        if concurrent_bump:
            # Another writer committed a newer state on this model before rollback runs.
            db.route_states[(MODEL_ID, r1)] = (False, True)
            db.bump(MODEL_ID)
        raise RuntimeError("injected post-commit reconcile failure")

    from fastapi import HTTPException

    monkeypatch.setattr(provider_routes, "_reconcile_model_via_runtime", failing_reconcile)

    with pytest.raises(HTTPException) as exc_info:
        await provider_routes.update_provider_route_state(
            f"{MODEL_ID}/{r1}",
            UpdateProviderRouteStateRequest(disabled=False),
            admin_id="admin-1",
            actor=AuditActor(type="admin", id="admin-1"),
            services=services,
            op_store=store,
        )

    assert exc_info.value.status_code == 503
    assert "Configuration was saved" in exc_info.value.detail
    assert "injected post-commit reconcile failure" in exc_info.value.detail
    provider_routes.log_admin_action.assert_awaited_once()
    assert provider_routes.log_admin_action.await_args.kwargs["action"] == (
        "routing.provider_routes.enable"
    )
    assert provider_routes.log_admin_action.await_args.kwargs["details"]["refresh_pending"] is True
    assert MODEL_ID in services.routing_retry_models
    if concurrent_bump:
        # Post-commit refresh failure never rolls back or clobbers a newer concurrent DB commit.
        assert db.route_states[(MODEL_ID, r1)] == (False, True)
    else:
        # Committed DB state (enabled -> default absent row) is durable and converges on retry.
        assert (MODEL_ID, r1) not in db.route_states

    monkeypatch.undo()
    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    assert await sync.refresh() is True
    assert MODEL_ID not in services.routing_retry_models
    expected_removed = concurrent_bump
    assert services.route_state_resolver.get(MODEL_ID, r1).disabled is False
    assert services.route_state_resolver.get(MODEL_ID, r1).removed is expected_removed


@pytest.mark.asyncio
async def test_p2_10_draining_bundle_unregisters_removed_provider_from_dynamic_keys() -> None:
    services, db, _store, rec = make_default_world()
    custom_provider = "ephemeral-gpu"
    defn = SimpleNamespace(
        provider=custom_provider,
        display_name="Ephemeral GPU",
        adapter_kind="openai_compat",
        default_base_url="http://127.0.0.1:9199/v1",
        status="active",
        serves_without_key=False,
    )
    db.provider_definitions[custom_provider] = defn
    db.keys["k-ephemeral"] = (custom_provider, "sk-ephemeral-1234567890", "active", "free")
    provider_registry.register_provider_definition(
        RuntimeProviderDefinition(
            provider=custom_provider,
            display_name="Ephemeral GPU",
            adapter_kind="openai_compat",
            default_base_url="http://127.0.0.1:9199/v1",
        )
    )
    seed_cloud_candidate(
        db,
        route_id=f"{MODEL_ID}:ephemeral-9199",
        port=9199,
        provider=custom_provider,
        api_key_id=None,
    )
    db.bump(PROVIDERS_SCOPE)
    db.bump(MODEL_ID)

    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    assert await sync.refresh() is True
    assert custom_provider in dynamic_keys.get_known_providers()

    v1 = rec.live_table.resolve(MODEL_ID)
    assert v1 is not None
    # Hold an active lease on v1 while the provider & route are removed.
    inflight_lease = v1.acquire_lease()

    db.candidates.pop((MODEL_ID, f"{MODEL_ID}:ephemeral-9199"))
    db.provider_definitions.pop(custom_provider)
    db.keys.pop("k-ephemeral")
    db.bump(PROVIDERS_SCOPE)
    db.bump(MODEL_ID)

    assert await sync.refresh() is True
    # While v1 is still draining, the removed provider stays known and queued in undefined_providers.
    assert v1.retired is True
    assert v1.drained is False
    assert custom_provider in sync.undefined_providers
    assert custom_provider in dynamic_keys.get_known_providers()

    # Releasing the last in-flight lease triggers _on_bundle_drained -> on_adapter_unregistered,
    # automatically unregistering the removed provider from dynamic_keys and undefined_providers.
    inflight_lease.release()
    assert v1.drained is True
    assert custom_provider not in dynamic_keys.get_known_providers()
    assert custom_provider not in sync.undefined_providers


@pytest.mark.asyncio
async def test_pr3_preflight_failure_performs_zero_db_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 invariant: preflight refusal fails before any DB write and leaves live state intact."""
    from fastapi import HTTPException

    from routing.routewise.envelope import EnvelopeNotCalibratedError

    services, db, store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:r1", port=9101)
    await rec.reconcile_model(MODEL_ID)
    before_bundle = rec.live_table.resolve(MODEL_ID)
    before_rev = db.revisions.get(MODEL_ID, 0)
    monkeypatch.setattr(provider_routes, "log_admin_action", AsyncMock())
    config_store = RoutingConfigStore(store)
    monkeypatch.setattr(app_config, "attached_store", lambda: config_store)

    def fail_calibration(_self: Any) -> None:
        raise EnvelopeNotCalibratedError("envelope not calibrated")

    monkeypatch.setattr(RouteWiseRouter, "_validate_envelope_calibration", fail_calibration)

    with pytest.raises(HTTPException) as exc_info:
        await provider_routes.update_provider_route_strategy(
            MODEL_ID,
            SimpleNamespace(strategy="routewise"),
            admin_id="admin-1",
            actor=AuditActor(type="admin", id="admin-1"),
            services=services,
            op_store=store,
        )

    assert exc_info.value.status_code == 409
    assert db.settings[f"model_router_strategy:{MODEL_ID}"] == "fixed"
    assert db.revisions.get(MODEL_ID, 0) == before_rev
    assert rec.live_table.resolve(MODEL_ID) is before_bundle


@pytest.mark.asyncio
async def test_pr3_stale_write_rejected_with_409_and_zero_db_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 invariant: stale optimistic lock fails with HTTP 409 and performs zero DB writes."""
    from fastapi import HTTPException

    from serving.servers.routers.admin.strategy_snapshot import StrategySnapshot

    services, db, store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:r1", port=9101)
    await rec.reconcile_model(MODEL_ID)
    before_bundle = rec.live_table.resolve(MODEL_ID)
    monkeypatch.setattr(provider_routes, "log_admin_action", AsyncMock())
    monkeypatch.setattr(RouteWiseRouter, "_validate_envelope_calibration", lambda _self: None)

    class _TxConn:
        @asynccontextmanager
        async def transaction(self, **_kwargs: Any):
            yield

        async def fetchrow(self, _sql: str, _src: str) -> dict[str, Any]:
            return {"epoch": db.epoch, "revision": db.revision, "contracts": {}}

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            if "FROM site_settings" in sql:
                wanted = set(args[0]) if args else set()
                return [
                    {"key": k, "value": v, "updated_by": "test", "updated_at": None}
                    for k, v in db.settings.items()
                    if k in wanted
                ]
            return [{"model_id": k, "revision": v} for k, v in db.revisions.items()]

        async def fetchval(self, _sql: str, mid: str) -> int | None:
            return db.revisions.get(mid)

        async def execute(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    class _FakeTx:
        @asynccontextmanager
        async def connection(self):
            yield _TxConn()

        async def fetch_setting(self, key: str) -> str | None:
            return db.settings.get(key)

    class _FakeConfigStore:
        @asynccontextmanager
        async def transaction(self):
            yield _FakeTx()

        @asynccontextmanager
        async def connection(self):
            yield _TxConn()

    store.on_connection = lambda _conn: store
    config_store = _FakeConfigStore()
    monkeypatch.setattr(app_config, "attached_store", lambda: config_store)

    orig_read = StrategySnapshot.read

    @classmethod  # type: ignore[misc]
    async def read_then_concurrent_bump(cls, cfg_store: Any, op_st: Any, mid: str) -> Any:
        snap = await orig_read.__func__(cls, cfg_store, op_st, mid)
        # Concurrent admin commits after our snapshot read, advancing the model revision.
        db.settings[f"model_router_strategy:{MODEL_ID}"] = "fixed"
        db.bump(MODEL_ID)
        return snap

    monkeypatch.setattr(StrategySnapshot, "read", read_then_concurrent_bump)
    set_setting_spy = AsyncMock()
    monkeypatch.setattr(store, "set_setting", set_setting_spy, raising=False)

    with pytest.raises(HTTPException) as exc_info:
        await provider_routes.update_provider_route_strategy(
            MODEL_ID,
            SimpleNamespace(strategy="routewise"),
            admin_id="admin-1",
            actor=AuditActor(type="admin", id="admin-1"),
            services=services,
            op_store=store,
        )

    assert exc_info.value.status_code == 409
    set_setting_spy.assert_not_awaited()
    assert db.settings[f"model_router_strategy:{MODEL_ID}"] == "fixed"
    assert rec.live_table.resolve(MODEL_ID) is before_bundle


@pytest.mark.asyncio
async def test_pr3_post_commit_refresh_failure_queues_retry_and_converges_without_clobbering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR 3 invariant: post-commit refresh failure preserves DB & live state and converges cleanly."""
    services, db, store, rec = make_default_world()
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:r1", port=9101)
    await rec.reconcile_model(MODEL_ID)
    before_bundle = rec.live_table.resolve(MODEL_ID)
    assert before_bundle is not None
    assert before_bundle.strategy == "fixed"
    monkeypatch.setattr(provider_routes, "log_admin_action", AsyncMock())
    monkeypatch.setattr(RouteWiseRouter, "_validate_envelope_calibration", lambda _self: None)

    async def fake_set_setting(key: str, value: str, _vtype: str, _updated_by: str) -> None:
        db.settings[key] = value
        db.bump(MODEL_ID)

    monkeypatch.setattr(store, "set_setting", fake_set_setting, raising=False)
    config_store = RoutingConfigStore(store)
    monkeypatch.setattr(app_config, "attached_store", lambda: config_store)

    async def fail_reconcile(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("transient post-commit refresh failure")

    from fastapi import HTTPException

    monkeypatch.setattr(rec, "reconcile_model_locked", fail_reconcile)

    with pytest.raises(HTTPException) as exc_info:
        await provider_routes.update_provider_route_strategy(
            MODEL_ID,
            SimpleNamespace(strategy="routewise"),
            admin_id="admin-1",
            actor=AuditActor(type="admin", id="admin-1"),
            services=services,
            op_store=store,
        )

    assert exc_info.value.status_code == 503
    assert "Configuration was saved" in exc_info.value.detail
    assert "transient post-commit refresh failure" in exc_info.value.detail
    provider_routes.log_admin_action.assert_awaited_once()
    assert provider_routes.log_admin_action.await_args.kwargs["action"] == (
        "routing.provider_routes.strategy.update"
    )
    assert provider_routes.log_admin_action.await_args.kwargs["details"]["refresh_pending"] is True

    # DB retains committed strategy; live table stays on prior bundle; model queued for retry.
    assert db.settings[f"model_router_strategy:{MODEL_ID}"] == "routewise"
    assert rec.live_table.resolve(MODEL_ID) is before_bundle
    assert MODEL_ID in services.routing_retry_models

    # Restore reconciler and run RoutingSynchronizer: live state converges to committed DB state.
    monkeypatch.undo()
    monkeypatch.setattr(RouteWiseRouter, "_validate_envelope_calibration", lambda _self: None)
    sync = RoutingSynchronizer(services, FakeSyncPool(db))
    assert await sync.refresh() is True
    assert MODEL_ID not in services.routing_retry_models
    converged = rec.live_table.resolve(MODEL_ID)
    assert converged is not None
    assert converged.strategy == "routewise"
