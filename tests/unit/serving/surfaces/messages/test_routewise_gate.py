"""Unit tests for ``serving.surfaces.messages.routewise_gate``."""

from __future__ import annotations

import gc
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from serving.adapters.anthropic_translator import UntranslatableRequest
from serving.batch.admission import MAX_JSON_DEPTH
from serving.protocols.reasoning import parse_reasoning
from serving.surfaces.messages import routewise_gate
from serving.surfaces.messages.routewise_gate import (
    MIXED_POOL_SELECTION_SETTING,
    NESTED_TOO_DEEPLY,
    copy_messages_body,
    validate_and_narrow_for_routewise,
)

if TYPE_CHECKING:
    import pytest


@dataclass
class _StubPricing:
    prompt: float = 1.0
    completion: float = 2.0


@dataclass
class _StubAdapterConfig:
    id: str
    endpoint_id: str
    pricing: Any = field(default_factory=lambda: {"prompt": 1.0, "completion": 2.0})
    supports_reasoning: bool = True
    reasoning_effort_levels: tuple[str, ...] | None = None
    reasoning_effort_map: dict[str, Any] | None = None
    supports_structured_output: bool = False


class _StubAdapter:
    """Minimal adapter test double for RouteWise pre-reservation pool validation."""

    def __init__(
        self,
        endpoint_id: str,
        *,
        model_id: str = "claude-sonnet-4-6",
        native_format: str = "openai",
        pricing: Any = _StubPricing,
        supports_reasoning: bool = True,
        levels: tuple[str, ...] | None = ("low", "medium", "high"),
        effort_map: dict[str, Any] | None = None,
        has_capacity: bool = True,
        translate_exc: BaseException | None = None,
    ) -> None:
        resolved_pricing = (
            {"prompt": 1.0, "completion": 2.0} if pricing is _StubPricing else pricing
        )
        self.endpoint_id = endpoint_id
        self.native_format = native_format
        self._has_capacity = has_capacity
        self._translate_exc = translate_exc
        self.translated_probes: list[dict[str, Any]] = []
        self.config = _StubAdapterConfig(
            id=model_id,
            endpoint_id=endpoint_id,
            pricing=resolved_pricing,
            supports_reasoning=supports_reasoning,
            reasoning_effort_levels=levels,
            reasoning_effort_map=effort_map,
        )

    def has_capacity_for_role(self, _role: str) -> bool:
        return self._has_capacity

    def _reads_images(self) -> bool:
        return True

    def _anthropic_to_openai(self, probe: dict[str, Any]) -> dict[str, Any]:
        self.translated_probes.append(probe)
        if self._translate_exc is not None:
            raise self._translate_exc
        return probe


class _StubRouteWiseRouter:
    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc = exc
        self.checked_scopes: list[tuple[str, frozenset[str]]] = []

    def require_reference_pricing(self, canonical: str, scope: Any) -> None:
        self.checked_scopes.append((canonical, frozenset(scope)))
        if self.exc is not None:
            raise self.exc


def _base_body(**extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 128,
        "messages": [{"role": "user", "content": "hello"}],
    }
    body.update(extra)
    return body


def test_validate_and_narrow_has_zero_closure_captures() -> None:
    """The extracted RouteWise pre-reservation gate must capture zero outer locals."""
    assert validate_and_narrow_for_routewise.__code__.co_freevars == ()


def test_copy_messages_body_container_isolation_depth_limit_and_gc_restoration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """copy_messages_body is the single canonical container copier and preserves GC state."""
    from serving.servers.routers import anthropic_messages

    assert anthropic_messages._copy_of is copy_messages_body

    # 1. Container isolation with scalar sharing.
    long_text = "x" * 1024
    original: dict[str, Any] = {
        "model": "claude-sonnet-4-6",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": long_text, "cache_control": {"type": "ephemeral"}}
                ],
            }
        ],
    }
    copied = copy_messages_body(original)
    assert copied is not None
    assert copied == original
    assert copied is not original
    assert copied["messages"] is not original["messages"]
    assert copied["messages"][0]["content"] is not original["messages"][0]["content"]
    assert copied["messages"][0]["content"][0]["text"] is long_text
    copied["messages"][0]["content"][0].pop("cache_control")
    assert "cache_control" in original["messages"][0]["content"][0]

    # 2. Exact MAX_JSON_DEPTH boundary (root is depth 1).
    def _nested_dict(levels: int) -> dict[str, Any]:
        node: dict[str, Any] = {"leaf": 1}
        for _ in range(levels - 1):
            node = {"child": node}
        return node

    at_limit = _nested_dict(MAX_JSON_DEPTH)
    assert copy_messages_body(at_limit) == at_limit
    past_limit = _nested_dict(MAX_JSON_DEPTH + 1)
    assert copy_messages_body(past_limit) is None

    # 3. GC paused during walk and restored accurately afterward (both enabled and disabled).
    observed_gc_during_walk: list[bool] = []
    real_walk = routewise_gate.copied_containers

    def _spying_walk(payload: dict[str, Any]) -> dict[str, Any] | None:
        observed_gc_during_walk.append(gc.isenabled())
        return real_walk(payload)

    monkeypatch.setattr(routewise_gate, "copied_containers", _spying_walk)
    was_enabled = gc.isenabled()
    try:
        gc.enable()
        assert copy_messages_body({"a": [1, 2]}) == {"a": [1, 2]}
        assert observed_gc_during_walk[-1] is False
        assert gc.isenabled() is True

        gc.disable()
        assert copy_messages_body({"a": [1, 2]}) == {"a": [1, 2]}
        assert observed_gc_during_walk[-1] is False
        assert gc.isenabled() is False
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()


def test_mapped_effort_narrows_heterogeneous_pool_and_handles_all_refused() -> None:
    """Mapped effort contracts narrow incompatible siblings or refuse with 400/503."""
    strict_low = _StubAdapter(
        "claude-sonnet-4-6:mapped-low",
        effort_map={"low": {"reasoning_effort": "low"}},
        levels=None,
    )
    flexible_oai = _StubAdapter(
        "claude-sonnet-4-6:oai-high",
        levels=("low", "medium", "high"),
    )
    body = _base_body(output_config={"effort": "high"})
    intent = parse_reasoning(body, "messages")

    # Heterogeneous pool: strict_low is filtered out, flexible_oai survives.
    plan = validate_and_narrow_for_routewise(
        pool_enabled=[strict_low, flexible_oai],
        pool_eligible=[strict_low, flexible_oai],
        base_scope=None,
        rw_router=None,
        pool_has_native=False,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-1",
        forwarded_headers={},
        intent=intent,
        resolved=None,
    )
    assert plan.refusal is None
    assert plan.admissible_enabled == [flexible_oai]
    assert plan.final_scope == frozenset({"claude-sonnet-4-6:oai-high"})

    # When the only effort-compatible sibling is circuit-ineligible -> 503 no_provider_available.
    ineligible_plan = validate_and_narrow_for_routewise(
        pool_enabled=[strict_low, flexible_oai],
        pool_eligible=[strict_low],
        base_scope=None,
        rw_router=None,
        pool_has_native=False,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-2",
        forwarded_headers={},
        intent=intent,
        resolved=None,
    )
    assert ineligible_plan.refusal is not None
    assert ineligible_plan.refusal.status == 503
    assert ineligible_plan.refusal.rejection_error_code == "no_provider_available"

    # All routes refuse the requested effort -> 400 invalid_request.
    all_refused = validate_and_narrow_for_routewise(
        pool_enabled=[strict_low],
        pool_eligible=[strict_low],
        base_scope=None,
        rw_router=None,
        pool_has_native=False,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-3",
        forwarded_headers={},
        intent=intent,
        resolved=None,
    )
    assert all_refused.refusal is not None
    assert all_refused.refusal.status == 400
    assert all_refused.refusal.rejection_error_code == "invalid_request"


def test_xhigh_poolwide_lowering_keeps_mapped_sibling() -> None:
    """When an unmapped OpenAI sibling lacks xhigh, mapped siblings are not prematurely evicted."""
    mapped_high = _StubAdapter(
        "claude-sonnet-4-6:mapped-high",
        effort_map={"high": {"reasoning_effort": "high"}},
        levels=None,
    )
    unmapped_high = _StubAdapter(
        "claude-sonnet-4-6:unmapped-high",
        levels=("low", "medium", "high"),
    )
    body = _base_body(output_config={"effort": "xhigh"})
    plan = validate_and_narrow_for_routewise(
        pool_enabled=[mapped_high, unmapped_high],
        pool_eligible=[mapped_high, unmapped_high],
        base_scope=None,
        rw_router=None,
        pool_has_native=False,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-xhigh",
        forwarded_headers={},
        intent=parse_reasoning(body, "messages"),
        resolved=None,
    )
    assert plan.refusal is None
    assert plan.admissible_enabled == [mapped_high, unmapped_high]


def test_openai_translation_failure_narrows_to_native_or_refuses_pure_openai() -> None:
    """Pre-reservation OpenAI translation errors narrow to native siblings or refuse with 400."""
    native = _StubAdapter("claude-sonnet-4-6:anthropic-api", native_format="anthropic")
    bad_openai = _StubAdapter(
        "claude-sonnet-4-6:oai-api",
        native_format="openai",
        translate_exc=UntranslatableRequest("citations unsupported on OpenAI route"),
    )
    body = _base_body()
    intent = parse_reasoning(body, "messages")

    mixed_plan = validate_and_narrow_for_routewise(
        pool_enabled=[bad_openai, native],
        pool_eligible=[bad_openai, native],
        base_scope=None,
        rw_router=None,
        pool_has_native=True,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-mixed-oai-fail",
        forwarded_headers={},
        intent=intent,
        resolved=None,
    )
    assert mixed_plan.refusal is None
    assert mixed_plan.admissible_enabled == [native]
    assert mixed_plan.final_scope == frozenset({"claude-sonnet-4-6:anthropic-api"})

    pure_oai_plan = validate_and_narrow_for_routewise(
        pool_enabled=[bad_openai],
        pool_eligible=[bad_openai],
        base_scope=None,
        rw_router=None,
        pool_has_native=False,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-pure-oai-fail",
        forwarded_headers={},
        intent=intent,
        resolved=None,
    )
    assert pure_oai_plan.refusal is not None
    assert pure_oai_plan.refusal.status == 400
    assert "citations unsupported" in pure_oai_plan.refusal.detail
    assert pure_oai_plan.refusal.rejection_error_code == "invalid_request"


def test_copy_body_depth_limit_and_billing_guards_refuse_without_rejection_log() -> None:
    """Depth-overflow and missing-pricing refusals leave rejection_error_code as None."""
    oai = _StubAdapter("claude-sonnet-4-6:oai-api")
    body = _base_body()
    intent = parse_reasoning(body, "messages")

    depth_plan = validate_and_narrow_for_routewise(
        pool_enabled=[oai],
        pool_eligible=[oai],
        base_scope=None,
        rw_router=None,
        pool_has_native=False,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-depth",
        forwarded_headers={},
        intent=intent,
        resolved=None,
        copy_body=lambda _b: None,
    )
    assert depth_plan.refusal is not None
    assert depth_plan.refusal.status == 400
    assert depth_plan.refusal.detail == NESTED_TOO_DEEPLY
    assert depth_plan.refusal.rejection_error_code is None

    from serving.exceptions import scrub_error_for_user

    rw = _StubRouteWiseRouter(exc=ValueError("secret-endpoint.pricing missing"))
    pricing_plan = validate_and_narrow_for_routewise(
        pool_enabled=[oai],
        pool_eligible=[oai],
        base_scope=None,
        rw_router=rw,  # type: ignore[arg-type]
        pool_has_native=False,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-ref-price",
        forwarded_headers={},
        intent=intent,
        resolved=None,
    )
    assert pricing_plan.refusal is not None
    assert pricing_plan.refusal.status == 400
    assert pricing_plan.refusal.detail == scrub_error_for_user(
        ValueError("secret-endpoint.pricing missing"), "req-ref-price", 400
    )
    assert "secret-endpoint" not in pricing_plan.refusal.detail
    assert pricing_plan.refusal.rejection_error_code is None
    assert rw.checked_scopes == [("claude-sonnet-4-6", frozenset({"claude-sonnet-4-6:oai-api"}))]


def test_unbilled_server_tool_refused_before_routewise_reservation() -> None:
    """Native Anthropic server tools that cannot be billed are refused with 400 invalid_request."""
    native = _StubAdapter("claude-sonnet-4-6:anthropic-api", native_format="anthropic")
    body = _base_body(tools=[{"type": "web_search_20250305", "name": "web_search"}])
    plan = validate_and_narrow_for_routewise(
        pool_enabled=[native],
        pool_eligible=[native],
        base_scope=None,
        rw_router=None,
        pool_has_native=True,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-unbilled",
        forwarded_headers={},
        intent=parse_reasoning(body, "messages"),
        resolved=None,
    )
    assert plan.refusal is not None
    assert plan.refusal.status == 400
    assert plan.refusal.rejection_error_code == "invalid_request"


def test_mixed_pool_preserve_order_vs_routewise_soft_native_preference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """preserve_order sets ordered_endpoint_ids; routewise sets preferred_scope without dropping fallbacks."""
    oai_saturated = _StubAdapter("claude-sonnet-4-6:oai-1", has_capacity=False)
    oai_ready = _StubAdapter("claude-sonnet-4-6:oai-2", has_capacity=True)
    native = _StubAdapter("claude-sonnet-4-6:anthropic-1", native_format="anthropic")
    body = _base_body()
    intent = parse_reasoning(body, "messages")

    monkeypatch.delenv(MIXED_POOL_SELECTION_SETTING, raising=False)
    preserve_plan = validate_and_narrow_for_routewise(
        pool_enabled=[oai_saturated, oai_ready, native],
        pool_eligible=[oai_saturated, oai_ready, native],
        base_scope=None,
        rw_router=None,
        pool_has_native=True,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-order-1",
        forwarded_headers={},
        intent=intent,
        resolved=None,
        prefer_native=True,
    )
    assert preserve_plan.refusal is None
    # Native first (prefer_native=True), then ready OpenAI, then deferred OpenAI.
    assert preserve_plan.ordered_endpoint_ids == (
        "claude-sonnet-4-6:anthropic-1",
        "claude-sonnet-4-6:oai-2",
        "claude-sonnet-4-6:oai-1",
    )
    assert preserve_plan.preferred_scope is None

    monkeypatch.setenv(MIXED_POOL_SELECTION_SETTING, "routewise")
    rw_mode_plan = validate_and_narrow_for_routewise(
        pool_enabled=[oai_ready, native],
        pool_eligible=[oai_ready, native],
        base_scope=frozenset({"claude-sonnet-4-6:oai-2", "claude-sonnet-4-6:anthropic-1"}),
        rw_router=None,
        pool_has_native=True,
        user_role="free",
        canonical="claude-sonnet-4-6",
        asked_model_for_gate="claude-sonnet-4-6",
        locked_body=body,
        request_id="req-order-2",
        forwarded_headers={},
        intent=intent,
        resolved=None,
        prefer_native=True,
    )
    assert rw_mode_plan.refusal is None
    assert rw_mode_plan.ordered_endpoint_ids is None
    assert rw_mode_plan.preferred_scope == frozenset({"claude-sonnet-4-6:anthropic-1"})
    assert rw_mode_plan.final_scope == frozenset(
        {"claude-sonnet-4-6:oai-2", "claude-sonnet-4-6:anthropic-1"}
    )


def test_failed_translation_does_not_retain_the_locked_request():
    import weakref

    class Body(dict):
        pass

    class RefusingAdapter(_StubAdapter):
        def _anthropic_to_openai(self, probe):
            raise UntranslatableRequest("unsupported")

    adapter = RefusingAdapter("claude-sonnet-4-6:openai")
    body = Body(_base_body())
    ref = weakref.ref(body)
    plan = validate_and_narrow_for_routewise(
        pool_enabled=[adapter],
        pool_eligible=[adapter],
        base_scope=None,
        rw_router=None,
        pool_has_native=False,
        user_role="free",
        canonical=body["model"],
        asked_model_for_gate=body["model"],
        locked_body=body,
        request_id="invalid",
        forwarded_headers={},
        intent=parse_reasoning(body, "messages"),
        resolved=None,
    )
    assert plan.refusal and plan.refusal.status == 400
    del body
    assert ref() is None


def test_zero_budget_cache_warmup_keeps_only_the_native_route():
    native = _StubAdapter("claude-sonnet-4-6:native", native_format="anthropic")
    translated = _StubAdapter("claude-sonnet-4-6:openai")
    body = _base_body(max_tokens=0)
    plan = validate_and_narrow_for_routewise(
        pool_enabled=[translated, native],
        pool_eligible=[translated, native],
        base_scope=None,
        rw_router=None,
        pool_has_native=True,
        user_role="free",
        canonical=body["model"],
        asked_model_for_gate=body["model"],
        locked_body=body,
        request_id="prewarm",
        forwarded_headers={},
        intent=parse_reasoning(body, "messages"),
        resolved=None,
    )
    assert plan.refusal is None
    assert plan.final_scope == {native.endpoint_id}
    assert plan.admissible_enabled == [native]
