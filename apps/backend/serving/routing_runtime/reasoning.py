"""Compile the reasoning capabilities of one published route and resolve request scopes."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from routing.route_scope import CanonicalEndpointIds
from routing.routers import adapter_supports_modalities
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.reasoning_effort import (
    EffortContract,
    ReasoningBinding,
    ResolvedReasoning,
    effort_contract,
    validate_off_mode,
)
from serving.routing_runtime.errors import RoutingValidationError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from serving.protocols.reasoning import ReasoningIntent


__all__ = [
    "CompiledReasoningPolicy",
    "ReasoningRefusal",
    "compile_policy",
    "policy_for",
    "unavailable",
]


class ReasoningRefusal(ValueError):
    """An impossible combination (400) or a currently unavailable one (503)."""

    def __init__(self, message: str, *, unavailable: bool = False):
        self.status = 503 if unavailable else 400
        self.code = "reasoning_unavailable" if unavailable else "unsupported_reasoning"
        super().__init__(message)

    @property
    def messages_detail(self) -> str:
        """Format the published-choice refusal message for the Messages surface."""
        return f"{self.code}: {self}"


@dataclass(frozen=True, slots=True)
class CompiledReasoningPolicy:
    """A bundle's public levels, including a separate range for batch-only endpoints."""

    default_effort: str | None
    supported_efforts: tuple[str, ...]
    endpoints: Mapping[str, CanonicalEndpointIds]
    bindings: Mapping[str, ReasoningBinding]
    enabled: CanonicalEndpointIds

    def resolve(
        self, intent: ReasoningIntent, *, candidate: str | None = None
    ) -> ResolvedReasoning | None:
        """Keep public levels through selection and retries. Never invent a budget mapping."""
        if intent.budget_tokens is not None or intent.mode in ("on", "adaptive"):
            raise ReasoningRefusal(
                "This model requires a reasoning effort instead of native thinking controls"
            )
        level = "none" if intent.mode == "off" else intent.effort
        if not intent.is_explicit:
            level = candidate if candidate is not None else self.default_effort
        if level is None:
            return None
        if level not in self.endpoints:
            raise self.unsupported()
        return ResolvedReasoning(level, self.bindings)

    def unsupported(self) -> ReasoningRefusal:
        """Describe only published choices, never endpoint or provider names."""
        return ReasoningRefusal(
            "No route supports this combination. Supported reasoning efforts: "
            + (", ".join(self.supported_efforts) or "none available")
        )

    def scope(
        self,
        resolved: ResolvedReasoning,
        route: Any,
        *,
        modalities: frozenset[str] | None = None,
        existing: frozenset[str] | None = None,
        pin: str | None = None,
        batch: bool = False,
    ) -> CanonicalEndpointIds:
        """Intersect requirements on the very same endpoint, without expanding IDs as labels."""
        candidates = self.endpoints[resolved.level]
        active_endpoints = getattr(route, "active_endpoints", None)
        entries = (
            active_endpoints if active_endpoints is not None else (a for a, _ in route.adapters)
        )
        possible = CanonicalEndpointIds(
            endpoint_id_for_adapter(a)
            for a in entries
            if endpoint_id_for_adapter(a) in candidates
            and (batch or not is_lab_route(a))
            and (existing is None or endpoint_id_for_adapter(a) in existing)
            and (not pin or pin in (a.config.provider, endpoint_id_for_adapter(a)))
            and adapter_supports_modalities(a, modalities)
        )
        if not possible:
            raise self.unsupported()
        allowed = CanonicalEndpointIds(possible & self.enabled)
        if not allowed:
            raise unavailable()
        return allowed


def unavailable() -> ReasoningRefusal:
    """Return a retryable refusal without disclosing upstream details."""
    return ReasoningRefusal("No provider is available for this reasoning effort", unavailable=True)


def compile_policy(
    route: Any, *, model_config: Any = None, disabled: frozenset[str] = frozenset()
) -> CompiledReasoningPolicy | None:
    """Build an immutable index before publication, including known but disabled levels."""
    entries = getattr(route, "adapters", ()) or ()
    if model_config is None:
        model_config = next(
            (
                a.config
                for a, _ in entries
                if getattr(getattr(a, "config", None), "strict_reasoning", False) is True
            ),
            None,
        )
    if getattr(model_config, "strict_reasoning", False) is not True:
        return None
    default = getattr(model_config, "default_reasoning_effort", None)
    # A stopped endpoint still declares its levels. Keep the default resolvable
    # so scope() can return 503 while other levels continue serving.
    default_configured = default is None
    levels: dict[str, set[str]] = {}
    public: dict[str, None] = {}
    bindings = {}
    enabled = set()
    seen = set()
    for adapter, _ in entries:
        config = adapter.config
        eid = endpoint_id_for_adapter(adapter)
        if eid in seen:
            raise RoutingValidationError("strict_reasoning requires distinct endpoint ids")
        seen.add(eid)
        contract = effort_contract(config)
        mode = config.reasoning_off_mode
        try:
            validate_off_mode(mode, config.admission)
        except ValueError as exc:
            raise RoutingValidationError(str(exc)) from exc
        live = eid not in disabled
        lab = is_lab_route(adapter)
        if not isinstance(adapter, OpenAICompatAdapter) or not contract.mapped:
            if live and not lab:
                raise RoutingValidationError(
                    "strict_reasoning requires an OpenAI-compatible reasoning_effort_map or preset on every active route"
                )
            continue
        # An Admin override can temporarily remove Off while retaining the
        # endpoint's switch for when the mapping is restored.
        if (
            mode != "effort_none"
            and "none" not in contract.levels
            and "capability_baseline" not in (config.route_metadata or {})
        ):
            raise RoutingValidationError("reasoning_off_mode requires a none mapping")
        if mode == "effort_none" and contract.upstream.get("none") in (
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ):
            raise RoutingValidationError("Off cannot map to a positive reasoning effort")
        frozen = EffortContract(True, contract.levels, MappingProxyType(dict(contract.upstream)))
        bindings[eid] = ReasoningBinding(frozen, mode)
        if not lab and default in contract.levels:
            default_configured = True
        if live:
            enabled.add(eid)
        for level in contract.levels:
            levels.setdefault(level, set()).add(eid)
            if live and not lab:
                public[level] = None
    if not default_configured:
        raise RoutingValidationError(
            "default_reasoning_effort must be supported by a configured non-lab route"
        )
    return CompiledReasoningPolicy(
        default,
        tuple(public),
        MappingProxyType({k: CanonicalEndpointIds(v) for k, v in levels.items()}),
        MappingProxyType(bindings),
        CanonicalEndpointIds(enabled),
    )


def policy_for(route: Any) -> CompiledReasoningPolicy | None:
    """Batch and Auto hold a RouteConfig reference to the same published snapshot."""
    if hasattr(route, "reasoning_policy"):
        return route.reasoning_policy
    return compile_policy(route)
