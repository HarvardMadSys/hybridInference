"""Admin model visibility endpoints: the role a model requires, and whom it is reserved for."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from serving.audit import AuditActor, AuditTarget
from serving.config import app_config
from serving.config.app_config import config_value
from serving.config.settings import VALID_ROLES
from serving.model_access import baseline_required_role
from serving.reserved_models import (
    ENV_RESERVED_MODELS,
    application_has_secret,
    known_applications,
    reserved_for,
    reserved_models,
    same_entries,
    with_reservation,
)
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.schemas_admin import (
    ListModelVisibilityResponse,
    ModelVisibilityItem,
    ReservationApplication,
    UpdateModelReservationRequest,
    UpdateModelVisibilityRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_operational_store,
    get_services,
    model_router_transition_lock,
    verify_admin_access,
)
from serving.servers.routers.admin._common import is_canonical_model
from serving.servers.routers.admin.config import log_config_changes
from serving.servers.routers.admin.reauthentication import confirm_administrator

router = APIRouter(prefix="/admin")


def _model_routes(services_or_router: Any) -> dict[str, object]:
    """Return chat and embedding gates keyed by their registered names."""
    router = getattr(services_or_router, "router", None)
    if router is not None:
        active_table = resolve_active_live_routing_table(services_or_router, router)
        if active_table is not None:
            return {
                b.model_id: b.route
                for b in active_table.all_bundles().values()
                if not active_table.is_model_retired(b.model_id)
            }
        target_router = router
    else:
        target_router = services_or_router
    return {
        **getattr(target_router, "routes", {}),
        **getattr(target_router, "embedding_routes", {}),
    }


def _effective_required_role_for_admin_list(baseline: str, override: str | None) -> str:
    if override is None:
        return baseline
    if override not in VALID_ROLES:
        return "admin"
    return override


def _baseline_role_for_route(route: Any) -> str:
    raw = getattr(route, "_catalog_or_runtime_baseline_role", None)
    if isinstance(raw, str) and raw:
        return raw
    return baseline_required_role(route)


@router.get("/models/visibility", response_model=ListModelVisibilityResponse)
async def list_model_visibility(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListModelVisibilityResponse:
    """List baseline, override, and effective required_role for canonical models."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    override_rows = await op_store.list_model_visibility_overrides()
    overrides = {row["model_id"]: row["required_role"] for row in override_rows}
    models: list[ModelVisibilityItem] = []

    routes = _model_routes(services)
    for model_id in sorted(routes):
        route = routes[model_id]
        if not is_canonical_model(model_id, route):
            continue

        baseline = _baseline_role_for_route(route)
        override = overrides.get(model_id)
        effective = _effective_required_role_for_admin_list(baseline, override)
        models.append(
            ModelVisibilityItem(
                model_id=model_id,
                baseline_required_role=baseline,
                override_required_role=override,
                effective_required_role=effective,
                reserved_for=reserved_for(model_id),
            )
        )

    return ListModelVisibilityResponse(models=models, applications=_applications())


def _applications() -> list[ReservationApplication]:
    """Every application a reservation names or may name, sorted by name."""
    listed = set(known_applications())
    named = {app for apps in reserved_models().values() for app in apps}
    return [
        ReservationApplication(
            application=app,
            secret_configured=application_has_secret(app),
            listed=app in listed,
        )
        for app in sorted(listed | named)
    ]


@router.patch("/models/{model_id:path}/visibility", response_model=ModelVisibilityItem)
async def update_model_visibility(
    request: Request,
    model_id: str,
    payload: UpdateModelVisibilityRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ModelVisibilityItem:
    """Set or clear a per-model required_role override.

    Who may use a model is what every account's role is measured against: one
    override opens a reserved model to everyone. The signed-in administrator
    therefore confirms the change (:func:`confirm_administrator`): with a recent
    code from an authenticator app (403 ``TWO_FACTOR_REQUIRED`` until then),
    else with ``password`` or a fresh single sign-on. ``ADMIN_TOKEN`` has no
    account to confirm and is refused. An unknown model is refused first, so a
    mistyped id spends no sign-in attempt.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    route = _model_routes(services).get(model_id)
    if route is None or not is_canonical_model(model_id, route):
        raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")
    await confirm_administrator(
        request, op_store, payload.password, action=f"Changing who may use {model_id}"
    )

    async with model_router_transition_lock(services, model_id):
        route = _model_routes(services).get(model_id)
        if route is None or not is_canonical_model(model_id, route):
            raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")

        baseline = _baseline_role_for_route(route)
        old_row = await op_store.get_model_visibility_override(model_id)
        old_override = None if old_row is None else old_row.get("required_role")
        old_effective = _effective_required_role_for_admin_list(baseline, old_override)

        if payload.required_role is not None and payload.required_role not in VALID_ROLES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid required_role: {payload.required_role}",
            )
        intended_effective = (
            baseline if payload.required_role is None else str(payload.required_role)
        )

        reconciler = services.routing_reconciler
        live_bundle = reconciler.live_table.resolve(model_id)
        from serving.config.settings import ROLE_RANK

        tightening = ROLE_RANK.get(intended_effective, 0) > ROLE_RANK.get(old_effective, 0) or (
            live_bundle is not None
            and ROLE_RANK.get(intended_effective, 0) > ROLE_RANK.get(live_bundle.required_role, 0)
        )
        if tightening:
            reconciler.security_gate.observe_local_role_tightening(model_id, intended_effective)

        resolver = services.model_visibility_resolver
        try:
            if payload.required_role is None:
                await op_store.delete_model_visibility_override(model_id)
                new_override = None
            else:
                await op_store.set_model_visibility_override(
                    model_id, payload.required_role, admin_id
                )
                new_override = payload.required_role
        except BaseException:
            if tightening:
                pending = getattr(services, "routing_retry_models", None)
                if isinstance(pending, set):
                    pending.add(reconciler.canonical_model_id(model_id))
            raise
        finally:
            # A write may commit before its transport surfaces an error. Fence
            # any pre-existing or in-flight role read regardless of outcome.
            if resolver is not None:
                resolver.invalidate_model(model_id)

        new_effective = baseline
        if resolver is not None:
            new_effective = await resolver.get_effective_required_role(model_id, baseline)
        elif new_override is not None:
            new_effective = new_override

        await reconciler.reconcile_after_committed_write(
            model_id,
            op_store=op_store,
            already_locked=True,
        )

        await log_admin_action(
            op_store,
            action="models.visibility.update",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={
                "model_id": model_id,
                "old_override_required_role": old_override,
                "new_override_required_role": new_override,
                "old_effective_required_role": _effective_required_role_for_admin_list(
                    baseline, old_override
                ),
                "new_effective_required_role": new_effective,
            },
        )

        return ModelVisibilityItem(
            model_id=model_id,
            baseline_required_role=baseline,
            override_required_role=new_override,
            effective_required_role=new_effective,
            reserved_for=reserved_for(model_id),
        )


@router.put("/models/{model_id:path}/reservation", response_model=ModelVisibilityItem)
async def update_model_reservation(
    request: Request,
    model_id: str,
    payload: UpdateModelReservationRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ModelVisibilityItem:
    """Reserve a model for exactly these applications; an empty list removes the reservation.

    A reserved model is served only to requests that carry a key one of its
    applications created and that application's secret
    (:mod:`serving.reserved_models`). This rewrites the model's entries of
    ``API_KEY_AUTHORIZATION_RESERVED_MODELS`` and leaves every other model's
    as written, through the same update ``PATCH /admin/config`` makes: the
    value is validated, the change is audited, and since removing a
    reservation opens the model to every caller its role admits, the
    administrator confirms it as for any security setting.

    An application must be listed for API key authorization, or already be
    one this model is reserved for, so that it can be removed.

    Raises:
        HTTPException: 404 for an unknown model, 400 for an application that
            is not listed, a refused confirmation or an invalid value, 409
            when the configuration changed meanwhile, and the configuration
            store's own refusals.
    """
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    route = _model_routes(services).get(model_id)
    if route is None or not is_canonical_model(model_id, route):
        raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")

    current = reserved_for(model_id)
    wanted = sorted({app.strip().lower() for app in payload.applications if app.strip()})
    allowed = set(known_applications()) | set(current)
    unlisted = [app for app in wanted if app not in allowed]
    if unlisted:
        raise HTTPException(
            status_code=400,
            detail=(
                f"{', '.join(unlisted)} is not an application listed in "
                "API_KEY_AUTHORIZATION_CALLBACKS."
            ),
        )
    await confirm_administrator(
        request,
        op_store,
        payload.password,
        action=f"Changing which applications {model_id} is reserved for",
    )

    # Both read before anything is awaited: the value holds every model's
    # reservation, so one written from a stale copy would drop another's.
    version = app_config.source_version()
    raw = config_value(ENV_RESERVED_MODELS) or ""
    value = with_reservation(raw, model_id, wanted)
    if not same_entries(value, raw):
        try:
            changes = await app_config.update(
                {ENV_RESERVED_MODELS: value}, updated_by=admin_id, expected_version=version
            )
        except app_config.ConfigUpdateError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
        await log_config_changes(op_store, changes, actor=actor)

    baseline = _baseline_role_for_route(route)
    resolver = services.model_visibility_resolver
    row = await op_store.get_model_visibility_override(model_id)
    override = None if row is None else row.get("required_role")
    effective = (
        await resolver.get_effective_required_role(model_id, baseline)
        if resolver is not None
        else _effective_required_role_for_admin_list(baseline, override)
    )
    return ModelVisibilityItem(
        model_id=model_id,
        baseline_required_role=baseline,
        override_required_role=override,
        effective_required_role=effective,
        reserved_for=reserved_for(model_id),
    )
