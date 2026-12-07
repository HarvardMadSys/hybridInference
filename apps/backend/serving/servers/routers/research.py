"""The research API: how the research platform (openEval) proposes and reads experiments.

The research platform is a separate service, where outside researchers apply,
agree to a data use agreement and propose shadow experiments. It calls these
endpoints with its own credential (:mod:`serving.servers.routers.research_auth`)
and acts only on research experiments, whose id starts ``oe-``
(:mod:`serving.experiments.research_policy`). It never starts one:

- ``PUT /internal/research/experiments/{id}`` creates or replaces a **stopped**
  research experiment. The gateway sets what the research policy fixes, keeps
  the role, user, project and organization filters an administrator set, and
  refuses to replace an experiment that is running (409 ``experiment_running``)
  or to save anything that would run (403 ``research_cannot_start``).
- A gateway administrator starts it in Admin → Experiments, which confirms
  the start as for any experiment and keeps the research policy there too.
- ``POST .../stop`` and ``DELETE`` stop and delete research experiments,
  never asking for confirmation, as Admin does.
- The rest reads: whether the gateway takes research experiments
  (``/status``), an account for the platform's sign-in and its reviewers
  (``/users/{id}``), the models and routes an experiment could use
  (``/models``, ``/targets``), research experiments, and their results.

Results reach the platform as allowlist projections
(:mod:`serving.servers.routers.research_schemas`): measurements, never text or
anything that names a user, a request or an endpoint. There is no endpoint for
one sample's text. The work of each endpoint is in
:mod:`serving.servers.routers.experiment_control`, which Admin shares, so the
two apply the same rules. Errors answer in the internal API's envelope.
Changes are audited as ``experiments.*`` with a ``service`` actor and the
credential's id.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, status

from serving import organizations
from serving.auth.signup_policy import research_consent_required
from serving.config.experiments import (
    DEFAULT_EXPIRY,
    MAX_EXPIRY,
    MAX_IN_FLIGHT_RANGE,
    MAX_RUNNING_PER_SOURCE,
    TIMEOUT_RANGE,
    EngineTarget,
    inactive_reason,
)
from serving.exceptions import generic_message_for_status
from serving.experiments.research_policy import (
    MAX_RESEARCH_EXPERIMENTS,
    is_research_id,
    research_problems,
)
from serving.experiments.variants import load_inventory, reached_routes, shared_capacity
from serving.schemas_admin import (
    ExperimentCapsSpec,
    ExperimentFiltersSpec,
    ExperimentTargetSpec,
    ExperimentVariantSpec,
    SaveExperimentRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import get_operational_store, get_services
from serving.servers.routers import experiment_control as control
from serving.servers.routers.internal_auth import error, require_store
from serving.servers.routers.research_auth import ResearchCaller, require_research_platform
from serving.servers.routers.research_schemas import (
    ResearchDeleteResponse,
    ResearchExperiment,
    ResearchExperimentRequest,
    ResearchExperimentsResponse,
    ResearchLimits,
    ResearchModel,
    ResearchModelsResponse,
    ResearchSamplesResponse,
    ResearchStatus,
    ResearchSummary,
    ResearchTargetCandidate,
    ResearchTargetsResponse,
    ResearchUnreadable,
    ResearchUser,
    project_experiment,
    project_samples,
    project_summary,
)
from serving.storage.experiment_store import MAX_PAGE_SIZE

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from serving.audit import AuditTarget
    from serving.config.experiments import Experiment

#: Guarded at the router: every route needs the research credential.
router = APIRouter(
    prefix="/internal/research",
    tags=["research"],
    dependencies=[Depends(require_research_platform)],
)

#: What a research save records in ``created_by`` and ``updated_by`` starts so.
PLATFORM_PREFIX = "research:"
#: The model type a research experiment copies and targets.
_CHAT = "chat"
#: The filters an administrator sets, which a research save keeps as stored.
_ADMIN_FILTERS = (
    "include_roles",
    "exclude_roles",
    "exclude_users",
    "exclude_projects",
    "exclude_organizations",
)
#: The error type of each status a shared operation answers with a plain message.
_ERROR_TYPES = {
    400: "invalid_request",
    404: "not_found",
    409: "conflict",
    422: "unprocessable_experiment",
    500: "internal_error",
    503: "unavailable",
}


# -- shared -------------------------------------------------------------------


@contextlib.contextmanager
def _enveloped() -> Iterator[None]:
    """Answer a shared operation's refusal in the internal API's envelope.

    The shared operations write each message they refuse with, never another
    exception's text (:mod:`~serving.servers.routers.experiment_control`), so a
    text message is kept; any other detail gets the status's generic message.
    """
    try:
        yield
    except HTTPException as exc:
        if isinstance(exc.detail, dict) and "error" in exc.detail:
            raise
        message = (
            exc.detail
            if isinstance(exc.detail, str)
            else generic_message_for_status(exc.status_code)
        )
        raise error(exc.status_code, _ERROR_TYPES.get(exc.status_code, "error"), message) from exc


def _not_found(experiment_id: str) -> HTTPException:
    return error(
        status.HTTP_404_NOT_FOUND,
        "not_found",
        f"Unknown research experiment: {experiment_id[:64]}",
    )


def _require_research_id(experiment_id: str) -> None:
    """Refuse an id that names no research experiment: the platform acts on no other."""
    if not (is_research_id(experiment_id) and control.is_experiment_id(experiment_id)):
        raise _not_found(experiment_id)


def _store(op_store: Any) -> Any:
    """The operational store; without one there are no experiments, so no research API."""
    return require_store(op_store)


def _actor(caller: ResearchCaller, op_store: Any) -> control.Actor:
    """The research platform acting on an experiment, and the audit rows it writes."""

    async def audit(action: str, target: AuditTarget, details: dict[str, Any]) -> None:
        await log_admin_action(
            op_store,
            action=action,
            actor=caller.actor,
            target=target,
            details={**details, "credential_id": caller.credential_id},
        )

    return control.Actor(name=caller.name, audit=audit)


async def _refuse_widening(_widened: tuple[str, ...], _action: str) -> None:
    """The research platform's confirmation: it never starts or widens an experiment."""
    raise error(
        status.HTTP_403_FORBIDDEN,
        "research_cannot_start",
        "The research platform cannot start or widen an experiment; a gateway "
        "administrator starts it in Admin > Experiments.",
    )


def _project(item: Any) -> ResearchExperiment:
    return project_experiment(item, platform_prefix=PLATFORM_PREFIX)


# -- what the gateway is ------------------------------------------------------


@router.get("/status", response_model=ResearchStatus)
async def research_status(
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchStatus:
    """Whether the gateway takes research experiments, how many it holds, and its limits."""
    store = _store(op_store)
    with _enveloped():
        resolver, _results = control.require_experiments(services)
    rows = await store.list_settings()
    research = {
        experiment_id: entry
        for experiment_id, entry in control.experiments_from_rows(rows).items()
        if is_research_id(experiment_id)
    }
    settings = control.settings_from_rows(
        {str(row["key"]): row for row in rows if str(row["key"]) in control.SETTING_KEYS.values()}
    )
    now = datetime.now(UTC)
    return ResearchStatus(
        research_consent_collected=research_consent_required(),
        experiments_enabled=settings.enabled,
        snapshot_fresh=resolver.ready(),
        research_experiments=len(research),
        running_research_experiments=sum(
            1
            for entry in research.values()
            if entry.experiment is not None and inactive_reason(entry.experiment, now) is None
        ),
        limits=ResearchLimits(
            max_research_experiments=MAX_RESEARCH_EXPERIMENTS,
            max_running_per_source=MAX_RUNNING_PER_SOURCE,
            default_expiry_days=DEFAULT_EXPIRY.days,
            max_expiry_days=MAX_EXPIRY.days,
            max_in_flight=MAX_IN_FLIGHT_RANGE[1],
            max_timeout_s=TIMEOUT_RANGE[1],
            summary_hours=sorted(control.SUMMARY_WINDOWS),
        ),
    )


@router.get("/users/{user_id}", response_model=ResearchUser)
async def research_user(
    user_id: str = Path(min_length=1, max_length=128),
    op_store=Depends(get_operational_store),
) -> ResearchUser:
    """Whether an account exists and may sign in, its role, and its verified email.

    The research platform asks this for the account its sign-in named, and
    again for each reviewer's action: an active administrator is a reviewer.
    An unknown account is a 200 with ``exists`` false.
    """
    store = require_store(op_store)
    user = await store.get_user_by_id(user_id)
    if user is None:
        return ResearchUser(user_id=user_id, exists=False, active=False)
    # Read fresh: a suspension, of the account or its organization, applies to
    # the reviewer's next action, not after a cache expires.
    active = await organizations.account_available(store, user, fresh=True)
    account_status = user.get("status")
    if account_status == "active" and not active:
        account_status = "suspended"
    role = user.get("role") or "free"
    return ResearchUser(
        user_id=user["id"],
        exists=True,
        active=active,
        status=account_status,
        role=role,
        administrator=active and role == "admin",
        email=user.get("email") if user.get("email_verified") else None,
    )


def _model_type(routes: list[Any]) -> str:
    adapter = routes[0].adapter if routes else None
    return getattr(getattr(adapter, "config", None), "model_type", _CHAT) or _CHAT


def _host(adapter: Any) -> str:
    try:
        return (urlsplit(getattr(adapter.config, "base_url", "") or "").hostname or "").lower()
    except (AttributeError, ValueError):
        return ""


@router.get("/models", response_model=ResearchModelsResponse)
async def research_models(
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchModelsResponse:
    """The chat models users' requests reach, which a research experiment may copy."""
    store = _store(op_store)
    inventory = await load_inventory(services.router, store)
    return ResearchModelsResponse(
        models=[
            ResearchModel(id=model_id)
            for model_id, routes in sorted(inventory.routes.items())
            if model_id in inventory.serves_users and _model_type(routes) == _CHAT
        ]
    )


@router.get("/targets", response_model=ResearchTargetsResponse)
async def research_targets(
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchTargetsResponse:
    """The routes a research experiment could send shadows to, for reviewers to link.

    Every route of a chat model only administrators may use, with why it
    cannot be a target now if it cannot, and the routes of models users reach
    that can be one: weight 0, and no provider key or engine shared with a
    route serving users.
    """
    store = _store(op_store)
    inventory = await load_inventory(services.router, store)
    targets: list[ResearchTargetCandidate] = []
    for model_id, routes in sorted(inventory.routes.items()):
        if _model_type(routes) != _CHAT:
            continue
        admin_only = model_id not in inventory.serves_users
        for route in routes:
            try:
                target = EngineTarget(mode="route", model=model_id, route_id=route.route_id)
            except ValueError:
                continue
            reached, problem = reached_routes(target, routes, inventory)
            if problem is None:
                problem = shared_capacity(reached, inventory)
            if problem is not None and not admin_only:
                continue
            targets.append(
                ResearchTargetCandidate(
                    model=model_id,
                    route_id=route.route_id,
                    host=_host(route.adapter),
                    weight=route.weight,
                    admin_only=admin_only,
                    problem=problem,
                )
            )
    return ResearchTargetsResponse(targets=targets)


# -- experiments --------------------------------------------------------------


@router.get("/experiments", response_model=ResearchExperimentsResponse)
async def list_research_experiments(
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchExperimentsResponse:
    """Every research experiment, whether it runs now and why not."""
    store = _store(op_store)
    with _enveloped():
        listing = await control.list_experiments(services, store, only=is_research_id)
    return ResearchExperimentsResponse(
        experiments_enabled=listing.settings.enabled,
        snapshot_fresh=listing.snapshot_fresh,
        experiments=[_project(item) for item in listing.experiments],
        unreadable=[
            ResearchUnreadable(experiment_id=entry.experiment_id, reason=entry.reason)
            for entry in listing.unreadable
        ],
    )


@router.get("/experiments/{experiment_id}", response_model=ResearchExperiment)
async def get_research_experiment(
    experiment_id: str,
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchExperiment:
    """One research experiment."""
    _require_research_id(experiment_id)
    store = _store(op_store)
    with _enveloped():
        experiment = await control.require_experiment(store, experiment_id)
        item = await control.describe(services, store, experiment)
    return _project(item)


def _save_request(
    payload: ResearchExperimentRequest, old: Experiment | None
) -> SaveExperimentRequest:
    """The save a proposal makes: the policy's fields set, an administrator's filters kept."""
    kept = {
        name: list(getattr(old.filters, name)) if old is not None else [] for name in _ADMIN_FILTERS
    }
    return SaveExperimentRequest(
        expected_version=payload.expected_version,
        name=payload.name,
        notes=payload.notes,
        source_model=payload.source_model,
        variant=ExperimentVariantSpec(
            kind="engine",
            target=ExperimentTargetSpec(
                mode="route", model=payload.target.model, route_id=payload.target.route_id
            ),
        ),
        rate=payload.rate,
        sample_by=payload.sample_by,
        salt=None,
        filters=ExperimentFiltersSpec(
            **kept,
            research_consent_only=True,
            stream=payload.filters.stream,
            source=payload.filters.source,
            max_prompt_chars=payload.filters.max_prompt_chars,
            surfaces=payload.filters.surfaces,
        ),
        caps=ExperimentCapsSpec(
            max_in_flight=payload.caps.max_in_flight,
            daily_budget_usd=payload.caps.daily_budget_usd,
            daily_requests=payload.caps.daily_requests,
            timeout_s=payload.caps.timeout_s,
        ),
        priority="lowest",
        store_text=False,
        state="stopped",
        expires_at=payload.expires_at,
        allow_shared_capacity=False,
        password=None,
    )


def _running(experiment_id: str) -> HTTPException:
    return error(
        status.HTTP_409_CONFLICT,
        "experiment_running",
        f"The research experiment {experiment_id!r} is running; stop it before replacing it.",
    )


def _keep_research_rules(
    old: Experiment | None, experiment: Experiment, stored: Mapping[str, control.Stored]
) -> None:
    """What a research save must also pass, checked against the row it replaces."""
    if old is not None and old.state == "running":
        raise _running(experiment.experiment_id)
    if old is None and sum(1 for other in stored if is_research_id(other)) >= (
        MAX_RESEARCH_EXPERIMENTS
    ):
        raise error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "research_experiment_limit",
            f"There are already {MAX_RESEARCH_EXPERIMENTS} research experiments; delete one first.",
        )
    if old is not None and any(
        getattr(old.filters, name) != getattr(experiment.filters, name) for name in _ADMIN_FILTERS
    ):
        # The filters were kept from an earlier read of the row than the one
        # this save replaces: an administrator changed them in between.
        raise error(
            status.HTTP_409_CONFLICT,
            "conflict",
            f"The experiment {experiment.experiment_id!r} changed since it was loaded; reload it.",
        )
    problems = research_problems(experiment)
    if problems:
        raise error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "research_policy",
            "A research experiment keeps the research policy: " + "; ".join(problems) + ".",
        )


@router.put("/experiments/{experiment_id}", response_model=ResearchExperiment)
async def save_research_experiment(
    experiment_id: str,
    payload: ResearchExperimentRequest = Body(...),
    caller: ResearchCaller = Depends(require_research_platform),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchExperiment:
    """Create a stopped research experiment, or replace the stopped one ``expected_version`` names.

    Refused when the deployment does not ask users for research consent (409
    ``research_consent_not_collected``), when the stored experiment runs (409
    ``experiment_running``), with more than
    :data:`~serving.experiments.research_policy.MAX_RESEARCH_EXPERIMENTS`
    research experiments (422), and as Admin refuses a save: fields out of
    range (400), a stale ``expected_version`` (409).
    """
    _require_research_id(experiment_id)
    store = _store(op_store)
    if not research_consent_required():
        raise error(
            status.HTTP_409_CONFLICT,
            "research_consent_not_collected",
            "This deployment does not ask its users for consent to research use, "
            "so it takes no research experiments.",
        )
    if payload.expires_at is not None:
        now = datetime.now(UTC)
        if payload.expires_at.tzinfo is None:
            raise error(
                status.HTTP_400_BAD_REQUEST, "invalid_request", "expires_at needs an offset."
            )
        if not now < payload.expires_at <= now + MAX_EXPIRY + timedelta(minutes=1):
            raise error(
                status.HTTP_400_BAD_REQUEST,
                "invalid_request",
                f"expires_at must be in the next {MAX_EXPIRY.days} days.",
            )
    with _enveloped():
        stored = await control.read_stored(store, experiment_id)
        if stored is not None and stored.experiment is None:
            raise control.unreadable(experiment_id, stored)
    old = stored.experiment if stored is not None else None
    if payload.expected_version is not None and (
        old is None or old.version != payload.expected_version
    ):
        raise error(
            status.HTTP_409_CONFLICT,
            "conflict",
            f"The experiment {experiment_id!r} was deleted."
            if old is None
            else f"The experiment {experiment_id!r} changed since it was loaded; reload it.",
        )
    if old is not None and old.state == "running":
        raise _running(experiment_id)
    with _enveloped():
        item = await control.save_experiment(
            services,
            store,
            experiment_id,
            _save_request(payload, old),
            actor=_actor(caller, store),
            confirm=_refuse_widening,
            vet=_keep_research_rules,
        )
    return _project(item)


@router.post("/experiments/{experiment_id}/stop", response_model=ResearchExperiment)
async def stop_research_experiment(
    experiment_id: str,
    caller: ResearchCaller = Depends(require_research_platform),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchExperiment:
    """Stop a research experiment. Never asks for confirmation, and retries a save that raced it."""
    _require_research_id(experiment_id)
    store = _store(op_store)
    with _enveloped():
        item = await control.stop_experiment(
            services, store, experiment_id, actor=_actor(caller, store)
        )
    return _project(item)


@router.delete("/experiments/{experiment_id}", response_model=ResearchDeleteResponse)
async def delete_research_experiment(
    experiment_id: str,
    caller: ResearchCaller = Depends(require_research_platform),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchDeleteResponse:
    """Delete a research experiment and its results; idempotent, and never asks for confirmation."""
    _require_research_id(experiment_id)
    store = _store(op_store)
    with _enveloped():
        result = await control.delete_experiment(
            services, store, experiment_id, actor=_actor(caller, store)
        )
    return ResearchDeleteResponse(
        experiment_id=result.experiment_id,
        deleted=result.deleted,
        results_deleted=result.results_deleted,
    )


# -- results ------------------------------------------------------------------


@router.get("/experiments/{experiment_id}/summary", response_model=ResearchSummary)
async def research_experiment_summary(
    experiment_id: str,
    hours: int = Query(24, description="1, 6, 24, 168 or 720"),
    version: int | None = Query(None, ge=1, le=control.MAX_VERSION_QUERY),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchSummary:
    """Compare a research experiment's two arms over the last ``hours``.

    As Admin's summary, and from the same cache: a summary is read at most
    every 20 seconds, which the research platform cannot skip.
    """
    _require_research_id(experiment_id)
    store = _store(op_store)
    with _enveloped():
        summary = await control.experiment_summary(
            services, store, experiment_id, hours=hours, version=version, refresh=False
        )
    return project_summary(summary)


@router.get("/experiments/{experiment_id}/pairs", response_model=ResearchSamplesResponse)
async def list_research_experiment_pairs(
    experiment_id: str,
    outcome: str = "all",
    limit: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    cursor: str | None = Query(None, max_length=512),
    hours: int | None = Query(None, ge=1, le=24 * 365),
    version: int | None = Query(None, ge=1, le=control.MAX_VERSION_QUERY),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchSamplesResponse:
    """A page of a research experiment's samples, newest first: measurements only.

    The filters are Admin's: ``outcome`` (``all``, ``both_ok``,
    ``shadow_failed``, ``primary_failed``, ``both_failed``, ``declined``,
    ``aborted``, ``incomplete``, ``answers_differ``), ``hours`` and ``version``.
    """
    _require_research_id(experiment_id)
    store = _store(op_store)
    with _enveloped():
        page = await control.list_pairs(
            services,
            store,
            experiment_id,
            outcome=outcome,
            limit=limit,
            cursor=cursor,
            hours=hours,
            version=version,
        )
    return project_samples(page)
