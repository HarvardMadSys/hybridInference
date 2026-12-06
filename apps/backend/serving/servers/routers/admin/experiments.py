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
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import dataclasses
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from serving.audit import AuditActor, AuditTarget
from serving.config.experiments import (
    DEFAULT_EXPIRY,
    EXPERIMENT_ID_RE,
    EXPERIMENT_VALUE_TYPE,
    EXPERIMENTS_ENABLED_KEY,
    MAX_EXPERIMENTS,
    MAX_EXPIRY,
    MAX_ID_CHARS,
    MAX_IN_FLIGHT_KEY,
    MAX_IN_FLIGHT_RANGE,
    MAX_RUNNING_PER_SOURCE,
    RESERVED_EXPERIMENT_IDS,
    RETENTION_DAYS_KEY,
    SHARED_CAPACITY_MAX_IN_FLIGHT,
    TIMEOUT_RANGE,
    EngineTarget,
    EngineVariant,
    Experiment,
    ExperimentCaps,
    ExperimentFilters,
    ExperimentResolver,
    Variant,
    decode_experiment,
    encode_experiment,
    id_from_setting_key,
    inactive_reason,
    new_salt,
    running_experiments_by_source,
    setting_key,
    validate_for_save,
    widens,
)
from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY, get_runtime_settings
from serving.config.settings import get_settings
from serving.exceptions import AdminConfirmationRequiredError
from serving.experiments import isolation
from serving.experiments.variants import VariantCheck, check_variant, load_inventory
from serving.schemas_admin import (
    DeleteExperimentResponse,
    ExperimentCapsSpec,
    ExperimentFiltersSpec,
    ExperimentItem,
    ExperimentLimits,
    ExperimentPrimaryArm,
    ExperimentSample,
    ExperimentSamplesResponse,
    ExperimentSampleText,
    ExperimentSettings,
    ExperimentShadowArm,
    ExperimentSpend,
    ExperimentSummaryResponse,
    ExperimentTargetSpec,
    ExperimentVariantSpec,
    ListExperimentsResponse,
    SaveExperimentRequest,
    UnreadableExperiment,
    UpdateExperimentSettingsRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_admin_user_id,
    get_operational_store,
    get_services,
    verify_admin_access,
)
from serving.servers.routers.admin.reauthentication import confirm_administrator
from serving.storage.experiment_store import MAX_PAGE_SIZE, OUTCOME_FILTERS
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from serving.storage.experiment_store import ExperimentStore

logger = get_logger(__name__)

router = APIRouter(prefix="/admin")

_PATH = "/experiments"

#: The windows a summary covers, in hours, and each one's bucket length in
#: seconds: a dozen to a few dozen points whatever the window.
SUMMARY_WINDOWS: dict[int, int] = {1: 300, 6: 900, 24: 3600, 168: 21600, 720: 86400}
#: How long a summary is reused before it is read again.
SUMMARY_CACHE_SECONDS = 20.0
_SUMMARY_CACHE_MAX = 32
#: How many times a stop retries a write that lost a race to another save.
_STOP_ATTEMPTS = 5
#: The highest id a result row can have (BIGSERIAL).
_MAX_ROW_ID = 2**63 - 1
#: The longest id DELETE accepts for a stored row it cannot read.
_MAX_STORED_ID_CHARS = 256
#: The highest version the result views may be narrowed to (a BIGINT).
_MAX_VERSION_QUERY = 2**63 - 1

#: The global settings, by their name in the API.
_SETTING_KEYS: dict[str, str] = {
    "enabled": EXPERIMENTS_ENABLED_KEY,
    "max_in_flight": MAX_IN_FLIGHT_KEY,
    "retention_days": RETENTION_DAYS_KEY,
}

#: The columns each arm of a sample shares, by their name in the API.
_ARM_FIELDS = (
    "status_code",
    "endpoint_id",
    "served_model_id",
    "latency_ms",
    "ttft_ms",
    "prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cost_usd",
    "finish_reason",
    "error",
    "response_chars",
)
_SHADOW_FIELDS = (*_ARM_FIELDS, "status", "error_class", "started_after_ms")
_TEXT_COLUMNS = ("prompt", "primary_response", "shadow_response")


# -- stored experiments -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Stored:
    """One stored row: its raw value, and the experiment in it or why there is none."""

    raw: str
    experiment: Experiment | None
    reason: str | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None


def _decode_row(experiment_id: str, row: Mapping[str, Any]) -> _Stored:
    raw = row.get("value")
    experiment: Experiment | None = None
    reason: str | None = None
    try:
        experiment = decode_experiment(raw)
        if experiment.experiment_id != experiment_id:
            raise ValueError(f"the row holds experiment {experiment.experiment_id!r}")
    except ValueError as exc:
        experiment, reason = None, str(exc)
    return _Stored(
        raw=raw if isinstance(raw, str) else "",
        experiment=experiment,
        reason=reason,
        updated_at=row.get("updated_at"),
        updated_by=row.get("updated_by"),
    )


def _is_experiment_id(experiment_id: str) -> bool:
    return (
        bool(EXPERIMENT_ID_RE.fullmatch(experiment_id))
        and experiment_id not in RESERVED_EXPERIMENT_IDS
    )


def _is_stored_id(experiment_id: str) -> bool:
    """Whether *experiment_id* could name a stored row, even one no save could write."""
    return 0 < len(experiment_id) <= _MAX_STORED_ID_CHARS and experiment_id.isprintable()


async def _read_stored(op_store: Any, experiment_id: str) -> _Stored | None:
    row = await op_store.get_setting(setting_key(experiment_id))
    return None if row is None else _decode_row(experiment_id, row)


def _experiments_from_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, _Stored]:
    stored: dict[str, _Stored] = {}
    for row in rows:
        experiment_id = id_from_setting_key(str(row["key"]))
        if experiment_id is not None:
            stored[experiment_id] = _decode_row(experiment_id, row)
    return stored


def _unreadable(experiment_id: str, stored: _Stored) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail=(
            f"The stored experiment {experiment_id!r} cannot be read ({stored.reason}), so it never runs; "
            "delete it"
        ),
    )


async def _require_experiment(op_store: Any, experiment_id: str) -> Experiment:
    stored = (
        await _read_stored(op_store, experiment_id) if _is_experiment_id(experiment_id) else None
    )
    if stored is None:
        raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
    if stored.experiment is None:
        raise _unreadable(experiment_id, stored)
    return stored.experiment


def _require_db(op_store: Any) -> None:
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")


def _require_experiments(services: Any) -> tuple[ExperimentResolver, ExperimentStore]:
    resolver = getattr(services, "experiment_resolver", None)
    store = getattr(services, "experiment_store", None)
    if resolver is None or store is None:
        raise HTTPException(status_code=500, detail="Experiments are not configured")
    return resolver, store


# -- the global settings ------------------------------------------------------


def _setting_value(name: str, row: Mapping[str, Any] | None) -> Any:
    """What a global setting holds: its row, else the environment's value or the default."""
    key = _SETTING_KEYS[name]
    entry = RUNTIME_SETTINGS_REGISTRY[key]
    if row is None or row.get("value") is None:
        return getattr(get_settings(), key, entry["default"])
    raw = str(row["value"]).strip()
    if entry["type"] == "bool":
        return raw.lower() in {"true", "1", "yes", "on"}
    try:
        return int(raw)
    except ValueError:
        # An unreadable row reads as the default, as RuntimeSettings reads it.
        return entry["default"]


def _settings_from_rows(rows: Mapping[str, Mapping[str, Any]]) -> ExperimentSettings:
    return ExperimentSettings(
        **{name: _setting_value(name, rows.get(key)) for name, key in _SETTING_KEYS.items()}
    )


async def _stored_setting_rows(op_store: Any) -> dict[str, Mapping[str, Any]]:
    rows = {key: await op_store.get_setting(key) for key in _SETTING_KEYS.values()}
    return {key: row for key, row in rows.items() if row is not None}


async def _stored_settings(op_store: Any) -> ExperimentSettings:
    return _settings_from_rows(await _stored_setting_rows(op_store))


def _canonical_problem(services: Any, model_id: str, label: str) -> str | None:
    """Why *model_id* cannot name a model here (an alias), or None."""
    canonical_id = getattr(services.router, "canonical_id", None)
    if not callable(canonical_id):
        return None
    try:
        canonical = canonical_id(model_id)
    except Exception:
        return None
    if canonical and canonical != model_id:
        return f"{label} {model_id!r} is an alias; name the model by its id, {canonical!r}"
    return None


# -- items --------------------------------------------------------------------


def _limits(store: ExperimentStore) -> ExperimentLimits:
    return ExperimentLimits(
        max_experiments=MAX_EXPERIMENTS,
        max_running_per_source=MAX_RUNNING_PER_SOURCE,
        default_expiry_days=DEFAULT_EXPIRY.days,
        max_expiry_days=MAX_EXPIRY.days,
        max_in_flight=MAX_IN_FLIGHT_RANGE[1],
        shared_capacity_max_in_flight=SHARED_CAPACITY_MAX_IN_FLIGHT,
        max_timeout_s=TIMEOUT_RANGE[1],
        text_storage_available=store.persist_text,
    )


async def _spend(
    store: ExperimentStore, experiments: Iterable[Experiment], *, now: datetime
) -> dict[str, ExperimentSpend] | None:
    """Each experiment's shadows today; None when they cannot be read."""
    epochs = {experiment.experiment_id: experiment.results_since(now) for experiment in experiments}
    try:
        spent = await store.spend_today(epochs)
    except Exception:
        logger.warning("Could not read the experiments' spend today", exc_info=True)
        return None
    return {
        experiment_id: ExperimentSpend(cost_usd=float(day.cost_usd), copied=day.copied)
        for experiment_id, day in spent.items()
    }


def _variant_spec(variant: Variant) -> ExperimentVariantSpec:
    """The API's form of a stored variant."""
    target = variant.target
    return ExperimentVariantSpec(
        kind=variant.kind,
        target=ExperimentTargetSpec(mode=target.mode, model=target.model, route_id=target.route_id),
    )


def _variant_from_spec(spec: ExperimentVariantSpec) -> Variant:
    """The variant a save stores.

    Raises:
        ValueError: A field is out of range.
    """
    target = spec.target
    return EngineVariant(
        target=EngineTarget(mode=target.mode, model=target.model, route_id=target.route_id)
    )


def _item(
    experiment: Experiment,
    *,
    check: VariantCheck,
    resolver: ExperimentResolver,
    enabled: bool,
    spend: Mapping[str, ExperimentSpend] | None,
    now: datetime,
) -> ExperimentItem:
    reason = inactive_reason(experiment, now)
    if reason is None and not enabled:
        reason = "experiments_disabled"
    if reason is None and check.problem is not None:
        reason = "variant_unavailable"
    if reason is None and not resolver.ready():
        reason = "snapshot_stale"
    record = resolver.get_record(experiment.experiment_id)
    return ExperimentItem(
        experiment_id=experiment.experiment_id,
        name=experiment.name,
        notes=experiment.notes,
        source_model=experiment.source_model,
        variant=_variant_spec(experiment.variant),
        rate=experiment.rate,
        sample_by=experiment.sample_by,
        salt=experiment.salt,
        filters=ExperimentFiltersSpec(
            include_roles=list(experiment.filters.include_roles),
            exclude_roles=list(experiment.filters.exclude_roles),
            exclude_users=list(experiment.filters.exclude_users),
            exclude_projects=list(experiment.filters.exclude_projects),
            exclude_organizations=list(experiment.filters.exclude_organizations),
            research_consent_only=experiment.filters.research_consent_only,
            stream=experiment.filters.stream,
            source=experiment.filters.source,
            max_prompt_chars=experiment.filters.max_prompt_chars,
            surfaces=list(experiment.filters.surfaces),
        ),
        caps=ExperimentCapsSpec(
            max_in_flight=experiment.caps.max_in_flight,
            daily_budget_usd=experiment.caps.daily_budget_usd,
            daily_requests=experiment.caps.daily_requests,
            timeout_s=experiment.caps.timeout_s,
        ),
        priority=experiment.priority,
        store_text=experiment.store_text,
        state=experiment.state,
        expires_at=experiment.expires_at,
        allow_shared_capacity=experiment.allow_shared_capacity,
        version=experiment.version,
        created_at=experiment.created_at,
        created_by=experiment.created_by,
        updated_at=experiment.updated_at,
        updated_by=experiment.updated_by,
        active=reason is None,
        inactive_reason=reason,
        variant_problem=check.problem,
        warnings=list(check.warnings),
        shadow_endpoints=list(check.endpoints),
        effective_max_in_flight=experiment.effective_max_in_flight,
        applied_here=record is not None and record.experiment == experiment,
        isolation_breaches=isolation.breaches(experiment.experiment_id),
        spend_today=(
            None
            if spend is None
            else spend.get(experiment.experiment_id, ExperimentSpend(cost_usd=0.0, copied=0))
        ),
    )


async def _describe(services: Any, op_store: Any, experiment: Experiment) -> ExperimentItem:
    """One experiment's item, read fresh."""
    resolver, store = _require_experiments(services)
    inventory = await load_inventory(services.router, op_store)
    settings = await _stored_settings(op_store)
    now = datetime.now(UTC)
    return _item(
        experiment,
        check=check_variant(
            services.router, experiment, inventory, text_storage=store.persist_text
        ),
        resolver=resolver,
        enabled=settings.enabled,
        spend=await _spend(store, [experiment], now=now),
        now=now,
    )


# -- confirmation and audit ---------------------------------------------------


async def _confirm(request: Request, op_store: Any, password: str | None, *, action: str) -> None:
    """Ask the signed-in administrator to confirm, before any proof is checked.

    Raises:
        AdminConfirmationRequiredError: 403, when a signed-in administrator sent
            no ``password``: the console asks for it and sends the request again.
        HTTPException: 403 for ``ADMIN_TOKEN``, which has no account to confirm;
            400 or 429 for a refused confirmation.
    """
    if password is None and get_admin_user_id(request) is not None:
        raise AdminConfirmationRequiredError(action)
    await confirm_administrator(request, op_store, password or None, action=action)


def _audit_fields(experiment: Experiment | None) -> dict[str, Any]:
    if experiment is None:
        return {}
    return {
        "state": experiment.state,
        "source_model": experiment.source_model,
        "variant": experiment.variant.encode(),
        "surfaces": list(experiment.filters.surfaces),
        "rate": experiment.rate,
        "store_text": experiment.store_text,
        "allow_shared_capacity": experiment.allow_shared_capacity,
        "expires_at": experiment.expires_at.isoformat(),
        "version": experiment.version,
    }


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
    _require_db(op_store)
    resolver, store = _require_experiments(services)
    rows = await op_store.list_settings()
    stored = _experiments_from_rows(rows)
    settings = _settings_from_rows(
        {str(row["key"]): row for row in rows if str(row["key"]) in _SETTING_KEYS.values()}
    )
    experiments = [
        entry.experiment for _, entry in sorted(stored.items()) if entry.experiment is not None
    ]
    inventory = await load_inventory(services.router, op_store)
    now = datetime.now(UTC)
    spend = await _spend(store, experiments, now=now)
    return ListExperimentsResponse(
        settings=settings,
        snapshot_fresh=resolver.ready(),
        experiments=[
            _item(
                experiment,
                check=check_variant(
                    services.router, experiment, inventory, text_storage=store.persist_text
                ),
                resolver=resolver,
                enabled=settings.enabled,
                spend=spend,
                now=now,
            )
            for experiment in experiments
        ],
        unreadable=[
            UnreadableExperiment(
                experiment_id=experiment_id,
                reason=entry.reason or "unreadable",
                updated_at=entry.updated_at,
                updated_by=entry.updated_by,
            )
            for experiment_id, entry in sorted(stored.items())
            if entry.experiment is None
        ],
        limits=_limits(store),
    )


@router.get(f"{_PATH}/settings", response_model=ExperimentSettings)
async def get_experiment_settings(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ExperimentSettings:
    """Return the kill switch, the in-flight cap per process and the retention."""
    _require_db(op_store)
    return await _stored_settings(op_store)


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
    _require_db(op_store)
    if rt is None:
        raise HTTPException(status_code=500, detail="Runtime settings are not available")
    rows = await _stored_setting_rows(op_store)
    old = _settings_from_rows(rows)
    changes: dict[str, Any] = {}
    for name, key in _SETTING_KEYS.items():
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
        await _confirm(request, op_store, payload.password, action=action)
    written: dict[str, Any] = {}
    for name, value in changes.items():
        key = _SETTING_KEYS[name]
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
            target=AuditTarget("setting", _SETTING_KEYS[name]),
            details={
                "key": _SETTING_KEYS[name],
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
    _require_db(op_store)
    _require_experiments(services)
    return await _describe(services, op_store, await _require_experiment(op_store, experiment_id))


def _build_experiment(
    experiment_id: str,
    payload: SaveExperimentRequest,
    old: Experiment | None,
    *,
    admin: str,
    now: datetime,
) -> Experiment:
    """The experiment a save stores.

    Raises:
        ValueError: A field is out of range, or the experiment breaks a rule.
    """
    filters = payload.filters
    caps = payload.caps
    variant = _variant_from_spec(payload.variant)
    experiment = Experiment(
        experiment_id=experiment_id,
        name=payload.name,
        notes=payload.notes,
        source_model=payload.source_model,
        variant=variant,
        rate=payload.rate,
        salt=payload.salt or (old.salt if old is not None else new_salt()),
        expires_at=payload.expires_at
        or (old.expires_at if old is not None else now + DEFAULT_EXPIRY),
        sample_by=payload.sample_by,
        filters=ExperimentFilters(
            include_roles=tuple(filters.include_roles),
            exclude_roles=tuple(filters.exclude_roles),
            exclude_users=tuple(filters.exclude_users),
            exclude_projects=tuple(filters.exclude_projects),
            exclude_organizations=tuple(filters.exclude_organizations),
            research_consent_only=filters.research_consent_only,
            stream=filters.stream,
            source=filters.source,
            max_prompt_chars=filters.max_prompt_chars,
            # Left out: every API the variant can serve.
            surfaces=(
                tuple(filters.surfaces) if filters.surfaces is not None else variant.surfaces()
            ),
        ),
        caps=ExperimentCaps(
            max_in_flight=caps.max_in_flight,
            daily_budget_usd=caps.daily_budget_usd,
            daily_requests=caps.daily_requests,
            timeout_s=caps.timeout_s,
        ),
        priority=payload.priority,
        store_text=payload.store_text,
        state=payload.state,
        allow_shared_capacity=payload.allow_shared_capacity,
        version=old.version + 1 if old is not None else 1,
        created_at=old.created_at if old is not None else now,
        created_by=old.created_by if old is not None else admin,
        updated_at=now,
        updated_by=admin,
    )
    validate_for_save(experiment, now=now)
    return experiment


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
    read.
    """
    _require_db(op_store)
    resolver, store = _require_experiments(services)
    if not _is_experiment_id(experiment_id):
        raise HTTPException(
            status_code=400,
            detail=(
                "An experiment id is 1-48 lowercase letters, digits or hyphens, starting and ending "
                "with a letter or digit, and not 'settings'"
            ),
        )
    rows = await op_store.list_settings()
    stored_experiments = _experiments_from_rows(rows)
    stored = stored_experiments.get(experiment_id)
    if stored is not None and stored.experiment is None:
        raise _unreadable(experiment_id, stored)
    old = stored.experiment if stored is not None else None
    if payload.expected_version is None and old is not None:
        raise HTTPException(
            status_code=409,
            detail=f"An experiment {experiment_id!r} already exists; load it to edit it",
        )
    if payload.expected_version is not None and (
        old is None or old.version != payload.expected_version
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"The experiment {experiment_id!r} was deleted"
                if old is None
                else f"The experiment {experiment_id!r} changed since it was loaded; reload it"
            ),
        )
    if old is None and len(stored_experiments) >= MAX_EXPERIMENTS:
        raise HTTPException(
            status_code=422,
            detail=f"There are already {MAX_EXPERIMENTS} experiments; delete one first",
        )

    now = datetime.now(UTC)
    admin = admin_id[:MAX_ID_CHARS]
    try:
        experiment = _build_experiment(experiment_id, payload, old, admin=admin, now=now)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    models = [(experiment.source_model, "The source model")]
    if isinstance(experiment.variant, EngineVariant):
        models.append((experiment.variant.target.model, "The target model"))
    for model_id, label in models:
        problem = _canonical_problem(services, model_id, label)
        if problem is not None:
            raise HTTPException(status_code=400, detail=problem)

    if inactive_reason(experiment, now) is None:
        inventory = await load_inventory(services.router, op_store)
        check = check_variant(
            services.router, experiment, inventory, text_storage=store.persist_text
        )
        if check.problem is not None:
            raise HTTPException(status_code=422, detail=check.problem)
        others = (
            entry.experiment
            for other_id, entry in stored_experiments.items()
            if other_id != experiment_id and entry.experiment is not None
        )
        running = sorted(
            running_experiments_by_source(others, now=now).get(experiment.source_model, ())
        )
        if len(running) >= MAX_RUNNING_PER_SOURCE:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"{len(running)} experiments of {experiment.source_model!r} already run "
                    f"({', '.join(running)}); stop one first"
                ),
            )

    widened = widens(old, experiment, now=now)
    if widened:
        action = (
            f"Starting experiment {experiment_id}"
            if widened == ("start",)
            else f"Widening experiment {experiment_id}"
        )
        await _confirm(request, op_store, payload.password, action=action)

    token = resolver.write_token()
    try:
        written = await op_store.compare_and_set_setting(
            setting_key(experiment_id),
            stored.raw if stored is not None else None,
            encode_experiment(experiment),
            EXPERIMENT_VALUE_TYPE,
            admin,
        )
    except BaseException:
        # The write may have committed before the transport failed. Run
        # nothing for the experiment until the next reload reads the durable value.
        resolver.clear_experiment(experiment_id)
        raise
    if not written:
        raise HTTPException(
            status_code=409,
            detail=f"The experiment {experiment_id!r} changed while it was saved; reload it",
        )
    resolver.set_experiment(experiment, updated_at=now, updated_by=admin, token=token)
    await log_admin_action(
        op_store,
        action="experiments.create" if old is None else "experiments.update",
        actor=actor,
        target=AuditTarget.experiment(experiment_id),
        details={
            "experiment_id": experiment_id,
            **_audit_fields(experiment),
            "widened": list(widened),
            "old": _audit_fields(old) or None,
        },
    )
    return await _describe(services, op_store, experiment)


@router.post(f"{_PATH}/{{experiment_id}}/stop", response_model=ExperimentItem)
async def stop_experiment(
    experiment_id: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ExperimentItem:
    """Stop an experiment. Never asks for confirmation, and retries a save that raced it."""
    _require_db(op_store)
    resolver, _store = _require_experiments(services)
    if not _is_experiment_id(experiment_id):
        raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
    admin = admin_id[:MAX_ID_CHARS]
    for _attempt in range(_STOP_ATTEMPTS):
        token = resolver.write_token()
        stored = await _read_stored(op_store, experiment_id)
        if stored is None:
            raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
        if stored.experiment is None:
            raise _unreadable(experiment_id, stored)
        old = stored.experiment
        if old.state == "stopped":
            # What this process runs follows the store at once.
            resolver.set_experiment(
                old, updated_at=stored.updated_at, updated_by=stored.updated_by, token=token
            )
            return await _describe(services, op_store, old)
        now = datetime.now(UTC)
        experiment = dataclasses.replace(
            old, state="stopped", version=old.version + 1, updated_at=now, updated_by=admin
        )
        try:
            written = await op_store.compare_and_set_setting(
                setting_key(experiment_id),
                stored.raw,
                encode_experiment(experiment),
                EXPERIMENT_VALUE_TYPE,
                admin,
            )
        except BaseException:
            resolver.clear_experiment(experiment_id)
            raise
        if not written:
            continue
        resolver.set_experiment(experiment, updated_at=now, updated_by=admin, token=token)
        await log_admin_action(
            op_store,
            action="experiments.stop",
            actor=actor,
            target=AuditTarget.experiment(experiment_id),
            details={"experiment_id": experiment_id, "version": experiment.version},
        )
        return await _describe(services, op_store, experiment)
    raise HTTPException(
        status_code=409,
        detail=f"The experiment {experiment_id!r} kept changing while it was stopped; retry",
    )


@router.delete(f"{_PATH}/{{experiment_id}}", response_model=DeleteExperimentResponse)
async def delete_experiment(
    experiment_id: str,
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> DeleteExperimentResponse:
    """Delete an experiment and its results; idempotent, and never asks for confirmation.

    Deletes an unreadable experiment too. Results the request cannot delete in time
    are removed by the hourly retention job, once the experiment has been gone for an
    hour.
    """
    _require_db(op_store)
    resolver, store = _require_experiments(services)
    if not _is_stored_id(experiment_id):
        raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
    previous = await _read_stored(op_store, experiment_id)
    if previous is None and not _is_experiment_id(experiment_id):
        # Only a row the list reported (one written by hand or by another
        # release) is deleted under an id no save could have given it.
        raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
    try:
        removed = await op_store.delete_setting(setting_key(experiment_id))
    except BaseException:
        resolver.clear_experiment(experiment_id)
        raise
    resolver.clear_experiment(experiment_id)
    try:
        results_deleted = await store.delete_experiment_results(experiment_id)
    except Exception:
        logger.warning(
            "Could not delete the results of experiment %s", experiment_id, exc_info=True
        )
        results_deleted = False
    if removed or previous is not None:
        await log_admin_action(
            op_store,
            action="experiments.delete",
            actor=actor,
            target=AuditTarget.experiment(experiment_id),
            details={
                "experiment_id": experiment_id,
                "results_deleted": results_deleted,
                "old": _audit_fields(previous.experiment if previous is not None else None) or None,
            },
        )
    return DeleteExperimentResponse(
        experiment_id=experiment_id, deleted=removed, results_deleted=results_deleted
    )


# -- endpoints: results -------------------------------------------------------


_SUMMARY_CACHE: dict[tuple[Any, ...], tuple[float, ExperimentSummaryResponse]] = {}
_SUMMARY_LOCK: asyncio.Lock | None = None
_SUMMARY_LOCK_LOOP: asyncio.AbstractEventLoop | None = None


def _summary_lock() -> asyncio.Lock:
    """The lock that runs one summary query at a time, bound to the running loop."""
    global _SUMMARY_LOCK, _SUMMARY_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _SUMMARY_LOCK is None or _SUMMARY_LOCK_LOOP is not loop:
        _SUMMARY_LOCK = asyncio.Lock()
        _SUMMARY_LOCK_LOOP = loop
    return _SUMMARY_LOCK


def _cached_summary(key: tuple[Any, ...]) -> ExperimentSummaryResponse | None:
    entry = _SUMMARY_CACHE.get(key)
    if entry is None:
        return None
    if time.monotonic() - entry[0] >= SUMMARY_CACHE_SECONDS:
        _SUMMARY_CACHE.pop(key, None)
        return None
    return entry[1]


def _window_start(experiment: Experiment, now: datetime, hours: int | None) -> datetime:
    """Where an experiment's window starts: *hours* ago, but never before it was created."""
    created = experiment.results_since(now)
    if hours is None:
        return created
    return max(now - timedelta(hours=hours), created)


@router.get(f"{_PATH}/{{experiment_id}}/summary", response_model=ExperimentSummaryResponse)
async def experiment_summary(
    experiment_id: str,
    hours: int = Query(24, description="1, 6, 24, 168 or 720"),
    version: int | None = Query(None, ge=1, le=_MAX_VERSION_QUERY),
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
    _require_db(op_store)
    _resolver, store = _require_experiments(services)
    if hours not in SUMMARY_WINDOWS:
        raise HTTPException(
            status_code=400,
            detail=f"hours must be one of {', '.join(str(h) for h in SUMMARY_WINDOWS)}",
        )
    experiment = await _require_experiment(op_store, experiment_id)
    key = (id(store), experiment_id, experiment.created_at, hours, version)
    if not refresh and (cached := _cached_summary(key)) is not None:
        return cached
    async with _summary_lock():
        # A request that queued behind the same miss takes its result.
        if not refresh and (cached := _cached_summary(key)) is not None:
            return cached
        now = datetime.now(UTC)
        try:
            summary = await store.summary(
                experiment_id,
                since=_window_start(experiment, now, hours),
                until=now,
                bucket_seconds=SUMMARY_WINDOWS[hours],
                version=version,
            )
        except asyncpg.QueryCanceledError as exc:
            raise HTTPException(
                status_code=503, detail="The summary took too long; try a shorter window"
            ) from exc
        response = ExperimentSummaryResponse(
            experiment_id=experiment_id, hours=hours, generated_at=now, **summary
        )
        _SUMMARY_CACHE.pop(key, None)
        _SUMMARY_CACHE[key] = (time.monotonic(), response)
        while len(_SUMMARY_CACHE) > _SUMMARY_CACHE_MAX:
            _SUMMARY_CACHE.pop(next(iter(_SUMMARY_CACHE)))
        return response


def _encode_cursor(cursor: tuple[datetime, int] | None) -> str | None:
    if cursor is None:
        return None
    text = f"{cursor[0].isoformat()}|{cursor[1]}"
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str | None) -> tuple[datetime, int] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        moment, _, row_id = base64.urlsafe_b64decode(padded).decode().rpartition("|")
        created_at = datetime.fromisoformat(moment)
        if created_at.tzinfo is None:
            raise ValueError("naive")
        number = int(row_id)
        if not 0 < number <= _MAX_ROW_ID:
            raise ValueError("row id out of range")
        # Converted here, where an offset past the range of datetime is a bad
        # cursor, rather than where asyncpg binds it.
        return created_at.astimezone(UTC), number
    except (ValueError, OverflowError, binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc


def _sample_item(row: Mapping[str, Any], *, with_text: bool) -> ExperimentSample:
    primary_hash = row.get("primary_response_hash")
    shadow_hash = row.get("shadow_response_hash")
    has_text = (
        bool(row["has_text"])
        if "has_text" in row
        else any(row.get(column) is not None for column in _TEXT_COLUMNS)
    )
    text = None
    if with_text and has_text:
        text = ExperimentSampleText(**{column: row.get(column) for column in _TEXT_COLUMNS})
    return ExperimentSample(
        id=row["id"],
        created_at=row["created_at"],
        experiment_version=row["experiment_version"],
        variant_kind=row["variant_kind"],
        shadow_request_id=row["shadow_request_id"],
        primary_request_id=row.get("primary_request_id"),
        source_model=row["source_model"],
        surface=row["surface"],
        stream=bool(row.get("stream")),
        request_source=row.get("request_source"),
        user_id=row.get("user_id"),
        credential_owner_id=row.get("credential_owner_id"),
        role=row.get("role"),
        prompt_chars=row.get("prompt_chars"),
        decline_reason=row.get("decline_reason"),
        target_mode=row.get("target_mode"),
        target_model=row.get("target_model"),
        target_route_id=row.get("target_route_id"),
        primary=ExperimentPrimaryArm(**{name: row.get(f"primary_{name}") for name in _ARM_FIELDS}),
        shadow=ExperimentShadowArm(**{name: row.get(f"shadow_{name}") for name in _SHADOW_FIELDS}),
        answers_identical=(
            None if primary_hash is None or shadow_hash is None else primary_hash == shadow_hash
        ),
        has_text=has_text,
        text=text,
        metadata=row.get("metadata") or {},
    )


@router.get(f"{_PATH}/{{experiment_id}}/pairs", response_model=ExperimentSamplesResponse)
async def list_experiment_pairs(
    experiment_id: str,
    outcome: str = "all",
    limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = None,
    hours: int | None = Query(None, ge=1, le=24 * 365),
    version: int | None = Query(None, ge=1, le=_MAX_VERSION_QUERY),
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
    _require_db(op_store)
    _resolver, store = _require_experiments(services)
    if outcome not in OUTCOME_FILTERS:
        raise HTTPException(
            status_code=400, detail=f"outcome must be one of {', '.join(OUTCOME_FILTERS)}"
        )
    before = _decode_cursor(cursor)
    experiment = await _require_experiment(op_store, experiment_id)
    page, next_cursor = await store.list_samples(
        experiment_id,
        since=_window_start(experiment, datetime.now(UTC), hours),
        outcome=outcome,
        limit=limit,
        before=before,
        version=version,
    )
    return ExperimentSamplesResponse(
        experiment_id=experiment_id,
        samples=[_sample_item(row, with_text=False) for row in page],
        next_cursor=_encode_cursor(next_cursor),
    )


@router.get(f"{_PATH}/{{experiment_id}}/pair", response_model=ExperimentSample)
async def get_experiment_pair(
    experiment_id: str,
    shadow_request_id: str = Query(..., min_length=1, max_length=256),
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ExperimentSample:
    """One sample of an experiment, by its shadow's request id, with its text if any was kept.

    The ``experiment`` entry of the user's request in the request log names it.
    """
    _require_db(op_store)
    _resolver, store = _require_experiments(services)
    if "\x00" in shadow_request_id:
        raise HTTPException(status_code=400, detail="Invalid request id")
    experiment = await _require_experiment(op_store, experiment_id)
    row = await store.get_sample(
        experiment_id, shadow_request_id, since=experiment.results_since(datetime.now(UTC))
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"No sample of {experiment_id} for {shadow_request_id}"
        )
    return _sample_item(row, with_text=True)
