"""Request and response models of the research API, and the projections that fill them.

The research platform (openEval) reads experiments and their results through
:mod:`serving.servers.routers.research`. Every response model here is an
allowlist: the functions at the end of this module build it field by field
from the admin models (:mod:`serving.schemas_admin`), copying only the fields
it declares, so a field the admin models gain later reaches the research
platform only once it is added here. Whatever the admin models hold, the
research platform never receives:

- prompt or answer text, or whether any was kept. The text a prompt
  experiment adds to its shadows' prompts (``prompt``) is the experiment's
  own, as the platform proposed it or an administrator changed it;
- who sent a request: ``user_id``, ``credential_owner_id`` and ``role``, nor
  the role, user, project and organization filters an administrator sets;
- ``primary_request_id`` and ``shadow_request_id``, which join to the request
  log;
- free-text ``error`` and ``metadata``, which can echo a prompt;
- the accounts of the administrators who changed an experiment;
- endpoint ids (``shadow_endpoints``, each arm's ``endpoint_id``, and the
  ``primary_endpoint`` and ``shadow_endpoint`` breakdowns), the model id an
  upstream reported, the sampling salt, and the isolation guards' counters;
- when a request was sampled, finer than the minute: each sample's
  ``created_at``, and a summary's ``first_at`` and ``last_at``, are cut to the
  minute. Nor does anything else in a page of samples tell a finer time, or
  how many results were written in between
  (:mod:`serving.servers.routers.research`). Each sample's ``id`` is a keyed
  hash, not its row id (a table-wide sequence, drawn as results are written);
  the samples of a minute run in the order of those ids, not of time; and
  the cursor is sealed.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 -- Pydantic reads the annotations at runtime
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from serving.schemas_admin import ExperimentSurface  # noqa: TC001 -- read at runtime, as above

if TYPE_CHECKING:
    from collections.abc import Callable

    from serving.schemas_admin import (
        ExperimentItem,
        ExperimentSample,
        ExperimentSamplesResponse,
        ExperimentSummaryResponse,
        ExperimentVariantSpec,
    )

#: The summary breakdowns the research platform reads; the others are by endpoint id.
RESEARCH_BREAKDOWNS = ("surface", "stream")

# -- requests -----------------------------------------------------------------


class ResearchTarget(BaseModel):
    """The route shadows are sent to: one route of a model, by its route id."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(max_length=256)
    route_id: str = Field(min_length=1, max_length=128)


class ResearchFilters(BaseModel):
    """Which sampled requests a research experiment may take.

    Only requests of users who consented to research use, whatever this says.
    ``surfaces`` left out is every API. The role, user, project and
    organization filters are an administrator's, set in Admin; a save keeps
    the stored ones.
    """

    model_config = ConfigDict(extra="forbid")

    stream: Literal["any", "stream", "non_stream"] = "any"
    source: Literal["interactive", "batch", "any"] = "interactive"
    max_prompt_chars: StrictInt | None = None
    surfaces: list[ExperimentSurface] | None = None


class ResearchCaps(BaseModel):
    """How much a research experiment may run; ``daily_requests`` is required."""

    model_config = ConfigDict(extra="forbid")

    max_in_flight: StrictInt = 2
    daily_budget_usd: float | None = Field(default=10.0, allow_inf_nan=False)
    daily_requests: StrictInt
    timeout_s: float = Field(default=300.0, allow_inf_nan=False)


class ResearchPromptEdit(BaseModel):
    """Text the shadow adds to one part of its prompt, at the ``start`` or the ``end`` of it."""

    model_config = ConfigDict(extra="forbid")

    at: Literal["start", "end"]
    text: str


class ResearchPromptChange(BaseModel):
    """What a research experiment adds to the shadow's prompt.

    ``system`` adds to the system prompt and ``user`` to the last user
    message; at least one is set. Each text is 1 to 2,000 characters, not only
    whitespace. Only the shadow's copy of a request changes: the user's own
    request is answered as they sent it, and is what the shadow is compared
    with. A sampled request with no place for the change is declined
    (``prompt_not_editable``), not run without it.
    """

    model_config = ConfigDict(extra="forbid")

    system: ResearchPromptEdit | None = None
    user: ResearchPromptEdit | None = None


class ResearchExperimentRequest(BaseModel):
    """Create or replace a stopped research experiment.

    ``expected_version`` is the version the proposal replaces, or ``null`` for
    a new experiment. The gateway sets everything the research policy fixes:
    the experiment is stopped, takes only requests of users who consented to
    research use, keeps no text, shares no capacity with users' requests and
    runs at the lowest priority. A ``null`` ``expires_at`` keeps the stored
    one; a new experiment ends 7 days after it is proposed, which an
    administrator moves when starting it. With ``prompt`` the shadow also
    changes its prompt (a ``prompt`` variant); without it, it is sent to the
    target as the user sent it (an ``engine`` variant).
    """

    model_config = ConfigDict(extra="forbid")

    expected_version: StrictInt | None = None
    name: str
    notes: str = ""
    source_model: str
    target: ResearchTarget
    prompt: ResearchPromptChange | None = None
    rate: float = Field(..., allow_inf_nan=False)
    sample_by: Literal["conversation", "caller", "request"] = "conversation"
    filters: ResearchFilters = Field(default_factory=ResearchFilters)
    caps: ResearchCaps
    expires_at: datetime | None = None


# -- what the gateway is ------------------------------------------------------


class ResearchLimits(BaseModel):
    """What a research experiment may be set to here."""

    max_research_experiments: int
    max_running_per_source: int
    default_expiry_days: int
    max_expiry_days: int
    max_in_flight: int
    max_timeout_s: float
    summary_hours: list[int]


class ResearchStatus(BaseModel):
    """Whether the gateway takes research experiments, and how many it holds.

    ``research_consent_collected`` is whether the deployment asks users for
    consent to research use; without it every proposal is refused.
    ``experiments_enabled`` is the experiments kill switch, which an
    administrator turns.
    """

    research_consent_collected: bool
    experiments_enabled: bool
    snapshot_fresh: bool
    research_experiments: int
    running_research_experiments: int
    limits: ResearchLimits


class ResearchUser(BaseModel):
    """Whether an account may sign in to the research platform, and whether it may review there.

    ``active``: it may sign in now; a member of a suspended organization may
    not. ``administrator``: it is active and has the administrator role, so it
    reviews. Nothing else of the account: not its email, which reaches the
    platform only in the identity token of the account's own sign-in, nor its
    role or status.
    """

    user_id: str
    exists: bool
    active: bool
    administrator: bool = False


class ResearchModel(BaseModel):
    """A model users' requests reach, which a research experiment may copy."""

    id: str


class ResearchModelsResponse(BaseModel):
    """The models a research experiment may take requests of, by canonical id."""

    models: list[ResearchModel]


class ResearchTargetCandidate(BaseModel):
    """A route a research experiment could send shadows to.

    ``admin_only``: its model is one only administrators may use, such as the
    model an administrator registered for a researcher's endpoint. ``problem``
    says why it cannot be a target now; a route of a model users reach is
    listed only when it can be one. Not where the route goes: no host or URL.
    """

    model: str
    route_id: str
    weight: float
    admin_only: bool
    problem: str | None = None


class ResearchTargetsResponse(BaseModel):
    """The routes research experiments could send shadows to."""

    targets: list[ResearchTargetCandidate]


# -- experiments --------------------------------------------------------------


class ResearchTargetView(BaseModel):
    """Where a stored experiment sends its shadows."""

    mode: str
    model: str
    route_id: str | None = None


class ResearchPromptEditView(BaseModel):
    """Text a stored experiment's shadows add to one part of the prompt, and where."""

    at: str
    text: str


class ResearchPromptView(BaseModel):
    """What a stored experiment's shadows add to the prompt."""

    system: ResearchPromptEditView | None = None
    user: ResearchPromptEditView | None = None


class ResearchFiltersView(BaseModel):
    """The filters of a stored experiment the research platform may see."""

    research_consent_only: bool
    stream: str
    source: str
    max_prompt_chars: int | None = None
    surfaces: list[str]


class ResearchCapsView(BaseModel):
    """The caps of a stored experiment."""

    max_in_flight: int
    daily_budget_usd: float | None = None
    daily_requests: int | None = None
    timeout_s: float


class ResearchSpend(BaseModel):
    """An experiment's shadows since the start of the current UTC day."""

    cost_usd: float
    copied: int


class ResearchExperiment(BaseModel):
    """One research experiment as stored, and whether it runs now.

    ``variant_kind`` is ``engine``, or ``prompt`` when the shadows also change
    the prompt as ``prompt`` says. ``updated_by`` says who changed it last:
    ``research_platform``, or an ``administrator`` (who starts it), never
    which one. ``inactive_reason``, ``variant_problem`` and ``warnings`` are
    as Admin shows them.
    """

    experiment_id: str
    name: str
    notes: str
    source_model: str
    variant_kind: str
    target: ResearchTargetView
    prompt: ResearchPromptView | None = None
    rate: float
    sample_by: str
    filters: ResearchFiltersView
    caps: ResearchCapsView
    priority: str
    store_text: bool
    allow_shared_capacity: bool
    state: str
    expires_at: datetime
    version: int
    created_at: datetime | None = None
    updated_at: datetime | None = None
    updated_by: Literal["research_platform", "administrator"] | None = None
    active: bool
    inactive_reason: str | None = None
    variant_problem: str | None = None
    warnings: list[str] = Field(default_factory=list)
    effective_max_in_flight: int
    applied_here: bool
    spend_today: ResearchSpend | None = None


class ResearchUnreadable(BaseModel):
    """A stored research experiment this release cannot read; delete it."""

    experiment_id: str
    reason: str


class ResearchExperimentsResponse(BaseModel):
    """Every research experiment, and those that cannot be read."""

    experiments_enabled: bool
    snapshot_fresh: bool
    experiments: list[ResearchExperiment]
    unreadable: list[ResearchUnreadable] = Field(default_factory=list)


class ResearchDeleteResponse(BaseModel):
    """What a delete removed; the hourly retention job removes results it could not."""

    experiment_id: str
    deleted: bool
    results_deleted: bool


# -- results ------------------------------------------------------------------


class ResearchArmStats(BaseModel):
    """One arm's distribution of a measurement."""

    n: int
    mean: float | None = None
    p50: float | None = None
    p90: float | None = None
    p99: float | None = None


class ResearchDeltaStats(BaseModel):
    """The paired difference, shadow minus primary, over the samples both served."""

    n: int
    mean: float | None = None
    median: float | None = None
    ci95_low: float | None = None
    ci95_high: float | None = None


class ResearchMetric(BaseModel):
    """One measurement compared arm against arm."""

    primary: ResearchArmStats
    shadow: ResearchArmStats
    delta: ResearchDeltaStats


class ResearchCounts(BaseModel):
    """How many samples the window holds, ran in shadow, or lack an arm."""

    sampled: int
    declined: int
    copied: int
    primary_missing: int
    shadow_missing: int


class ResearchOutcomes(BaseModel):
    """The two-by-two table of the arms' outcomes, plus the aborted samples."""

    both_ok: int
    primary_ok_shadow_failed: int
    primary_failed_shadow_ok: int
    both_failed: int
    aborted: int


class ResearchSuccess(BaseModel):
    """Each arm's success rate over the comparable samples, and the paired difference."""

    n: int
    primary_rate: float | None = None
    shadow_rate: float | None = None
    delta: float | None = None
    ci95_low: float | None = None
    ci95_high: float | None = None


class ResearchAnswers(BaseModel):
    """How often the two answers were the same text, of the samples both served."""

    compared: int
    identical: int
    finish_reasons_differ: int


class ResearchCost(BaseModel):
    """What each arm cost over the window."""

    shadow_usd: float
    primary_usd: float


class ResearchDeclineCount(BaseModel):
    """How many samples did not run in shadow for one reason."""

    reason: str | None = None
    count: int


class ResearchStatusCount(BaseModel):
    """How many shadows ended one way."""

    status: str | None = None
    error_class: str | None = None
    count: int


class ResearchBreakdownRow(BaseModel):
    """The samples of one value of a breakdown dimension."""

    key: str | None = None
    samples: int
    both_ok: int
    primary_failed: int
    shadow_failed: int
    declined: int
    latency_delta_ms: float | None = None
    ttft_delta_ms: float | None = None


class ResearchBucket(BaseModel):
    """The samples of one time bucket."""

    start: datetime
    samples: int
    declined: int
    shadow_ok: int
    shadow_failed: int
    primary_failed: int
    both_ok: int
    primary_latency_p50: float | None = None
    shadow_latency_p50: float | None = None
    primary_ttft_p50: float | None = None
    shadow_ttft_p50: float | None = None


class ResearchVersionCount(BaseModel):
    """How many samples of a window one version of the experiment took.

    ``first_at`` and ``last_at``, its first and newest sample, are to the
    minute, as each sample's ``created_at`` is.
    """

    version: int
    samples: int
    first_at: datetime
    last_at: datetime


class ResearchSummary(BaseModel):
    """The comparison of a research experiment's two arms over a window.

    As Admin's summary, broken down by ``surface`` and ``stream`` only.
    """

    experiment_id: str
    version: int | None = None
    versions: list[ResearchVersionCount]
    hours: int
    since: datetime
    until: datetime
    bucket_seconds: int
    generated_at: datetime
    counts: ResearchCounts
    outcomes: ResearchOutcomes
    success: ResearchSuccess
    metrics: dict[str, ResearchMetric]
    answers: ResearchAnswers
    cost: ResearchCost
    declines: list[ResearchDeclineCount]
    shadow_statuses: list[ResearchStatusCount]
    breakdowns: dict[str, list[ResearchBreakdownRow]]
    buckets: list[ResearchBucket]


class ResearchPrimaryArm(BaseModel):
    """What the primary did for one sample, as measurements.

    ``errored`` is whether the arm recorded an error, whose text is not given.
    """

    status_code: int | None = None
    latency_ms: int | None = None
    ttft_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cost_usd: float | None = None
    finish_reason: str | None = None
    response_chars: int | None = None
    errored: bool = False


class ResearchShadowArm(ResearchPrimaryArm):
    """What the shadow did for one sample; ``status`` is how it ended."""

    status: str | None = None
    error_class: str | None = None
    started_after_ms: int | None = None


class ResearchSample(BaseModel):
    """One sampled request's measurements, both arms side by side, and nothing of who sent it.

    ``created_at`` is the minute the request was sampled in, its seconds cut:
    with the size, API and stream mode of a request, an exact time could single
    out who sent it. ``id`` is opaque: a keyed hash of the experiment and the
    sample's row, the same on every page while the gateway keeps its
    ``JWT_SECRET_KEY``. Two ids tell neither which sample was taken first nor
    how many results the gateway wrote between them, as row ids would.
    """

    id: str
    created_at: datetime
    experiment_version: int
    variant_kind: str
    source_model: str
    surface: str
    stream: bool
    request_source: str | None = None
    prompt_chars: int | None = None
    decline_reason: str | None = None
    target_mode: str | None = None
    target_model: str | None = None
    target_route_id: str | None = None
    primary: ResearchPrimaryArm
    shadow: ResearchShadowArm
    answers_identical: bool | None = None


class ResearchSamplesResponse(BaseModel):
    """A page of a research experiment's samples, newest minute first.

    Within a minute the samples run by ``id``, highest first, not in the
    order they were taken. ``next_cursor`` asks for the next page, passed
    back unchanged. It is sealed, so it tells nothing, a sample's time
    included, and the gateway refuses one that was changed or issued for
    another experiment (400).
    """

    experiment_id: str
    samples: list[ResearchSample]
    next_cursor: str | None = None


# -- projections --------------------------------------------------------------

_M = TypeVar("_M", bound=BaseModel)


def _pick(model: type[_M], source: Any, **values: Any) -> _M:
    """*model* from the fields of *source* it declares; *values* give the rest.

    Only names *model* declares are read, so a field *source* has and *model*
    does not is never copied.
    """
    picked = {name: getattr(source, name) for name in model.model_fields if name not in values}
    return model(**picked, **values)


def _to_the_minute(moment: datetime) -> datetime:
    """*moment* without its seconds: when a sample was taken, as the research platform learns it."""
    return moment.replace(second=0, microsecond=0)


def _updated_by(updated_by: str | None, platform_name: str | None) -> str | None:
    if not updated_by:
        return None
    if platform_name is not None and updated_by.startswith(platform_name):
        return "research_platform"
    return "administrator"


def _prompt_view(variant: ExperimentVariantSpec) -> ResearchPromptView | None:
    """What *variant* adds to the shadow's prompt, or None when it adds nothing."""
    if variant.system is None and variant.user is None:
        return None
    return ResearchPromptView(
        system=None if variant.system is None else _pick(ResearchPromptEditView, variant.system),
        user=None if variant.user is None else _pick(ResearchPromptEditView, variant.user),
    )


def project_experiment(item: ExperimentItem, *, platform_prefix: str) -> ResearchExperiment:
    """What the research platform sees of *item*.

    Args:
        item: The experiment as Admin describes it.
        platform_prefix: How the research platform's saves record themselves in
            ``updated_by``; any other value is an administrator's account.
    """
    target = item.variant.target
    return _pick(
        ResearchExperiment,
        item,
        variant_kind=item.variant.kind,
        target=ResearchTargetView(mode=target.mode, model=target.model, route_id=target.route_id),
        prompt=_prompt_view(item.variant),
        filters=_pick(
            ResearchFiltersView, item.filters, surfaces=list(item.filters.surfaces or [])
        ),
        caps=_pick(ResearchCapsView, item.caps),
        updated_by=_updated_by(item.updated_by, platform_prefix),
        spend_today=None if item.spend_today is None else _pick(ResearchSpend, item.spend_today),
    )


def project_summary(summary: ExperimentSummaryResponse) -> ResearchSummary:
    """What the research platform sees of an experiment's summary."""
    return _pick(
        ResearchSummary,
        summary,
        versions=[
            _pick(
                ResearchVersionCount,
                row,
                first_at=_to_the_minute(row.first_at),
                last_at=_to_the_minute(row.last_at),
            )
            for row in summary.versions
        ],
        counts=_pick(ResearchCounts, summary.counts),
        outcomes=_pick(ResearchOutcomes, summary.outcomes),
        success=_pick(ResearchSuccess, summary.success),
        metrics={
            name: ResearchMetric(
                primary=_pick(ResearchArmStats, metric.primary),
                shadow=_pick(ResearchArmStats, metric.shadow),
                delta=_pick(ResearchDeltaStats, metric.delta),
            )
            for name, metric in summary.metrics.items()
        },
        answers=_pick(ResearchAnswers, summary.answers),
        cost=_pick(ResearchCost, summary.cost),
        declines=[_pick(ResearchDeclineCount, row) for row in summary.declines],
        shadow_statuses=[_pick(ResearchStatusCount, row) for row in summary.shadow_statuses],
        breakdowns={
            name: [_pick(ResearchBreakdownRow, row) for row in rows]
            for name, rows in summary.breakdowns.items()
            if name in RESEARCH_BREAKDOWNS
        },
        buckets=[_pick(ResearchBucket, row) for row in summary.buckets],
    )


def project_sample(sample: ExperimentSample, *, sample_id: Callable[[int], str]) -> ResearchSample:
    """What the research platform sees of one sample: its time to the minute, and an opaque id.

    Args:
        sample: The sample as Admin describes it.
        sample_id: The research id of a sample of this experiment, from its row
            id (:func:`serving.servers.routers.research._sample_ids`).
    """
    return _pick(
        ResearchSample,
        sample,
        id=sample_id(sample.id),
        created_at=_to_the_minute(sample.created_at),
        primary=_pick(ResearchPrimaryArm, sample.primary, errored=sample.primary.error is not None),
        shadow=_pick(ResearchShadowArm, sample.shadow, errored=sample.shadow.error is not None),
    )


def project_samples(
    page: ExperimentSamplesResponse, *, sample_id: Callable[[int], str]
) -> ResearchSamplesResponse:
    """What the research platform sees of a page of samples; *sample_id* as for one."""
    return ResearchSamplesResponse(
        experiment_id=page.experiment_id,
        samples=[project_sample(sample, sample_id=sample_id) for sample in page.samples],
        next_cursor=page.next_cursor,
    )
