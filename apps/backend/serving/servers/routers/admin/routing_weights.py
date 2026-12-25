"""Admin route weight override endpoints."""

from __future__ import annotations

import math
from dataclasses import replace

from fastapi import APIRouter, Depends, HTTPException

from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from serving.audit import AuditActor, AuditTarget
from serving.config import nimbus_routes
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.schemas_admin import (
    ListAllRouteWeightsResponse,
    ListRouteWeightsResponse,
    RouteWeightItem,
    UpdateRouteWeightRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_operational_store,
    get_services,
    model_router_transition_lock,
    verify_admin_access,
)
from serving.servers.routers.admin import provider_routes
from serving.servers.routers.admin._common import (
    is_canonical_model,
    nimbus_engine,
    raw_route_entries,
)
from serving.servers.routers.admin.strategy_snapshot import (
    require_config_store,
)

router = APIRouter(prefix="/admin")


def _strategy_for_model(services, model_id: str) -> str:
    active_table = resolve_active_live_routing_table(services, getattr(services, "router", None))
    if active_table is not None:
        bundle = active_table.resolve(model_id)
        if bundle is not None and not active_table.is_model_retired(bundle.model_id):
            return bundle.strategy
    registry = getattr(services, "model_router_registry", None)
    if registry is None:
        return "fixed"
    return registry.get_router_name(model_id)


def _canonical_chat_routes(services) -> dict[str, object]:
    active_table = resolve_active_live_routing_table(services, getattr(services, "router", None))
    if active_table is not None:
        return {
            bundle.model_id: bundle.route
            for bundle in active_table.all_bundles().values()
            if bundle.model_type != "embedding"
            and not active_table.is_model_retired(bundle.model_id)
        }
    return {
        model_id: route
        for model_id, route in services.router.routes.items()
        if is_canonical_model(model_id, route)
    }


def _raw_route_entries(route) -> list[tuple[object, float, str]]:
    # Local engines have their own weights. Counting one here could let
    # the generic editor zero the last cloud route on a Nimbus model.
    return [entry for entry in raw_route_entries(route) if not nimbus_engine(entry[0])]


def _zeroing_refusal(
    router,
    model_id: str,
    endpoint_id: str,
    overrides: dict[str, float],
    strategy: str,
    *,
    route=None,
) -> str | None:
    """Check the remaining routes when this endpoint's weight becomes zero.

    The router excludes disabled providers and disabled or removed routes
    even if their configured weights are positive. Batch-only lab routes
    cannot keep an interactive pool alive.
    """
    if route is None:
        route = router.routes[model_id]
    entries = _raw_route_entries(route)
    remaining = {
        key
        for adapter, raw_weight, key in entries
        if key != endpoint_id
        and overrides.get(key, raw_weight) > 0
        and not router.route_admin_exclusion(model_id, adapter)
    }
    lab_ids = {key for adapter, _, key in entries if is_lab_route(adapter)}
    if strategy == "nimbus" and endpoint_id not in lab_ids:
        admitted_ids = {
            key
            for adapter, _, key in entries
            if getattr(adapter.config, "admission", None) == "nimbus"
        }
        interactive = remaining - lab_ids
        if endpoint_id not in admitted_ids:
            if not interactive - admitted_ids:
                return "cannot zero all cloud routes for Nimbus model"
        elif not interactive & admitted_ids and not any(
            (eng := nimbus_engine(adapter))
            and not eng["disabled"]
            and eng["weight"] > 0
            and not router.route_admin_exclusion(model_id, adapter)
            for adapter, _, _ in raw_route_entries(route)
        ):
            return "cannot zero all local Nimbus routes for model"
        return None
    if endpoint_id in lab_ids or not lab_ids:
        if not remaining:
            return "cannot zero all routes for model"
    elif not remaining - lab_ids:
        return "cannot zero all interactive routes for model: its lab routes serve batch work only"
    return None


async def _overrides_for_model(op_store, model_id: str) -> dict[str, float]:
    rows = await op_store.list_weight_overrides_for_model(model_id)
    return _overrides_from_rows(rows)


def _overrides_from_rows(rows) -> dict[str, float]:
    return {str(row["endpoint_id"]): float(row["weight"]) for row in rows}


def _route_row(
    model_id: str,
    strategy: str,
    adapter,
    yaml_weight: float,
    override_weight: float | None,
) -> RouteWeightItem:
    endpoint_id = endpoint_id_for_adapter(adapter)
    return RouteWeightItem(
        model_id=model_id,
        strategy=strategy,
        endpoint_id=endpoint_id,
        provider=adapter.config.provider,
        base_url=getattr(adapter.config, "base_url", None),
        yaml_weight=float(yaml_weight),
        override_weight=override_weight,
        effective_weight=float(yaml_weight if override_weight is None else override_weight),
    )


def _validate_canonical_route(services, model_id: str):
    active_table = resolve_active_live_routing_table(services, getattr(services, "router", None))
    if active_table is not None:
        bundle = active_table.resolve(model_id)
        if (
            bundle is None
            or bundle.model_type == "embedding"
            or bundle.model_id != model_id
            or active_table.is_model_retired(bundle.model_id)
        ):
            raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")
        return bundle.route
    route = services.router.routes.get(model_id)
    if route is None or not is_canonical_model(model_id, route):
        raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")
    return route


def _split_model_endpoint_path(services, model_endpoint_path: str):
    routes = _canonical_chat_routes(services)
    for model_id in sorted(routes, key=len, reverse=True):
        route = routes[model_id]
        prefix = f"{model_id}/"
        if model_endpoint_path.startswith(prefix):
            return model_id, model_endpoint_path[len(prefix) :], route
    raise HTTPException(status_code=404, detail="Unknown model")


def _entry_for_endpoint(route, endpoint_id: str):
    for adapter, yaml_weight, adapter_endpoint_id in _raw_route_entries(route):
        if adapter_endpoint_id == endpoint_id:
            return adapter, float(yaml_weight), adapter_endpoint_id
    raise HTTPException(status_code=400, detail="unknown endpoint for model")


def _build_routes_for_model(
    services,
    model_id: str,
    route,
    overrides: dict[str, float],
) -> list[RouteWeightItem]:
    strategy = _strategy_for_model(services, model_id)
    return [
        _route_row(model_id, strategy, adapter, yaml_weight, overrides.get(endpoint_id))
        for adapter, yaml_weight, endpoint_id in _raw_route_entries(route)
    ]


def _set_weight_override_snapshot(
    services,
    model_id: str,
    endpoint_id: str,
    weight: float,
) -> None:
    resolver = getattr(services, "weight_override_resolver", None)
    if resolver is not None and hasattr(resolver, "set_override"):
        resolver.set_override(model_id, endpoint_id, weight)


def _clear_weight_override_snapshot(services, model_id: str, endpoint_id: str) -> None:
    resolver = getattr(services, "weight_override_resolver", None)
    if resolver is not None and hasattr(resolver, "clear_override"):
        resolver.clear_override(model_id, endpoint_id)


def _clear_weight_override_model_snapshot(services, model_id: str) -> None:
    resolver = getattr(services, "weight_override_resolver", None)
    clear_model = getattr(resolver, "clear_model", None)
    if callable(clear_model):
        clear_model(model_id)


@router.get("/routing/weights/{model_id:path}", response_model=ListRouteWeightsResponse)
async def list_route_weights(
    model_id: str,
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListRouteWeightsResponse:
    """List YAML, override, and effective route weights for one canonical model."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    route = _validate_canonical_route(services, model_id)
    overrides = await _overrides_for_model(op_store, model_id)
    return ListRouteWeightsResponse(
        model_id=model_id,
        routes=_build_routes_for_model(services, model_id, route, overrides),
    )


@router.get("/routing/weights", response_model=ListAllRouteWeightsResponse)
async def list_all_route_weights(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListAllRouteWeightsResponse:
    """List YAML, override, and effective route weights for all canonical models."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    override_rows = await op_store.list_all_weight_overrides()
    overrides_by_model: dict[str, dict[str, float]] = {}
    for row in override_rows:
        model_id = str(row["model_id"])
        overrides_by_model.setdefault(model_id, {})[str(row["endpoint_id"])] = float(row["weight"])

    all_rows: list[RouteWeightItem] = []
    routes = _canonical_chat_routes(services)
    for model_id in sorted(routes):
        route = routes[model_id]
        all_rows.extend(
            _build_routes_for_model(services, model_id, route, overrides_by_model.get(model_id, {}))
        )
    return ListAllRouteWeightsResponse(routes=all_rows)


@router.put("/routing/weights/{model_endpoint_path:path}", response_model=RouteWeightItem)
async def set_route_weight(
    model_endpoint_path: str,
    payload: UpdateRouteWeightRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> RouteWeightItem:
    """Set a runtime route weight override for one endpoint."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    # NaN compares false to everything, so it would pass both checks below.
    if not math.isfinite(payload.weight):
        raise HTTPException(status_code=400, detail="weight must be a finite number")
    if payload.weight < 0:
        raise HTTPException(status_code=400, detail="weight must be >= 0")

    return await _change_route_weight(
        services, op_store, actor, model_endpoint_path, float(payload.weight), admin_id
    )


@router.delete("/routing/weights/{model_endpoint_path:path}", response_model=RouteWeightItem)
async def clear_route_weight(
    model_endpoint_path: str,
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> RouteWeightItem:
    """Clear a runtime route weight override, reverting to YAML weight."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    return await _change_route_weight(services, op_store, actor, model_endpoint_path, None)


async def _change_route_weight(
    services,
    op_store,
    actor: AuditActor,
    model_endpoint_path: str,
    weight: float | None,
    admin_id: str | None = None,
) -> RouteWeightItem:
    """Validate either edit against one route snapshot and fence it through commit."""
    model_id, endpoint_id, _ = _split_model_endpoint_path(services, model_endpoint_path)
    async with model_router_transition_lock(services, model_id):
        store = require_config_store()
        snapshot = await provider_routes.read_strategy_snapshot(services, op_store, model_id)
        view, _ = await provider_routes._strategy_view(services, op_store, snapshot, strict=False)
        route = view.router.routes[model_id]
        strategy = provider_routes.committed_model_strategy(
            services,
            model_id,
            nimbus_routes.decode(snapshot.settings.get(nimbus_routes.SETTING_KEY)),
            snapshot.settings.get(provider_routes._model_strategy_setting_key(model_id)),
        )
        overrides = snapshot.weights.get_snapshot_for_model(model_id)
        adapter, yaml_weight, endpoint_id = _entry_for_endpoint(route, endpoint_id)
        old_override = overrides.get(endpoint_id)
        effective_weight = weight if weight is not None else yaml_weight
        if effective_weight == 0:
            refusal = _zeroing_refusal(
                view.router, model_id, endpoint_id, overrides, strategy, route=route
            )
            if refusal:
                raise HTTPException(status_code=400, detail=refusal)
        elif (
            overrides.get(endpoint_id, yaml_weight) == 0
            and getattr(route, "reasoning_policy", None) is not None
        ):
            # A stopped strict route may lack an effort map. Re-enabling it
            # (including by clearing a zero override) must be publishable.
            proposed_weights = dict(snapshot.weight_overrides)
            if weight is None:
                proposed_weights.pop(endpoint_id, None)
            else:
                proposed_weights[endpoint_id] = weight
            await provider_routes._preflight_proposed_snapshot(
                services,
                op_store,
                replace(snapshot, weight_overrides=proposed_weights),
                strict=False,
            )

        reconciler = services.routing_reconciler
        try:
            async with store.transaction() as tx, tx.connection() as conn:
                await snapshot.lock_for_write(conn)
                bound = op_store.on_connection(conn)
                if weight is None:
                    await bound.delete_weight_override(model_id, endpoint_id)
                else:
                    await bound.upsert_weight_override(model_id, endpoint_id, weight, admin_id)
        except HTTPException:
            # A revision conflict refused the edit before any write.
            raise
        except BaseException:
            # The write may have committed before the transport failed. Drop
            # the whole synchronous snapshot instead of routing on stale data,
            # fail-close any potentially committed zero-weight restriction, and
            # queue the model for background retry so the fence clears cleanly.
            if effective_weight == 0:
                reconciler.security_gate.observe_local_zero_weight_endpoint(model_id, endpoint_id)
                pending = getattr(services, "routing_retry_models", None)
                if isinstance(pending, set):
                    pending.add(reconciler.canonical_model_id(model_id))
            _clear_weight_override_model_snapshot(services, model_id)
            raise

        details = {
            "model_id": model_id,
            "endpoint_id": endpoint_id,
            "old_override_weight": old_override,
        }
        if effective_weight == 0:
            reconciler.security_gate.observe_local_zero_weight_endpoint(model_id, endpoint_id)
        if weight is None:
            _clear_weight_override_snapshot(services, model_id, endpoint_id)
        else:
            _set_weight_override_snapshot(services, model_id, endpoint_id, weight)
            details["new_override_weight"] = weight
        await reconciler.reconcile_after_committed_write(
            model_id,
            op_store=op_store,
            already_locked=True,
        )
        await log_admin_action(
            op_store,
            action="routing.weights.clear" if weight is None else "routing.weights.update",
            actor=actor,
            target=AuditTarget.model(model_id),
            details=details,
        )
        return _route_row(model_id, strategy, adapter, yaml_weight, weight)
