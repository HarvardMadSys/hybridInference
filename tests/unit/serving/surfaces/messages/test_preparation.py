"""Unit tests for ``serving.surfaces.messages.models`` and ``preparation``."""

from __future__ import annotations

import ast
import dataclasses
import pathlib
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from routing.endpoints import endpoint_id_for_adapter, route_id_for_adapter
from routing.routers import FixedRouter
from serving.adapters import OpenAICompatAdapter
from serving.adapters.base import ModelConfig
from serving.adapters.reasoning_effort import ResolvedReasoning
from serving.config import app_config
from serving.config.batch_routes import BatchRouteResolver
from serving.protocols.reasoning import parse_reasoning
from serving.routing_runtime.bundle import LiveRoutingTable, PublishedModelBundle
from serving.routing_runtime.checkout import BoundRequestExecution, checkout_model
from serving.routing_runtime.reasoning import compile_policy
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.specs import CompiledEndpoint, EndpointSpec
from serving.servers.routers.anthropic_messages import (
    MessagesConstraints,
    MessagesResponse,
    MessagesServices,
    execute_messages,
)
from serving.surfaces.context import (
    ClientOrigin,
    ExecutionContext,
    UntrackedAdmission,
    origin_headers,
)
from serving.surfaces.messages import models as models_mod, preparation as prep_mod
from serving.surfaces.messages.models import PreparedMessagesRequest, snapshot_locked_body
from serving.surfaces.messages.preparation import (
    _extract_forwarded_headers,
    _is_reasoning_model,
    _is_tool_safety_check,
    _maybe_reroute_small_reasoning_call,
    _pick_adapter_for_role,
    _prompt_tokens,
    _resolve,
    may_reroute_small_call,
    prefill_inputs,
    prepare_messages_request,
)
from serving.utils.request_ip import ClientIpInfo


def _make_adapter(
    model_id: str = "reasoner-1",
    *,
    provider: str = "openai_compat",
    endpoint_id: str | None = None,
    supported_params: list[str] | None = None,
    native_format: str = "openai",
    has_capacity: bool = True,
    strict_reasoning: bool = False,
    reasoning_effort_map: dict[str, str] | None = None,
    default_reasoning_effort: str | None = None,
) -> Any:
    cfg = ModelConfig(
        id=model_id,
        name=model_id,
        provider=provider,
        endpoint_id=endpoint_id or f"{model_id}:{provider}",
        base_url=f"https://{provider}.example.test/v1",
        api_key="sk-test",
        chat_path="/chat/completions",
        max_output_length=4096,
        supported_params=supported_params or ["temperature", "max_tokens", "stream"],
        pricing={"prompt": "1.0", "completion": "2.0"},
        strict_reasoning=strict_reasoning,
        reasoning_effort_map=reasoning_effort_map,
        default_reasoning_effort=default_reasoning_effort,
    )
    adapter = OpenAICompatAdapter(cfg)
    adapter.native_format = native_format  # type: ignore[misc]
    adapter.has_capacity_for_role = lambda _role: has_capacity  # type: ignore[method-assign]
    return adapter


def _origin(headers: dict[str, str] | None = None) -> ClientOrigin:
    raw = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    ip = ClientIpInfo(
        client_ip="127.0.0.1",
        peer_ip="127.0.0.1",
        source="peer",
        x_forwarded_for=None,
        x_real_ip=None,
        trusted_proxy_headers=False,
        resolved=True,
    )
    return ClientOrigin(
        resolve_ip=lambda: ip,
        user_agent=None,
        referer=None,
        route_path="/v1/messages",
        authorization_header=False,
        headers=origin_headers(raw),
    )


def _publish_bundle_to_table(
    live_table: LiveRoutingTable,
    shared_router: FixedRouter,
    *,
    model_id: str,
    adapters: list[tuple[Any, float]],
    revision: int = 1,
) -> PublishedModelBundle:
    route_table = FixedRouter(
        health_registry=shared_router.endpoint_health_registry,
        dispatch_gate=live_table.security_gate,
    )
    route_table.register_route(model_id, list(adapters))
    route = route_table.routes[model_id]
    compiled = tuple(
        CompiledEndpoint(
            spec=EndpointSpec(
                model_id=model_id,
                route_id=adapter.config.endpoint_id or f"{model_id}:ep{idx}",
                endpoint_id=adapter.config.endpoint_id or f"{model_id}:ep{idx}",
                origin="db",
                model_type="chat",
                route_type="on_demand",
                upstream_provider=adapter.config.provider,
                adapter_kind="openai_compat",
                key_provider="",
                base_url=adapter.config.base_url or "https://example.test/v1",
                provider_model_id=adapter.config.provider_model_id or model_id,
                weight=float(weight),
                deployment_type="provider_api",
            ),
            fingerprint=f"fp-{model_id}-{revision}-{idx}",
            adapter=adapter,
        )
        for idx, (adapter, weight) in enumerate(adapters)
    )
    bundle = PublishedModelBundle(
        model_id=model_id,
        model_type="chat",
        origin="catalog",
        aliases=(),
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(epoch="ep-test", model_revision=revision, provider_revision=1),
        endpoints=compiled,
        route=route,
        route_table=route_table,
        router=route_table,
    )
    live_table.publish(bundle)
    return bundle


@dataclass
class _TrackingAdmission(UntrackedAdmission):
    retargeted: list[str] = field(default_factory=list)

    def retarget(self, canonical_model_id: str) -> None:
        self.retargeted.append(canonical_model_id)


def test_preparation_and_models_have_zero_nested_closures_and_no_reverse_reflection() -> None:
    """Every function/method in models.py & preparation.py has zero co_freevars and zero sys.modules hooks."""
    for mod in (models_mod, prep_mod):
        source = pathlib.Path(mod.__file__).read_text(encoding="utf-8")
        assert "sys.modules" not in source
        assert "host_module" not in source
        compile_obj = compile(source, mod.__file__, "exec")
        stack = [compile_obj]
        while stack:
            code = stack.pop()
            if code.co_name != "<genexpr>":
                assert code.co_freevars == (), (
                    f"{mod.__name__}:{code.co_name} captures {code.co_freevars}"
                )
            for const in code.co_consts:
                if hasattr(const, "co_freevars"):
                    stack.append(const)

    for mod in (models_mod, prep_mod):
        tree = ast.parse(pathlib.Path(mod.__file__).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                nested = [
                    child.name
                    for child in ast.walk(node)
                    if child is not node
                    and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
                assert not nested, f"nested function(s) in {mod.__name__}.{node.name}: {nested}"


def test_snapshot_locked_body_restores_or_removes_injected_reasoning_effort() -> None:
    """snapshot_locked_body restores original reasoning_effort or pops an injected one."""
    resolved = ResolvedReasoning(level="high", bindings={})
    injected_body: dict[str, Any] = {
        "model": "reasoner-1",
        "max_tokens": 128,
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "high",
    }
    snap_without = snapshot_locked_body(
        injected_body,
        resolved,
        had_reasoning_effort=False,
        orig_reasoning_effort=None,
    )
    assert snap_without is not None
    assert "reasoning_effort" not in snap_without
    assert injected_body["reasoning_effort"] == "high"

    snap_with = snapshot_locked_body(
        injected_body,
        resolved,
        had_reasoning_effort=True,
        orig_reasoning_effort="medium",
    )
    assert snap_with is not None
    assert snap_with["reasoning_effort"] == "medium"

    assert (
        snapshot_locked_body(
            injected_body,
            resolved,
            had_reasoning_effort=False,
            orig_reasoning_effort=None,
            copy_body=lambda _b: None,
        )
        is None
    )


def test_prefill_inputs_and_prompt_tokens_respect_native_vs_openai_format() -> None:
    """Size the schema in the same wire format before and after OpenAI translation."""
    body: dict[str, Any] = {
        "system": "System instructions.",
        "messages": [{"role": "user", "content": "Hello"}],
        "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
        "output_config": {
            "format": {
                "type": "json_schema",
                "schema": {"type": "object", "properties": {"answer": {"type": "string"}}},
            }
        },
    }
    msgs, tools = prefill_inputs(body)
    assert msgs[0] == {"role": "system", "content": "System instructions."}
    assert len(msgs) == 2
    assert tools == body["tools"]

    oai_adapter = _make_adapter(native_format="openai")
    native_adapter = _make_adapter(native_format="anthropic")
    from routing.prefill_load import estimate_prefill_tokens

    fmt = body["output_config"]["format"]
    translated = {
        "type": "json_schema",
        "json_schema": {
            "name": "response",
            "strict": True,
            "schema": fmt["schema"],
        },
    }
    assert _prompt_tokens(body, native_adapter) == estimate_prefill_tokens(
        msgs, tools=tools, response_format=fmt
    )
    expected = estimate_prefill_tokens(msgs, tools=tools, response_format=translated)
    assert _prompt_tokens(body, oai_adapter) == expected
    del body["output_config"]
    body["response_format"] = translated
    assert _prompt_tokens(body, oai_adapter) == expected


def test_pick_adapter_for_role_and_header_forwarding_and_safety_checks() -> None:
    """Key-tier capacity preference, header allowlist, and Claude Code safety check detection."""
    capped = _make_adapter("m", provider="p1", has_capacity=False)
    open_adp = _make_adapter("m", provider="p2", has_capacity=True)
    assert _pick_adapter_for_role([(capped, 1.0), (open_adp, 1.0)], "free")[0] is open_adp
    assert _pick_adapter_for_role([(capped, 1.0)], "free")[0] is capped

    headers = {
        "anthropic-beta": "interleaved-thinking-2025-05-14",
        "x-api-key": "secret",
        "authorization": "Bearer secret",
    }
    assert _extract_forwarded_headers(headers) == {
        "anthropic-beta": "interleaved-thinking-2025-05-14"
    }

    assert _is_reasoning_model(_make_adapter(supported_params=["thinking", "max_tokens"]))
    assert not _is_reasoning_model(_make_adapter(supported_params=["max_tokens"]))
    assert _is_tool_safety_check(
        {
            "messages": [
                {
                    "role": "user",
                    "content": "Review the SPECIFIC action under review carefully.",
                }
            ]
        }
    )
    assert not _is_tool_safety_check({"messages": [{"role": "user", "content": "Write tests"}]})
    assert not _is_tool_safety_check(
        {"system": [{"type": "image", "text": 99}], "messages": [{"role": "user", "content": "hi"}]}
    )


def test_modality_filtering_and_empty_reroute_config_fallback(monkeypatch) -> None:
    """_pick_dispatch_adapter filters modalities and _load_small_call_reroute tolerates empty env."""
    monkeypatch.setenv("SMALL_MAXTOK_REASONING_THRESHOLD", "")
    monkeypatch.setenv("SMALL_MAXTOK_REASONING_FLOOR", "not-an-int")
    app_config.reset_state()
    prep_mod._load_small_call_reroute()
    assert prep_mod._SMALL_MAXTOK_THRESHOLD == 64
    assert prep_mod._SMALL_MAXTOK_FLOOR == 512

    text_only = _make_adapter("media-m", provider="p1")
    text_only.config.input_modalities = ["text"]
    table = FixedRouter()
    table.register_route("media-m", [(text_only, 1.0)])
    with pytest.raises(HTTPException) as exc_info:
        prep_mod._pick_dispatch_adapter(
            "media-m", "media-m", table, "pro", modalities=frozenset({"image"})
        )
    assert exc_info.value.status_code == 400
    assert "image" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_resolve_and_small_call_reroute_and_prepare_messages_request(monkeypatch) -> None:
    """prepare_messages_request produces a frozen PreparedMessagesRequest and reroutes small calls."""
    reasoner = _make_adapter(
        "reasoner-1",
        provider="reasoner",
        supported_params=["temperature", "max_tokens", "thinking"],
    )
    fast = _make_adapter(
        "fast-1", provider="sglang", supported_params=["temperature", "max_tokens"]
    )
    table = FixedRouter()
    table.register_route("reasoner-1", [(reasoner, 1.0)])
    table.register_route("fast-1", [(fast, 1.0)])

    async def _enabled() -> bool:
        return True

    monkeypatch.setattr(prep_mod, "_SMALL_MAXTOK_REROUTE_TARGET", "fast-1")
    monkeypatch.setattr(prep_mod, "_SMALL_MAXTOK_THRESHOLD", 64)
    monkeypatch.setattr(prep_mod, "_SMALL_MAXTOK_FLOOR", 512)
    monkeypatch.setattr(prep_mod, "_reroute_enabled", _enabled)

    route = table.routes["reasoner-1"]
    small_body: dict[str, Any] = {
        "model": "reasoner-1",
        "max_tokens": 32,
        "temperature": 0.2,
        "messages": [{"role": "user", "content": "Generate a short title"}],
        "metadata": {"user_id": "user_abc_account__session_11111111-2222-3333-4444-555555555555"},
    }
    assert await may_reroute_small_call("reasoner-1", route, small_body) is True
    explicit_body = {**small_body, "thinking": {"type": "enabled", "budget_tokens": 16}}
    assert await may_reroute_small_call("reasoner-1", route, explicit_body) is False

    canon, resolved_route, resolved_adp = await _resolve(
        "reasoner-1", table, {"role": "pro"}, for_dispatch=False
    )
    assert (canon, resolved_route, resolved_adp) == ("reasoner-1", route, reasoner)
    with pytest.raises(HTTPException) as missing_exc:
        await _resolve("unknown-model", table, {"role": "pro"})
    assert missing_exc.value.status_code == 404

    probe_body = dict(small_body)
    new_canon, _new_route, new_adp = await _maybe_reroute_small_reasoning_call(
        "reasoner-1", route, reasoner, probe_body, table, {"role": "pro"}, None, "req_test"
    )
    assert (new_canon, new_adp) == ("fast-1", fast)
    assert probe_body["max_tokens"] == 512

    admission = _TrackingAdmission()
    ctx = ExecutionContext(
        user_ctx={"authenticated": True, "user_id": "u1", "role": "pro"},
        origin=_origin({"anthropic-beta": "token-efficient-tools-2025-02-19"}),
        admission=admission,
        batch=None,
        timeout_probe=None,
    )
    services = SimpleNamespace(
        router=table,
        visibility=None,
        app_services=None,
        dispatch=None,
    )
    constraints = SimpleNamespace(
        adapter_requirement=None,
        pin_model=False,
        batch_routes_only=False,
    )
    rejections: list[dict[str, Any]] = []
    live_body = dict(small_body)
    intent = parse_reasoning(live_body, "messages")

    async with checkout_model("reasoner-1", router_exec=table, app_services=None) as execution:
        outcome = await prepare_messages_request(
            execution,
            body=live_body,
            model_id="reasoner-1",
            intent=intent,
            auto_selection=None,
            client_request=None,
            ctx=ctx,
            services=services,
            constraints=constraints,
            carry=None,
            request_id="amsg_test_1",
            start=1234.5,
            error_factory=lambda status, msg: ("err", status, msg),
            log_rejection_fn=lambda *_a, **kw: rejections.append(kw),
        )

    assert isinstance(outcome, tuple) and len(outcome) == 3
    prepared, final_route, final_adapter = outcome
    assert isinstance(prepared, PreparedMessagesRequest)
    with pytest.raises(dataclasses.FrozenInstanceError):
        prepared.canonical = "mutated"  # type: ignore[misc]

    assert final_adapter is fast
    assert final_route is table.routes["fast-1"]
    assert prepared.canonical == "fast-1"
    assert prepared.asked_model == "reasoner-1"
    assert prepared.served_model_id == "fast-1"
    assert admission.retargeted == ["fast-1"]
    assert prepared.reroute_info == {
        "from": "reasoner-1",
        "to": "fast-1",
        "reason": "small_max_tokens_reasoning",
        "orig_max_tokens": 32,
        "new_max_tokens": 512,
    }
    assert prepared.params_for_log["max_tokens"] == 512
    assert prepared.request_payload_for_log["max_tokens"] == 32
    assert prepared.forwarded_headers == {"anthropic-beta": "token-efficient-tools-2025-02-19"}
    assert prepared.declared_session is not None
    assert "11111111-2222-3333-4444-555555555555" in prepared.declared_session.session_id
    assert rejections == []


@pytest.mark.asyncio
async def test_small_call_reroute_reads_live_floor_updated_during_async_target_validation(
    monkeypatch,
) -> None:
    """P1 #1 regression: live SMALL_MAXTOK_REASONING_FLOOR update during async target validation wins."""
    shared_router = FixedRouter()
    live_table = LiveRoutingTable()
    reasoner = _make_adapter(
        "reasoner-live",
        provider="reasoner",
        supported_params=["temperature", "max_tokens", "thinking"],
    )
    fast = _make_adapter(
        "fast-live",
        provider="sglang",
        supported_params=["temperature", "max_tokens"],
    )
    dispatched_max_tokens: list[Any] = []

    async def _fast_chat(messages: list[dict[str, Any]], **params: Any) -> dict[str, Any]:
        dispatched_max_tokens.append(params.get("max_tokens"))
        return fast.format_response(content="fast reply", model="fast-live")

    fast.chat_completion = _fast_chat  # type: ignore[method-assign]
    shared_router.register_route("reasoner-live", [(reasoner, 1.0)])
    shared_router.register_route("fast-live", [(fast, 1.0)])
    reasoner_bundle = _publish_bundle_to_table(
        live_table, shared_router, model_id="reasoner-live", adapters=[(reasoner, 1.0)]
    )
    fast_bundle = _publish_bundle_to_table(
        live_table, shared_router, model_id="fast-live", adapters=[(fast, 1.0)]
    )

    monkeypatch.setattr(
        prep_mod, "_SMALL_MAXTOK_REROUTE_TARGET", prep_mod._SMALL_MAXTOK_REROUTE_TARGET
    )
    monkeypatch.setattr(prep_mod, "_SMALL_MAXTOK_THRESHOLD", prep_mod._SMALL_MAXTOK_THRESHOLD)
    monkeypatch.setattr(prep_mod, "_SMALL_MAXTOK_FLOOR", prep_mod._SMALL_MAXTOK_FLOOR)
    monkeypatch.setenv("SMALL_MAXTOK_REASONING_TARGET", "fast-live")
    monkeypatch.setenv("SMALL_MAXTOK_REASONING_THRESHOLD", "64")
    monkeypatch.setenv("SMALL_MAXTOK_REASONING_FLOOR", "512")
    app_config.reset_state()
    prep_mod._load_small_call_reroute()
    assert prep_mod._SMALL_MAXTOK_FLOOR == 512

    async def _always_enabled() -> bool:
        return True

    monkeypatch.setattr(prep_mod, "_reroute_enabled", _always_enabled)

    orig_check_access = BoundRequestExecution.check_access

    async def _hot_reload_floor_during_target_check(
        self: BoundRequestExecution, *args: Any, **kwargs: Any
    ) -> Any:
        if self.bundle is not None and self.bundle.model_id == "fast-live":
            monkeypatch.setenv("SMALL_MAXTOK_REASONING_FLOOR", "1024")
            app_config.reset_state()
            prep_mod._load_small_call_reroute()
            assert prep_mod._SMALL_MAXTOK_FLOOR == 1024
        return await orig_check_access(self, *args, **kwargs)

    monkeypatch.setattr(
        BoundRequestExecution, "check_access", _hot_reload_floor_during_target_check
    )

    app_services = SimpleNamespace(
        live_routing_table=live_table,
        router=shared_router,
        model_router_registry=None,
        log_store=None,
        runtime_settings=None,
    )
    ctx = ExecutionContext(
        user_ctx={"authenticated": True, "user_id": "u-live", "role": "pro"},
        origin=_origin(),
        admission=_TrackingAdmission(),
        batch=None,
        timeout_probe=None,
    )
    services = MessagesServices(
        router=shared_router,
        log_store=None,
        op_store=None,
        visibility=None,
        completions_logger=None,
        app_services=app_services,
    )
    try:
        outcome = await execute_messages(
            {
                "model": "reasoner-live",
                "max_tokens": 32,
                "messages": [{"role": "user", "content": "Short title"}],
            },
            ctx,
            services,
            MessagesConstraints.online(),
        )
    finally:
        app_config.reset_state()

    assert isinstance(outcome, MessagesResponse)
    assert dispatched_max_tokens == [1024]
    assert reasoner_bundle.active_leases == 0
    assert fast_bundle.active_leases == 0


@pytest.mark.asyncio
async def test_batch_strict_reasoning_scope_observes_route_switch_during_async_visibility_check() -> (
    None
):
    """P1 #2 regression: batch_endpoint_scope is evaluated after async visibility checks complete."""
    batch_resolver = BatchRouteResolver(None)
    router = FixedRouter()
    router.batch_route_resolver = batch_resolver  # type: ignore[attr-defined]
    route_a = _make_adapter(
        "strict-batch",
        provider="prov_a",
        endpoint_id="strict-batch:route-a",
        supported_params=["temperature", "max_tokens", "stream", "reasoning_effort"],
        strict_reasoning=True,
        reasoning_effort_map={"none": "none", "high": "high"},
        default_reasoning_effort="high",
    )
    route_b = _make_adapter(
        "strict-batch",
        provider="prov_b",
        endpoint_id="strict-batch:route-b",
        supported_params=["temperature", "max_tokens", "stream", "reasoning_effort"],
        strict_reasoning=True,
        reasoning_effort_map={"none": "none", "high": "high"},
        default_reasoning_effort="high",
    )
    called_routes: list[str] = []

    async def _route_a_chat(messages: list[dict[str, Any]], **params: Any) -> dict[str, Any]:
        called_routes.append("A")
        return route_a.format_response(content="from A", model="strict-batch")

    async def _route_b_chat(messages: list[dict[str, Any]], **params: Any) -> dict[str, Any]:
        called_routes.append("B")
        return route_b.format_response(content="from B", model="strict-batch")

    route_a.chat_completion = _route_a_chat  # type: ignore[method-assign]
    route_b.chat_completion = _route_b_chat  # type: ignore[method-assign]

    router.register_route("strict-batch", [(route_a, 1.0), (route_b, 1.0)])
    route_cfg = router.routes["strict-batch"]
    route_cfg.reasoning_policy = compile_policy(route_cfg)  # type: ignore[attr-defined]
    assert route_cfg.reasoning_policy is not None  # type: ignore[attr-defined]

    # Trip route A's circuit so route A cannot serve; route B is healthy.
    ep_a = endpoint_id_for_adapter(route_a)
    for _ in range(20):
        router.endpoint_health_registry.record_failure(ep_a, reason="upstream_500")
    assert not router.endpoint_health_registry.allow_request(ep_a)

    # Before _resolve awaits visibility, only route A is batch-allowed.
    batch_resolver.set_choice("strict-batch", route_id_for_adapter(route_a), True)
    batch_resolver.set_choice("strict-batch", route_id_for_adapter(route_b), False)

    visibility_called = False

    class _SwitchingVisibilityResolver:
        async def get_effective_required_role(
            self, canonical_model_id: str, default_role: str
        ) -> str:
            nonlocal visibility_called
            assert canonical_model_id == "strict-batch"
            visibility_called = True
            # Admin switches batch policy A -> B while visibility await is in flight.
            batch_resolver.set_choice("strict-batch", route_id_for_adapter(route_a), False)
            batch_resolver.set_choice("strict-batch", route_id_for_adapter(route_b), True)
            return default_role

    body: dict[str, Any] = {
        "model": "strict-batch",
        "max_tokens": 128,
        "output_config": {"effort": "high"},
        "messages": [{"role": "user", "content": "Run batch item"}],
    }
    ctx = ExecutionContext(
        user_ctx={"authenticated": True, "user_id": "u-batch", "role": "pro"},
        origin=_origin(),
        admission=_TrackingAdmission(),
        batch=None,
        timeout_probe=None,
    )
    services = MessagesServices(
        router=router,
        log_store=None,
        op_store=None,
        visibility=_SwitchingVisibilityResolver(),
        completions_logger=None,
        app_services=None,
    )
    outcome = await execute_messages(
        body,
        ctx,
        services,
        MessagesConstraints.for_batch_item(body, "2023-06-01"),
    )

    assert visibility_called
    assert isinstance(outcome, MessagesResponse), outcome
    assert called_routes == ["B"]
