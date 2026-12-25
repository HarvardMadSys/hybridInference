"""The research API: how the research platform (openEval) proposes and reads experiments.

The research platform is a separate service, where outside researchers apply,
agree to a data use agreement and propose shadow experiments. It calls these
endpoints with its own credential (:mod:`serving.servers.routers.research_auth`)
and acts only on research experiments, whose id starts ``oe-``
(:mod:`serving.experiments.research_policy`). It never starts one:

- ``PUT /internal/research/experiments/{id}`` creates or replaces a **stopped**
  research experiment, whose shadows go to one route and, with ``prompt``,
  add text to their prompt. The gateway sets what the research policy fixes,
  keeps the role, user, project and organization filters an administrator
  set, and refuses to replace an experiment that is running (409
  ``experiment_running``) or to save anything that would run (403
  ``research_cannot_start``).
- A gateway administrator starts it in Admin → Experiments, which confirms
  the start as for any experiment and keeps the research policy there too.
- ``POST .../stop`` and ``DELETE`` stop and delete research experiments,
  never asking for confirmation, as Admin does.
- The rest reads: whether the gateway takes research experiments
  (``/status``), whether an account may sign in to the platform and review
  there (``/users/{id}``), the models and routes an experiment could use
  (``/models``, ``/targets``), research experiments, and their results.

Results reach the platform as allowlist projections
(:mod:`serving.servers.routers.research_schemas`): measurements, never text or
anything that names a user, a request or an endpoint, and no sample's time
finer than the minute. Nothing else in a page of samples tells a finer time:
each sample's id is a keyed hash in place of its row id, the samples of a
minute run in the order of those ids, and the cursor is sealed. There is
no endpoint for one sample's text. The work of each endpoint is in
:mod:`serving.servers.routers.experiment_control`, which Admin shares, so the
two apply the same rules. Errors answer in the internal API's envelope.
Changes are audited as ``experiments.*`` with a ``service`` actor and the
credential's id.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import hmac
import os
import struct
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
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
    RESEARCH_ID_PREFIX,
    is_research_id,
    research_problems,
)
from serving.experiments.variants import load_inventory, reached_routes, shared_capacity
from serving.schemas_admin import (
    ExperimentCapsSpec,
    ExperimentFiltersSpec,
    ExperimentPromptEditSpec,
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
    ResearchPromptEdit,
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
from serving.storage.experiment_store import MAX_PAGE_SIZE, MinuteSampleLimitReached
from serving.utils.jwt import get_jwt_secret

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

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
    """Whether an account exists and may sign in, and whether it is an active administrator.

    The research platform asks this for the account its sign-in named, again
    for each reviewer's action, and for the owners of running experiments. An
    unknown account is a 200 with ``exists`` false. Never the account's email,
    role or status: the platform learns an email only from the identity token
    of that account's own sign-in (:func:`~serving.utils.identity_tokens.mint_identity_token`).
    """
    store = require_store(op_store)
    user = await store.get_user_by_id(user_id)
    if user is None:
        return ResearchUser(user_id=user_id, exists=False, active=False)
    # Read fresh: a suspension, of the account or its organization, applies to
    # the reviewer's next action, not after a cache expires.
    active = await organizations.account_available(store, user, fresh=True)
    return ResearchUser(
        user_id=user["id"],
        exists=True,
        active=active,
        administrator=active and user.get("role") == "admin",
    )


def _model_type(routes: list[Any]) -> str:
    adapter = routes[0].adapter if routes else None
    return getattr(getattr(adapter, "config", None), "model_type", _CHAT) or _CHAT


@router.get("/models", response_model=ResearchModelsResponse)
async def research_models(
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
) -> ResearchModelsResponse:
    """The chat models users' requests reach, which a research experiment may copy."""
    store = _store(op_store)
    inventory = await load_inventory(services.router, store, app_services=services)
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
    route serving users. Named by model and route id only: where a route goes
    is not the platform's to know.
    """
    store = _store(op_store)
    inventory = await load_inventory(services.router, store, app_services=services)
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


def _edit(edit: ResearchPromptEdit | None) -> ExperimentPromptEditSpec | None:
    return None if edit is None else ExperimentPromptEditSpec(at=edit.at, text=edit.text)


def _variant(payload: ResearchExperimentRequest) -> ExperimentVariantSpec:
    """The variant a proposal saves: the target's route, and the change to the prompt if any."""
    target = ExperimentTargetSpec(
        mode="route", model=payload.target.model, route_id=payload.target.route_id
    )
    if payload.prompt is None:
        return ExperimentVariantSpec(kind="engine", target=target)
    return ExperimentVariantSpec(
        kind="prompt",
        target=target,
        system=_edit(payload.prompt.system),
        user=_edit(payload.prompt.user),
    )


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
        variant=_variant(payload),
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


def _too_many_research_experiments() -> HTTPException:
    return error(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "research_experiment_limit",
        f"There are already {MAX_RESEARCH_EXPERIMENTS} research experiments; delete one first.",
    )


#: How many research experiments may exist, besides the gateway's own limit.
_RESEARCH_EXPERIMENTS = control.Limit(
    prefix=RESEARCH_ID_PREFIX,
    most=MAX_RESEARCH_EXPERIMENTS,
    refusal=_too_many_research_experiments,
)


def _keep_research_rules(
    old: Experiment | None, experiment: Experiment, _stored: Mapping[str, control.Stored]
) -> None:
    """What a research save must also pass, checked against the row it replaces."""
    if old is not None and old.state == "running":
        raise _running(experiment.experiment_id)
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
            limits=(_RESEARCH_EXPERIMENTS,),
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

#: Domain separation: no other use of JWT_SECRET_KEY derives these keys.
_CURSOR_KEY_LABEL = b"hybridinference/research-samples-cursor/v1"
_SAMPLE_ID_KEY_LABEL = b"hybridinference/research-sample-id/v1"
#: The bytes of its keyed hash a sample's id keeps: with 128 bits, two samples'
#: ids never collide in practice.
_SAMPLE_ID_BYTES = 16
#: A sealed cursor's first byte: its format. Format 1 sealed a sample's exact
#: time, before the pages ran by minute; it opens no more.
_CURSOR_FORMAT = b"\x02"
_CURSOR_NONCE_BYTES = 12
#: What a cursor seals: the minute of its position, counted in minutes since
#: the epoch, and its row id.
_CURSOR_POSITION = struct.Struct(">qq")
#: The length of every sealed cursor: format, nonce, position and AES-GCM's tag.
_CURSOR_BYTES = len(_CURSOR_FORMAT) + _CURSOR_NONCE_BYTES + _CURSOR_POSITION.size + 16
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MINUTE = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class _Keys:
    """The keys of the samples' cursors and ids, each derived from ``JWT_SECRET_KEY``."""

    cursors: AESGCM
    sample_ids: bytes


@functools.lru_cache(maxsize=1)
def _derive_keys(secret: str) -> _Keys:
    """The HMAC-SHA256 of *secret* under each key's label; a new secret replaces the entry."""

    def derive(label: bytes) -> bytes:
        return hmac.new(secret.encode(), label, hashlib.sha256).digest()

    return _Keys(cursors=AESGCM(derive(_CURSOR_KEY_LABEL)), sample_ids=derive(_SAMPLE_ID_KEY_LABEL))


def _keys() -> _Keys:
    """The keys of the samples' cursors and ids, or 503 without a ``JWT_SECRET_KEY``.

    Every process of the gateway derives the same keys, so any of them reads a
    cursor another issued and gives a sample the same id. Changing
    ``JWT_SECRET_KEY`` voids the cursors issued before and gives every sample a
    new id.
    """
    try:
        secret = get_jwt_secret()
    except ValueError:
        raise error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "unavailable",
            "Samples cannot be read on this gateway right now.",
        ) from None
    return _derive_keys(secret)


def _sample_ids(experiment_id: str) -> Callable[[int], str]:
    """The research id of each sample of *experiment_id*, from the sample's row id.

    The HMAC-SHA256 of the row id and the experiment's id, under a key of its
    own, cut to 128 bits and written in unpadded base64url. Without the key,
    two ids tell neither which row came first nor how many rows lie between
    them, so they stand in for the row id, and within a minute the research
    pages run by them (:func:`_paging`).
    """
    key = _keys().sample_ids
    experiment = experiment_id.encode()

    def sample_id(row_id: int) -> str:
        digest = hmac.digest(key, row_id.to_bytes(8, "big") + experiment, "sha256")
        return base64.urlsafe_b64encode(digest[:_SAMPLE_ID_BYTES]).decode().rstrip("=")

    return sample_id


def _cursor_text(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _seal_cursor(experiment_id: str, position: control.Position) -> str:
    """The cursor after a page that ends at *position*, sealed for *experiment_id*.

    *position* is the minute of the page's last sample and its row id.
    Encrypted and authenticated (AES-GCM, a fresh nonce every time), with the
    experiment's id bound to it: it tells nothing of the position, two cursors
    for one position differ, and every cursor is as long as any other.
    """
    minute, row_id = position
    nonce = os.urandom(_CURSOR_NONCE_BYTES)
    plain = _CURSOR_POSITION.pack((minute - _EPOCH) // _MINUTE, row_id)
    sealed = _keys().cursors.encrypt(nonce, plain, _CURSOR_FORMAT + experiment_id.encode())
    return _cursor_text(_CURSOR_FORMAT + nonce + sealed)


def _open_cursor(experiment_id: str, cursor: str) -> control.Position:
    """The position a cursor :func:`_seal_cursor` sealed for *experiment_id* names.

    Raises:
        ValueError: It is not one: changed by as much as a character, sealed
            for another experiment or under another ``JWT_SECRET_KEY``, or of
            another format.
    """
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    if (
        len(raw) != _CURSOR_BYTES
        or not raw.startswith(_CURSOR_FORMAT)
        or _cursor_text(raw) != cursor
    ):
        raise ValueError("not a research cursor")
    nonce, sealed = raw[1 : 1 + _CURSOR_NONCE_BYTES], raw[1 + _CURSOR_NONCE_BYTES :]
    try:
        plain = _keys().cursors.decrypt(nonce, sealed, _CURSOR_FORMAT + experiment_id.encode())
    except InvalidTag:
        raise ValueError("not a cursor this gateway sealed for this experiment") from None
    minutes, row_id = _CURSOR_POSITION.unpack(plain)
    return _EPOCH + minutes * _MINUTE, row_id


def _paging(sample_id: Callable[[int], str]) -> control.Paging:
    """An experiment's research pages: by minute, and within a minute by *sample_id*.

    *sample_id* is the experiment's :func:`_sample_ids`: each sample's research
    id is its rank, never its time. The cursors are sealed, so that none tells
    a position.
    """
    return control.Paging(
        encode=_seal_cursor,
        decode=_open_cursor,
        rank=lambda row_id: sample_id(row_id).encode(),
    )


def _minute_too_full(exc: MinuteSampleLimitReached) -> HTTPException:
    return error(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "minute_sample_limit",
        f"More than {exc.most:,} samples that match fall in the minute "
        f"{exc.minute:%Y-%m-%d %H:%M} UTC, too many for a page to order; narrow "
        "the page with outcome or version.",
    )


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
    """A page of a research experiment's samples, newest minute first: measurements only.

    The filters are Admin's: ``outcome`` (``all``, ``both_ok``,
    ``shadow_failed``, ``primary_failed``, ``both_failed``, ``declined``,
    ``aborted``, ``incomplete``, ``answers_differ``), ``hours`` and ``version``.
    Each sample's ``created_at`` is to the minute, and its ``id`` is a keyed
    hash (:func:`_sample_ids`), never its row id. Within a minute the samples
    run by ``id``, highest first, not in the order they were taken, as Admin
    shows them; a page that needs a minute holding more than
    :data:`~serving.storage.experiment_store.MAX_MINUTE_SAMPLES` samples that
    match answers 422 (``minute_sample_limit``).
    ``next_cursor`` is sealed (:func:`_seal_cursor`): a cursor that was
    changed, or issued for another experiment, answers 400.

    One pass through the pages returns every sample recorded before its first
    page exactly once. One recorded during the pass, as the newest minute's
    are, may come on a later page or not at all.
    """
    _require_research_id(experiment_id)
    store = _store(op_store)
    # One function both orders the page and names its samples, so the two
    # agree. Without the key it answers 503 before the experiment is looked up.
    sample_id = _sample_ids(experiment_id)
    try:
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
                paging=_paging(sample_id),
            )
    except MinuteSampleLimitReached as exc:
        raise _minute_too_full(exc) from exc
    return project_samples(page, sample_id=sample_id)
