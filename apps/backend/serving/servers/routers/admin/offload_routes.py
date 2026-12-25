"""Admin endpoints for per-model queue-offload routes (see ``routing.offload``).

An admin designates one route of a fixed-routed model as its *offload route*
and sets how long a request may wait -- for an outbound concurrency slot, then
for its engine's first token -- before it is sent there, and optionally how many
streaming requests a local engine may have without a first token before the
gateway holds the rest in its own queue, and how long a prompt may be offloaded
at all. The offload route then
takes no ordinary traffic: ``FixedRouter`` reserves it for requests whose
selected route kept them waiting past the wait, and for requests no other route
could serve. Each request is judged on its own wait (``routing.engine_wait``):
nothing marks a route that kept one waiting, and it takes the next as usual.

Each policy is one ``site_settings`` row, applied to routing through
``OffloadRouteResolver``'s in-process snapshot the moment the write succeeds.
The route is named by its route id, the identity that survives an edit moving
the route to another host, so a retargeted route stays the offload route.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from routing.endpoints import route_id_for_adapter
from routing.offload import OffloadPolicy
from serving.adapters.upstream_limiter import get_upstream_limiter
from serving.audit import AuditActor, AuditTarget
from serving.config import nimbus_routes
from serving.config.offload_routes import (
    OFFLOAD_ROUTE_VALUE_TYPE,
    OffloadRouteRecord,
    OffloadRouteResolver,
    encode_offload_policy,
    offload_route_setting_key,
)
from serving.routing_runtime.view import (
    resolve_active_live_routing_table,
    resolve_readonly_model_view,
)
from serving.schemas_admin import (
    ListOffloadRoutesResponse,
    ModelOffloadRouteResponse,
    OffloadRouteItem,
    UpdateOffloadRouteRequest,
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
    raw_route_entries as _raw_route_entries,
)
from serving.servers.routers.admin.strategy_snapshot import (
    StrategySnapshot,
    require_config_store,
)

router = APIRouter(prefix="/admin")


def _canonical_route(services: Any, model_id: str) -> Any | None:
    active_table = resolve_active_live_routing_table(services, getattr(services, "router", None))
    if active_table is not None:
        bundle = active_table.resolve(model_id)
        if (
            bundle is None
            or bundle.model_type == "embedding"
            or bundle.model_id != model_id
            or active_table.is_model_retired(bundle.model_id)
        ):
            return None
        return bundle.route
    route = services.router.routes.get(model_id)
    if route is None or not is_canonical_model(model_id, route):
        return None
    return route


def _require_canonical_route(services: Any, model_id: str) -> Any:
    route = _canonical_route(services, model_id)
    if route is None:
        raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")
    return route


def _require_resolver(services: Any) -> OffloadRouteResolver:
    resolver = getattr(services, "offload_route_resolver", None)
    if resolver is None:
        raise HTTPException(status_code=500, detail="Offload routes are not configured")
    return resolver


def _entries_for_route_id(route: Any, route_id: str) -> list[tuple[Any, float, str]]:
    return [
        entry for entry in _raw_route_entries(route) if route_id_for_adapter(entry[0]) == route_id
    ]


def _router_blocker(services: Any, model_id: str) -> str | None:
    """Return why the model's router would not apply an offload route, or None.

    Offload is a behavior of the shared ``FixedRouter``. RouteWise plans its own
    candidates, and the opt-in hybrid composition drives the fixed router one
    planned attempt at a time, so neither walks on to an offload route.
    """
    active_table = resolve_active_live_routing_table(services, getattr(services, "router", None))
    if active_table is not None:
        view = resolve_readonly_model_view(services, model_id, live_table=active_table)
        if view is None or view.model_type == "embedding":
            return None
        if view.strategy != "fixed":
            return (
                f"The model uses the {view.strategy} routing policy; "
                "offload routes need fixed routing"
            )
        if view.uses_hybrid_composition:
            return "The model uses hybrid composition, which does not apply offload routes"
        return None
    registry = getattr(services, "model_router_registry", None)
    if registry is None:
        return None
    strategy = registry.get_router_name(model_id)
    if strategy != "fixed":
        return f"The model uses the {strategy} routing policy; offload routes need fixed routing"
    if registry.get_router(model_id) is not services.router:
        return "The model uses hybrid composition, which does not apply offload routes"
    return None


def _route_is_weighted(
    services: Any,
    model_id: str,
    adapter: Any,
    raw_weight: float,
    endpoint_id: str,
) -> bool:
    """Return whether routing gives the route a weight above zero.

    Mirrors the runtime rules ``FixedRouter`` applies on top of the model
    registry: a per-endpoint weight override, the provider kill switch, and a
    disabled route. Any of them at zero means routing sends the route nothing,
    offloads included.
    """
    disabled = getattr(services, "disabled_provider_resolver", None)
    if disabled is not None and disabled.is_disabled(adapter.config.provider):
        return False
    route_states = getattr(services, "route_state_resolver", None)
    if route_states is not None and route_states.is_excluded(
        model_id, route_id_for_adapter(adapter)
    ):
        return False
    weight = float(raw_weight)
    overrides = getattr(services, "weight_override_resolver", None)
    get_snapshot = getattr(overrides, "get_snapshot_for_model", None)
    if callable(get_snapshot):
        weight = float(get_snapshot(model_id).get(endpoint_id, weight))
    return weight > 0


def _offload_item(services: Any, model_id: str, record: OffloadRouteRecord) -> OffloadRouteItem:
    """Describe one stored policy and whether routing currently applies it."""
    policy = record.policy
    endpoint_id: str | None = None
    reason: str | None = None
    route = _canonical_route(services, model_id)
    if route is None:
        reason = "The model no longer exists"
    else:
        try:
            reason = _router_blocker(services, model_id)
        except Exception:
            # One model whose router cannot be resolved must not take the whole
            # list down with it; report it instead.
            reason = "The model's router could not be resolved"
        entries = _entries_for_route_id(route, policy.route_id)
        if not entries:
            reason = reason or "The route no longer exists"
        else:
            adapter, raw_weight, endpoint_id = entries[0]
            route_states = getattr(services, "route_state_resolver", None)
            if (
                reason is None
                and route_states is not None
                and route_states.is_excluded(model_id, policy.route_id)
            ):
                reason = "The route is disabled, so routing sends it nothing; enable it first"
            if reason is None and not _route_is_weighted(
                services, model_id, adapter, raw_weight, endpoint_id
            ):
                reason = (
                    "The route's effective weight is 0, so routing sends it nothing; "
                    "give it a weight above 0 (it still takes no ordinary traffic)"
                )
    return OffloadRouteItem(
        model_id=model_id,
        route_id=policy.route_id,
        wait_seconds=policy.wait_seconds,
        engine_queue_limit=policy.engine_queue_limit,
        max_input_tokens=policy.max_input_tokens,
        endpoint_id=endpoint_id,
        active=reason is None,
        inactive_reason=reason,
        updated_at=record.updated_at,
        updated_by=record.updated_by,
    )


def _model_response(
    services: Any,
    model_id: str,
    record: OffloadRouteRecord | None,
) -> ModelOffloadRouteResponse:
    return ModelOffloadRouteResponse(
        model_id=model_id,
        offload=_offload_item(services, model_id, record) if record is not None else None,
    )


@router.get("/routing/offload-routes", response_model=ListOffloadRoutesResponse)
async def list_offload_routes(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListOffloadRoutesResponse:
    """List every model's offload route and the queue they are measured against."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    resolver = _require_resolver(services)
    limiter = get_upstream_limiter()
    records = resolver.list_records()
    return ListOffloadRoutesResponse(
        queue_enabled=limiter.enabled,
        max_wait_seconds=limiter.acquire_timeout,
        offload_routes=[
            _offload_item(services, model_id, records[model_id]) for model_id in sorted(records)
        ],
    )


@router.get("/routing/offload-routes/{model_id:path}", response_model=ModelOffloadRouteResponse)
async def get_offload_route(
    model_id: str,
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ModelOffloadRouteResponse:
    """Return one model's offload route, or ``offload: null`` when it has none."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    resolver = _require_resolver(services)
    record = resolver.get_record(model_id)
    if record is None:
        # A stored policy is reported even for a model that has since gone, so
        # it can be found and cleared; with no policy, an unknown id is a 404.
        _require_canonical_route(services, model_id)
    return _model_response(services, model_id, record)


@asynccontextmanager
async def _offload_writer(op_store, snapshot: StrategySnapshot | None = None):
    """Serialize with strategy edits. Clearing an orphan policy needs no live model."""
    async with require_config_store().transaction() as tx, tx.connection() as conn:
        if snapshot is not None:
            await snapshot.lock_for_write(conn)
        yield op_store.on_connection(conn)


@router.put("/routing/offload-routes/{model_id:path}", response_model=ModelOffloadRouteResponse)
async def set_offload_route(
    model_id: str,
    payload: UpdateOffloadRouteRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ModelOffloadRouteResponse:
    """Designate one of a model's routes as its offload route."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    resolver = _require_resolver(services)
    # No ceiling past positive and finite (the request model's own checks). A
    # wait longer than the limiter's acquire timeout still ends a queue wait at
    # that timeout, which offloads the request too; what it lengthens is the
    # engine's first-token wait, which a model whose long prompts take a while
    # to start answering needs (``routing.engine_wait``).
    _require_canonical_route(services, model_id)

    async with model_router_transition_lock(services, model_id):
        _require_canonical_route(services, model_id)
        blocker = _router_blocker(services, model_id)
        if blocker is not None:
            raise HTTPException(status_code=422, detail=blocker)
        snapshot = await provider_routes.read_strategy_snapshot(services, op_store, model_id)
        # Active Nimbus also stores a cloud-only strategy for older workers.
        strategy = provider_routes.committed_model_strategy(
            services,
            model_id,
            nimbus_routes.decode(snapshot.settings.get(nimbus_routes.SETTING_KEY)),
            snapshot.settings.get(provider_routes._model_strategy_setting_key(model_id)),
        )
        if strategy != "fixed":
            raise HTTPException(422, f"Offload routes need fixed routing, got {strategy}")
        view, _ = await provider_routes._strategy_view(services, op_store, snapshot)
        route = view.router.routes[model_id]
        entries = _raw_route_entries(route)
        matches = _entries_for_route_id(route, payload.route_id)
        if not matches:
            raise HTTPException(status_code=400, detail="unknown route id")
        if len(matches) > 1:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"duplicate provider route id {payload.route_id!r}; set unique "
                    "endpoint_id values before choosing an offload route"
                ),
            )
        if len(entries) < 2:
            raise HTTPException(
                status_code=422,
                detail=(
                    "An offload route takes no ordinary traffic, so the model needs at least "
                    "one other route to offload from"
                ),
            )
        _adapter, _weight, endpoint_id = matches[0]
        policy = OffloadPolicy(
            route_id=payload.route_id,
            wait_seconds=payload.wait_seconds,
            engine_queue_limit=payload.engine_queue_limit,
            max_input_tokens=payload.max_input_tokens,
        )
        previous = resolver.get_record(model_id)
        try:
            async with _offload_writer(op_store, snapshot) as writer:
                await writer.set_setting(
                    offload_route_setting_key(model_id),
                    encode_offload_policy(policy),
                    OFFLOAD_ROUTE_VALUE_TYPE,
                    admin_id,
                )
        except HTTPException:
            # The revision check rejected the edit before any write.
            raise
        except BaseException:
            # The write may have committed before the transport failed. Route
            # without an offload until the next reload reads the durable value,
            # rather than on a snapshot that may disagree with it.
            resolver.clear_model(model_id)
            raise
        updated_at = datetime.now(UTC)
        resolver.set_policy(
            model_id,
            policy,
            updated_by=admin_id,
            updated_at=updated_at,
        )
        reconciler = services.routing_reconciler
        published_bundle = await reconciler.reconcile_after_committed_write(
            model_id,
            op_store=op_store,
            already_locked=True,
        )
        if published_bundle is None and reconciler.live_table.resolve(model_id) is not None:
            resolver.clear_model(model_id)
        await log_admin_action(
            op_store,
            action="routing.offload_routes.update",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={
                "model_id": model_id,
                "route_id": policy.route_id,
                "endpoint_id": endpoint_id,
                "wait_seconds": policy.wait_seconds,
                "engine_queue_limit": policy.engine_queue_limit,
                "max_input_tokens": policy.max_input_tokens,
                "old_route_id": previous.policy.route_id if previous is not None else None,
                "old_wait_seconds": (
                    previous.policy.wait_seconds if previous is not None else None
                ),
                "old_engine_queue_limit": (
                    previous.policy.engine_queue_limit if previous is not None else None
                ),
                "old_max_input_tokens": (
                    previous.policy.max_input_tokens if previous is not None else None
                ),
            },
        )
        return _model_response(services, model_id, resolver.get_record(model_id))


@router.delete(
    "/routing/offload-routes/{model_id:path}",
    response_model=ModelOffloadRouteResponse,
)
async def clear_offload_route(
    model_id: str,
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ModelOffloadRouteResponse:
    """Clear a model's offload route; its route returns to ordinary selection.

    Idempotent, and deliberately not gated on the model still existing: a policy
    left behind by a model that was removed from the registry has to be
    clearable too.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    resolver = _require_resolver(services)

    async with model_router_transition_lock(services, model_id):
        previous = resolver.get_record(model_id)
        try:
            async with _offload_writer(op_store) as writer:
                removed = await writer.delete_setting(offload_route_setting_key(model_id))
        except BaseException:
            resolver.clear_model(model_id)
            raise
        reconciler = services.routing_reconciler
        published_bundle = await reconciler.reconcile_after_committed_write(
            model_id,
            op_store=op_store,
            already_locked=True,
        )
        if published_bundle is None:
            resolver.clear_model(model_id)
        if previous is not None or removed:
            await log_admin_action(
                op_store,
                action="routing.offload_routes.clear",
                actor=actor,
                target=AuditTarget.model(model_id),
                details={
                    "model_id": model_id,
                    "old_route_id": previous.policy.route_id if previous is not None else None,
                    "old_wait_seconds": (
                        previous.policy.wait_seconds if previous is not None else None
                    ),
                    "old_engine_queue_limit": (
                        previous.policy.engine_queue_limit if previous is not None else None
                    ),
                    "old_max_input_tokens": (
                        previous.policy.max_input_tokens if previous is not None else None
                    ),
                },
            )
        return _model_response(services, model_id, resolver.get_record(model_id))
