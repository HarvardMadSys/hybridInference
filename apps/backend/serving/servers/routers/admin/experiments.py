"""Admin endpoints for experiments (``serving.config.experiments``).

An experiment runs a sampled share of one model's requests a second time, in
shadow, with its variant applied, and records both outcomes side by side
(``serving.storage.experiment_store``). These endpoints list, save, stop and
delete experiments, edit the three global settings, and read the results.

Every save is optimistic: it names the version it edits (``expected_version``,
none for a new experiment), and one that lost a race answers 409, so the
console can reload instead of overwriting another administrator's edit. A save
that runs more, or something else, than the stored experiment did
(:func:`~serving.config.experiments.widens`) asks the signed-in administrator
to confirm, and so does turning the kill switch on or raising a global limit.
Stopping, deleting, narrowing and switching off never ask, so ``ADMIN_TOKEN``
automation can always stop experiments and never start them.

A running experiment needs a usable variant. For an engine variant, the target
route exists and is in service, and unless the experiment sets
``allow_shared_capacity``, neither it nor the provider key or engine it reaches
already serves users' requests, since a shadow competes with whatever shares
its capacity. A router target must be a model only administrators may use,
because its router learns from the shadows, and none of its routes may share an
endpoint id with a route of a model users reach, because routing keeps health,
claims and circuit alerts by endpoint id. A save applies in this process at once and in
the others within the resolver's reload interval.

Experiments whose id starts ``oe-`` are research experiments, proposed by the
research platform (:mod:`serving.servers.routers.research`). Administrators do
not create them here, but start, stop, edit and delete them like any other, and
every save of one keeps the research policy
(:func:`~serving.experiments.research_policy.research_problems`).

The work of each endpoint is in :mod:`serving.servers.routers.experiment_control`,
which the research API shares; this router adds who acts and how a save that
widens is confirmed.

Every endpoint answers 404 while the deployment has experiments off
(``features.experiments``, :func:`serving.experiments.require_feature_enabled`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from serving.audit import AuditActor, AuditTarget
from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY, get_runtime_settings
from serving.experiments.feature import require_feature_enabled
from serving.experiments.research_policy import is_research_id, research_problems
from serving.schemas_admin import (
    DeleteExperimentResponse,
    ExperimentItem,
    ExperimentSample,
    ExperimentSamplesResponse,
    ExperimentSettings,
    ExperimentSummaryResponse,
    ListExperimentsResponse,
    SaveExperimentRequest,
    UpdateExperimentSettingsRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_operational_store,
    get_services,
    verify_admin_access,
)
from serving.servers.routers import experiment_control as control
from serving.servers.routers.admin.reauthentication import ask_then_confirm_administrator
from serving.storage.experiment_store import MAX_PAGE_SIZE

if TYPE_CHECKING:
    from collections.abc import Mapping

    from serving.config.experiments import Experiment

router = APIRouter(prefix="/admin", dependencies=[Depends(require_feature_enabled)])

_PATH = "/experiments"
_research_source: str | None = None


def register_research_source(label: str) -> None:
    """Name the deployment's external proposer on the admin experiment list only."""
    global _research_source
    if _research_source is not None or not label.strip():
        raise ValueError("Invalid or duplicate research source")
    _research_source = label.strip()


# -- confirmation and audit ---------------------------------------------------


def _actor(admin_id: str, actor: AuditActor, op_store: Any) -> control.Actor:
    """The administrator acting on an experiment, and the audit rows they write."""

    async def audit(action: str, target: AuditTarget, details: dict[str, Any]) -> None:
        await log_admin_action(op_store, action=action, actor=actor, target=target, details=details)

    return control.Actor(name=admin_id, audit=audit)


def _keep_research_policy(
    old: Experiment | None, experiment: Experiment, _stored: Mapping[str, control.Stored]
) -> None:
    """Refuse a new ``oe-`` id, and a save of a research experiment that breaks its policy."""
    if not is_research_id(experiment.experiment_id):
        return
    if old is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "Experiments whose id starts 'oe-' are proposed by the research platform; "
                "choose another id"
            ),
        )
    from serving.analytics.site_reports import site_reports

    problems = research_problems(experiment)
    if problems:
        raise HTTPException(
            status_code=422,
            detail="A research experiment keeps the research policy: " + "; ".join(problems),
        )
    if experiment.state == "running" and site_reports().research_platform is None:
        raise HTTPException(409, detail="The research platform is disabled")


def _widens_setting(old: ExperimentSettings, name: str, value: Any) -> bool:
    """Whether setting *name* to *value* runs more: switching on, or a higher limit."""
    if name == "enabled":
        return value is True and not old.enabled
    return value > getattr(old, name)


# -- endpoints: the list and the global settings ------------------------------


@router.get(_PATH, response_model=ListExperimentsResponse)
async def list_experiments(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ListExperimentsResponse:
    """List every experiment, whether it runs now and why not, and its spend today."""
    control.require_db(op_store)
    listing = await control.list_experiments(services, op_store)
    listing.research_source = _research_source
    return listing


@router.get(f"{_PATH}/settings", response_model=ExperimentSettings)
async def get_experiment_settings(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ExperimentSettings:
    """Return the kill switch, the in-flight cap per process and the retention."""
    control.require_db(op_store)
    return await control.stored_settings(op_store)


@router.patch(f"{_PATH}/settings", response_model=ExperimentSettings)
async def update_experiment_settings(
    payload: UpdateExperimentSettingsRequest,
    request: Request,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    rt=Depends(get_runtime_settings),
) -> ExperimentSettings:
    """Change the global experiments settings.

    Turning experiments on, or raising a limit, asks the signed-in administrator
    to confirm (``ADMIN_TOKEN`` cannot); turning it off or lowering a limit
    never does. Every process applies a change within seconds.

    Each value is written only over the one this request read, so a change
    judged against a value someone else has since replaced (a "lower" that
    would now raise) is never written: 409, with the values written before it
    kept.
    """
    control.require_db(op_store)
    if rt is None:
        raise HTTPException(status_code=500, detail="Runtime settings are not available")
    rows = await control.stored_setting_rows(op_store)
    old = control.settings_from_rows(rows)
    changes: dict[str, Any] = {}
    for name, key in control.SETTING_KEYS.items():
        value = getattr(payload, name)
        if value is None or value == getattr(old, name):
            continue
        entry = RUNTIME_SETTINGS_REGISTRY[key]
        low, high = entry.get("min"), entry.get("max")
        if (low is not None and value < low) or (high is not None and value > high):
            raise HTTPException(status_code=400, detail=f"{name} must be between {low} and {high}")
        changes[name] = value
    if not changes:
        return old
    widened = sorted(name for name, value in changes.items() if _widens_setting(old, name, value))
    if widened:
        action = (
            "Turning experiments on" if "enabled" in widened else "Raising the experiment limits"
        )
        await ask_then_confirm_administrator(request, op_store, payload.password, action=action)
    written: dict[str, Any] = {}
    for name, value in changes.items():
        key = control.SETTING_KEYS[name]
        row = rows.get(key)
        if not await op_store.compare_and_set_setting(
            key,
            None if row is None else str(row["value"]),
            str(value),
            RUNTIME_SETTINGS_REGISTRY[key]["type"],
            admin_id,
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{name} changed while the settings were saved; reload them"
                    + (f" ({', '.join(sorted(written))} saved)" if written else "")
                ),
            )
        written[name] = value
        rt.set_cached(key, value)
        await log_admin_action(
            op_store,
            action="experiments.settings",
            actor=actor,
            target=AuditTarget("setting", key),
            details={
                "key": key,
                "old_value": getattr(old, name),
                "new_value": value,
                "widened": name in widened,
            },
        )
    return old.model_copy(update=written)


# -- endpoints: one experiment ------------------------------------------------------


@router.get(f"{_PATH}/{{experiment_id}}", response_model=ExperimentItem)
async def get_experiment(
    experiment_id: str,
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ExperimentItem:
    """Return one experiment as stored, and whether it runs now."""
    control.require_db(op_store)
    control.require_experiments(services)
    experiment = await control.require_experiment(op_store, experiment_id)
    return await control.describe(services, op_store, experiment)


@router.put(f"{_PATH}/{{experiment_id}}", response_model=ExperimentItem)
async def save_experiment(
    experiment_id: str,
    payload: SaveExperimentRequest,
    request: Request,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ExperimentItem:
    """Create an experiment, or replace the version ``expected_version`` names.

    Everything is checked before any confirmation is asked for, so a save that
    would be refused never spends a password attempt: the fields (400), and for
    an experiment that runs, its variant and the limits on how many experiments
    run (422). A save that runs more, or something else, than the stored
    experiment did asks the signed-in administrator to confirm. 409 when the
    stored experiment changed since ``expected_version`` was read, or cannot be
    read. An ``oe-`` id is refused for a new experiment (400), and a save of an
    existing research experiment that breaks the research policy answers 422.
    """
    control.require_db(op_store)

    async def confirm(_widened: tuple[str, ...], action: str) -> None:
        await ask_then_confirm_administrator(request, op_store, payload.password, action=action)

    return await control.save_experiment(
        services,
        op_store,
        experiment_id,
        payload,
        actor=_actor(admin_id, actor, op_store),
        confirm=confirm,
        vet=_keep_research_policy,
    )


@router.post(f"{_PATH}/{{experiment_id}}/stop", response_model=ExperimentItem)
async def stop_experiment(
    experiment_id: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ExperimentItem:
    """Stop an experiment. Never asks for confirmation, and retries a save that raced it."""
    control.require_db(op_store)
    return await control.stop_experiment(
        services, op_store, experiment_id, actor=_actor(admin_id, actor, op_store)
    )


@router.delete(f"{_PATH}/{{experiment_id}}", response_model=DeleteExperimentResponse)
async def delete_experiment(
    experiment_id: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> DeleteExperimentResponse:
    """Delete an experiment and its results; idempotent, and never asks for confirmation.

    Deletes an unreadable experiment too. Results the request cannot delete in time
    are removed by the hourly retention job, once the experiment has been gone for an
    hour.
    """
    control.require_db(op_store)
    return await control.delete_experiment(
        services, op_store, experiment_id, actor=_actor(admin_id, actor, op_store)
    )


# -- endpoints: results -------------------------------------------------------


@router.get(f"{_PATH}/{{experiment_id}}/summary", response_model=ExperimentSummaryResponse)
async def experiment_summary(
    experiment_id: str,
    hours: int = Query(24, description="1, 6, 24, 168 or 720"),
    version: int | None = Query(None, ge=1, le=control.MAX_VERSION_QUERY),
    refresh: bool = False,
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ExperimentSummaryResponse:
    """Compare an experiment's two arms over the last ``hours``.

    ``version`` counts only the samples taken under that version of the
    experiment. Reused for 20 seconds unless ``refresh`` is set, and read one
    at a time per process, each statement bounded by the store's statement
    timeout.
    """
    control.require_db(op_store)
    return await control.experiment_summary(
        services, op_store, experiment_id, hours=hours, version=version, refresh=refresh
    )


@router.get(f"{_PATH}/{{experiment_id}}/pairs", response_model=ExperimentSamplesResponse)
async def list_experiment_pairs(
    experiment_id: str,
    outcome: str = "all",
    limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = None,
    hours: int | None = Query(None, ge=1, le=24 * 365),
    version: int | None = Query(None, ge=1, le=control.MAX_VERSION_QUERY),
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ExperimentSamplesResponse:
    """A page of an experiment's samples, newest first, without their text.

    ``outcome`` filters them (``all``, ``both_ok``, ``shadow_failed``,
    ``primary_failed``, ``both_failed``, ``declined``, ``aborted``,
    ``incomplete``, ``answers_differ``); ``hours`` keeps the last hours only,
    and ``version`` the samples taken under that version.
    """
    control.require_db(op_store)
    return await control.list_pairs(
        services,
        op_store,
        experiment_id,
        outcome=outcome,
        limit=limit,
        cursor=cursor,
        hours=hours,
        version=version,
    )


@router.get(f"{_PATH}/{{experiment_id}}/pair", response_model=ExperimentSample)
async def get_experiment_pair(
    experiment_id: str,
    shadow_request_id: str = Query(..., min_length=1, max_length=256),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ExperimentSample:
    """One sample of an experiment, by its shadow's request id, with its text if any was kept.

    The ``experiment`` entry of the user's request in the request log names it.
    A read that returns text is audited against the account whose request it is.
    """
    control.require_db(op_store)
    sample = await control.get_pair(
        services, op_store, experiment_id, shadow_request_id=shadow_request_id
    )
    if sample.text is not None:
        await log_admin_action(
            op_store,
            action="experiments.sample.read",
            actor=actor,
            target=AuditTarget.user(sample.user_id) if sample.user_id else None,
            details={"experiment_id": experiment_id, "shadow_request_id": shadow_request_id},
        )
    return sample
