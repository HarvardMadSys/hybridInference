"""Admin route weight override endpoints."""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, HTTPException

from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from serving.audit import AuditActor, AuditTarget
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
from serving.servers.routers.admin._common import nimbus_engine, raw_route_entries
from serving.servers.routewise_rebuild import (
    rebuild_routewise_routers as _rebuild_routewise_routers,
)

router = APIRouter(prefix="/admin")


def _strategy_for_model(services, model_id: str) -> str:
    registry = getattr(services, "model_router_registry", None)
    if registry is None:
        return "fixed"
    return registry.get_router_name(model_id)


def _is_canonical_model(model_id: str, route) -> bool:
    return (
        getattr(route, "published", True)
        and bool(route.adapters)
        and route.adapters[0][0].config.id == model_id
    )


def _raw_route_entries(route) -> list[tuple[object, float, str]]:
    # Local engines have their own weights. Counting one here could let
    # the generic editor zero the last cloud route on a Nimbus model.
    return [entry for entry in raw_route_entries(route) if not nimbus_engine(entry[0])]


def _zeroing_refusal(
    route, effective: dict[str, float], endpoint_id: str, *, strategy: str = "fixed"
) -> str | None:
    """Why weights *effective*, written to *endpoint_id*, leave the model nothing to serve.

    A lab route (``routing.endpoints.is_lab_route``) serves batch work only, so
    its weight serves no interactive request. A write to an interactive route
    is checked against the interactive routes alone: counting a lab route
    would let it zero the model's last one. A write to a lab route is checked
    against every route, so a model whose routes are all lab routes keeps one.
    None when the write leaves the model a route with weight above 0.
    """
    entries = _raw_route_entries(route)
    lab_ids = {
        adapter_endpoint_id
        for adapter, _raw_weight, adapter_endpoint_id in entries
        if is_lab_route(adapter)
    }
    if strategy == "nimbus":
        admitted_ids = {
            adapter_endpoint_id
            for adapter, _raw_weight, adapter_endpoint_id in entries
            if getattr(adapter.config, "admission", None) == "nimbus"
        }
        if endpoint_id not in lab_ids and endpoint_id not in admitted_ids:
            if (
                sum(
                    weight
                    for key, weight in effective.items()
                    if key not in lab_ids and key not in admitted_ids
                )
                <= 0
            ):
                return "cannot zero all cloud routes for Nimbus model"
            return None
        if endpoint_id in admitted_ids:
            has_runtime_local = any(
                (eng := nimbus_engine(adapter)) and not eng["disabled"] and eng["weight"] > 0
                for adapter, _, _ in raw_route_entries(route)
            )
            if (
                not has_runtime_local
                and sum(weight for key, weight in effective.items() if key in admitted_ids) <= 0
            ):
                return "cannot zero all local Nimbus routes for model"
            return None
    if endpoint_id in lab_ids or not lab_ids:
        if sum(effective.values()) <= 0:
            return "cannot zero all routes for model"
        return None
    if sum(weight for key, weight in effective.items() if key not in lab_ids) <= 0:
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
    route = services.router.routes.get(model_id)
    if route is None or not _is_canonical_model(model_id, route):
        raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")
    return route


def _split_model_endpoint_path(services, model_endpoint_path: str):
    for model_id in sorted(services.router.routes, key=len, reverse=True):
        route = services.router.routes[model_id]
        prefix = f"{model_id}/"
        if _is_canonical_model(model_id, route) and model_endpoint_path.startswith(prefix):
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
    for model_id in sorted(services.router.routes):
        route = services.router.routes[model_id]
        if not _is_canonical_model(model_id, route):
            continue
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

    model_id, _endpoint_id, _route = _split_model_endpoint_path(services, model_endpoint_path)
    async with model_router_transition_lock(services, model_id):
        model_id, endpoint_id, route = _split_model_endpoint_path(services, model_endpoint_path)
        adapter, yaml_weight, endpoint_id = _entry_for_endpoint(route, endpoint_id)
        overrides = await _overrides_for_model(op_store, model_id)
        effective = {
            adapter_endpoint_id: float(overrides.get(adapter_endpoint_id, raw_weight))
            for _, raw_weight, adapter_endpoint_id in _raw_route_entries(route)
        }
        old_override = overrides.get(endpoint_id)
        effective[endpoint_id] = float(payload.weight)
        strategy = _strategy_for_model(services, model_id)
        if (
            refusal := _zeroing_refusal(route, effective, endpoint_id, strategy=strategy)
        ) is not None:
            raise HTTPException(status_code=400, detail=refusal)

        try:
            await op_store.upsert_weight_override(
                model_id, endpoint_id, float(payload.weight), admin_id
            )
        except BaseException:
            # The write may have committed before the transport failed. Drop
            # the whole synchronous snapshot instead of routing on stale data.
            _clear_weight_override_model_snapshot(services, model_id)
            raise
        _set_weight_override_snapshot(services, model_id, endpoint_id, float(payload.weight))
        _rebuild_routewise_routers(services)
        await log_admin_action(
            op_store,
            action="routing.weights.update",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={
                "model_id": model_id,
                "endpoint_id": endpoint_id,
                "old_override_weight": old_override,
                "new_override_weight": float(payload.weight),
            },
        )
        return _route_row(
            model_id,
            _strategy_for_model(services, model_id),
            adapter,
            yaml_weight,
            float(payload.weight),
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

    model_id, _endpoint_id, _route = _split_model_endpoint_path(services, model_endpoint_path)
    async with model_router_transition_lock(services, model_id):
        model_id, endpoint_id, route = _split_model_endpoint_path(services, model_endpoint_path)
        adapter, yaml_weight, endpoint_id = _entry_for_endpoint(route, endpoint_id)
        overrides = await _overrides_for_model(op_store, model_id)
        old_override = overrides.get(endpoint_id)
        effective = {
            adapter_endpoint_id: float(overrides.get(adapter_endpoint_id, raw_weight))
            for _, raw_weight, adapter_endpoint_id in _raw_route_entries(route)
        }
        effective[endpoint_id] = float(yaml_weight)
        strategy = _strategy_for_model(services, model_id)
        if (
            refusal := _zeroing_refusal(route, effective, endpoint_id, strategy=strategy)
        ) is not None:
            raise HTTPException(status_code=400, detail=refusal)

        try:
            await op_store.delete_weight_override(model_id, endpoint_id)
        except BaseException:
            _clear_weight_override_model_snapshot(services, model_id)
            raise
        _clear_weight_override_snapshot(services, model_id, endpoint_id)
        _rebuild_routewise_routers(services)
        await log_admin_action(
            op_store,
            action="routing.weights.clear",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={
                "model_id": model_id,
                "endpoint_id": endpoint_id,
                "old_override_weight": old_override,
            },
        )
        return _route_row(
            model_id,
            _strategy_for_model(services, model_id),
            adapter,
            yaml_weight,
            None,
        )
