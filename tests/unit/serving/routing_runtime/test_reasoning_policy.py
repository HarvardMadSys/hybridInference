"""Strict reasoning policy compilation and scope intersections."""

import pytest

from routing.route_scope import CanonicalEndpointIds
from routing.routers import RouteConfig
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.protocols.reasoning import ReasoningIntent
from serving.routing_runtime.errors import RoutingValidationError
from serving.routing_runtime.reasoning import ReasoningRefusal, compile_policy
from serving.routing_runtime.snapshot import normalize_runtime_model_capabilities
from serving.routing_runtime.specs import _capability_config_fields, validate_route_for_strategy
from serving.servers.registry import RegistryConfigError, check_model_entry


def _adapter(eid, levels, **kwargs):
    return OpenAICompatAdapter(
        ModelConfig(
            id="test",
            name="test",
            endpoint_id=eid,
            provider="shared",
            base_url="http://localhost:8000/v1",
            reasoning_effort_map=levels,
            strict_reasoning=True,
            **kwargs,
        )
    )


def test_scope_is_canonical_and_never_expands_empty_or_disabled():
    a = _adapter("shared", {"none": "none", "high": "max"})
    b = _adapter("cloud", {"low": "high"})
    lab = _adapter("lab", {"batch": "high"}, route_metadata={"lab_machine": "worker"})
    route = RouteConfig(adapters=[(a, 1), (b, 1), (lab, 1)])
    policy = compile_policy(route, disabled=frozenset({"cloud"}))
    assert policy.supported_efforts == ("none", "high")
    off = policy.resolve(ReasoningIntent("off"))
    scope = policy.scope(off, route)
    assert isinstance(scope, CanonicalEndpointIds) and scope == {"shared"}
    with pytest.raises(ReasoningRefusal) as exc:
        policy.scope(off, route, existing=frozenset())
    assert exc.value.status == 400
    with pytest.raises(ReasoningRefusal) as exc:
        policy.scope(policy.resolve(ReasoningIntent("effort", "low")), route)
    assert exc.value.status == 503
    batch = policy.resolve(ReasoningIntent("effort", "batch"))
    with pytest.raises(ReasoningRefusal):
        policy.scope(batch, route)
    assert policy.scope(batch, route, batch=True) == {"lab"}
    with pytest.raises(TypeError):
        off.bindings["shared"].contract.upstream["high"] = "other"


@pytest.mark.parametrize("mode", ["thinking_disabled", "reasoning_disabled", "unknown"])
def test_nimbus_rejects_invisible_off_switch(mode):
    a = _adapter(
        "a",
        {"none": "none"},
        reasoning_off_mode=mode,
        admission="nimbus",
        admission_lease_socket="/run/test.sock",
        deployment_type="self_hosted",
    )
    with pytest.raises(RoutingValidationError, match="reasoning_off_mode"):
        validate_route_for_strategy(a, "nimbus")


@pytest.mark.parametrize(
    "setting",
    [
        {"strict_reasoning": "false"},
        {"strict_reasoning": True, "type": "completion"},
        {"strict_reasoning": True, "model_type": "embedding"},
        {"default_reasoning_effort": "high"},
        {"strict_reasoning": True, "default_reasoning_effort": 42},
        {"reasoning_off_mode": "thinking_disabled"},
    ],
)
def test_invalid_catalog_setting(setting):
    with pytest.raises(RegistryConfigError, match="reasoning"):
        check_model_entry(
            {
                "id": "a",
                "name": "a",
                "route": [{"kind": "vllm", "base_url": "http://localhost:8000"}],
                **setting,
            }
        )


def test_unmapped_and_unknown_default_rejected_before_publication():
    a = _adapter("a", {"high": "high"}, default_reasoning_effort="max")
    b = _adapter("b", {})
    with pytest.raises(RoutingValidationError, match="reasoning_effort_map"):
        compile_policy(RouteConfig(adapters=[(a, 1), (b, 1)]))
    with pytest.raises(RoutingValidationError, match="default_reasoning_effort"):
        compile_policy(RouteConfig(adapters=[(a, 1)]))
    lab = _adapter("lab", {"max": "max"}, route_metadata={"lab_machine": "batch"})
    with pytest.raises(RoutingValidationError, match="default_reasoning_effort"):
        compile_policy(RouteConfig(adapters=[(a, 1), (lab, 1)]))
    a.config.default_reasoning_effort = "high"
    a.config.reasoning_off_mode = "template_thinking_false"
    with pytest.raises(RoutingValidationError, match="none mapping"):
        compile_policy(RouteConfig(adapters=[(a, 1)]))


def test_disabled_default_is_known_but_not_public_or_dispatchable():
    a = _adapter("a", {"high": "high"}, default_reasoning_effort="high")
    route = RouteConfig(adapters=[(a, 1)])
    policy = compile_policy(route, disabled=frozenset({"a"}))
    assert policy.supported_efforts == ()
    assert policy.default_effort == "high"
    with pytest.raises(ReasoningRefusal) as error:
        policy.scope(policy.resolve(ReasoningIntent()), route)
    assert error.value.status == 503


def test_runtime_override_roundtrip_preserves_the_switch():
    values = {
        "context_length": 8192,
        "max_output_length": 4096,
        "input_modalities": ["text"],
        "supports_tools": True,
        "reasoning_off_mode": "template_enable_thinking_false",
        "reasoning_effort_map": [["none", "none"]],
    }
    restored = _capability_config_fields(normalize_runtime_model_capabilities(values))
    assert restored["reasoning_effort_map"] == {"none": "none"}
    assert restored["reasoning_off_mode"] == values["reasoning_off_mode"]
    with pytest.raises(ValueError, match="reasoning_off_mode"):
        normalize_runtime_model_capabilities({**values, "reasoning_off_mode": "unknown"})


def test_another_destination_needs_its_own_control_contract():
    from serving.routing_runtime.specs import _config_to_dict

    a = _adapter("a", {"none": "none", "high": "xhigh"}, reasoning_off_mode="thinking_disabled")
    clone = _config_to_dict(a.config, strip_route_capabilities=True)
    assert clone["strict_reasoning"]
    assert not clone.get("reasoning_effort_map")
    assert not clone.get("reasoning_off_mode")


def test_a_positive_effort_cannot_implement_off():
    a = _adapter("a", {"none": "low"})
    with pytest.raises(RoutingValidationError, match="positive reasoning effort"):
        compile_policy(RouteConfig(adapters=[(a, 1)]))


def test_interactive_levels_exclude_disabled_and_lab_routes():
    local = _adapter("a", {"max": "max", "high": "high"}, deployment_type="self_hosted")
    cloud = _adapter("b", {"none": "none", "high": "high"}, deployment_type="provider_api")
    lab = _adapter("c", {"batch": "high", "none": "none"}, route_metadata={"lab_machine": "lab"})
    disabled = _adapter("d", {"low": "low", "max": "max"})
    route = RouteConfig(adapters=[(a, 1) for a in (local, cloud, lab, disabled)])
    policy = compile_policy(route, disabled=frozenset({"d"}))
    assert policy.supported_efforts == ("max", "high", "none")
    assert policy.endpoints["high"] == {"a", "b"}
    assert policy.scope(policy.resolve(ReasoningIntent("off")), route) == {"b"}
