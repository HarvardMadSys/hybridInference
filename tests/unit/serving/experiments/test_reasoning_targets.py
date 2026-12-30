"""Strict shadow controls are public levels, never source endpoint bindings."""

from types import SimpleNamespace

import pytest

from routing.protocols import RoutingRequestOptions
from routing.routers import RouteConfig
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.experiments import observe
from serving.experiments.variants import EngineDispatch, MessagesTarget, Route, ServingPlan
from serving.protocols.reasoning import ReasoningIntent
from serving.routing_runtime.reasoning import ReasoningRefusal, compile_policy


def _route(model, eid, mapping):
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id=model,
            name=model,
            endpoint_id=eid,
            provider="shared",
            base_url="http://localhost:8000/v1",
            strict_reasoning=True,
            reasoning_effort_map=mapping,
        )
    )
    return RouteConfig(adapters=[(adapter, 1)])


@pytest.mark.parametrize(
    ("eid", "mode"),
    [
        ("source-id", "router"),
        ("target-id", "router"),
        ("target-id", "leaf"),
        ("target-id", "messages"),
    ],
)
def test_shadow_rebinds_public_choice_to_leased_target(eid, mode):
    source = _route("source", "source-id", {"high": "xhigh"})
    resolved = compile_policy(source).resolve(ReasoningIntent("effort", "high"))
    target = _route("target", eid, {"high": "max"})
    adapter = target.adapters[0][0]
    policy = compile_policy(target)
    # A later capability edit cannot change the already leased binding.
    adapter.config.reasoning_effort_map = {"high": "low"}
    lease = SimpleNamespace(bundle=SimpleNamespace(route=target, reasoning_policy=policy))
    route = Route("target", eid, eid, adapter, 1, None)
    plan = ServingPlan("target", eid, route=route)
    if mode == "messages":
        dispatch = MessagesTarget(plan, experiment_id="x", bundle_lease=lease)
        rebound, scope = dispatch.bind_reasoning(resolved, frozenset())
        assert scope == {eid}
    else:
        if mode == "router":
            plan = ServingPlan("target", "router:target", router=object())
        engine = EngineDispatch(plan, experiment_id="x", bundle_lease=lease)
        params = {
            "_resolved_reasoning": resolved,
            "reasoning_effort": "high",
            "routing_options": RoutingRequestOptions(endpoint_scope=frozenset({"source-id"})),
        }
        if mode == "router":
            out = engine._router_params(params)
            assert out["routing_options"].endpoint_scope == {eid}
        else:
            out = engine._leaf_params(params)
            assert "routing_options" not in out
        rebound = out["_resolved_reasoning"]
    _, upstream = adapter._resolve_effort({"_resolved_reasoning": rebound})
    assert upstream == "max"
    assert rebound.bindings[eid].contract.upstream["high"] == "max"
    assert resolved.bindings["source-id"].contract.upstream["high"] == "xhigh"


@pytest.mark.parametrize("strict", [True, False])
def test_incompatible_shadow_is_not_a_failed_provider_attempt(strict):
    source = _route("source", "id", {"none": "none"})
    resolved = compile_policy(source).resolve(ReasoningIntent("off"))
    target = _route("target", "id", {"high": "high"})
    lease = SimpleNamespace(
        bundle=SimpleNamespace(
            route=target, reasoning_policy=compile_policy(target) if strict else None
        )
    )
    engine = EngineDispatch(
        ServingPlan("target", "router:target", router=object()),
        experiment_id="x",
        bundle_lease=lease,
    )
    with pytest.raises(ReasoningRefusal) as exc:
        engine._router_params({"_resolved_reasoning": resolved})
    assert observe.classify_failure(exc.value).status == observe.STATUS_NOT_SENT
