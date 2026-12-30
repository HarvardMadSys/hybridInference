"""Normalized endpoint specifications, DNS/URL validation, and fingerprint-based adapter builds."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import socket
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

import aiohttp

from serving.accounting import USD, get_accounting_policy
from serving.adapters import ModelConfig, OpenAICompatAdapter, provider_registry
from serving.adapters.key_pool import KeyPool
from serving.adapters.openrouter import openrouter_attribution_headers
from serving.adapters.reasoning_effort import EFFORT_MAP_FIELD, read_effort_map, validate_off_mode
from serving.adapters.upstream_limiter import is_local_endpoint
from serving.config.provider_names import by_current_provider, current_provider_name
from serving.config.settings import ROUTE_TYPE_ORDER, get_settings, parse_provider_route_types
from serving.servers.registry import (
    ADAPTER_FACTORIES,
    HIDES_REASONING_NEEDS_STREAM_USAGE,
    _make_adapter,
    adapter_asks_for_stream_usage,
    parse_openrouter_kind,
)
from serving.utils.admin_upstreams import upstream_refusal
from serving.utils.ip_classification import parse_ip
from serving.utils.logging import get_logger
from serving.utils.metadata_addresses import is_metadata_hostname

from .errors import (
    BaseUrlNotResolvedError,
    PrivateUpstreamRefusedError,
    RoutingBadGatewayError,
    RoutingConflictError,
    RoutingValidationError,
)
from .provider_specs import (
    OPENROUTER_API_BASE_URL,
    OPENROUTER_PROVIDER_RE,
    PROVIDER_TARGETS,
    ProviderTarget,
    apply_target_adapter_defaults,
    base_url_with_provider_default,
    model_config_provider_for_target,
    openrouter_pin_for_target,
    primary_provider_for_target,
    same_upstream_target,
    target_for_provider,
)
from .snapshot import MODEL_ROUTER_STRATEGIES, freeze_value, thaw_value

logger = get_logger(__name__)

__all__ = [
    "CompiledEndpoint",
    "EndpointSpec",
    "adapter_route_type",
    "allowed_route_types",
    "canonical_base_url",
    "committed_model_strategy",
    "compile_endpoint",
    "fetch_openrouter_endpoint_payload",
    "normalize_base_url",
    "origin_text",
    "preserved_catalog_route_metadata",
    "refuse_openrouter_pin_elsewhere",
    "refuse_query_or_fragment",
    "resolve_base_url_host",
    "resolve_openrouter_endpoint_pricing_with_status",
    "route_type_policy",
    "url_origin",
    "validate_base_url",
    "validate_base_url_for_target",
    "validate_create_route_type_for_provider",
    "validate_hidden_reasoning",
    "validate_model_type_for_strategy",
    "validate_positive_weight",
    "validate_resource_route_target",
    "validate_route_for_strategy",
    "validate_route_limits",
    "validate_route_type_for_strategy",
]

_VALID_ROUTE_TYPES: frozenset[str] = frozenset({"on_demand", "quota", "concurrency"})
_RESOURCE_ROUTE_TYPES: frozenset[str] = frozenset({"quota", "concurrency"})
_VALID_MODEL_TYPES: frozenset[str] = frozenset({"chat", "completion", "embedding"})

_EndpointOrigin = Literal["catalog", "catalog_override", "runtime_candidate", "nimbus_local"]

_BASE_URL_DNS_TIMEOUT_SEC = 5.0
_UNRESOLVED_HOST_RETRY_SEC = 60.0
_QUERY_OR_FRAGMENT_DETAIL = "base_url must not include a query or fragment"
_OPENROUTER_ENDPOINT_DISCOVERY_TIMEOUT_SEC = 8.0
_OPENROUTER_ENDPOINT_DISCOVERY_CACHE_TTL_SEC = 300.0
_OPENROUTER_MODEL_ID_RE = re.compile(
    r"^[A-Za-z0-9_.:-]*[A-Za-z0-9][A-Za-z0-9_.:-]*/"
    r"[A-Za-z0-9_.:-]*[A-Za-z0-9][A-Za-z0-9_.:-]*$"
)
_OPENROUTER_ENDPOINT_DISCOVERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

# Hosts a rebuild could not resolve: hostname -> (failed_monotonic_ts, detail).
_UNRESOLVED_HOSTS: dict[str, tuple[float, str]] = {}
_DEFAULT_PORTS = {"http": 80, "https": 443}
_UrlOrigin = tuple[str, str, int]

_UNCLONEABLE_ENDPOINT_FACTS = ("null_cache_details_means_miss",)

#: Explicit allowlist of model-level fields safe to carry across destinations.
_PORTABLE_ACROSS_DESTINATIONS: frozenset[str] = frozenset(
    {
        "id",
        "name",
        "provider",
        "base_url",
        "model_type",
        "aliases",
        "provider_model_id",
        "endpoint_id",
        "quantization",
        "input_modalities",
        "output_modalities",
        "context_length",
        "max_output_length",
        "token_limits_declared",
        "supports_tools",
        "supports_structured_output",
        "supported_params",
        "reasoning_efforts",
        "strict_reasoning",
        "default_reasoning_effort",
        "reasoning_effort_map",
        "reasoning_effort_declared",
        "pricing",
        "pricing_schedule",
        "pricing_source",
        "pricing_currency",
        "deployment_type",
        "deployment_type_inferred",
        "provider_type",
        "routewise_pool",
        "quota_pool",
        "concurrency_pool",
        "quota_source",
        "quota",
        "concurrency",
        "hides_reasoning",
        "admission",
        "admission_lease_socket",
        "admission_json_formats",
    }
)

_SAME_PROVIDER_PROTOCOL_FIELDS: frozenset[str] = frozenset(
    {
        "chat_path",
        "embeddings_path",
        "provider_profile",
        "processor",
        "use_bearer_auth",
        "auth_header_name",
        "auth_format",
    }
)


def route_type_policy() -> dict[str, frozenset[str]]:
    """Return the parsed provider-to-allowed-route-types policy from settings."""
    return by_current_provider(parse_provider_route_types(get_settings().provider_route_types))


def allowed_route_types(provider: str, policy: Mapping[str, frozenset[str]]) -> list[str]:
    """Return the ordered route types permitted for *provider* under *policy*."""
    allowed = policy.get(provider)
    return [kind for kind in ROUTE_TYPE_ORDER if allowed is None or kind in allowed]


def refuse_query_or_fragment(base_url: str) -> None:
    """Refuse a Base URL holding ``?`` or ``#`` before host lookup."""
    if "?" in base_url or "#" in base_url:
        raise RoutingValidationError(_QUERY_OR_FRAGMENT_DETAIL)


def validate_positive_weight(weight: float) -> float:
    """Validate a positive finite route weight (rejecting bool, NaN, Inf, and <= 0)."""
    if isinstance(weight, bool):
        raise RoutingValidationError("weight must be a positive finite number")
    value = float(weight)
    if not math.isfinite(value) or value <= 0:
        raise RoutingValidationError("weight must be a positive finite number")
    return value


def _validate_non_negative_weight(weight: float) -> float:
    """Validate a non-negative finite route weight (rejecting bool, NaN, Inf, and < 0)."""
    if isinstance(weight, bool):
        raise RoutingValidationError("weight must be a non-negative finite number")
    value = float(weight)
    if not math.isfinite(value) or value < 0:
        raise RoutingValidationError("weight must be a non-negative finite number")
    return value


def _capability_config_fields(
    capabilities: Mapping[str, Any], *, declared: bool = True
) -> dict[str, Any]:
    """Return the ``ModelConfig`` fields a route declared with *capabilities* uses."""
    return {
        "context_length": capabilities["context_length"],
        "max_output_length": capabilities["max_output_length"],
        "token_limits_declared": declared,
        "input_modalities": list(capabilities["input_modalities"]),
        "supports_tools": capabilities["supports_tools"],
        EFFORT_MAP_FIELD: read_effort_map(thaw_value(capabilities.get(EFFORT_MAP_FIELD))),
        **(
            {"reasoning_off_mode": capabilities["reasoning_off_mode"]}
            if capabilities.get("reasoning_off_mode")
            else {}
        ),
    }


def _relabelled_analytics_label(config: Any) -> str | None:
    """Return a catalog route's custom ``config.provider`` analytics label, if relabelled."""
    label = str(getattr(config, "provider", "") or "")
    meta = getattr(config, "route_metadata", None) or {}
    pinned = str(meta.get("upstream_provider") or "") if isinstance(meta, Mapping) else ""
    if not label or not pinned:
        return None
    try:
        base_pinned, _pin = parse_openrouter_kind(pinned)
    except ValueError:
        base_pinned = pinned
    return label if label != base_pinned else None


def preserved_catalog_route_metadata(config: Any) -> dict[str, Any] | None:
    """Extract policy-bearing baseline ``route_metadata`` keys (e.g. ``lab_machine``) to preserve."""
    meta = getattr(config, "route_metadata", None)
    kept: dict[str, Any] = {}
    if isinstance(meta, Mapping):
        if meta.get("lab_machine"):
            kept["lab_machine"] = thaw_value(meta["lab_machine"])
        for key in ("explicit_endpoint_id", "local_quota_fallback"):
            if key in meta and meta[key] is not None:
                kept[key] = thaw_value(meta[key])
    analytics_label = _relabelled_analytics_label(config)
    if analytics_label is not None:
        kept["_analytics_label"] = analytics_label
    return kept or None


def _config_to_dict(
    config: Any,
    *,
    strip_route_capabilities: bool = False,
    same_provider: bool = False,
    keep_route_metadata: bool = False,
) -> dict[str, Any]:
    """Clone a ``ModelConfig`` into a mutable build dictionary preserving schedules and currency."""
    if is_dataclass(config):
        values = asdict(config)
        values["pricing_schedule"] = getattr(config, "pricing_schedule", None)
    else:
        values = {}
        for f in fields(ModelConfig):
            if hasattr(config, f.name):
                values[f.name] = thaw_value(getattr(config, f.name))
    for name in _UNCLONEABLE_ENDPOINT_FACTS:
        values.pop(name, None)
    if strip_route_capabilities:
        allowed = (
            _PORTABLE_ACROSS_DESTINATIONS | _SAME_PROVIDER_PROTOCOL_FIELDS
            if same_provider
            else _PORTABLE_ACROSS_DESTINATIONS
        )
        if keep_route_metadata:
            allowed = allowed | {"route_metadata"}
        values = {k: v for k, v in values.items() if k in allowed}
        values["reasoning_effort_declared"] = False
        if values.get("strict_reasoning"):
            # A different destination needs its own verified map or exact preset.
            values.pop(EFFORT_MAP_FIELD, None)
    return values


def _baseline_capabilities_from_config(config: Any) -> dict[str, Any]:
    """Extract the pre-override baseline capabilities and optional effort map from *config*."""
    route_metadata = getattr(config, "route_metadata", None) or {}
    saved_baseline = route_metadata.get("capability_baseline")
    if isinstance(saved_baseline, Mapping):
        return thaw_value(saved_baseline)
    capabilities: dict[str, Any] = {
        "context_length": int(config.context_length),
        "max_output_length": int(config.max_output_length),
        "input_modalities": list(config.input_modalities or ["text"]),
        "supports_tools": bool(config.supports_tools),
    }
    if getattr(config, "reasoning_off_mode", "effort_none") != "effort_none":
        capabilities["reasoning_off_mode"] = config.reasoning_off_mode
    effort_map = getattr(config, EFFORT_MAP_FIELD, None)
    if effort_map:
        capabilities[EFFORT_MAP_FIELD] = dict(effort_map)
    return capabilities


def _json_safe_for_fingerprint(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _json_safe_for_fingerprint(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe_for_fingerprint(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_json_safe_for_fingerprint(v) for v in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if is_dataclass(value):
        return _json_safe_for_fingerprint(asdict(value))
    return repr(value)


def _canonicalize_capabilities_for_fingerprint(
    capabilities: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if capabilities is None:
        return None
    out: dict[str, Any] = {}
    for key, value in capabilities.items():
        if key == EFFORT_MAP_FIELD:
            if value is None:
                out[key] = None
            else:
                out[key] = [[pub, up] for pub, up in read_effort_map(thaw_value(value)).items()]
        else:
            out[key] = _json_safe_for_fingerprint(value)
    return out


def _credential_fingerprint(
    api_key: str | None = None,
    api_keys: Sequence[str] | None = None,
) -> str:
    """Return a non-reversible SHA-256 digest of resolved credential material."""
    payload = {
        "api_key": api_key,
        "api_keys": list(api_keys) if api_keys is not None else None,
    }
    encoded = b"hi-cred-v1:" + json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _template_fingerprint(template_config: Any | None) -> dict[str, Any] | None:
    if template_config is None:
        return None
    tpl_meta = getattr(template_config, "route_metadata", None) or {}
    cloned = _config_to_dict(template_config, strip_route_capabilities=False)
    for transient in ("api_key", "api_keys", "route_metadata"):
        cloned.pop(transient, None)
    if cloned.get(EFFORT_MAP_FIELD):
        cloned[EFFORT_MAP_FIELD] = [
            [pub, up] for pub, up in read_effort_map(cloned[EFFORT_MAP_FIELD]).items()
        ]
    cloned["null_cache_details_means_miss"] = bool(
        getattr(template_config, "null_cache_details_means_miss", False)
    )
    cloned["template_upstream_provider"] = str(
        tpl_meta.get("upstream_provider") or getattr(template_config, "provider", "")
    )
    cloned["capability_baseline"] = thaw_value(tpl_meta.get("capability_baseline"))
    return _json_safe_for_fingerprint(cloned)


def _validate_positive_int_limit(value: Any, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RoutingValidationError(f"{field_name} must be a positive integer")


def validate_route_limits(
    route_type: str,
    quota_limit: int | None,
    concurrency_limit: int | None,
) -> None:
    """Validate route_type and its required/forbidden positive-integer resource limits."""
    if route_type not in _VALID_ROUTE_TYPES:
        raise RoutingValidationError("unknown route_type")
    if route_type == "quota":
        if quota_limit is None:
            raise RoutingValidationError("quota_limit is required for quota routes")
        _validate_positive_int_limit(quota_limit, "quota_limit")
    elif quota_limit is not None:
        raise RoutingValidationError("quota_limit is only valid for quota routes")
    if route_type == "concurrency":
        if concurrency_limit is None:
            raise RoutingValidationError("concurrency_limit is required for concurrency routes")
        _validate_positive_int_limit(concurrency_limit, "concurrency_limit")
    elif concurrency_limit is not None:
        raise RoutingValidationError("concurrency_limit is only valid for concurrency routes")


def validate_create_route_type_for_provider(
    route_type: str,
    upstream_provider: str,
    *,
    policy: Mapping[str, frozenset[str]] | None = None,
) -> None:
    """Ensure *route_type* is permitted for *upstream_provider* under deployment policy."""
    target = target_for_provider(upstream_provider)
    provider = primary_provider_for_target(target)
    allowed = (route_type_policy() if policy is None else policy).get(provider)
    if allowed is None or route_type in allowed:
        return
    ordered = [kind for kind in ROUTE_TYPE_ORDER if kind in allowed]
    allowed_text = ", ".join(ordered or sorted(allowed))
    raise RoutingValidationError(f"{provider} can only be added as {allowed_text}")


def validate_resource_route_target(route_type: str, target: ProviderTarget) -> None:
    """Ensure OpenRouter concurrency routes specify an explicit sub-provider pin."""
    if route_type != "concurrency" or primary_provider_for_target(target) != "openrouter":
        return
    _base_kind, pinned = parse_openrouter_kind(target.kind)
    if pinned:
        return
    raise RoutingValidationError("openrouter concurrency routes require openrouter_provider")


def validate_model_type_for_strategy(model_type: str, strategy: str) -> None:
    """Ensure embedding models are never paired with chat-only dynamic strategies."""
    normalized = str(model_type or "chat").strip().lower()
    if normalized not in _VALID_MODEL_TYPES:
        raise RoutingValidationError(f"unknown model_type {model_type!r}")
    if (normalized == "embedding" and strategy == "routewise") or (
        normalized != "chat" and strategy == "nimbus"
    ):
        raise RoutingValidationError(f"{strategy} requires a chat model")


def validate_route_type_for_strategy(
    route_type: str,
    strategy: str,
    *,
    admission: str | None = None,
    nimbus_routewise: bool = False,
) -> None:
    """Ensure resource-managed route types only bind to strategies that track them."""
    if route_type not in _RESOURCE_ROUTE_TYPES:
        return
    if admission == "nimbus":
        raise RoutingValidationError(f"Nimbus admission routes cannot use {route_type}")
    if strategy == "routewise" or (strategy == "nimbus" and nimbus_routewise):
        return
    if strategy == "nimbus":
        raise RoutingValidationError(
            f"{route_type} routes on a nimbus model require RouteWise on its remote pool "
            "(router_params.routewise)"
        )
    raise RoutingValidationError(
        f"{route_type} routes require routewise strategy (or nimbus with router_params.routewise)"
    )


def adapter_route_type(adapter: Any) -> str:
    """Return the normalized route_type declared on *adapter* (config.provider_type first)."""
    raw_meta = getattr(adapter.config, "route_metadata", None)
    metadata = raw_meta if isinstance(raw_meta, Mapping) else {}
    raw_pt = getattr(adapter.config, "provider_type", None)
    meta_pt = metadata.get("provider_type")
    provider_type = (
        raw_pt
        if isinstance(raw_pt, str) and raw_pt.strip()
        else (meta_pt if isinstance(meta_pt, str) and meta_pt.strip() else "on_demand")
    )
    return provider_type.strip().lower()


def validate_route_for_strategy(
    adapter: Any,
    strategy: str,
    *,
    nimbus_routewise: bool = False,
    expected_model_type: str | None = None,
) -> None:
    """Validate an adapter's model_type, route_type, deployment scope, and admission contract."""
    config = adapter.config
    if expected_model_type is not None:
        raw_mt = getattr(config, "model_type", "chat")
        adapter_model_type = (
            raw_mt.strip().lower() if isinstance(raw_mt, str) and raw_mt.strip() else "chat"
        )
        if adapter_model_type not in _VALID_MODEL_TYPES:
            raise RoutingValidationError(f"unknown model_type {adapter_model_type!r}")
        if adapter_model_type != expected_model_type:
            raise RoutingValidationError(
                f"route model_type {adapter_model_type!r} does not match "
                f"model_type {expected_model_type!r}"
            )
        validate_model_type_for_strategy(adapter_model_type, strategy)
    admission = getattr(config, "admission", None)
    # Other strategies can also host extensions without the gateway's ModelConfig.
    if admission == "nimbus" or isinstance(config, ModelConfig):
        try:
            validate_off_mode(getattr(config, "reasoning_off_mode", "effort_none"), admission)
        except ValueError as exc:
            raise RoutingValidationError(str(exc)) from exc
    validate_route_type_for_strategy(
        adapter_route_type(adapter),
        strategy,
        admission=admission,
        nimbus_routewise=nimbus_routewise,
    )
    if strategy != "nimbus":
        return
    self_hosted = is_local_endpoint(config.base_url, deployment_type=config.deployment_type)
    if self_hosted and admission != "nimbus":
        raise RoutingValidationError(
            "A self-hosted route on a Nimbus model must declare Nimbus admission in the catalog"
        )
    if not self_hosted and admission == "nimbus":
        raise RoutingValidationError("Nimbus admission requires a self-hosted engine")
    if admission == "nimbus":
        modalities = set(getattr(config, "input_modalities", None) or ["text"])
        if modalities - {"text"}:
            raise RoutingValidationError("Nimbus admission routes only support text input")


def validate_hidden_reasoning(adapter: Any) -> None:
    """Refuse a route that hides reasoning without asking for stream usage."""
    if getattr(adapter.config, "hides_reasoning", False) is not True:
        return
    if not isinstance(adapter, OpenAICompatAdapter) or adapter_asks_for_stream_usage(adapter):
        return
    raise RoutingValidationError(
        f"{HIDES_REASONING_NEEDS_STREAM_USAGE}. This route keeps hides_reasoning from the "
        "model catalog, and the route editor cannot set include_usage_in_stream: declare "
        "the route in the model catalog instead"
    )


def committed_model_strategy(
    *,
    is_runtime_model: bool,
    configured_strategy: str,
    model_id: str,
    nimbus_models: Mapping[str, Any],
    stored_strategy: str | None,
) -> str | None:
    """Resolve a model's committed strategy from Nimbus runtime bindings and settings."""
    nimbus = nimbus_models.get(model_id)
    if nimbus and nimbus["active"]:
        return "nimbus"
    if stored_strategy in MODEL_ROUTER_STRATEGIES:
        return stored_strategy
    if is_runtime_model:
        return None
    return configured_strategy


@dataclass(frozen=True, slots=True)
class EndpointSpec:
    """Normalized immutable specification of one model endpoint."""

    model_id: str
    route_id: str
    endpoint_id: str
    origin: _EndpointOrigin
    model_type: str
    route_type: str
    upstream_provider: str
    adapter_kind: str
    key_provider: str
    base_url: str
    provider_model_id: str
    api_key_id: str | None = None
    openrouter_sort: str | None = None
    deployment_type: str = "provider_api"
    deployment_type_inferred: bool = False
    weight: float = 1.0
    disabled: bool = False
    quota_limit: int | None = None
    concurrency_limit: int | None = None
    admission: str | None = None
    admission_lease_socket: str | None = None
    admission_json_formats: bool = False
    capabilities: Mapping[str, Any] | None = None
    capability_override: Mapping[str, Any] | None = None
    pricing: Mapping[str, str] | None = None
    openrouter_endpoint_pricing: Mapping[str, Any] | None = None
    route_provider: str | None = None
    routewise_pool: str | None = None
    quota_pool: str | None = None
    concurrency_pool: str | None = None
    quota_source: Mapping[str, Any] | None = None
    quota_config: Mapping[str, Any] | None = None
    concurrency_config: Mapping[str, Any] | None = None
    extra_route_metadata: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "capabilities",
            "capability_override",
            "pricing",
            "openrouter_endpoint_pricing",
            "quota_source",
            "quota_config",
            "concurrency_config",
            "extra_route_metadata",
        ):
            val = getattr(self, field_name)
            if val is not None:
                object.__setattr__(self, field_name, freeze_value(val))

    def validate(self, *, allow_zero_weight: bool = False) -> None:
        """Validate identifiers, model_type, limits, and weight invariants."""
        if not self.model_id or not self.model_id.strip():
            raise RoutingValidationError("model_id must not be blank")
        if not self.route_id or not self.route_id.strip():
            raise RoutingValidationError("route_id must not be blank")
        if not self.endpoint_id or not self.endpoint_id.strip():
            raise RoutingValidationError("endpoint_id must not be blank")
        if self.model_type not in _VALID_MODEL_TYPES:
            raise RoutingValidationError(f"unknown model_type {self.model_type!r}")
        if not self.provider_model_id or not self.provider_model_id.strip():
            raise RoutingValidationError("provider_model_id must not be blank")
        validate_route_limits(self.route_type, self.quota_limit, self.concurrency_limit)
        if allow_zero_weight:
            _validate_non_negative_weight(self.weight)
        else:
            validate_positive_weight(self.weight)

    def _fingerprint_payload(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "route_id": self.route_id,
            "endpoint_id": self.endpoint_id,
            "origin": self.origin,
            "model_type": self.model_type,
            "route_type": self.route_type,
            "upstream_provider": self.upstream_provider,
            "route_provider": self.route_provider or self.upstream_provider,
            "adapter_kind": self.adapter_kind,
            "key_provider": self.key_provider,
            "base_url": self.base_url,
            "provider_model_id": self.provider_model_id,
            "api_key_id": self.api_key_id,
            "openrouter_sort": self.openrouter_sort,
            "deployment_type": self.deployment_type,
            "deployment_type_inferred": self.deployment_type_inferred,
            "quota_limit": self.quota_limit,
            "concurrency_limit": self.concurrency_limit,
            "routewise_pool": self.routewise_pool,
            "quota_pool": self.quota_pool,
            "concurrency_pool": self.concurrency_pool,
            "quota_source": _json_safe_for_fingerprint(self.quota_source),
            "quota_config": _json_safe_for_fingerprint(self.quota_config),
            "concurrency_config": _json_safe_for_fingerprint(self.concurrency_config),
            "extra_route_metadata": _json_safe_for_fingerprint(self.extra_route_metadata),
            "admission": self.admission,
            "admission_lease_socket": self.admission_lease_socket,
            "admission_json_formats": self.admission_json_formats,
            "capabilities": _canonicalize_capabilities_for_fingerprint(self.capabilities),
            "capability_override": _canonicalize_capabilities_for_fingerprint(
                self.capability_override
            ),
            "pricing": _json_safe_for_fingerprint(self.pricing),
            "openrouter_endpoint_pricing": _json_safe_for_fingerprint(
                self.openrouter_endpoint_pricing
            ),
        }

    def adapter_fingerprint(self) -> str:
        """Return a deterministic SHA-256 digest of spec-level adapter attributes."""
        encoded = json.dumps(
            _json_safe_for_fingerprint(self._fingerprint_payload()),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def effective_adapter_fingerprint(
        self,
        *,
        api_key: str | None = None,
        api_keys: Sequence[str] | None = None,
        template_config: Any | None = None,
    ) -> str:
        """Return the full reuse digest including non-secret credential and template state."""
        payload = {
            "spec": _json_safe_for_fingerprint(self._fingerprint_payload()),
            "credentials": _credential_fingerprint(api_key=api_key, api_keys=api_keys),
            "template": _json_safe_for_fingerprint(_template_fingerprint(template_config)),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class CompiledEndpoint:
    """One validated, compiled endpoint ready for bundle publication."""

    spec: EndpointSpec
    fingerprint: str
    adapter: Any
    reused: bool = False


@dataclass(frozen=True)
class _OpenRouterEndpointPricing:
    """OpenRouter endpoint pricing normalized to USD per million tokens."""

    provider: str
    pricing: dict[str, str]


def _openrouter_endpoint_provider_slug(endpoint: Mapping[str, Any]) -> str | None:
    tag = endpoint.get("tag")
    if isinstance(tag, str) and tag.strip():
        slug = tag.strip().lower()
        if OPENROUTER_PROVIDER_RE.fullmatch(slug):
            return slug
    provider_name = endpoint.get("provider_name")
    if isinstance(provider_name, str) and provider_name.strip():
        slug = re.sub(r"[^a-z0-9_.-]+", "-", provider_name.strip().lower()).strip("-")
        if slug and OPENROUTER_PROVIDER_RE.fullmatch(slug):
            return slug
    return None


def _openrouter_price_per_million(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = Decimal(text) * Decimal("1000000")
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value < 0:
        return None
    normalized = format(value.normalize(), "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized or "0"


def _openrouter_endpoint_pricing(endpoint: Mapping[str, Any]) -> dict[str, str] | None:
    raw_pricing = endpoint.get("pricing")
    if not isinstance(raw_pricing, Mapping):
        return None
    prompt = _openrouter_price_per_million(raw_pricing.get("prompt"))
    completion = _openrouter_price_per_million(raw_pricing.get("completion"))
    if prompt is None or completion is None:
        return None
    cache_writes = _openrouter_price_per_million(raw_pricing.get("input_cache_write")) or "0"
    if 0 < Decimal(cache_writes) < Decimal(prompt):
        # No provider writes a cache for less than plain input. For Gemini, OpenRouter
        # lists the storage alone, which it charges on top of the input price.
        cache_writes = format(Decimal(prompt) + Decimal(cache_writes), "f")
    return {
        "prompt": prompt,
        "completion": completion,
        "image": "0",
        "request": "0",
        "input_cache_reads": _openrouter_price_per_million(raw_pricing.get("input_cache_read"))
        or "0",
        "input_cache_writes": cache_writes,
    }


def _openrouter_provider_matches(slug: str, provider: str) -> bool:
    if slug == provider:
        return True
    return "/" not in provider and slug.split("/", 1)[0] == provider


def _parse_openrouter_endpoint_pricing(
    payload: Mapping[str, Any],
    provider: str,
) -> _OpenRouterEndpointPricing | None:
    """Select the lowest-priced matching endpoint pricing from an OpenRouter discovery payload."""
    pin = provider.strip().lower()
    if not pin:
        return None
    data = payload.get("data")
    endpoints = data.get("endpoints") if isinstance(data, Mapping) else None
    if not isinstance(endpoints, list):
        return None

    exact_matches: list[_OpenRouterEndpointPricing] = []
    base_matches: list[_OpenRouterEndpointPricing] = []
    for endpoint in endpoints:
        if not isinstance(endpoint, Mapping):
            continue
        slug = _openrouter_endpoint_provider_slug(endpoint)
        if not slug:
            continue
        pricing = _openrouter_endpoint_pricing(endpoint)
        if pricing is None:
            continue
        option = _OpenRouterEndpointPricing(provider=slug, pricing=pricing)
        if slug == pin:
            exact_matches.append(option)
        elif _openrouter_provider_matches(slug, pin):
            base_matches.append(option)

    matches = exact_matches or base_matches
    if not matches:
        return None
    return min(
        matches,
        key=lambda option: (
            Decimal(option.pricing["prompt"]) + Decimal(option.pricing["completion"]),
            option.provider,
        ),
    )


def _openrouter_endpoints_url(provider_model_id: str) -> str:
    """Validate and build the OpenRouter per-model endpoint discovery URL."""
    model_id = provider_model_id.strip()
    if not model_id:
        raise RoutingValidationError("provider_model_id must not be blank")
    if not _OPENROUTER_MODEL_ID_RE.fullmatch(model_id):
        raise RoutingValidationError(
            "provider_model_id must be an OpenRouter slug like provider/model"
        )
    encoded_model_id = "/".join(quote(segment, safe="") for segment in model_id.split("/"))
    return f"{OPENROUTER_API_BASE_URL}/models/{encoded_model_id}/endpoints"


async def fetch_openrouter_endpoint_payload(provider_model_id: str) -> dict[str, Any]:
    """Fetch and cache the OpenRouter per-model endpoint discovery payload (HTTP-agnostic)."""
    url = _openrouter_endpoints_url(provider_model_id)
    model_id = provider_model_id.strip()
    now = time.monotonic()
    cached = _OPENROUTER_ENDPOINT_DISCOVERY_CACHE.get(model_id)
    if cached and now - cached[0] < _OPENROUTER_ENDPOINT_DISCOVERY_CACHE_TTL_SEC:
        return cached[1]

    timeout = aiohttp.ClientTimeout(total=_OPENROUTER_ENDPOINT_DISCOVERY_TIMEOUT_SEC)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.get(url, headers=openrouter_attribution_headers()) as response,
        ):
            if response.status >= 400:
                body = (await response.text() or response.reason or "")[:300]
                raise RoutingBadGatewayError(
                    f"OpenRouter provider discovery failed with HTTP {response.status}: {body}",
                    retryable=response.status not in (400, 404),
                )
            payload = await response.json(content_type=None)
    except RoutingBadGatewayError:
        raise
    except (TimeoutError, aiohttp.ClientError) as exc:
        detail = (str(exc) or type(exc).__name__)[:300]
        raise RoutingBadGatewayError(f"OpenRouter provider discovery failed: {detail}") from exc

    _OPENROUTER_ENDPOINT_DISCOVERY_CACHE[model_id] = (now, payload)
    return payload


async def resolve_openrouter_endpoint_pricing_with_status(
    *,
    provider_model_id: str,
    target: ProviderTarget,
    fetcher: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
) -> tuple[dict[str, Any] | None, str | None, RoutingBadGatewayError | None]:
    """Resolve OpenRouter pinned-endpoint pricing alongside pin identity and fetch errors."""
    _base_kind, pinned_provider = parse_openrouter_kind(target.kind)
    if not pinned_provider:
        return None, None, None
    fetch_fn = fetcher if fetcher is not None else fetch_openrouter_endpoint_payload
    try:
        payload = await fetch_fn(provider_model_id)
    except RoutingBadGatewayError as exc:
        logger.warning(
            "Failed to fetch OpenRouter endpoint pricing for model=%s provider=%s: %s",
            provider_model_id,
            pinned_provider,
            exc,
        )
        return None, pinned_provider, exc
    except Exception as exc:
        detail = (str(getattr(exc, "detail", None) or exc) or type(exc).__name__)[:300]
        logger.warning(
            "Failed to fetch OpenRouter endpoint pricing for model=%s provider=%s: %s",
            provider_model_id,
            pinned_provider,
            detail,
        )
        return (
            None,
            pinned_provider,
            RoutingBadGatewayError(
                f"OpenRouter provider discovery failed: {detail}",
                retryable=not isinstance(exc, RoutingValidationError),
            ),
        )
    resolved = _parse_openrouter_endpoint_pricing(payload, pinned_provider)
    if resolved is None:
        logger.warning(
            "OpenRouter endpoint pricing unavailable for model=%s provider=%s",
            provider_model_id,
            pinned_provider,
        )
        return None, pinned_provider, None
    return {"provider": resolved.provider, "pricing": dict(resolved.pricing)}, pinned_provider, None


def _apply_openrouter_endpoint_pricing_to_cfg(
    cfg: dict[str, Any],
    *,
    spec: EndpointSpec,
) -> None:
    """Apply resolved OpenRouter endpoint pricing (or clear stale endpoint pricing) on *cfg*."""
    endpoint_pricing = thaw_value(spec.openrouter_endpoint_pricing)
    existing_meta = cfg.get("route_metadata")
    route_metadata = existing_meta if isinstance(existing_meta, dict) else dict(existing_meta or {})
    if not isinstance(endpoint_pricing, Mapping):
        if route_metadata.get("pricing_source") == "openrouter_endpoint":
            cfg.pop("pricing", None)
            cfg.pop("pricing_schedule", None)
            cfg.pop("pricing_source", None)
            route_metadata.pop("pricing_source", None)
            route_metadata.pop("pricing_provider", None)
            cfg["route_metadata"] = route_metadata
        return
    cfg["pricing"] = dict(endpoint_pricing["pricing"])
    if get_accounting_policy().native:
        cfg["pricing_currency"] = USD
    cfg["pricing_schedule"] = None
    cfg["pricing_source"] = None
    route_metadata["pricing_source"] = "openrouter_endpoint"
    route_metadata["pricing_provider"] = str(endpoint_pricing["provider"])
    cfg["route_metadata"] = route_metadata


def url_origin(url: str | None) -> _UrlOrigin | None:
    """Return ``(scheme, host, port)`` for *url*, treating scheme-less URLs as ``https``."""
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    try:
        parsed = urlparse(cleaned if "://" in cleaned else f"https://{cleaned.lstrip('/')}")
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    default_port = _DEFAULT_PORTS.get(scheme)
    if not parsed.hostname or default_port is None:
        return None
    return (
        scheme,
        parsed.hostname.rstrip(".").lower(),
        default_port if port is None else port,
    )


def origin_text(origin: _UrlOrigin) -> str:
    """Format *origin* as a normalized URL prefix, omitting default ports."""
    scheme, host, port = origin
    shown = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown}" if port == _DEFAULT_PORTS[scheme] else f"{scheme}://{shown}:{port}"


def _reset_unresolved_host_state() -> None:
    """Clear the negative DNS cache used during background rebuilds (for tests)."""
    _UNRESOLVED_HOSTS.clear()


def normalize_base_url(base_url: str) -> str:
    """Trim *base_url* and add an ``https://`` scheme when omitted."""
    cleaned = base_url.strip()
    if not cleaned:
        raise RoutingValidationError("base_url must not be blank")
    if "://" not in cleaned:
        return f"https://{cleaned.lstrip('/')}"
    return cleaned


def canonical_base_url(base_url: str | None) -> str | None:
    """Normalize a base URL down to the canonical origin and path sent upstream."""
    if not base_url:
        return None
    cleaned = base_url.strip()
    if "?" in cleaned or "#" in cleaned:
        return None
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme:
        return cleaned.rstrip("/")
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    if (scheme, port) in {("https", 443), ("http", 80)}:
        netloc = netloc.rsplit(":", 1)[0]
    return urlunsplit((scheme, netloc, parts.path.rstrip("/"), "", ""))


async def resolve_base_url_host(
    hostname: str,
    port: int | None,
    *,
    rebuilt: bool,
    dns_timeout_sec: float | None = None,
    unresolved_retry_sec: float | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    getaddrinfo_fn: Callable[..., Any] | None = None,
) -> list[str]:
    """Resolve *hostname* to IP strings with timeout and unresolved-host retry backoff."""
    effective_timeout = _BASE_URL_DNS_TIMEOUT_SEC if dns_timeout_sec is None else dns_timeout_sec
    effective_retry = (
        _UNRESOLVED_HOST_RETRY_SEC if unresolved_retry_sec is None else unresolved_retry_sec
    )
    held = _UNRESOLVED_HOSTS.get(hostname)
    if rebuilt and held is not None and monotonic_fn() - held[0] < effective_retry:
        raise BaseUrlNotResolvedError(held[1])
    lookup = getaddrinfo_fn if getaddrinfo_fn is not None else socket.getaddrinfo
    try:
        resolved = await asyncio.wait_for(
            asyncio.to_thread(lookup, hostname, port, type=socket.SOCK_STREAM),
            timeout=effective_timeout,
        )
    except (TimeoutError, socket.gaierror) as exc:
        detail = (
            "base_url host resolution timed out"
            if isinstance(exc, TimeoutError)
            else "base_url host could not be resolved"
        )
        if rebuilt:
            now = monotonic_fn()
            for host, (failed_at, _detail) in list(_UNRESOLVED_HOSTS.items()):
                if now - failed_at >= effective_retry:
                    del _UNRESOLVED_HOSTS[host]
            _UNRESOLVED_HOSTS[hostname] = (now, detail)
        raise BaseUrlNotResolvedError(detail) from exc
    _UNRESOLVED_HOSTS.pop(hostname, None)
    return [str(result[4][0]) for result in resolved]


async def validate_base_url(
    base_url: str,
    *,
    rebuilt: bool = False,
    dns_timeout_sec: float | None = None,
    unresolved_retry_sec: float | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
    resolve_host_fn: Callable[..., Any] | None = None,
) -> str:
    """Validate and normalize *base_url* without FastAPI dependencies."""
    cleaned = normalize_base_url(base_url)
    try:
        parsed = urlparse(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise RoutingValidationError("base_url must be a valid URL") from exc
    if not parsed.netloc or not parsed.hostname:
        raise RoutingValidationError("base_url must include a host")
    if parsed.username or parsed.password:
        raise RoutingValidationError("base_url must not include credentials")
    if parsed.query or parsed.fragment:
        raise RoutingValidationError(_QUERY_OR_FRAGMENT_DETAIL)
    if parsed.scheme not in {"http", "https"}:
        raise RoutingValidationError("base_url must use http or https")

    hostname = parsed.hostname.rstrip(".").lower()
    if is_metadata_hostname(hostname):
        raise RoutingValidationError("base_url host is not allowed")

    try:
        addresses = [str(parse_ip(hostname))]
    except ValueError:
        if resolve_host_fn is not None:
            addresses = await resolve_host_fn(hostname, parsed.port, rebuilt=rebuilt)
        else:
            addresses = await resolve_base_url_host(
                hostname,
                parsed.port,
                rebuilt=rebuilt,
                dns_timeout_sec=dns_timeout_sec,
                unresolved_retry_sec=unresolved_retry_sec,
                monotonic_fn=monotonic_fn,
            )

    for address in addresses:
        refusal = upstream_refusal(address)
        if refusal == "invalid":
            raise RoutingValidationError("base_url host resolved to an invalid address")
        if refusal == "metadata":
            raise RoutingValidationError("base_url host is not allowed")
        if refusal == "private" and not rebuilt:
            raise PrivateUpstreamRefusedError(
                "base_url host is a private, loopback or link-local address, which this "
                "deployment does not allow (ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS)"
            )
    return cleaned


def _default_base_url_host(target: ProviderTarget) -> str | None:
    if not target.default_base_url:
        return None
    parsed = urlparse(target.default_base_url)
    return parsed.hostname.rstrip(".").lower() if parsed.hostname else None


def validate_base_url_for_target(target: ProviderTarget, base_url: str) -> None:
    """Refuse a base_url whose hostname belongs to a different built-in provider."""
    hostname = urlparse(base_url).hostname
    if hostname is None:
        return
    normalized_host = hostname.rstrip(".").lower()
    expected_host = _default_base_url_host(target)
    if expected_host and normalized_host == expected_host:
        return
    target_provider = primary_provider_for_target(target)
    for other in PROVIDER_TARGETS.values():
        other_provider = primary_provider_for_target(other)
        if other_provider == target_provider:
            continue
        if normalized_host == _default_base_url_host(other):
            raise RoutingValidationError(
                f"base_url host belongs to provider {other_provider!r}, not {target_provider!r}"
            )


def refuse_openrouter_pin_elsewhere(target: ProviderTarget, base_url: str) -> None:
    """Refuse an unknown-provider fallback OpenRouter pin when its URL is not OpenRouter."""
    pin = openrouter_pin_for_target(target)
    if pin is None or target.provider != pin or pin in PROVIDER_TARGETS:
        return
    allowed = url_origin(OPENROUTER_API_BASE_URL)
    origin = url_origin(base_url)
    if allowed is not None and origin == allowed:
        return
    where = origin_text(origin) if origin is not None else repr(base_url)
    openrouter = origin_text(allowed) if allowed is not None else OPENROUTER_API_BASE_URL
    raise RoutingValidationError(
        f"No provider named {pin!r} is defined here, so this route would be an OpenRouter "
        f"route pinned to {pin!r}, which sends this deployment's OpenRouter keys and goes "
        f"only to {openrouter}, not {where}. Create the provider first."
    )


def _live_adapter_credential_fingerprint(adapter: Any) -> str:
    pool = getattr(adapter, "_key_pool", None)
    if pool is not None:
        return _credential_fingerprint(api_key=None, api_keys=pool.snapshot_keys())
    cfg = getattr(adapter, "config", None)
    return _credential_fingerprint(
        api_key=getattr(cfg, "api_key", None),
        api_keys=getattr(cfg, "api_keys", None),
    )


def _live_adapter_matches(
    adapter: Any,
    *,
    expected_cred_fp: str,
    spec: EndpointSpec,
) -> bool:
    if _live_adapter_credential_fingerprint(adapter) != expected_cred_fp:
        return False
    cfg = getattr(adapter, "config", None)
    if spec.route_type == "quota" and spec.quota_limit is not None:
        quota = getattr(cfg, "quota", None) or {}
        if quota.get("limit") != spec.quota_limit:
            return False
    if spec.route_type == "concurrency" and spec.concurrency_limit is not None:
        conc = getattr(cfg, "concurrency", None) or {}
        if conc.get("limit") != spec.concurrency_limit:
            return False
    return True


def _validate_endpoint_target_and_admission(spec: EndpointSpec, target: ProviderTarget) -> None:
    base_kind, _pinned = parse_openrouter_kind(spec.adapter_kind)
    target_base_kind, _target_pinned = parse_openrouter_kind(target.kind)
    if spec.origin == "nimbus_local" or spec.admission == "nimbus":
        if (
            spec.model_type != "chat"
            or spec.deployment_type != "self_hosted"
            or not (spec.admission_lease_socket and spec.admission_lease_socket.strip())
            or base_kind == "openrouter"
            or base_kind in ADAPTER_FACTORIES
        ):
            raise RoutingValidationError(
                "Nimbus admission requires a self_hosted SGLang/OpenAICompat chat route "
                "with admission_lease_socket"
            )
        return

    refuse_openrouter_pin_elsewhere(target, spec.base_url)
    if spec.origin == "runtime_candidate":
        validate_base_url_for_target(target, spec.base_url)
        if spec.adapter_kind != target.kind:
            raise RoutingValidationError(
                f"runtime candidate adapter_kind {spec.adapter_kind!r} does not match "
                f"provider target kind {target.kind!r}"
            )
        if spec.key_provider != target.key_provider:
            raise RoutingValidationError(
                f"runtime candidate key_provider {spec.key_provider!r} does not match "
                f"provider target key_provider {target.key_provider!r}"
            )
    elif (
        base_kind != target_base_kind
        and base_kind != "openai_compat"
        # A provider may have a second kind, and a route keeps the one it was built with.
        and current_provider_name(base_kind) != target.provider
        and not (
            spec.origin == "catalog_override"
            and base_kind not in ADAPTER_FACTORIES
            and base_kind != "openrouter"
            and target_base_kind not in ADAPTER_FACTORIES
            and target_base_kind != "openrouter"
        )
    ):
        raise RoutingValidationError(
            f"adapter_kind {spec.adapter_kind!r} is incompatible with target {target.kind!r}"
        )


def _install_withheld_empty_key_pool(adapter: Any, fallback_label: str) -> None:
    if not isinstance(adapter, OpenAICompatAdapter) and not hasattr(adapter, "_key_pool"):
        raise RoutingConflictError("Provider key is disabled")
    label = getattr(adapter, "_key_pool_provider_label", None) or fallback_label
    pool = KeyPool(keys=["__withheld_key_placeholder__"], provider_label=label)
    pool.remove_key("__withheld_key_placeholder__")
    adapter._key_pool = pool


def compile_endpoint(
    spec: EndpointSpec,
    *,
    strategy: str,
    remote_routewise: bool = False,
    expected_model_type: str | None = None,
    existing_by_fingerprint: Mapping[str, Any] | None = None,
    api_key: str | None = None,
    api_keys: list[str] | None = None,
    fingerprint_api_keys: list[str] | None = None,
    template_config: ModelConfig | None = None,
    adapter_factory: Callable[[str, dict[str, Any]], Any] = _make_adapter,
) -> CompiledEndpoint:
    """Compile one ``EndpointSpec`` into a ``CompiledEndpoint``, reusing matching live adapters."""
    spec.validate(allow_zero_weight=True)
    if spec.origin == "nimbus_local":
        target = ProviderTarget("sglang", "SGLang", "sglang", "sglang", spec.base_url)
    elif (
        spec.origin == "catalog"
        and spec.upstream_provider not in PROVIDER_TARGETS
        and provider_registry.get_provider_definition(spec.upstream_provider) is None
        and parse_openrouter_kind(spec.adapter_kind)[0] != "openrouter"
    ):
        target = ProviderTarget(
            provider=spec.upstream_provider,
            label=spec.upstream_provider,
            kind=spec.adapter_kind,
            key_provider=spec.key_provider,
            default_base_url=base_url_with_provider_default(spec.upstream_provider, ""),
        )
    else:
        target = target_for_provider(spec.upstream_provider)
        if spec.origin == "runtime_candidate":
            validate_create_route_type_for_provider(spec.route_type, spec.upstream_provider)
    validate_resource_route_target(spec.route_type, target)
    _validate_endpoint_target_and_admission(spec, target)

    fp_keys = api_keys if fingerprint_api_keys is None else fingerprint_api_keys
    expected_cred_fp = _credential_fingerprint(api_key=api_key, api_keys=fp_keys)
    declared_cred_fp = _credential_fingerprint(api_key=api_key, api_keys=api_keys)
    fingerprint = spec.effective_adapter_fingerprint(
        api_key=api_key,
        api_keys=fp_keys,
        template_config=template_config,
    )
    if declared_cred_fp != expected_cred_fp:
        fingerprint = f"{fingerprint}:declared={declared_cred_fp}"
    if existing_by_fingerprint is not None and fingerprint in existing_by_fingerprint:
        reused_adapter = existing_by_fingerprint[fingerprint]
        if _live_adapter_matches(reused_adapter, expected_cred_fp=expected_cred_fp, spec=spec):
            validate_route_for_strategy(
                reused_adapter,
                strategy,
                nimbus_routewise=remote_routewise,
                expected_model_type=expected_model_type or spec.model_type,
            )
            validate_hidden_reasoning(reused_adapter)
            return CompiledEndpoint(
                spec=spec,
                fingerprint=fingerprint,
                adapter=reused_adapter,
                reused=True,
            )

    same_prov = False
    same_endpoint = False
    same_catalog_identity = False
    cfg: dict[str, Any] = {}
    if template_config is not None:
        tpl_meta = getattr(template_config, "route_metadata", None) or {}
        tpl_provider = str(
            tpl_meta.get("upstream_provider") or getattr(template_config, "provider", "")
        )
        tpl_url = canonical_base_url(getattr(template_config, "base_url", None))
        spec_url = canonical_base_url(spec.base_url)
        same_prov = bool(
            spec.origin in ("catalog", "catalog_override")
            and same_upstream_target(target, tpl_provider)
        )
        same_endpoint = bool(same_prov and spec_url is not None and spec_url == tpl_url)
        cfg = _config_to_dict(
            template_config,
            strip_route_capabilities=not same_endpoint,
            same_provider=same_prov,
        )
        if spec.origin in ("catalog", "catalog_override"):
            tpl_model_id = getattr(template_config, "provider_model_id", None) or getattr(
                template_config, "id", None
            )
            same_catalog_identity = bool(same_endpoint and spec.provider_model_id == tpl_model_id)
            cfg["reasoning_effort_declared"] = bool(
                same_catalog_identity
                and getattr(template_config, "reasoning_effort_declared", True)
            )
        if (
            same_endpoint
            and spec.endpoint_id == getattr(template_config, "endpoint_id", None)
            and getattr(template_config, "null_cache_details_means_miss", False)
        ):
            cfg["null_cache_details_means_miss"] = True

    route_metadata: dict[str, Any] = (
        thaw_value(spec.extra_route_metadata) if spec.extra_route_metadata is not None else {}
    )
    analytics_label = route_metadata.pop("_analytics_label", None)
    direct_relabelled_catalog = False
    if analytics_label is None and spec.origin in ("catalog", "catalog_override"):
        if template_config is not None:
            if spec.extra_route_metadata is None:
                analytics_label = _relabelled_analytics_label(template_config)
        elif spec.origin == "catalog" and spec.route_provider:
            try:
                base_up, _pin = parse_openrouter_kind(spec.upstream_provider)
            except ValueError:
                base_up = spec.upstream_provider
            if spec.route_provider != base_up:
                analytics_label = spec.route_provider
                direct_relabelled_catalog = True
    provider_for_cfg = (
        str(analytics_label) if analytics_label else model_config_provider_for_target(target)
    )
    route_metadata.update(
        {
            "route_id": spec.route_id,
            "key_provider": spec.key_provider,
            "route_provider": (
                spec.upstream_provider
                if direct_relabelled_catalog
                else (spec.route_provider or spec.upstream_provider)
            ),
            "upstream_provider": spec.upstream_provider,
            "provider_type": spec.route_type,
            "openrouter_sort": spec.openrouter_sort,
            "api_key_id": spec.api_key_id,
            "runtime_candidate": spec.origin == "runtime_candidate",
            "adapter_fingerprint": fingerprint,
            "adapter_base_fingerprint": spec.adapter_fingerprint(),
        }
    )

    withheld_empty_pool = api_key is None and api_keys is not None and len(api_keys) == 0
    cfg.update(
        {
            "id": spec.model_id,
            "name": spec.model_id,
            "model_type": spec.model_type,
            "provider": provider_for_cfg,
            "base_url": spec.base_url,
            "deployment_type": spec.deployment_type,
            "deployment_type_inferred": spec.deployment_type_inferred,
            "admission": spec.admission,
            "admission_lease_socket": spec.admission_lease_socket,
            "admission_json_formats": spec.admission_json_formats,
            "api_key": None if withheld_empty_pool else api_key,
            "api_keys": (
                None if withheld_empty_pool else (list(api_keys) if api_keys is not None else None)
            ),
            "provider_model_id": spec.provider_model_id,
            "openrouter_sort": spec.openrouter_sort,
            "endpoint_id": spec.endpoint_id,
            "provider_type": spec.route_type,
            "routewise_pool": spec.routewise_pool,
            "quota_pool": spec.quota_pool,
            "quota_source": thaw_value(spec.quota_source),
            "quota": thaw_value(spec.quota_config),
            "concurrency_pool": spec.concurrency_pool,
            "concurrency": thaw_value(spec.concurrency_config),
            "route_metadata": route_metadata,
        }
    )
    if spec.pricing is not None:
        cfg["pricing"] = thaw_value(spec.pricing)
        if spec.origin == "catalog_override":
            cfg["pricing_schedule"] = None
            cfg["pricing_source"] = None
    if not same_prov:
        apply_target_adapter_defaults(cfg, target)
    if spec.origin in ("runtime_candidate", "catalog_override") and spec.pricing is None:
        _apply_openrouter_endpoint_pricing_to_cfg(cfg, spec=spec)
    if spec.capabilities is not None:
        cfg.update(_capability_config_fields(spec.capabilities, declared=True))
        route_metadata["declared_capabilities"] = True
    elif spec.origin == "runtime_candidate":
        route_metadata.pop("declared_capabilities", None)
        if template_config is not None:
            cfg.update(
                _capability_config_fields(
                    {
                        **_baseline_capabilities_from_config(template_config),
                        EFFORT_MAP_FIELD: None,
                        "reasoning_off_mode": None,
                    },
                    declared=False,
                )
            )
    elif spec.origin in ("catalog", "catalog_override") and template_config is not None:
        tpl_meta_caps = getattr(template_config, "route_metadata", None) or {}
        if "capability_baseline" in tpl_meta_caps:
            true_baseline = _baseline_capabilities_from_config(template_config)
            base_declared = bool(
                tpl_meta_caps.get("capability_baseline_token_limits_declared", False)
            )
            cfg["reasoning_off_mode"] = true_baseline.get("reasoning_off_mode", "effort_none")
            cfg.update(_capability_config_fields(true_baseline, declared=base_declared))
            cfg[EFFORT_MAP_FIELD] = dict(true_baseline.get(EFFORT_MAP_FIELD) or {})
    if (
        cfg.get("strict_reasoning")
        and spec.origin == "catalog_override"
        and not same_catalog_identity
        and spec.capabilities is None
    ):
        cfg.pop(EFFORT_MAP_FIELD, None)
        cfg.pop("reasoning_off_mode", None)
    baseline_effort = cfg.get(EFFORT_MAP_FIELD)
    if spec.capability_override is not None:
        baseline_caps: dict[str, Any] = {
            "context_length": int(cfg.get("context_length", 128_000)),
            "max_output_length": int(cfg.get("max_output_length", 4096)),
            "input_modalities": list(cfg.get("input_modalities") or ["text"]),
            "supports_tools": bool(cfg.get("supports_tools", True)),
        }
        if cfg.get("reasoning_off_mode", "effort_none") != "effort_none":
            baseline_caps["reasoning_off_mode"] = cfg["reasoning_off_mode"]
        if baseline_effort:
            baseline_caps[EFFORT_MAP_FIELD] = dict(baseline_effort)
        route_metadata["capability_baseline"] = baseline_caps
        route_metadata["capability_baseline_token_limits_declared"] = bool(
            cfg.get("token_limits_declared", False)
        )
        override_fields = _capability_config_fields(spec.capability_override, declared=True)
        if spec.capability_override.get(EFFORT_MAP_FIELD) is None and baseline_effort:
            override_fields[EFFORT_MAP_FIELD] = dict(baseline_effort)
        cfg.update(override_fields)
    if spec.origin == "nimbus_local":
        cfg.update(
            admission="nimbus",
            admission_lease_socket=spec.admission_lease_socket,
            input_modalities=["text"],
        )
    if spec.route_type == "quota":
        if cfg["quota_pool"] is None and cfg["quota_source"] is None:
            quota_pool = f"{spec.route_id}:runtime-quota"
            cfg["quota_pool"] = quota_pool
            cfg["quota_source"] = {
                "provider": "local",
                "usage_label": f"routewise:{quota_pool}",
                "unit": "requests",
            }
            cfg["route_metadata"]["local_quota_fallback"] = True
        if spec.quota_limit is not None:
            quota_cfg = dict(cfg["quota"] or {})
            quota_cfg["limit"] = spec.quota_limit
            cfg["quota"] = quota_cfg
    elif spec.route_type == "concurrency":
        if cfg["concurrency_pool"] is None:
            cfg["concurrency_pool"] = f"{spec.route_id}:runtime-concurrency"
        if spec.concurrency_limit is not None:
            conc_cfg = dict(cfg["concurrency"] or {})
            conc_cfg["limit"] = spec.concurrency_limit
            cfg["concurrency"] = conc_cfg

    adapter = adapter_factory(spec.adapter_kind, cfg)
    if withheld_empty_pool:
        _install_withheld_empty_key_pool(adapter, spec.key_provider)
    explicit_effort = bool(
        (spec.capabilities and read_effort_map(thaw_value(spec.capabilities.get(EFFORT_MAP_FIELD))))
        or (
            spec.capability_override
            and read_effort_map(thaw_value(spec.capability_override.get(EFFORT_MAP_FIELD)))
        )
    )
    if cfg.get(EFFORT_MAP_FIELD) and not getattr(adapter, "forwards_reasoning_effort", False):
        if explicit_effort and spec.capability_override is None:
            raise RoutingValidationError(
                f"{EFFORT_MAP_FIELD} on model {spec.model_id!r}, route {spec.route_id!r}: "
                "this adapter does not send reasoning_effort, so there is nothing to translate"
            )
        setattr(adapter.config, EFFORT_MAP_FIELD, {})
    validate_route_for_strategy(
        adapter,
        strategy,
        nimbus_routewise=remote_routewise,
        expected_model_type=expected_model_type or spec.model_type,
    )
    validate_hidden_reasoning(adapter)
    return CompiledEndpoint(
        spec=spec,
        fingerprint=fingerprint,
        adapter=adapter,
        reused=False,
    )
