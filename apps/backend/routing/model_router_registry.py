"""Per-model router registry driven by the model catalog.

Reads each model's ``router`` and ``router_params`` from ``MODEL_CATALOG``.
Fixed routing reuses the process-scoped router passed at construction; other
strategies are constructed through ``routing.strategies.build_router``. Routers
are cached per model_id, so the first ``get_router(model_id)`` call pays the
construction cost and subsequent calls return the same instance.

When a model omits ``router``, ``default_router_name`` (read from
``ROUTING_POLICY``'s ``default_router``) is used.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from routing.protocols import RouteTableRefreshable
from routing.routers import ManagedRouter
from routing.strategies import build_router, validate_router_config
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from routing.dependencies import RouterBuildDependencies
    from routing.protocols import RouterProtocol
    from routing.routers import FixedRouter

logger = get_logger(__name__)


def _attach_accepts_model_scope(attach: Any) -> bool:
    """Report whether a route-table binding hook takes ``model_scope``.

    In-tree strategies always do. An external strategy may implement the
    documented ``attach_route_table(route_table)`` without it; calling that with
    the keyword would raise, so it gets the unscoped bind it was written for.
    """
    try:
        parameters = inspect.signature(attach).parameters
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        return False
    if "model_scope" in parameters:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


@runtime_checkable
class HybridRouterFactory(Protocol):
    """Composition hook that builds the hybrid entry point for one model.

    Implemented by the composition root (``serving.servers.bootstrap``), which
    is the only place that knows a deployment's explicit local endpoint range.
    Returning ``None`` means "leave this model on the shared fixed router": a
    deployment with no local scope configured cannot express the split, and
    silently treating every route as cloud would change its behavior.
    """

    def build(
        self,
        *,
        shared_fixed: FixedRouter,
        model_id: str,
        params: dict[str, Any],
    ) -> RouterProtocol | None:
        """Return the hybrid router for ``model_id``, or None to keep the shared one."""
        ...


@dataclass(frozen=True, slots=True)
class RouterRuntimeOverride:
    """Effective runtime override owned by one canonical model router."""

    canonical_model_id: str
    strategy: str
    configured_strategy: str


class ModelRouterRegistry:
    """Maps ``model_id -> RouterProtocol`` from each model's catalog entry.

    Args:
        models_config: Mapping ``{model_id: per_model_dict}``.  Each
            ``per_model_dict`` may contain ``router`` (strategy name) and
            ``router_params`` (dict).  Models not in the mapping fall back
            to ``default_router_name`` with empty params.
        default_router_name: Strategy name used when a model omits
            ``router``.  Must be a registered strategy (e.g. ``"fixed"``).
        alias_to_model: Optional alias-to-canonical-model mapping used to
            collapse stateful routers onto one cached instance.
        dependencies: Optional process-scoped collaborators propagated to
            every router built by this registry.
        shared_fixed_router: Process-scoped FixedRouter populated with the
            live route table. Required before the first router lookup.
    """

    def __init__(
        self,
        models_config: dict[str, dict[str, Any]],
        default_router_name: str = "fixed",
        alias_to_model: dict[str, str] | None = None,
        dependencies: RouterBuildDependencies | None = None,
        *,
        shared_fixed_router: FixedRouter | None = None,
        hybrid_router_factory: HybridRouterFactory | None = None,
    ) -> None:
        self._configs = models_config
        self._hybrid_router_factory = hybrid_router_factory
        self._default = default_router_name
        self._cache: dict[str, RouterProtocol] = {}
        self._alias_to_model = dict(alias_to_model or {})
        self._router_overrides: dict[str, str] = {}
        self._nimbus_overrides: dict[str, dict[str, Any]] = {}
        self._dependencies = dependencies
        self._shared_fixed: FixedRouter | None = None
        if shared_fixed_router is not None:
            self._register_shared_fixed_router(shared_fixed_router)

    def _register_shared_fixed_router(self, fixed_router: FixedRouter) -> None:
        """Register the process-scoped FixedRouter at the composition boundary."""
        if (
            self._dependencies is not None
            and fixed_router.endpoint_health_registry is not self._dependencies.health_registry
        ):
            raise ValueError("shared FixedRouter must use RouterBuildDependencies.health_registry")
        self._shared_fixed = fixed_router

    def for_validation(self, table: FixedRouter) -> ModelRouterRegistry:
        """Use catalog defaults with an isolated route table and no live overrides or owners."""
        return ModelRouterRegistry(
            self._configs,
            self._default,
            self._alias_to_model,
            self._dependencies,
            shared_fixed_router=table,
        )

    def set_hybrid_router_factory(self, factory: HybridRouterFactory) -> None:
        """Attach the hybrid composition hook after construction.

        The composition root builds this factory from the registry it is
        attaching to (the factory derives each model's local scope from the
        registry's route table), so the two cannot be supplied in one call. It
        must be attached before the first ``get_router`` for it to take effect,
        which this guard enforces rather than silently building the wrong router
        for whichever models were already cached.
        """
        if self._cache:
            raise RuntimeError("hybrid router factory must be attached before router lookup")
        self._hybrid_router_factory = factory

    def get_router(self, model_id: str) -> RouterProtocol:
        """Return (constructing on first call) the router for ``model_id``."""
        canonical_model_id = self.canonical_model_id(model_id)
        cached = self._cache.get(canonical_model_id)
        if cached is not None:
            self._cache[model_id] = cached
            return cached
        cfg = self._configs.get(canonical_model_id, self._configs.get(model_id, {}))
        name, params = self._router_spec(canonical_model_id, cfg)
        router = self._build_router_for_spec(
            canonical_model_id=canonical_model_id,
            requested_model_id=model_id,
            name=name,
            params=params,
        )
        self._cache[canonical_model_id] = router
        self._cache[model_id] = router
        return router

    def _build_router_for_spec(
        self,
        *,
        canonical_model_id: str,
        requested_model_id: str,
        name: str,
        params: dict[str, Any],
    ) -> RouterProtocol:
        """Build one validated router without mutating registry state."""
        shared_fixed = self._shared_fixed
        if shared_fixed is None:
            # Preserve config fail-fast ordering without constructing and
            # caching an empty FixedRouter or an unattached RouteWise router.
            validate_router_config(name, params, dependencies=self._dependencies)
            raise RuntimeError(
                "shared FixedRouter is not registered; pass "
                "shared_fixed_router=... when constructing ModelRouterRegistry"
            )
        # Fixed entries share the populated process router. Per-model params
        # (currently only informational local_fraction) are still validated,
        # but cannot mutate a shared instance without last-write-wins behavior.
        if name == "fixed":
            validate_router_config(
                name,
                params,
                dependencies=self._dependencies,
            )
            router: RouterProtocol = shared_fixed
            if self._hybrid_router_factory is not None:
                # Composition root opted into the hybrid seam: the model's
                # requests enter through HybridRouter, which runs the global
                # `fixed` decision above the local and cloud execution domains.
                # The plain shared router stays in place when the factory
                # declines (for example no local scope is configured), so a
                # deployment that cannot express the split keeps working.
                hybrid = self._hybrid_router_factory.build(
                    shared_fixed=shared_fixed,
                    model_id=canonical_model_id,
                    params=params,
                )
                if hybrid is not None:
                    router = hybrid
        else:
            router = build_router(name, params, dependencies=self._dependencies)
            # Late-bind the read-only route-table port for RouteWise (and any
            # future late-bound strategy that exposes attach_route_table).
            attach = getattr(router, "attach_route_table", None)
            if attach is not None:
                # The shared table carries every model; this router serves one.
                # Without the scope a strategy that derives background work
                # from the table (RouteWise's active latency probe) would act
                # on the whole fleet, including models routed by `fixed` and
                # admin-only models this router must never call.
                if _attach_accepts_model_scope(attach):
                    attach(shared_fixed, model_scope={canonical_model_id})
                else:
                    attach(shared_fixed)
        logger.info(
            "router_initialized",
            extra={
                "event": "router_initialized",
                "model": canonical_model_id,
                "requested_model": requested_model_id,
                "strategy": name,
                "param_keys": sorted(params.keys()),
            },
        )
        return router

    def get_router_name(self, model_id: str) -> str:
        """Return the active strategy name for ``model_id``."""
        canonical_model_id = self.canonical_model_id(model_id)
        cfg = self._configs.get(canonical_model_id, self._configs.get(model_id, {}))
        name, _params = self._router_spec(canonical_model_id, cfg)
        return name

    def get_configured_router_name(self, model_id: str) -> str:
        """Return the catalog-configured strategy name for ``model_id``."""
        canonical_model_id = self.canonical_model_id(model_id)
        cfg = self._configs.get(canonical_model_id, self._configs.get(model_id, {}))
        return str(cfg.get("router") or self._default)

    def _router_spec(
        self, canonical_model_id: str, cfg: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        configured_name = str(cfg.get("router") or self._default)
        override_name = self._router_overrides.get(canonical_model_id)
        name = override_name or configured_name
        if name == "nimbus" and canonical_model_id in self._nimbus_overrides:
            return name, self._nimbus_overrides[canonical_model_id]
        # Router params belong to the configured router. When an admin
        # temporarily switches strategies, do not pass fixed-only params into
        # RouteWise or vice versa.
        params = (cfg.get("router_params") or {}) if name == configured_name else {}
        return str(name), dict(params)

    def get_nimbus_params(self, model_id: str) -> dict[str, Any] | None:
        """Return the active Nimbus override or the catalog defaults, including nulls."""
        canonical_model_id = self.canonical_model_id(model_id)
        if canonical_model_id in self._nimbus_overrides:
            return deepcopy(self._nimbus_overrides[canonical_model_id])
        return self.get_catalog_nimbus_params(model_id)

    def get_catalog_nimbus_params(self, model_id: str) -> dict[str, Any] | None:
        """Return validated Nimbus catalog defaults regardless of the active strategy."""
        canonical_model_id = self.canonical_model_id(model_id)
        cfg = self._configs.get(canonical_model_id, self._configs.get(model_id, {}))
        if (cfg.get("router") or self._default) != "nimbus":
            return None
        return validate_router_config(
            "nimbus", cfg.get("router_params"), dependencies=self._dependencies
        ).model_dump()

    def validate_router_strategy(
        self, model_id: str, strategy: str, *, nimbus_params: dict[str, Any] | None = None
    ) -> None:
        """Validate ``strategy`` for ``model_id`` without constructing it."""
        canonical_model_id = self.canonical_model_id(model_id)
        cfg = self._configs.get(canonical_model_id, self._configs.get(model_id, {}))
        configured_name = str(cfg.get("router") or self._default)
        params = (cfg.get("router_params") or {}) if strategy == configured_name else {}
        if strategy == "nimbus":
            params = self.get_nimbus_params(model_id) if nimbus_params is None else nimbus_params
        validate_router_config(strategy, params, dependencies=self._dependencies)

    def clear_router_override(self, model_id: str) -> None:
        """Remove an override and cached router without constructing a fallback.

        For a model being retired: constructing and caching the configured
        fallback would resurrect a route that no longer exists. A change of
        strategy is published as a bundle instead (``LiveRoutingTable.publish``).
        """
        canonical_model_id = self.canonical_model_id(model_id)
        self._router_overrides.pop(canonical_model_id, None)
        self._nimbus_overrides.pop(canonical_model_id, None)
        self._invalidate_router_cache(canonical_model_id)

    def runtime_override_for_router(
        self,
        router: RouterProtocol,
    ) -> RouterRuntimeOverride | None:
        """Return the one effective runtime override currently owning ``router``."""
        matches: list[RouterRuntimeOverride] = []
        for canonical_model_id, strategy in self._router_overrides.items():
            cfg = self._configs.get(canonical_model_id, {})
            configured_strategy = str(cfg.get("router") or self._default)
            if strategy == configured_strategy and canonical_model_id not in self._nimbus_overrides:
                continue
            if self._cache.get(canonical_model_id) is not router:
                continue
            matches.append(
                RouterRuntimeOverride(
                    canonical_model_id=canonical_model_id,
                    strategy=strategy,
                    configured_strategy=configured_strategy,
                )
            )

        if len(matches) > 1:
            raise RuntimeError("router owns multiple effective runtime overrides")
        return matches[0] if matches else None

    def _invalidate_router_cache(self, canonical_model_id: str) -> None:
        """Evict the canonical router and every alias that resolves to it."""
        self._cache.pop(canonical_model_id, None)
        for alias, target in self._alias_to_model.items():
            if target == canonical_model_id:
                self._cache.pop(alias, None)

    def unregister_model(self, model_id: str) -> None:
        """Remove a skipped model and its aliases from cached routers and config."""
        canonical_model_id = self.canonical_model_id(model_id)
        self._invalidate_router_cache(canonical_model_id)
        self._configs.pop(canonical_model_id, None)
        self._router_overrides.pop(canonical_model_id, None)
        self._nimbus_overrides.pop(canonical_model_id, None)
        for alias, target in list(self._alias_to_model.items()):
            if target == canonical_model_id:
                self._configs.pop(alias, None)
                self._alias_to_model.pop(alias, None)

    def canonical_model_id(self, model_id: str) -> str:
        """Return the canonical id used for router and setting ownership."""
        canonical_model_id = self._alias_to_model.get(model_id, model_id)
        shared_fixed = self._shared_fixed
        if shared_fixed is not None:
            canonical_model_id = shared_fixed.canonical_id(canonical_model_id)
        return canonical_model_id

    def has_model(self, model_id: str) -> bool:
        """Return whether ``model_id`` is known without constructing a router."""
        canonical_model_id = self.canonical_model_id(model_id)
        if canonical_model_id in self._configs:
            return True
        if canonical_model_id in self._router_overrides:
            return True
        shared_fixed = self._shared_fixed
        if shared_fixed is None:
            return False
        # Include a staged-but-unpublished runtime model while its strategy
        # transition is being prepared. A cache entry is deliberately not
        # existence evidence: get_router() remains backward-compatible and can
        # construct a fallback router for an arbitrary id.
        route_snapshot = shared_fixed.snapshot_for_transition(canonical_model_id)
        return any(
            route.canonical_model_id == canonical_model_id
            for route in route_snapshot.iter_effective_routes()
        )

    def nimbus_uses_routewise(self, model_id: str) -> bool:
        """Return whether Nimbus uses RouteWise, even during a strategy override."""
        canonical_model_id = self.canonical_model_id(model_id)
        if canonical_model_id in self._nimbus_overrides:
            return self._nimbus_overrides[canonical_model_id]["routewise"] is not None
        cfg = self._configs.get(canonical_model_id, self._configs.get(model_id, {}))
        if str(cfg.get("router") or self._default) == "nimbus":
            params = cfg.get("router_params")
            return isinstance(params, dict) and params.get("routewise") is not None
        return bool(getattr(self._cache.get(canonical_model_id), "uses_cloud_routewise", False))

    def get_catalog_routewise_params(self, model_id: str) -> dict[str, Any]:
        """Return validated RouteWise defaults from the immutable catalog config only."""
        canonical_model_id = self.canonical_model_id(model_id)
        cfg = self._configs.get(canonical_model_id, self._configs.get(model_id))
        if not isinstance(cfg, Mapping):
            return {}
        configured_strategy = str(cfg.get("router") or self._default)
        params = cfg.get("router_params") or {}
        if configured_strategy == "nimbus":
            params = params.get("routewise") if isinstance(params, Mapping) else None
        elif configured_strategy != "routewise":
            return {}
        if params is None:
            return {}
        validated = validate_router_config(
            "routewise",
            params,
            dependencies=self._dependencies,
        )
        return dict(validated.model_dump(exclude_unset=True))

    def get_configured_routewise_params(self, model_id: str) -> dict[str, Any]:
        """Return the model's active Nimbus cloud or catalog RouteWise defaults."""
        canonical_model_id = self.canonical_model_id(model_id)
        if not self.has_model(canonical_model_id):
            raise KeyError(f"unknown model: {model_id}")
        cfg = self._configs.get(canonical_model_id, self._configs.get(model_id, {}))
        configured_strategy = str(cfg.get("router") or self._default)
        params = cfg.get("router_params") or {}
        # A fixed cloud pool does not erase the RouteWise defaults needed to
        # prepare a future RouteWise router before publishing the change.
        override = self._nimbus_overrides.get(canonical_model_id, {}).get("routewise")
        if override is not None:
            params = override
        elif configured_strategy == "nimbus":
            params = params.get("routewise")
        elif configured_strategy != "routewise":
            return {}
        if params is None:
            return {}
        validated = validate_router_config(
            "routewise",
            params,
            dependencies=self._dependencies,
        )
        return dict(validated.model_dump(exclude_unset=True))

    def get_cached_router(self, model_id: str) -> RouterProtocol | None:
        """Return a live cached router without constructing a missing instance."""
        canonical_model_id = self.canonical_model_id(model_id)
        return self._cache.get(canonical_model_id)

    def registered_models(self) -> dict[str, str]:
        """Return ``{model_id: router_class_name}`` for every cached entry."""
        return {mid: type(r).__name__ for mid, r in self._cache.items()}

    def refresh_route_tables(self) -> None:
        """Refresh each unique cached router that exposes the capability.

        A router that refuses its new routes keeps the old ones. Every other
        router is still refreshed before the first error is raised, so one
        model's bad route cannot hold back another's weights or disabled
        providers.
        """
        seen_ids: set[int] = set()
        first_error: Exception | None = None
        for router in tuple(self._cache.values()):
            if id(router) in seen_ids:
                continue
            seen_ids.add(id(router))
            if isinstance(router, RouteTableRefreshable):
                try:
                    router.refresh_route_table()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
                    else:
                        logger.exception("Another router failed to refresh its routes")
        if first_error is not None:
            raise first_error

    def configured_model_ids(self) -> list[str]:
        """Return model ids known to the registry config."""
        return list(self._configs.keys())

    def managed_routers(self) -> list[ManagedRouter]:
        """Return unique cached routers with async lifecycle hooks."""
        seen_ids: set[int] = set()
        managed: list[ManagedRouter] = []
        for router in self._cache.values():
            if id(router) in seen_ids:
                continue
            if isinstance(router, ManagedRouter):
                seen_ids.add(id(router))
                managed.append(router)
        return managed
