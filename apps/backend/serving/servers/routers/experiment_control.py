"""Experiment operations shared by Admin → Experiments and the research API.

Two routers act on experiments (:mod:`serving.config.experiments`): the admin
API (:mod:`serving.servers.routers.admin.experiments`) and the research
platform's internal API (:mod:`serving.servers.routers.research`), through which
an outside service proposes experiments for gateway administrators to start.
Both describe, list, save, stop and delete experiments and read their results
through the functions here, so they apply the same rules: optimistic saves, the
limits on how many experiments exist (held against creates that race each
other) and run, a usable variant for a running experiment, and a confirmation
for every save that runs more, or something else, than the stored experiment
did (:func:`~serving.config.experiments.widens`).

What differs between the two is passed in, never imported back from either:
who acts (:class:`Actor`: the name a save records in ``created_by`` and
``updated_by``, and the audit row each change writes), how a save that widens
is confirmed (:data:`Confirm`), any rule of its own a save must also pass
(:data:`Vet`), any limit of its own on how many experiments exist
(:class:`Limit`), and how the pages of samples run and write their cursors
(:class:`Paging`). This module is shared by the two routers, as
:mod:`~serving.servers.routers.internal_auth` is, so that neither imports the
other's private names. It defines no routes.

Each refusal here is an ``HTTPException`` whose message is written in this
module, or is a field check's own message
(:class:`~serving.config.experiments.ExperimentFieldError`), never another
exception's text: the research API is not an operator's surface, and passes
the message on.

Every save is optimistic: it names the version it edits (``expected_version``,
none for a new experiment), and one that lost a race answers 409. Stopping and
deleting never ask for confirmation, and retry or proceed whatever the stored
experiment holds. Each change applies in this process at once and in the others
within the resolver's reload interval.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import dataclasses
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
from fastapi import HTTPException

from serving.audit import AuditTarget
from serving.config.experiments import (
    DEFAULT_EXPIRY,
    EXPERIMENT_ID_RE,
    EXPERIMENT_SETTING_PREFIX,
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
    ExperimentFieldError,
    ExperimentFilters,
    ExperimentResolver,
    PromptEdit,
    PromptVariant,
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
from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY
from serving.config.settings import get_settings
from serving.exceptions import scrub_error_for_user
from serving.experiments import isolation
from serving.experiments.feature import feature_enabled, site_config_stale, site_config_valid
from serving.experiments.variants import VariantCheck, check_variant, load_inventory
from serving.routing_runtime.view import (
    resolve_active_live_routing_table,
    resolve_readonly_model_view,
)
from serving.schemas_admin import (
    DeleteExperimentResponse,
    ExperimentCapsSpec,
    ExperimentFiltersSpec,
    ExperimentItem,
    ExperimentLimits,
    ExperimentPrimaryArm,
    ExperimentPromptEditSpec,
    ExperimentSample,
    ExperimentSamplesResponse,
    ExperimentSampleText,
    ExperimentSettings,
    ExperimentShadowArm,
    ExperimentSpend,
    ExperimentSummaryResponse,
    ExperimentTargetSpec,
    ExperimentVariantSpec,
    ExperimentWorkerStatus,
    ListExperimentsResponse,
    SaveExperimentRequest,
    UnreadableExperiment,
)
from serving.servers import restart
from serving.storage.base import SettingsLimitReached
from serving.storage.experiment_store import OUTCOME_FILTERS
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from serving.storage.experiment_store import ExperimentStore

logger = get_logger(__name__)

#: Why a stored row cannot be read, when the error that refused it is not a field check's.
_UNREADABLE = "it is not an experiment this release can read"

#: The windows a summary covers, in hours, and each one's bucket length in
#: seconds: a dozen to a few dozen points whatever the window.
SUMMARY_WINDOWS: dict[int, int] = {1: 300, 6: 900, 24: 3600, 168: 21600, 720: 86400}
#: How long a summary is reused before it is read again.
SUMMARY_CACHE_SECONDS = 20.0
_SUMMARY_CACHE_MAX = 32
#: How many times a stop retries a write that lost a race to another save.
STOP_ATTEMPTS = 5
#: The highest id a result row can have (BIGSERIAL).
_MAX_ROW_ID = 2**63 - 1
#: The longest id DELETE accepts for a stored row it cannot read.
_MAX_STORED_ID_CHARS = 256
#: The highest version the result views may be narrowed to (a BIGINT).
MAX_VERSION_QUERY = 2**63 - 1

#: The global settings, by their name in the API.
SETTING_KEYS: dict[str, str] = {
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


# -- who acts, and how --------------------------------------------------------

#: Writes one audit row: the action, what it was done to and its details. The
#: router binds who acted and where the row goes.
AuditWriter = Callable[[str, AuditTarget, dict[str, Any]], Awaitable[None]]

#: Asked before a save that widens is written, with :func:`widens`'s reasons and
#: a phrase naming the action ("Starting experiment x"). It returns to let the
#: save proceed and raises to refuse it, before anything is written.
Confirm = Callable[[tuple[str, ...], str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Actor:
    """Who changes an experiment.

    Attributes:
        name: What a save records in ``created_by`` and ``updated_by``: an
            account id, or a service's name. Cut to the longest id an
            experiment holds.
        audit: Writes the audit row of each change.
    """

    name: str
    audit: AuditWriter

    @property
    def recorded(self) -> str:
        """The name as an experiment stores it."""
        return self.name[:MAX_ID_CHARS]


# -- stored experiments -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Stored:
    """One stored row: its raw value, and the experiment in it or why there is none."""

    raw: str
    experiment: Experiment | None
    reason: str | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None


#: A rule of the caller's own that a save must also pass, given the stored
#: experiment (None for a new one), the experiment the save would write and
#: every stored row. It raises an ``HTTPException`` to refuse the save, after
#: the fields are checked and before any confirmation is asked for.
Vet = Callable[[Experiment | None, Experiment, "Mapping[str, Stored]"], None]


@dataclass(frozen=True, slots=True)
class Limit:
    """How many experiments whose id starts with ``prefix`` may exist.

    It holds the creates of ids with that prefix. One that would pass it is
    refused twice over: against the rows the save reads first, before any
    confirmation is asked for, and again as the row is inserted, in one step
    with every other create
    (:meth:`~serving.storage.base.OperationalStore.insert_setting_within_limits`),
    so creates that race each other cannot pass it together.

    Attributes:
        prefix: The ids it counts; empty for every experiment.
        most: How many may exist.
        refusal: Makes the refusal of a create that would pass it.
    """

    prefix: str
    most: int
    refusal: Callable[[], HTTPException]


def _too_many_experiments() -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=f"There are already {MAX_EXPERIMENTS} experiments; delete one first",
    )


#: The gateway's own limit, which every create is held to.
ALL_EXPERIMENTS = Limit(prefix="", most=MAX_EXPERIMENTS, refusal=_too_many_experiments)


def _decode_row(experiment_id: str, row: Mapping[str, Any]) -> Stored:
    raw = row.get("value")
    experiment: Experiment | None = None
    reason: str | None = None
    try:
        experiment = decode_experiment(raw)
        if experiment.experiment_id != experiment_id:
            raise ExperimentFieldError(f"the row holds experiment {experiment.experiment_id!r}")
    except ValueError as exc:
        # A field check's own message names what is wrong; any other error's
        # text is not ours to show, whoever lists the row.
        reason = str(exc) if isinstance(exc, ExperimentFieldError) else _UNREADABLE
        experiment = None
    return Stored(
        raw=raw if isinstance(raw, str) else "",
        experiment=experiment,
        reason=reason,
        updated_at=row.get("updated_at"),
        updated_by=row.get("updated_by"),
    )


def is_experiment_id(experiment_id: str) -> bool:
    """Whether a save could give an experiment *experiment_id*."""
    return (
        bool(EXPERIMENT_ID_RE.fullmatch(experiment_id))
        and experiment_id not in RESERVED_EXPERIMENT_IDS
    )


def _is_stored_id(experiment_id: str) -> bool:
    """Whether *experiment_id* could name a stored row, even one no save could write."""
    return 0 < len(experiment_id) <= _MAX_STORED_ID_CHARS and experiment_id.isprintable()


async def read_stored(op_store: Any, experiment_id: str) -> Stored | None:
    """The stored row of one experiment, or None when there is none."""
    row = await op_store.get_setting(setting_key(experiment_id))
    return None if row is None else _decode_row(experiment_id, row)


def experiments_from_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, Stored]:
    """Every stored experiment among *rows* (all of ``site_settings``), by id."""
    stored: dict[str, Stored] = {}
    for row in rows:
        experiment_id = id_from_setting_key(str(row["key"]))
        if experiment_id is not None:
            stored[experiment_id] = _decode_row(experiment_id, row)
    return stored


def unreadable(experiment_id: str, stored: Stored) -> HTTPException:
    """The 409 for a stored experiment this release cannot read."""
    return HTTPException(
        status_code=409,
        detail=(
            f"The stored experiment {experiment_id!r} cannot be read ({stored.reason}), so it never runs; "
            "delete it"
        ),
    )


async def require_experiment(op_store: Any, experiment_id: str) -> Experiment:
    """The stored experiment *experiment_id*: 404 when there is none, 409 when unreadable."""
    stored = await read_stored(op_store, experiment_id) if is_experiment_id(experiment_id) else None
    if stored is None:
        raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
    if stored.experiment is None:
        raise unreadable(experiment_id, stored)
    return stored.experiment


def require_db(op_store: Any) -> None:
    """Refuse a request when the deployment has no database."""
    if op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")


def require_experiments(services: Any) -> tuple[ExperimentResolver, ExperimentStore]:
    """The experiments resolver and results store, or a 500 when they are missing."""
    resolver = getattr(services, "experiment_resolver", None)
    store = getattr(services, "experiment_store", None)
    if resolver is None or store is None:
        raise HTTPException(status_code=500, detail="Experiments are not configured")
    return resolver, store


# -- the global settings ------------------------------------------------------


def _setting_value(name: str, row: Mapping[str, Any] | None) -> Any:
    """What a global setting holds: its row, else the environment's value or the default."""
    key = SETTING_KEYS[name]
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


def settings_from_rows(rows: Mapping[str, Mapping[str, Any]]) -> ExperimentSettings:
    """The global settings, from their rows by key (a missing row reads as its default)."""
    return ExperimentSettings(
        **{name: _setting_value(name, rows.get(key)) for name, key in SETTING_KEYS.items()}
    )


async def stored_setting_rows(op_store: Any) -> dict[str, Mapping[str, Any]]:
    """The stored rows of the global settings, by key; a setting never written has none."""
    rows = {key: await op_store.get_setting(key) for key in SETTING_KEYS.values()}
    return {key: row for key, row in rows.items() if row is not None}


async def stored_settings(op_store: Any) -> ExperimentSettings:
    """The global settings as stored."""
    return settings_from_rows(await stored_setting_rows(op_store))


def _canonical_problem(services: Any, model_id: str, label: str) -> str | None:
    """Why *model_id* cannot name a model here (an alias), or None."""
    active_table = resolve_active_live_routing_table(services, getattr(services, "router", None))
    if active_table is not None:
        view = resolve_readonly_model_view(
            services, model_id, getattr(services, "router", None), live_table=active_table
        )
        if view is not None and view.model_id != model_id:
            return f"{label} {model_id!r} is an alias; name the model by its id, {view.model_id!r}"
        return None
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


def limits(store: ExperimentStore) -> ExperimentLimits:
    """What an experiment may be set to here."""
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


def _edit_spec(edit: PromptEdit | None) -> ExperimentPromptEditSpec | None:
    return None if edit is None else ExperimentPromptEditSpec(at=edit.at, text=edit.text)


def _variant_spec(variant: Variant) -> ExperimentVariantSpec:
    """The API's form of a stored variant."""
    target = variant.target
    spec = ExperimentVariantSpec(
        kind=variant.kind,
        target=ExperimentTargetSpec(mode=target.mode, model=target.model, route_id=target.route_id),
    )
    if isinstance(variant, PromptVariant):
        spec.system = _edit_spec(variant.system)
        spec.user = _edit_spec(variant.user)
    return spec


def _edit_from_spec(spec: ExperimentPromptEditSpec | None) -> PromptEdit | None:
    return None if spec is None else PromptEdit(at=spec.at, text=spec.text)


def _variant_from_spec(spec: ExperimentVariantSpec) -> Variant:
    """The variant a save stores.

    Raises:
        ValueError: A field is out of range, or an engine variant names a
            change to the prompt.
    """
    target = spec.target
    engine_target = EngineTarget(mode=target.mode, model=target.model, route_id=target.route_id)
    if spec.kind == PromptVariant.kind:
        return PromptVariant(
            target=engine_target,
            system=_edit_from_spec(spec.system),
            user=_edit_from_spec(spec.user),
        )
    if spec.system is not None or spec.user is not None:
        raise ExperimentFieldError(
            "an engine variant changes no prompt: variant.system and variant.user belong to "
            "the prompt kind"
        )
    return EngineVariant(target=engine_target)


def _item(
    experiment: Experiment,
    *,
    check: VariantCheck,
    resolver: ExperimentResolver,
    settings: ExperimentSettings,
    spend: Mapping[str, ExperimentSpend] | None,
    now: datetime,
) -> ExperimentItem:
    reason = inactive_reason(experiment, now)
    if reason is None and not settings.enabled:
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
        effective_max_in_flight=min(experiment.effective_max_in_flight, settings.max_in_flight),
        applied_here=record is not None and record.experiment == experiment,
        isolation_breaches=isolation.breaches(experiment.experiment_id),
        spend_today=(
            None
            if spend is None
            else spend.get(experiment.experiment_id, ExperimentSpend(cost_usd=0.0, copied=0))
        ),
    )


async def describe(services: Any, op_store: Any, experiment: Experiment) -> ExperimentItem:
    """One experiment's item, read fresh."""
    resolver, store = require_experiments(services)
    inventory = await load_inventory(services.router, op_store, app_services=services)
    settings = await stored_settings(op_store)
    now = datetime.now(UTC)
    return _item(
        experiment,
        check=check_variant(
            services.router, experiment, inventory, text_storage=store.persist_text
        ),
        resolver=resolver,
        settings=settings,
        spend=await _spend(store, [experiment], now=now),
        now=now,
    )


def worker_status(services: Any) -> ExperimentWorkerStatus:
    """Live experiments runtime state of the single gateway worker answering this request."""
    runner = getattr(services, "experiment_runner", None)
    site_valid = site_config_valid()
    site_fresh = not site_config_stale()
    if runner is None:
        return ExperimentWorkerStatus(
            instance=restart.INSTANCE_ID,
            runner_configured=False,
            site_config_valid=site_valid,
            site_config_fresh=site_fresh,
            settings_fresh=False,
            snapshot_fresh=False,
            kill_switch_loaded=False,
            kill_switch_off=False,
            feature_enabled=feature_enabled(),
            enabled=False,
            watching=False,
            draining=False,
            running=0,
            in_flight=0,
            pending_pairs=0,
            unwritten=0,
            finished=True,
        )
    report = runner.handoff_report()
    status = runner.status()
    if "settings_fresh" in report:
        settings_fresh = bool(report["settings_fresh"])
    else:
        settings_fresh_fn = getattr(runner, "settings_fresh", None)
        if callable(settings_fresh_fn):
            settings_fresh = bool(settings_fresh_fn())
        else:
            settings_stale_fn = getattr(runner, "_settings_stale", None)
            settings_fresh = not bool(settings_stale_fn()) if callable(settings_stale_fn) else False
    if "snapshot_fresh" in report:
        snapshot_fresh = bool(report["snapshot_fresh"])
    else:
        resolver = getattr(services, "experiment_resolver", None)
        ready = getattr(resolver, "ready", None)
        snapshot_fresh = bool(ready()) if callable(ready) else False
    return ExperimentWorkerStatus(
        instance=restart.INSTANCE_ID,
        runner_configured=bool(report.get("runner_configured", True)),
        site_config_valid=bool(report.get("site_config_valid", site_valid)),
        site_config_fresh=bool(report.get("site_config_fresh", site_fresh)),
        settings_fresh=settings_fresh,
        snapshot_fresh=snapshot_fresh,
        kill_switch_loaded=bool(report.get("kill_switch_loaded", False)),
        kill_switch_off=bool(report.get("kill_switch_off", False)),
        feature_enabled=bool(report.get("feature_enabled", feature_enabled())),
        enabled=bool(report.get("enabled", status.get("enabled", False))),
        watching=bool(report.get("watching", runner.watching())),
        draining=bool(status.get("draining", False)),
        running=int(report.get("running", 0)),
        in_flight=int(status.get("in_flight", 0)),
        pending_pairs=int(report.get("pending_pairs", 0)),
        unwritten=int(report.get("unwritten", 0)),
        finished=bool(report.get("finished", True)),
    )


async def list_experiments(
    services: Any, op_store: Any, *, only: Callable[[str], bool] | None = None
) -> ListExperimentsResponse:
    """Every experiment, whether it runs now and why not, and its spend today.

    Args:
        services: The application's services.
        op_store: The operational store.
        only: Keeps the experiments, and the unreadable rows, whose id it accepts;
            None keeps all of them.
    """
    resolver, store = require_experiments(services)
    rows = await op_store.list_settings()
    stored = experiments_from_rows(rows)
    if only is not None:
        stored = {
            experiment_id: entry for experiment_id, entry in stored.items() if only(experiment_id)
        }
    settings = settings_from_rows(
        {str(row["key"]): row for row in rows if str(row["key"]) in SETTING_KEYS.values()}
    )
    experiments = [
        entry.experiment for _, entry in sorted(stored.items()) if entry.experiment is not None
    ]
    inventory = await load_inventory(services.router, op_store, app_services=services)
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
                settings=settings,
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
        limits=limits(store),
        worker=None if only is not None else worker_status(services),
    )


def audit_fields(experiment: Experiment | None) -> dict[str, Any]:
    """What an audit row records about an experiment, empty for none."""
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


# -- saving, stopping and deleting --------------------------------------------


def build_experiment(
    experiment_id: str,
    payload: SaveExperimentRequest,
    old: Experiment | None,
    *,
    actor: str,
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
        created_by=old.created_by if old is not None else actor,
        updated_at=now,
        updated_by=actor,
    )
    validate_for_save(experiment, now=now)
    return experiment


async def save_experiment(
    services: Any,
    op_store: Any,
    experiment_id: str,
    payload: SaveExperimentRequest,
    *,
    actor: Actor,
    confirm: Confirm,
    vet: Vet | None = None,
    limits: Sequence[Limit] = (),
) -> ExperimentItem:
    """Create an experiment, or replace the version ``expected_version`` names.

    Everything is checked before any confirmation is asked for, so a save that
    would be refused never spends a confirmation: for a new experiment,
    :data:`ALL_EXPERIMENTS` and *limits*; the fields (400); *vet*; and for an
    experiment that runs, its variant and the limits on how many experiments
    run (422). A save that runs more, or something else, than the stored
    experiment did is then put to *confirm*. 409 when the stored experiment
    changed since ``expected_version`` was read, or cannot be read.
    ``payload.password`` is read only by the caller's *confirm*. A create that
    raced another past a limit is refused as it is written, after *confirm*.
    """
    resolver, store = require_experiments(services)
    if not is_experiment_id(experiment_id):
        raise HTTPException(
            status_code=400,
            detail=(
                "An experiment id is 1-48 lowercase letters, digits or hyphens, starting and ending "
                "with a letter or digit, and not 'settings'"
            ),
        )
    rows = await op_store.list_settings()
    stored_experiments = experiments_from_rows(rows)
    stored = stored_experiments.get(experiment_id)
    if stored is not None and stored.experiment is None:
        raise unreadable(experiment_id, stored)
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
    held = tuple(
        limit for limit in (ALL_EXPERIMENTS, *limits) if experiment_id.startswith(limit.prefix)
    )
    if old is None:
        for limit in held:
            if sum(1 for other in stored_experiments if other.startswith(limit.prefix)) >= (
                limit.most
            ):
                raise limit.refusal()

    now = datetime.now(UTC)
    recorded = actor.recorded
    try:
        experiment = build_experiment(experiment_id, payload, old, actor=recorded, now=now)
    except ValueError as exc:
        # A field check's own message passes through (ExperimentFieldError);
        # any other error is answered with the generic message for a 400.
        raise HTTPException(status_code=400, detail=scrub_error_for_user(exc, None, 400)) from exc
    models = [(experiment.source_model, "The source model")]
    if isinstance(experiment.variant, EngineVariant | PromptVariant):
        models.append((experiment.variant.target.model, "The target model"))
    for model_id, label in models:
        problem = _canonical_problem(services, model_id, label)
        if problem is not None:
            raise HTTPException(status_code=400, detail=problem)
    if vet is not None:
        vet(old, experiment, stored_experiments)

    if inactive_reason(experiment, now) is None:
        inventory = await load_inventory(services.router, op_store, app_services=services)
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
        await confirm(widened, action)

    token = resolver.write_token()
    key, value = setting_key(experiment_id), encode_experiment(experiment)
    by_prefix = {f"{EXPERIMENT_SETTING_PREFIX}{limit.prefix}": limit for limit in held}
    try:
        if stored is None:
            written = await op_store.insert_setting_within_limits(
                key,
                value,
                EXPERIMENT_VALUE_TYPE,
                recorded,
                [(prefix, limit.most) for prefix, limit in by_prefix.items()],
            )
        else:
            written = await op_store.compare_and_set_setting(
                key, stored.raw, value, EXPERIMENT_VALUE_TYPE, recorded
            )
    except SettingsLimitReached as exc:
        # Another create took the last place after this save read the rows.
        raise by_prefix[exc.prefix].refusal() from exc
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
    resolver.set_experiment(experiment, updated_at=now, updated_by=recorded, token=token)
    await actor.audit(
        "experiments.create" if old is None else "experiments.update",
        AuditTarget.experiment(experiment_id),
        {
            "experiment_id": experiment_id,
            **audit_fields(experiment),
            "widened": list(widened),
            "old": audit_fields(old) or None,
        },
    )
    return await describe(services, op_store, experiment)


async def stop_experiment(
    services: Any, op_store: Any, experiment_id: str, *, actor: Actor
) -> ExperimentItem:
    """Stop an experiment. Never asks for confirmation, and retries a save that raced it."""
    resolver, _store = require_experiments(services)
    if not is_experiment_id(experiment_id):
        raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
    recorded = actor.recorded
    for _attempt in range(STOP_ATTEMPTS):
        token = resolver.write_token()
        stored = await read_stored(op_store, experiment_id)
        if stored is None:
            raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
        if stored.experiment is None:
            raise unreadable(experiment_id, stored)
        old = stored.experiment
        if old.state == "stopped":
            # What this process runs follows the store at once.
            resolver.set_experiment(
                old, updated_at=stored.updated_at, updated_by=stored.updated_by, token=token
            )
            return await describe(services, op_store, old)
        now = datetime.now(UTC)
        experiment = dataclasses.replace(
            old, state="stopped", version=old.version + 1, updated_at=now, updated_by=recorded
        )
        try:
            written = await op_store.compare_and_set_setting(
                setting_key(experiment_id),
                stored.raw,
                encode_experiment(experiment),
                EXPERIMENT_VALUE_TYPE,
                recorded,
            )
        except BaseException:
            resolver.clear_experiment(experiment_id)
            raise
        if not written:
            continue
        resolver.set_experiment(experiment, updated_at=now, updated_by=recorded, token=token)
        await actor.audit(
            "experiments.stop",
            AuditTarget.experiment(experiment_id),
            {"experiment_id": experiment_id, "version": experiment.version},
        )
        return await describe(services, op_store, experiment)
    raise HTTPException(
        status_code=409,
        detail=f"The experiment {experiment_id!r} kept changing while it was stopped; retry",
    )


async def delete_experiment(
    services: Any, op_store: Any, experiment_id: str, *, actor: Actor
) -> DeleteExperimentResponse:
    """Delete an experiment and its results; idempotent, and never asks for confirmation.

    Deletes an unreadable experiment too. Results the request cannot delete in time
    are removed by the hourly retention job, once the experiment has been gone for an
    hour.
    """
    resolver, store = require_experiments(services)
    if not _is_stored_id(experiment_id):
        raise HTTPException(status_code=404, detail=f"Unknown experiment: {experiment_id}")
    previous = await read_stored(op_store, experiment_id)
    if previous is None and not is_experiment_id(experiment_id):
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
        await actor.audit(
            "experiments.delete",
            AuditTarget.experiment(experiment_id),
            {
                "experiment_id": experiment_id,
                "results_deleted": results_deleted,
                "old": audit_fields(previous.experiment if previous is not None else None) or None,
            },
        )
    return DeleteExperimentResponse(
        experiment_id=experiment_id, deleted=removed, results_deleted=results_deleted
    )


# -- results ------------------------------------------------------------------


#: Summaries read recently, by store, experiment, window and version. Shared by
#: every caller, so the console and the research API reading the same window
#: read it once.
SUMMARY_CACHE: dict[tuple[Any, ...], tuple[float, ExperimentSummaryResponse]] = {}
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
    entry = SUMMARY_CACHE.get(key)
    if entry is None:
        return None
    if time.monotonic() - entry[0] >= SUMMARY_CACHE_SECONDS:
        SUMMARY_CACHE.pop(key, None)
        return None
    return entry[1]


def _window_start(experiment: Experiment, now: datetime, hours: int | None) -> datetime:
    """Where an experiment's window starts: *hours* ago, but never before it was created."""
    created = experiment.results_since(now)
    if hours is None:
        return created
    return max(now - timedelta(hours=hours), created)


async def experiment_summary(
    services: Any,
    op_store: Any,
    experiment_id: str,
    *,
    hours: int,
    version: int | None,
    refresh: bool,
) -> ExperimentSummaryResponse:
    """Compare an experiment's two arms over the last ``hours``.

    ``version`` counts only the samples taken under that version of the
    experiment. Reused for 20 seconds unless ``refresh`` is set, and read one
    at a time per process, each statement bounded by the store's statement
    timeout.
    """
    _resolver, store = require_experiments(services)
    if hours not in SUMMARY_WINDOWS:
        raise HTTPException(
            status_code=400,
            detail=f"hours must be one of {', '.join(str(h) for h in SUMMARY_WINDOWS)}",
        )
    experiment = await require_experiment(op_store, experiment_id)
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
        SUMMARY_CACHE.pop(key, None)
        SUMMARY_CACHE[key] = (time.monotonic(), response)
        while len(SUMMARY_CACHE) > _SUMMARY_CACHE_MAX:
            SUMMARY_CACHE.pop(next(iter(SUMMARY_CACHE)))
        return response


#: Where a page of samples ends: its last sample's time and row id. The time
#: is the sample's ``created_at`` when the pages run by exact time, and the
#: minute it falls in when they run by minute (:attr:`Paging.rank`).
Position = tuple[datetime, int]


@dataclass(frozen=True, slots=True)
class Paging:
    """How the pages of an experiment's samples run, and how each writes the cursor of the next.

    Without a ``rank``, the results store pages newest first by each sample's
    ``created_at`` and row id
    (:meth:`~serving.storage.experiment_store.ExperimentStore.list_samples`).
    :data:`ADMIN_PAGING` pages that way and writes the position as it is,
    since Admin shows each sample's time and row id anyway.

    With a ``rank``, the store pages newest minute first, and within a minute
    by the rank of each sample
    (:meth:`~serving.storage.experiment_store.ExperimentStore.list_samples_by_minute`).
    The research API pages that way (:mod:`serving.servers.routers.research`),
    with a paging of each experiment's own. Its rank is each sample's research
    id, a keyed hash that no caller can compute, and its cursors are sealed, so
    neither the order of a minute's samples nor a cursor tells when a sample
    was taken.

    Attributes:
        encode: The cursor after a page of an experiment, from the experiment's
            id and the position the page ends at.
        decode: The position a cursor of that experiment names. Raises
            ``ValueError`` for a cursor it did not write.
        rank: The rank of each sample of the experiment paged within its
            minute, from the sample's row id; None pages by exact time.
    """

    encode: Callable[[str, Position], str]
    decode: Callable[[str, str], Position]
    rank: Callable[[int], bytes] | None = None


def _encode_cursor(_experiment_id: str, position: Position) -> str:
    text = f"{position[0].isoformat()}|{position[1]}"
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _decode_cursor(_experiment_id: str, cursor: str) -> Position:
    padded = cursor + "=" * (-len(cursor) % 4)
    moment, _, row_id = base64.urlsafe_b64decode(padded).decode().rpartition("|")
    return datetime.fromisoformat(moment), int(row_id)


#: Admin's pages: by exact time, each cursor the unpadded base64url of
#: ``<created_at ISO>|<row id>``.
ADMIN_PAGING = Paging(encode=_encode_cursor, decode=_decode_cursor)


def _read_cursor(paging: Paging, experiment_id: str, cursor: str | None) -> Position | None:
    """Where the page before *cursor* ended; None for the first page, 400 for a bad cursor."""
    if not cursor:
        return None
    try:
        moment, row_id = paging.decode(experiment_id, cursor)
        if moment.tzinfo is None:
            raise ValueError("naive")
        if not 0 < row_id <= _MAX_ROW_ID:
            raise ValueError("row id out of range")
        # Converted here, where an offset past the range of datetime is a bad
        # cursor, rather than where asyncpg binds it.
        moment = moment.astimezone(UTC)
        if paging.rank is not None and (moment.second, moment.microsecond) != (0, 0):
            raise ValueError("not a minute")
        return moment, row_id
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


async def list_pairs(
    services: Any,
    op_store: Any,
    experiment_id: str,
    *,
    outcome: str,
    limit: int,
    cursor: str | None,
    hours: int | None,
    version: int | None,
    paging: Paging = ADMIN_PAGING,
) -> ExperimentSamplesResponse:
    """A page of an experiment's samples, newest first, without their text.

    ``outcome`` filters them (``all``, ``both_ok``, ``shadow_failed``,
    ``primary_failed``, ``both_failed``, ``declined``, ``aborted``,
    ``incomplete``, ``answers_differ``); ``hours`` keeps the last hours only,
    and ``version`` the samples taken under that version. *paging* orders the
    pages, by exact time or by minute, and writes their cursors: ``cursor``
    is the ``next_cursor`` of the page before, and one it cannot read answers
    400. By minute, a page that needs a minute holding more samples than the
    store orders raises
    :class:`~serving.storage.experiment_store.MinuteSampleLimitReached`.
    """
    _resolver, store = require_experiments(services)
    if outcome not in OUTCOME_FILTERS:
        raise HTTPException(
            status_code=400, detail=f"outcome must be one of {', '.join(OUTCOME_FILTERS)}"
        )
    before = _read_cursor(paging, experiment_id, cursor)
    experiment = await require_experiment(op_store, experiment_id)
    window: dict[str, Any] = {
        "since": _window_start(experiment, datetime.now(UTC), hours),
        "outcome": outcome,
        "limit": limit,
        "before": before,
        "version": version,
    }
    if paging.rank is None:
        page, end = await store.list_samples(experiment_id, **window)
    else:
        page, end = await store.list_samples_by_minute(experiment_id, rank=paging.rank, **window)
    return ExperimentSamplesResponse(
        experiment_id=experiment_id,
        samples=[_sample_item(row, with_text=False) for row in page],
        next_cursor=None if end is None else paging.encode(experiment_id, end),
    )


async def get_pair(
    services: Any, op_store: Any, experiment_id: str, *, shadow_request_id: str
) -> ExperimentSample:
    """One sample of an experiment, by its shadow's request id, with its text if any was kept."""
    _resolver, store = require_experiments(services)
    if "\x00" in shadow_request_id:
        raise HTTPException(status_code=400, detail="Invalid request id")
    experiment = await require_experiment(op_store, experiment_id)
    row = await store.get_sample(
        experiment_id, shadow_request_id, since=experiment.results_since(datetime.now(UTC))
    )
    if row is None:
        raise HTTPException(
            status_code=404, detail=f"No sample of {experiment_id} for {shadow_request_id}"
        )
    return _sample_item(row, with_text=True)
