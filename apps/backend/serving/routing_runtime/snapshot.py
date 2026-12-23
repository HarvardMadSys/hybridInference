"""Stored routing row readers and detached PostgreSQL model strategy snapshots."""

from __future__ import annotations

import inspect
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Self

from serving.adapters.upstream_limiter import resolve_deployment_classification
from serving.config import nimbus_instances, nimbus_routes, revisions
from serving.config.disabled_providers import DisabledProviderResolver
from serving.config.offload_routes import (
    OffloadPolicy,
    OffloadRouteResolver,
    decode_offload_policy,
    encode_offload_policy,
    offload_route_setting_key,
)
from serving.config.route_states import RouteState, RouteStateResolver
from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY
from serving.config.settings import get_settings
from serving.config.weight_overrides import WeightOverrideResolver
from serving.schemas_admin import RuntimeModelCapabilities
from serving.utils.logging import get_logger

from .errors import RoutingConflictError, RoutingUnavailableError

try:
    from routing.routewise.config import RouteWiseConfig
    from serving.config.routewise_model_settings import (
        ROUTEWISE_SETTING_FIELDS,
        ROUTEWISE_SETTING_KEYS,
        _coerce_setting_value,
        model_routewise_setting_key,
        model_routewise_setting_keys,
    )
except ImportError:  # pragma: no cover - RouteWise optional in minimal installs
    RouteWiseConfig = None  # type: ignore[assignment,misc]
    ROUTEWISE_SETTING_FIELDS = {}
    ROUTEWISE_SETTING_KEYS = ()

    def _coerce_setting_value(_key: str, raw: Any) -> Any:
        return raw

    def model_routewise_setting_key(routewise_key: str, canonical_model_id: str) -> str:
        return f"model_routewise_setting:{routewise_key}:{canonical_model_id}"

    def model_routewise_setting_keys(_canonical_model_id: str) -> tuple[str, ...]:
        return ()


logger = get_logger(__name__)

__all__ = [
    "MODEL_REQUIRED_ROLE_SETTING_PREFIX",
    "MODEL_ROUTER_STRATEGIES",
    "MODEL_ROUTER_STRATEGY_SETTING_PREFIX",
    "PROVIDERS_SCOPE",
    "ROUTEWISE_DEFAULTS_SCOPE",
    "RoutingModelSnapshot",
    "SnapshotStamp",
    "candidate_restore_sort_key",
    "candidate_row_args",
    "freeze_value",
    "has_async_store_method",
    "model_required_role_setting_key",
    "model_strategy_setting_key",
    "normalize_runtime_model_capabilities",
    "normalize_runtime_model_pricing",
    "thaw_value",
]

#: The counter that provider definitions, provider keys and env-key state share.
PROVIDERS_SCOPE = "@providers"
#: The counter that global RouteWise runtime settings share.
ROUTEWISE_DEFAULTS_SCOPE = "@routewise_defaults"
MODEL_ROUTER_STRATEGY_SETTING_PREFIX = "model_router_strategy:"
MODEL_REQUIRED_ROLE_SETTING_PREFIX = "model_required_role:"
MODEL_ROUTER_STRATEGIES = {"fixed", "routewise"}


def freeze_value(value: Any) -> Any:
    """Recursively freeze mappings, lists, and sets into read-only containers."""
    if isinstance(value, MappingProxyType):
        return value
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(freeze_value(v) for v in value)
    if isinstance(value, tuple):
        return tuple(freeze_value(v) for v in value)
    if isinstance(value, set):
        return frozenset(freeze_value(v) for v in value)
    return value


def thaw_value(value: Any) -> Any:
    """Recursively copy read-only containers back into plain mutable Python objects."""
    if isinstance(value, Mapping):
        return {k: thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [thaw_value(v) for v in value]
    if isinstance(value, list):
        return [thaw_value(v) for v in value]
    if isinstance(value, frozenset):
        return {thaw_value(v) for v in value}
    return value


def has_async_store_method(store: Any, name: str) -> bool:
    """Return True when *store* provides a real callable async method *name*."""
    if store is None:
        return False
    method = getattr(store, name, None)
    if method is None or not callable(method):
        return False
    if inspect.iscoroutinefunction(method):
        return True
    # Detect AsyncMock / unittest.mock wraps without treating bare MagicMock attributes as real.
    cls_name = type(method).__name__
    if "AsyncMock" in cls_name:
        return True
    return type(store).__name__ != "MagicMock" and not cls_name.startswith("MagicMock")


def model_strategy_setting_key(model_id: str) -> str:
    """Return the site_settings key storing *model_id*'s router strategy override."""
    return f"{MODEL_ROUTER_STRATEGY_SETTING_PREFIX}{model_id}"


def model_required_role_setting_key(model_id: str) -> str:
    """Return the site_settings key storing *model_id*'s required role."""
    return f"{MODEL_REQUIRED_ROLE_SETTING_PREFIX}{model_id}"


@dataclass(frozen=True, slots=True)
class SnapshotStamp:
    """Four-axis publication freshness stamp for an out-of-transaction routing build.

    ``epoch`` is an opaque random hex string generated by PostgreSQL; it has no
    ordering and must only be compared for equality.
    """

    epoch: str
    model_revision: int = 0
    provider_revision: int = 0
    routewise_defaults_revision: int = 0

    def same_epoch(self, other: SnapshotStamp | revisions.SourceVersion) -> bool:
        """Compare epochs strictly by equality (never ordering)."""
        return self.epoch == other.epoch

    def matches_observed(self, current: SnapshotStamp) -> bool:
        """Return whether a candidate built from this stamp matches all four live axes."""
        return (
            self.epoch == current.epoch
            and self.model_revision == current.model_revision
            and self.provider_revision == current.provider_revision
            and self.routewise_defaults_revision == current.routewise_defaults_revision
        )


def normalize_runtime_model_pricing(raw: Any) -> dict[str, str]:
    """Validate and normalize runtime model pricing into a string map."""
    raw = thaw_value(raw)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("runtime model pricing must be a JSON object") from exc
    if not isinstance(raw, Mapping):
        raise ValueError("runtime model pricing is required")

    required_keys = ("prompt", "completion")
    missing = [key for key in required_keys if key not in raw]
    if missing:
        raise ValueError(f"runtime model pricing missing: {', '.join(missing)}")

    pricing: dict[str, str] = {}
    for key, value in raw.items():
        key_text = str(key).strip()
        value_text = str(value).strip()
        if not key_text:
            raise ValueError("runtime model pricing keys must not be blank")
        try:
            parsed = float(value_text)
        except ValueError as exc:
            raise ValueError(f"runtime model pricing.{key_text} must be numeric") from exc
        if not math.isfinite(parsed) or parsed < 0:
            raise ValueError(
                f"runtime model pricing.{key_text} must be a non-negative finite number"
            )
        pricing[key_text] = value_text
    return pricing


def normalize_runtime_model_capabilities(raw: Any) -> dict[str, Any] | None:
    """Return a runtime model's declared capabilities, or None if none were declared."""
    raw = thaw_value(raw)
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("runtime model capabilities must be a JSON object") from exc
    return RuntimeModelCapabilities.model_validate(raw).model_dump(exclude_none=True)


def _stored_capabilities(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return the capabilities a stored runtime route declared, or None to restore without."""
    try:
        return normalize_runtime_model_capabilities(row.get("capabilities"))
    except ValueError as exc:
        logger.warning(
            "Ignoring invalid stored capabilities for model=%s route_id=%s; "
            "restoring the route without them: %s",
            row.get("model_id"),
            row.get("route_id"),
            exc,
        )
        return None


def candidate_restore_sort_key(row: Mapping[str, Any]) -> tuple[str, bool, str]:
    """Order stored candidate rows so pricing-bearing seed routes restore first."""
    try:
        normalize_runtime_model_pricing(row.get("pricing"))
        missing_runtime_pricing = False
    except ValueError:
        missing_runtime_pricing = True
    return (
        str(row["model_id"]),
        missing_runtime_pricing,
        str(row["route_id"]),
    )


def candidate_row_args(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return normalized build arguments from a stored runtime route candidate row."""
    resolved_type, resolved_inferred = resolve_deployment_classification(
        row.get("deployment_type"),
        str(row["base_url"]),
        inferred=bool(row.get("deployment_type_inferred", False)),
    )
    return {
        "model_id": str(row["model_id"]),
        "route_id": str(row["route_id"]),
        "route_type": str(row["route_type"]),
        "upstream_provider": str(row["provider"]),
        "openrouter_sort": row.get("openrouter_sort"),
        "base_url": str(row["base_url"]),
        "api_key_id": row.get("api_key_id"),
        "provider_model_id": str(row["provider_model_id"]),
        "quota_limit": row.get("quota_limit"),
        "concurrency_limit": row.get("concurrency_limit"),
        "weight": float(row["weight"]),
        "deployment_type": resolved_type,
        "deployment_type_inferred": resolved_inferred,
        "endpoint_id": row.get("endpoint_id"),
        "capabilities": _stored_capabilities(row),
    }


async def _read_scope(conn: Any, model_id: str) -> dict[str, int]:
    rows = await conn.fetch(
        "SELECT model_id, revision FROM routing_config_revisions WHERE model_id = ANY($1::text[])",
        [model_id, PROVIDERS_SCOPE, ROUTEWISE_DEFAULTS_SCOPE],
    )
    return {str(row["model_id"]): int(row["revision"]) for row in rows}


def _write_lock_scope(scope: Mapping[str, int], model_id: str) -> dict[str, int]:
    return {k: int(v) for k, v in scope.items() if k in (model_id, PROVIDERS_SCOPE)}


def _build_detached_weights(
    model_id: str, weight_overrides: Mapping[str, float]
) -> WeightOverrideResolver:
    resolver = WeightOverrideResolver(None)
    for endpoint_id, weight in weight_overrides.items():
        resolver.set_override(model_id, endpoint_id, weight)
    return resolver


def _build_detached_states(
    route_states: Mapping[tuple[str, str], RouteState],
) -> RouteStateResolver:
    resolver = RouteStateResolver(None)
    resolver._states = dict(route_states)
    resolver._load_state = "loaded"
    return resolver


def _build_detached_providers(disabled_providers: frozenset[str]) -> DisabledProviderResolver:
    resolver = DisabledProviderResolver(None)
    resolver._disabled = frozenset(disabled_providers)
    return resolver


def _extract_state_map(
    raw_states: Any,
    *,
    model_id: str | None = None,
) -> dict[tuple[str, str], RouteState]:
    state_map: dict[tuple[str, str], RouteState] = {}
    for row in raw_states or ():
        row_model_id = str(row["model_id"])
        if model_id is not None and row_model_id != model_id:
            continue
        state = RouteState(
            disabled=bool(row["disabled"]),
            removed=bool(row["removed"]),
        )
        if state.disabled or state.removed:
            state_map[(row_model_id, str(row["route_id"]))] = state
    return state_map


def _extract_disabled_set(raw_disabled: Any) -> frozenset[str]:
    return frozenset(
        str(item["provider"] if isinstance(item, Mapping) else item)
        for item in (raw_disabled or ())
        if str(item["provider"] if isinstance(item, Mapping) else item)
    )


def _extract_bound_db_keys(
    all_config_rows: Any,
    all_candidate_rows: Any,
    settings_map: Mapping[str, str],
) -> frozenset[str] | None:
    if all_config_rows is None or all_candidate_rows is None:
        return None
    bound_key_ids: set[str] = set()
    for row in (*all_config_rows, *all_candidate_rows):
        kid = row.get("api_key_id")
        if isinstance(kid, str) and kid and not kid.startswith("env:"):
            bound_key_ids.add(kid)
    raw_nimbus_doc = settings_map.get(nimbus_routes.SETTING_KEY)
    if raw_nimbus_doc:
        bound_key_ids.update(nimbus_routes.pinned_keys(nimbus_routes.decode(raw_nimbus_doc)))
    return frozenset(bound_key_ids)


@dataclass(frozen=True)
class RoutingModelSnapshot:
    """Detached routing snapshot read once before validation or out-of-transaction build.

    Holds no database connection, transaction-bound store, or live mutable
    resolver reference. ``weights``, ``states``, and ``providers`` are detached
    store-less views built from the same consistent read.
    """

    model_id: str
    version: revisions.SourceVersion
    scope: dict[str, int]
    settings: dict[str, str]
    candidates: list[dict[str, Any]]
    configs: dict[str, dict[str, Any]]
    capabilities: list[dict[str, Any]]
    weights: WeightOverrideResolver
    states: RouteStateResolver
    providers: DisabledProviderResolver
    stamp: SnapshotStamp = field(default_factory=lambda: SnapshotStamp(epoch=""))
    weight_overrides: Mapping[str, float] = field(default_factory=lambda: MappingProxyType({}))
    route_states: Mapping[tuple[str, str], RouteState] = field(
        default_factory=lambda: MappingProxyType({})
    )
    disabled_providers: frozenset[str] = frozenset()
    visibility_override: str | None = None
    bound_db_key_ids: frozenset[str] | None = None
    settings_audit: Mapping[str, tuple[str | None, Any]] = field(
        default_factory=lambda: MappingProxyType({})
    )

    @classmethod
    def _assemble(
        cls,
        *,
        model_id: str,
        version: revisions.SourceVersion,
        scope_dict: dict[str, int],
        settings_map: dict[str, str],
        settings_audit_map: dict[str, tuple[str | None, Any]],
        candidate_rows: Any,
        config_rows: Any,
        capability_rows: Any,
        raw_weights: Any,
        raw_states: Any,
        raw_disabled: Any,
        vis_row: Any,
        all_config_rows: Any,
        all_candidate_rows: Any,
        precomputed_bound_db_keys: frozenset[str] | None = None,
    ) -> Self:
        stamp = SnapshotStamp(
            epoch=version.epoch,
            model_revision=scope_dict.get(model_id, 0),
            provider_revision=scope_dict.get(PROVIDERS_SCOPE, 0),
            routewise_defaults_revision=scope_dict.get(ROUTEWISE_DEFAULTS_SCOPE, 0),
        )
        weight_map = {str(row["endpoint_id"]): float(row["weight"]) for row in (raw_weights or ())}
        state_map = _extract_state_map(raw_states, model_id=model_id)
        disabled_set = _extract_disabled_set(raw_disabled)
        candidates = sorted(
            (dict(row) for row in (candidate_rows or ())), key=candidate_restore_sort_key
        )
        configs = {str(row["route_id"]): dict(row) for row in (config_rows or ())}
        capabilities = [dict(row) for row in (capability_rows or ())]
        visibility_override = (
            str(vis_row["required_role"])
            if vis_row is not None and vis_row.get("required_role") is not None
            else None
        )
        bound_db_keys = (
            precomputed_bound_db_keys
            if precomputed_bound_db_keys is not None
            else _extract_bound_db_keys(all_config_rows, all_candidate_rows, settings_map)
        )
        return cls(
            model_id=model_id,
            version=version,
            scope=scope_dict,
            settings=settings_map,
            candidates=candidates,
            configs=configs,
            capabilities=capabilities,
            weights=_build_detached_weights(model_id, weight_map),
            states=_build_detached_states(state_map),
            providers=_build_detached_providers(disabled_set),
            stamp=stamp,
            weight_overrides=MappingProxyType(weight_map),
            route_states=MappingProxyType(state_map),
            disabled_providers=disabled_set,
            visibility_override=visibility_override,
            bound_db_key_ids=bound_db_keys,
            settings_audit=MappingProxyType(settings_audit_map),
        )

    @classmethod
    async def read(
        cls,
        store: Any,
        op_store: Any,
        model_id: str,
        *,
        cached_bound_db_keys: tuple[str, int, frozenset[str]] | None = None,
    ) -> Self:
        """Read the revision and all mutable routing inputs in a short RO transaction."""
        keys = [
            nimbus_instances.SETTING_KEY,
            nimbus_routes.SETTING_KEY,
            model_strategy_setting_key(model_id),
            model_required_role_setting_key(model_id),
            offload_route_setting_key(model_id),
            *ROUTEWISE_SETTING_KEYS,
            *model_routewise_setting_keys(model_id),
        ]
        try:
            async with (
                store.connection() as conn,
                conn.transaction(isolation="repeatable_read", readonly=True),
            ):
                version, _ = await revisions.read_version(conn, "routing")
                if version is None:
                    raise RuntimeError("Missing routing revision")
                bound = op_store.on_connection(conn)
                raw_weights = await bound.list_weight_overrides_for_model(model_id)
                raw_states = (
                    await bound.list_provider_route_states_for_model(model_id)
                    if has_async_store_method(bound, "list_provider_route_states_for_model")
                    else await bound.list_all_provider_route_states()
                )
                raw_disabled = await bound.list_disabled_providers()
                settings_rows = await conn.fetch(
                    "SELECT key, value, updated_by, updated_at "
                    "FROM site_settings WHERE key = ANY($1::text[])",
                    keys,
                )
                scope_dict = await _read_scope(conn, model_id)
                config_rows = await bound.list_provider_route_configs_for_model(model_id)
                candidate_rows = await bound.list_provider_route_candidates_for_model(model_id)
                prov_rev = scope_dict.get(PROVIDERS_SCOPE, 0)
                if (
                    cached_bound_db_keys is not None
                    and cached_bound_db_keys[0] == version.epoch
                    and cached_bound_db_keys[1] == prov_rev
                ):
                    precomputed_bound_db_keys: frozenset[str] | None = cached_bound_db_keys[2]
                    all_config_rows = None
                    all_candidate_rows = None
                else:
                    precomputed_bound_db_keys = None
                    has_global = has_async_store_method(
                        bound, "list_all_provider_route_configs"
                    ) and has_async_store_method(bound, "list_all_provider_route_candidates")
                    all_config_rows = (
                        await bound.list_all_provider_route_configs() if has_global else None
                    )
                    all_candidate_rows = (
                        await bound.list_all_provider_route_candidates() if has_global else None
                    )
                capability_rows = await bound.list_route_capability_overrides_for_model(model_id)
                vis_row = (
                    await bound.get_model_visibility_override(model_id)
                    if has_async_store_method(bound, "get_model_visibility_override")
                    else None
                )
            settings_map = {str(row["key"]): str(row["value"]) for row in settings_rows}
            settings_audit_map = {
                str(row["key"]): (row.get("updated_by", None), row.get("updated_at", None))
                for row in settings_rows
            }
            return cls._assemble(
                model_id=model_id,
                version=version,
                scope_dict=scope_dict,
                settings_map=settings_map,
                settings_audit_map=settings_audit_map,
                candidate_rows=candidate_rows,
                config_rows=config_rows,
                capability_rows=capability_rows,
                raw_weights=raw_weights,
                raw_states=raw_states,
                raw_disabled=raw_disabled,
                vis_row=vis_row,
                all_config_rows=all_config_rows,
                all_candidate_rows=all_candidate_rows,
                precomputed_bound_db_keys=precomputed_bound_db_keys,
            )
        except Exception as exc:
            logger.warning("Cannot read strategy snapshot for model=%s", model_id, exc_info=True)
            raise RoutingUnavailableError("Could not read the current routes. Retry.") from exc

    @classmethod
    async def from_op_store(
        cls,
        op_store: Any,
        model_id: str,
        *,
        version: revisions.SourceVersion | None = None,
        scope: Mapping[str, int] | None = None,
        fallback_weights: WeightOverrideResolver | None = None,
        fallback_states: RouteStateResolver | None = None,
        fallback_disabled: DisabledProviderResolver | None = None,
        fallback_offload: OffloadRouteResolver | None = None,
        precomputed_bound_db_keys: frozenset[str] | None = None,
    ) -> Self:
        """Build a detached snapshot from an ``OperationalStore`` without a config-store pool."""
        effective_version = version or revisions.SourceVersion("local", 0)
        scope_dict = {str(k): int(v) for k, v in (scope or {}).items()}
        keys = {
            nimbus_instances.SETTING_KEY,
            nimbus_routes.SETTING_KEY,
            model_strategy_setting_key(model_id),
            model_required_role_setting_key(model_id),
            offload_route_setting_key(model_id),
            *ROUTEWISE_SETTING_KEYS,
            *model_routewise_setting_keys(model_id),
        }
        try:
            if has_async_store_method(op_store, "list_weight_overrides_for_model"):
                raw_weights = await op_store.list_weight_overrides_for_model(model_id)
            elif fallback_weights is not None:
                raw_weights = [
                    {"endpoint_id": ep_id, "weight": weight}
                    for ep_id, weight in fallback_weights.get_snapshot_for_model(model_id).items()
                ]
            else:
                raw_weights = []

            if has_async_store_method(op_store, "list_provider_route_states_for_model"):
                raw_states = await op_store.list_provider_route_states_for_model(model_id)
            elif has_async_store_method(op_store, "list_all_provider_route_states"):
                raw_states = await op_store.list_all_provider_route_states()
            elif fallback_states is not None:
                raw_states = [
                    {
                        "model_id": owner,
                        "route_id": rid,
                        "disabled": st.disabled,
                        "removed": st.removed,
                    }
                    for (owner, rid), st in getattr(fallback_states, "_states", {}).items()
                    if owner == model_id
                ]
            else:
                raw_states = []

            if has_async_store_method(op_store, "list_disabled_providers"):
                raw_disabled = await op_store.list_disabled_providers()
            elif fallback_disabled is not None:
                raw_disabled = list(getattr(fallback_disabled, "_disabled", ()))
            else:
                raw_disabled = []

            settings_map: dict[str, str] = {}
            settings_audit_map: dict[str, tuple[str | None, Any]] = {}
            if has_async_store_method(op_store, "list_settings"):
                for row in await op_store.list_settings():
                    key = str(row["key"])
                    if key in keys and row.get("value") is not None:
                        settings_map[key] = str(row["value"])
                        settings_audit_map[key] = (
                            row.get("updated_by", None),
                            row.get("updated_at", None),
                        )
            if has_async_store_method(op_store, "get_setting"):
                for key in keys:
                    if key in settings_map:
                        continue
                    row = await op_store.get_setting(key)
                    if row is not None:
                        if isinstance(row, Mapping):
                            if row.get("value") is not None:
                                settings_map[key] = str(row["value"])
                                settings_audit_map[key] = (
                                    row.get("updated_by", None),
                                    row.get("updated_at", None),
                                )
                        else:
                            settings_map[key] = str(row)
            offload_key = offload_route_setting_key(model_id)
            if offload_key not in settings_map and fallback_offload is not None:
                policy = fallback_offload.policy_for_model(model_id)
                if policy is not None:
                    settings_map[offload_key] = encode_offload_policy(policy)

            has_model_configs = has_async_store_method(
                op_store, "list_provider_route_configs_for_model"
            )
            has_model_candidates = has_async_store_method(
                op_store, "list_provider_route_candidates_for_model"
            )
            config_rows = (
                await op_store.list_provider_route_configs_for_model(model_id)
                if has_model_configs
                else []
            )
            candidate_rows = (
                await op_store.list_provider_route_candidates_for_model(model_id)
                if has_model_candidates
                else []
            )
            need_all_configs = precomputed_bound_db_keys is None or not has_model_configs
            need_all_candidates = precomputed_bound_db_keys is None or not has_model_candidates
            all_config_rows = (
                await op_store.list_all_provider_route_configs()
                if need_all_configs
                and has_async_store_method(op_store, "list_all_provider_route_configs")
                else None
            )
            all_candidate_rows = (
                await op_store.list_all_provider_route_candidates()
                if need_all_candidates
                and has_async_store_method(op_store, "list_all_provider_route_candidates")
                else None
            )
            if not config_rows and all_config_rows:
                config_rows = [r for r in all_config_rows if str(r.get("model_id")) == model_id]
            if not candidate_rows and all_candidate_rows:
                candidate_rows = [
                    r for r in all_candidate_rows if str(r.get("model_id")) == model_id
                ]
            capability_rows = (
                await op_store.list_route_capability_overrides_for_model(model_id)
                if has_async_store_method(op_store, "list_route_capability_overrides_for_model")
                else []
            )
            vis_row = (
                await op_store.get_model_visibility_override(model_id)
                if has_async_store_method(op_store, "get_model_visibility_override")
                else None
            )
            return cls._assemble(
                model_id=model_id,
                version=effective_version,
                scope_dict=scope_dict,
                settings_map=settings_map,
                settings_audit_map=settings_audit_map,
                candidate_rows=candidate_rows,
                config_rows=config_rows,
                capability_rows=capability_rows,
                raw_weights=raw_weights,
                raw_states=raw_states,
                raw_disabled=raw_disabled,
                vis_row=vis_row,
                all_config_rows=all_config_rows,
                all_candidate_rows=all_candidate_rows,
                precomputed_bound_db_keys=precomputed_bound_db_keys,
            )
        except Exception as exc:
            logger.warning("Cannot build op-store snapshot for model=%s", model_id, exc_info=True)
            raise RoutingUnavailableError("Could not read the current routes. Retry.") from exc

    def build_weight_override_view(self) -> WeightOverrideResolver:
        """Create a store-less WeightOverrideResolver hydrated purely from detached data."""
        return _build_detached_weights(self.model_id, self.weight_overrides)

    def build_route_state_view(self) -> RouteStateResolver:
        """Create a store-less RouteStateResolver hydrated purely from detached data."""
        return _build_detached_states(self.route_states)

    def build_disabled_provider_view(self) -> DisabledProviderResolver:
        """Create a store-less DisabledProviderResolver hydrated purely from detached data."""
        return _build_detached_providers(self.disabled_providers)

    def resolve_offload_policy(self) -> OffloadPolicy | None:
        """Decode the model's detached Fixed offload policy from snapshot settings, if any."""
        raw = self.settings.get(offload_route_setting_key(self.model_id))
        if not raw:
            return None
        try:
            return decode_offload_policy(raw)
        except ValueError:
            logger.warning(
                "Ignoring invalid stored offload policy for model=%s",
                self.model_id,
                exc_info=True,
            )
            return None

    def resolve_routewise_overrides(
        self,
        configured_params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve effective RouteWise runtime overrides purely from detached snapshot settings."""
        if RouteWiseConfig is None:
            return {}
        configured = configured_params or {}
        built_in = RouteWiseConfig()
        settings_obj = get_settings()
        resolved: dict[str, Any] = {}
        for key, field_name in ROUTEWISE_SETTING_FIELDS.items():
            override_key = model_routewise_setting_key(key, self.model_id)
            if override_key in self.settings:
                try:
                    resolved[field_name] = _coerce_setting_value(key, self.settings[override_key])
                    continue
                except (TypeError, ValueError):
                    logger.warning(
                        "Ignoring invalid per-model RouteWise setting key=%s model=%s",
                        key,
                        self.model_id,
                        exc_info=True,
                    )
            if field_name in configured:
                resolved[field_name] = configured[field_name]
                continue
            entry = RUNTIME_SETTINGS_REGISTRY[key]
            if key in self.settings:
                try:
                    resolved[field_name] = _coerce_setting_value(key, self.settings[key])
                    continue
                except (TypeError, ValueError):
                    logger.warning(
                        "Ignoring invalid global RouteWise setting key=%s; using env/default",
                        key,
                        exc_info=True,
                    )
            raw_default = getattr(settings_obj, key, entry["default"])
            try:
                resolved[field_name] = _coerce_setting_value(key, raw_default)
            except (TypeError, ValueError):
                resolved[field_name] = getattr(built_in, field_name)
        return resolved

    async def model_revision(self, conn: Any, *, lock: bool = False) -> tuple[str, int | None]:
        """Identify the exact committed write a failed publication may undo."""
        version, _ = (
            await revisions.lock_version(conn, "routing")
            if lock
            else await revisions.read_version(conn, "routing")
        )
        if version is None:
            raise RoutingUnavailableError("Missing routing revision")
        return version.epoch, (await _read_scope(conn, self.model_id)).get(self.model_id)

    async def lock_for_write(self, conn: Any) -> None:
        """Fence all routing triggers, including inserts of previously absent overrides."""
        current, _ = await revisions.lock_version(conn, "routing")
        if current == self.version:
            return
        # Unrelated model edits (or @routewise_defaults) can advance the source without
        # conflicting with this model's route/strategy/provider write.
        if (
            current is None
            or current.epoch != self.version.epoch
            or _write_lock_scope(await _read_scope(conn, self.model_id), self.model_id)
            != _write_lock_scope(self.scope, self.model_id)
        ):
            raise RoutingConflictError("Routing changed. Reload before saving.")
