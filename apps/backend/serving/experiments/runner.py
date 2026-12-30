"""The coordinator of one process's experiments: sample, replay in shadow, pair, store.

:class:`ExperimentRunner` is the data plane of one process. The copy point
(:mod:`serving.experiments.edge`) hands it every request it may copy
(:meth:`ExperimentRunner.capture`). It finds the running experiments of the
model the request names, samples the request, applies the experiment's
filters, plans where its variant serves the shadow, and checks the backoff and
the caps; then it starts the shadow, or opens the sample as *declined* with
the reason, and returns the sample's mark. A prompt variant's sample is sized
with its prompt changed, and declined when the request has no place for the
change (``prompt_not_editable``). It never raises, and it awaits
nothing but a cached setting.

The shadow is a task of its own, in a context of its own
(:mod:`serving.experiments.context`), outside the request's cancel scopes, with
the experiment's timeout. It replays the request through the gateway's own
execution, with services that write nothing (:mod:`serving.experiments.shadow`),
and every way it can end becomes its arm of the row, read from the row its
replay would have logged.

The user's arm comes from the row the request logs: the request logger hands
every row of a sampled request to :meth:`ExperimentRunner.observe_log`, and the
copy point says when the request is over (:meth:`ExperimentRunner.primary_ended`).
The pair registry (:mod:`serving.experiments.pairs`) completes each row and the
results writer (:mod:`serving.experiments.writer`) stores it.

A watch loop cancels shadows within about a second on the worker that handles a
stop or switch-off (and after settings refresh, up to ~10 seconds, plus the
~1-second watch loop on other replicas, failing closed after 60 seconds if
database refresh fails), and writes the samples whose user's arm never came. A
refresh loop re-reads the route inventory every 10 seconds and the day's spend
every minute, while experiments are on and one runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import json
import re
import secrets
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from routing.prefill_load import estimate_prefill_tokens
from serving.adapters.anthropic_aliases import resolve_anthropic_alias
from serving.analytics.site_reports import site_reports
from serving.config.experiments import (
    EXPERIMENTS_ENABLED_KEY,
    MAX_IN_FLIGHT_KEY,
    SHARED_CAPACITY_MAX_IN_FLIGHT,
    STALE_AFTER_SECONDS,
    SURFACE_MESSAGES,
    PromptVariant,
    inactive_reason,
)
from serving.experiments import observe
from serving.experiments.caps import DailyUsage, InFlight, TargetBackoff
from serving.experiments.context import (
    ExperimentFork,
    new_shadow_request_id,
    shadow_caller,
    shadow_context,
    shadow_priority,
)
from serving.experiments.feature import feature_enabled, site_config_stale, site_config_valid
from serving.experiments.filters import (
    DEFAULT_ROLE,
    RequestFeatures,
    prompt_chars,
    rejection,
    requested_stream,
)
from serving.experiments.pairs import PairRegistry
from serving.experiments.prompts import PromptNotEditable, change_prompt
from serving.experiments.research_policy import is_research_id
from serving.experiments.sampler import is_sampled, unit_key
from serving.experiments.shadow import LiveServices, ShadowRequest, replay, shadow_services
from serving.experiments.variants import (
    EngineDispatch,
    Inventory,
    MessagesTarget,
    RequestNeeds,
    VariantCheck,
    check_variant,
    load_inventory,
    plan_engine,
    request_messages,
    request_needs,
)
from serving.experiments.writer import ResultWriter
from serving.model_access import route_canonical_model_id
from serving.protocols.structured_output import requested_format
from serving.routing_runtime.checkout import acquire_shadow_target_lease
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.schemas import message_modalities
from serving.servers.middleware.timeout import longest_request_seconds
from serving.spend_ledger import spend_check_of
from serving.storage.bounded_log import LOGGED_CONTENT_MAX_CHARS
from serving.storage.experiment_store import ArmOutcome, ExperimentResult, ShadowOutcome
from serving.surfaces.context import ShadowRun
from serving.surfaces.messages.preparation import (
    may_reroute_small_call,
    prefill_inputs,
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.request_ip import derive_affinity_key
from serving.utils.session_identity import session_identity

if TYPE_CHECKING:
    from collections.abc import Mapping

    from serving.config.experiments import Experiment, ExperimentResolver
    from serving.experiments.edge import Capture
    from serving.experiments.shadow import ShadowServices
    from serving.storage.experiment_store import ExperimentStore
    from serving.surfaces.context import ClientOrigin
    from serving.utils.request_ip import ClientIpInfo

logger = get_logger(__name__)

#: Shadows one process runs at once when the setting cannot be read.
DEFAULT_MAX_IN_FLIGHT = 8
#: How long a batch item's attempt may run (``SchedulerTimings.attempt_timeout_seconds``).
BATCH_ATTEMPT_SECONDS = 3600.0
#: How long a sample waits for its user's arm when no stream cap bounds the request.
UNCAPPED_PRIMARY_WAIT_SECONDS = 6 * 3600.0
#: How much longer than its user's request may run a sample waits for that request's row.
PRIMARY_WAIT_MARGIN_SECONDS = 60.0
#: How long a sample waits for its user's row once the request is over.
PRIMARY_GRACE_SECONDS = 30.0
#: How often in-flight shadows are checked against their experiments, and overdue samples written.
WATCH_INTERVAL_SECONDS = 1.0
#: How often the route inventory is re-read while experiments run.
INVENTORY_INTERVAL_SECONDS = 10.0
#: An inventory older than this is not trusted: nothing is sampled until the next read.
INVENTORY_STALE_SECONDS = 60.0
#: How often the day's spend is re-read from the results table.
SPEND_INTERVAL_SECONDS = 60.0
#: How long in-flight shadows may finish once a release handoff starts draining.
DRAIN_GRACE_SECONDS = 5.0
#: How long in-flight shadows may finish when the process stops.
STOP_GRACE_SECONDS = 2.0
#: How long the writer may take to store what is queued when the process stops.
WRITER_STOP_SECONDS = 5.0
#: Each kind of unexpected failure is logged at most this often, in seconds.
_FAILURE_LOG_INTERVAL = 60.0
#: The setting that streams a non-streaming chat request upstream (``ChatOptions.online``).
_FORCE_STREAMING_KEY = "force_chat_completions_streaming"


def primary_wait_seconds() -> float:
    """How long a sample waits for its user's arm before it is written as it stands.

    As long as the user's request may run under the current settings, plus a
    minute for its row to be logged: its response must start within
    ``REQUEST_TIMEOUT_SECONDS`` and may then stream for
    ``STREAM_REQUEST_TIMEOUT_SECONDS``, and a batch item's attempt may take an
    hour. Six hours when the stream cap is removed. The copy point shortens
    this to :data:`PRIMARY_GRACE_SECONDS` once the request is over. The
    shadow's arm needs no wait: it is written when the shadow ends, completing
    the row if the sample was written without it.
    """
    longest = longest_request_seconds()
    if longest is None:
        longest = UNCAPPED_PRIMARY_WAIT_SECONDS
    return max(longest, BATCH_ATTEMPT_SECONDS) + PRIMARY_WAIT_MARGIN_SECONDS


@dataclass(slots=True, eq=False)
class _Shadow:
    """One shadow in flight, and what its row needs once it ends."""

    experiment: Experiment
    #: The shadow's request id: the pair registry's key.
    key: str
    sample: ExperimentResult
    #: What the backoff and the per-target cap count the shadow against.
    target_key: str
    request: ShadowRequest
    services: ShadowServices
    #: Where it is sent: a Messages shadow's ``MessagesTarget``, any other's ``EngineDispatch``.
    dispatch: EngineDispatch | MessagesTarget
    #: When the request was captured, on the monotonic clock.
    captured_at: float
    keep_text: bool
    #: When its task began to replay the request.
    started_at: float | None = None
    #: Why the runner cancelled it, when it did.
    cancel_reason: str | None = None
    #: Whether its own timeout ended it.
    timed_out: bool = False
    settled: bool = False


class ExperimentRunner:
    """The experiments of one process: requests sampled, replayed in shadow, paired and stored."""

    def __init__(
        self,
        *,
        resolver: ExperimentResolver,
        store: ExperimentStore,
        runtime_settings: Any,
        live: LiveServices,
        model_router_registry: Any = None,
        op_store: Any = None,
    ) -> None:
        """Run the experiments *resolver* holds, storing their rows in *store*.

        Args:
            resolver: The experiments, as this process last read them.
            store: The results table.
            runtime_settings: The runtime settings, for the kill switch, the
                global in-flight cap and forced streaming; None reads the first
                two as their defaults (off).
            live: The live services a shadow reads, among them the shared
                router: the route inventory, and the router of a model whose
                own is the shared Fixed one.
            model_router_registry: The per-model routers, or None when every
                model routes through the shared router.
            op_store: The operational store, for the models' role overrides.
        """
        self._resolver = resolver
        self._store = store
        self._settings = runtime_settings
        self._live = live
        self._router = live.router
        self._registry = model_router_registry
        self._op_store = op_store
        self._usage = DailyUsage()
        #: The running experiments the last read of the day's spend covered.
        self._spend_read_for: frozenset[str] = frozenset()
        self._writer = ResultWriter(store, on_written=self._row_written)
        self._pairs = PairRegistry(self._writer.put)
        self._in_flight = InFlight()
        self._backoff = TargetBackoff()
        self._shadows: dict[asyncio.Task[None], _Shadow] = {}
        self._inventory: Inventory | None = None
        self._inventory_at = -float("inf")
        self._checks: dict[tuple[Any, ...], VariantCheck] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._drain_handle: asyncio.TimerHandle | None = None
        self._draining = False
        self._stopped = False
        #: When each kind of failure was last logged (:meth:`_log_failure`).
        self._failures_logged_at: dict[str, float] = {}
        #: What happened to the requests that reached the runner, by kind.
        self.counts: Counter[str] = Counter()

    # -- settings ---------------------------------------------------------------

    def _kill_switch_cached(self) -> tuple[bool, bool | None]:
        """Return ``(loaded, value)`` for this worker's cached ``experiments_enabled`` switch."""
        get_cached = getattr(self._settings, "get_cached", None)
        if not callable(get_cached):
            return False, None
        found, value = get_cached(EXPERIMENTS_ENABLED_KEY)
        if found and isinstance(value, bool):
            return True, value
        return False, None

    def _settings_stale(self) -> bool:
        """Whether ``runtime_settings`` has gone stale past :data:`STALE_AFTER_SECONDS`."""
        seconds_since_refresh = getattr(self._settings, "seconds_since_refresh", None)
        if not callable(seconds_since_refresh):
            return False
        age = seconds_since_refresh()
        return age is not None and age > STALE_AFTER_SECONDS

    def settings_fresh(self) -> bool:
        """Whether this worker's runtime settings cache has a fresh confirmed refresh."""
        if self._settings is None:
            return False
        seconds_since_refresh = getattr(self._settings, "seconds_since_refresh", None)
        if not callable(seconds_since_refresh):
            return True
        age = seconds_since_refresh()
        return (
            isinstance(age, int | float)
            and not isinstance(age, bool)
            and age <= STALE_AFTER_SECONDS
        )

    def _config_stale(self) -> bool:
        """Whether site configuration or runtime settings have gone stale."""
        return site_config_stale() or self._settings_stale()

    def _enabled(self) -> bool:
        """Whether experiments are on: the deployment offers them and the kill switch is on.

        Off while site configuration or runtime settings are stale
        (:meth:`_config_stale`), or while ``features.experiments`` is not ``true``
        (:func:`feature_enabled`), whatever the kill switch says; else the kill
        switch as last loaded, off until it was loaded.
        """
        if self._config_stale() or not feature_enabled():
            return False
        loaded, value = self._kill_switch_cached()
        return loaded and value is True

    def _stop_reason(self, experiment_id: str, *, now: datetime | None = None) -> str | None:
        """Why *experiment_id* must not run a shadow now, or ``None`` while it may."""
        if self._config_stale() or not self._resolver.ready():
            return "config_stale"
        if not self._enabled():
            return "experiments_off"
        record = self._resolver.get_record(experiment_id)
        if record is None:
            return "experiment_deleted"
        if is_research_id(experiment_id) and (
            site_reports().research_platform is None
            or not record.experiment.filters.research_consent_only
        ):
            return "experiments_off"
        inactive = inactive_reason(record.experiment, now or datetime.now(UTC))
        return None if inactive is None else f"experiment_{inactive}"

    def _max_in_flight(self) -> int:
        get_cached = getattr(self._settings, "get_cached", None)
        if callable(get_cached):
            found, value = get_cached(MAX_IN_FLIGHT_KEY)
            if found and isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        return DEFAULT_MAX_IN_FLIGHT

    async def _force_streaming(self) -> bool:
        get_bool = getattr(self._settings, "get_bool", None)
        if not callable(get_bool):
            return False
        try:
            return bool(await get_bool(_FORCE_STREAMING_KEY))
        except Exception:
            return False

    def _accepting(self) -> bool:
        return not self._stopped and not self._draining

    def watching(self) -> bool:
        """Whether this process copies requests now: experiments on, and not stopping.

        Read for every request a route could copy, so it reads only cached state.
        """
        return self._accepting() and self._enabled()

    @property
    def running(self) -> tuple[asyncio.Task[None], ...]:
        """The shadows in flight."""
        return tuple(self._shadows)

    # -- the copy -----------------------------------------------------------------

    async def capture(self, capture: Capture) -> ExperimentFork | None:
        """Sample *capture* and start its shadow, or open its sample as declined.

        Never raises: whatever goes wrong here leaves the user's request as it
        was.

        Returns:
            The sample's mark when an experiment sampled the request, whether
            or not a shadow was started; None when none did.
        """
        try:
            return await self._capture(capture)
        except Exception:
            self.counts["capture_error"] += 1
            self._log_failure(
                "capture",
                "Experiment: capturing a request to %s failed; the request is unaffected",
                capture.origin.route_path,
            )
            return None

    def _log_failure(self, kind: str, message: str, *args: Any) -> None:
        """Log the exception being handled, at most once a minute for each *kind* of failure."""
        now = time.monotonic()
        if now - self._failures_logged_at.get(kind, -float("inf")) < _FAILURE_LOG_INTERVAL:
            return
        self._failures_logged_at[kind] = now
        logger.exception(message, *args)

    async def _capture(self, capture: Capture) -> ExperimentFork | None:
        if not self.watching():
            return None
        model = capture.body.get("model")
        if capture.surface == SURFACE_MESSAGES and isinstance(model, str):
            # As the Messages execution reads it: an Anthropic name, or one
            # marked for the long context, names the gateway's model.
            model = resolve_anthropic_alias(model)
        active_table = resolve_active_live_routing_table(self._live, self._router)
        if active_table is not None:
            bundle = active_table.resolve(model) if isinstance(model, str) else None
            if (
                bundle is None
                or bundle.model_type == "embedding"
                or active_table.is_model_retired(bundle.model_id)
            ):
                return None
            route = bundle.route
            source_model = bundle.model_id
        else:
            routes = getattr(self._router, "routes", None)
            route = (
                routes.get(model) if isinstance(model, str) and isinstance(routes, dict) else None
            )
            if route is None:
                # Not a routed model: an auto model, an embedding model, or none.
                return None
            source_model = route_canonical_model_id(route, model)
        now = datetime.now(UTC)
        experiments = self._resolver.experiments_for_model(source_model, now=now)
        if not experiments:
            return None
        user_ctx = capture.user_ctx
        # Cached on the request, as every later reader of it finds it.
        ip = capture.origin.ip
        affinity = derive_affinity_key(
            user_ctx.get("auth_key_hash"), ip, grant_id=user_ctx.get("agent_grant_id")
        )
        declared = session_identity(capture.origin.headers, capture.body)
        session_id = declared.session_id if declared is not None else None
        request_id = (req_ctx.get() or {}).get("request_id") or secrets.token_hex(12)
        features: RequestFeatures | None = None
        for experiment in experiments:
            # An old row may still be running when a site removes the platform.
            # Never replay it without both a mounted platform and a consent filter.
            if is_research_id(experiment.experiment_id) and (
                site_reports().research_platform is None
                or not experiment.filters.research_consent_only
            ):
                continue
            unit = unit_key(
                experiment.sample_by,
                request_id=str(request_id),
                caller=user_ctx.get("user_id"),
                affinity_key=affinity,
                session_id=session_id,
            )
            if not is_sampled(experiment.rate, experiment.salt, unit):
                continue
            if features is None:
                check = spend_check_of(user_ctx)
                features = RequestFeatures(
                    surface=capture.surface,
                    role=user_ctx.get("role") or DEFAULT_ROLE,
                    user_id=user_ctx.get("user_id"),
                    project_id=user_ctx.get("project_id"),
                    organization_id=getattr(check, "organization_id", None),
                    research_consent_at=user_ctx.get("research_consent_at"),
                    received_at=now,
                    stream=capture.batch is None and requested_stream(capture.body.get("stream")),
                    source="batch" if capture.batch is not None else "interactive",
                    prompt_chars=prompt_chars(capture.surface, dict(capture.body)),
                )
            if rejection(experiment.filters, features) is not None:
                continue
            return await self._start(
                experiment,
                capture,
                unit=unit,
                features=features,
                model=model,
                route=route,
                source_model=source_model,
                ip=ip,
                now=now,
            )
        return None

    async def _start(
        self,
        experiment: Experiment,
        capture: Capture,
        *,
        unit: str,
        features: RequestFeatures,
        model: str,
        route: Any,
        source_model: str,
        ip: ClientIpInfo,
        now: datetime,
    ) -> ExperimentFork | None:
        """Start the shadow of a sampled request, or open its sample as declined.

        *model* is the name the request's route is found by, aliases of the
        Messages API resolved; *source_model* the route's canonical model.
        """
        if self._pairs.full:
            self.counts["registry_full"] += 1
            return None
        check = self._variant_check(experiment)
        if check is None:
            # No route inventory to judge the variant by yet: not a sample.
            self.counts["no_inventory"] += 1
            return None
        try:
            messages, needs = await self._request_needs(capture, route, features)
        except Exception:
            # A body its own execution refuses: the request has no answer to compare.
            self.counts["unreadable_body"] += 1
            return None
        if not self._accepting() or self._stop_reason(experiment.experiment_id) is not None:
            return None
        prompt = experiment.variant if isinstance(experiment.variant, PromptVariant) else None
        prompt_decline: str | None = None
        if prompt is not None:
            try:
                needs = self._shadow_needs(capture, prompt, needs)
            except PromptNotEditable:
                # Run with half of the change, or none, it would not be the variant.
                prompt_decline = "prompt_not_editable"
            except Exception:
                # The body was just read without fault, so this is a fault in
                # making the change: counted apart, and logged.
                self.counts["prompt_change_failed"] += 1
                self._log_failure(
                    "prompt_change",
                    "Experiment %s: changing the prompt of a request to %s failed; "
                    "the request is unaffected",
                    experiment.experiment_id,
                    capture.origin.route_path,
                )
                return None
        active_table = resolve_active_live_routing_table(self._live, self._router)
        plan = plan_engine(
            experiment,
            check,
            unit,
            needs,
            router=self._router,
            registry=self._registry,
            live_table=active_table,
        )
        reason = prompt_decline or plan.decline
        if (
            reason is None
            and capture.surface == SURFACE_MESSAGES
            and await may_reroute_small_call(model, route, capture.body)
        ):
            # The user's request may be served by another model, which a
            # shadow of this one would not compare with.
            reason = "rerouted"
        if not self._accepting() or self._stop_reason(experiment.experiment_id) is not None:
            return None
        if reason is None and self._backoff.remaining(plan.target_key) > 0:
            reason = "backoff"
        if reason is None:
            reason = self._usage.exhausted(experiment)
        if reason is None:
            reason = self._in_flight.try_acquire(
                experiment.experiment_id,
                plan.target_key,
                total_limit=self._max_in_flight(),
                experiment_limit=experiment.effective_max_in_flight,
                target_limit=(
                    SHARED_CAPACITY_MAX_IN_FLIGHT if experiment.allow_shared_capacity else None
                ),
            )

        shadow_id = new_shadow_request_id()
        priority = shadow_priority(experiment.priority, needs.context_tokens)
        variant = experiment.variant
        target = getattr(variant, "target", None)
        sample = ExperimentResult(
            experiment_id=experiment.experiment_id,
            experiment_version=experiment.version,
            variant_kind=variant.kind,
            shadow_request_id=shadow_id,
            source_model=source_model,
            surface=capture.surface,
            stream=features.stream,
            target_mode=getattr(target, "mode", None),
            target_model=getattr(target, "model", None),
            target_route_id=plan.route.route_id if plan.route is not None else None,
            request_source=features.source,
            user_id=features.user_id,
            role=features.role,
            prompt_chars=features.prompt_chars,
            store_text=experiment.store_text,
            metadata={"priority": experiment.priority, "upstream_priority": priority},
            created_at=now,
        )
        wait_s = primary_wait_seconds()
        fork = ExperimentFork(
            experiment_id=experiment.experiment_id,
            experiment_version=experiment.version,
            shadow_request_id=shadow_id,
        )

        target_lease: Any | None = None
        if reason is None:
            target_ok, target_lease = acquire_shadow_target_lease(
                active_table,
                target_model=plan.target_model,
                adapter=plan.route.adapter if plan.route is not None else None,
                router=plan.router,
            )
            if not target_ok:
                self._in_flight.release(experiment.experiment_id, plan.target_key)
                reason = "target_unavailable"

        if reason is not None:
            sample = dataclasses.replace(sample, decline_reason=reason)
            if not self._pairs.open_declined(shadow_id, sample, wait_s=wait_s):
                self.counts["registry_full"] += 1
                return None
            self.counts[f"declined:{reason}"] += 1
            return fork

        keep_text = self._store.keeps_text(sample)
        if keep_text:
            sample = dataclasses.replace(sample, prompt_text=_prompt_text(messages))
        dispatch: EngineDispatch | MessagesTarget | None = None
        pair_opened = False
        job: _Shadow | None = None
        task_ref: list[asyncio.Task[None]] = []

        def _before_dispatch() -> None:
            stop_reason = self._stop_reason(experiment.experiment_id)
            if stop_reason is None:
                return
            if job is not None:
                job.cancel_reason = job.cancel_reason or stop_reason
            current: asyncio.Task[Any] | None = None
            with contextlib.suppress(RuntimeError):
                current = asyncio.current_task()
            if task_ref and not task_ref[0].done() and current is not task_ref[0]:
                task_ref[0].cancel()
            raise asyncio.CancelledError(stop_reason)

        try:
            dispatch = (
                MessagesTarget(
                    plan,
                    experiment_id=experiment.experiment_id,
                    registry=self._registry,
                    bundle_lease=target_lease,
                    live_table=active_table,
                    before_dispatch=_before_dispatch,
                )
                if capture.surface == SURFACE_MESSAGES
                else EngineDispatch(
                    plan,
                    experiment_id=experiment.experiment_id,
                    registry=self._registry,
                    bundle_lease=target_lease,
                    live_table=active_table,
                    before_dispatch=_before_dispatch,
                )
            )
            target_lease = None
            request = ShadowRequest(
                surface=capture.surface,
                body=capture.raw_body,
                origin=_shadow_origin(capture.origin, ip),
                user_ctx=shadow_caller(
                    capture.user_ctx, experiment_id=experiment.experiment_id, client_ip=ip
                ),
                batch=capture.batch,
                shadow=ShadowRun(
                    experiment_id=experiment.experiment_id,
                    experiment_version=experiment.version,
                    variant_kind=variant.kind,
                    request_id=shadow_id,
                ),
                prompt=prompt,
            )
            services = shadow_services(
                self._live, dispatch, batch=capture.batch is not None, surface=capture.surface
            )
            if not self._pairs.open(shadow_id, sample, wait_s=wait_s):
                dispatch.release()
                self._in_flight.release(experiment.experiment_id, plan.target_key)
                self.counts["registry_full"] += 1
                return None
            pair_opened = True
            self._usage.add_copy(experiment.experiment_id, day=_row_day(sample))
            job = _Shadow(
                experiment=experiment,
                key=shadow_id,
                sample=sample,
                target_key=plan.target_key,
                request=request,
                services=services,
                dispatch=dispatch,
                captured_at=time.monotonic(),
                keep_text=keep_text,
            )
            context = shadow_context(
                experiment_id=experiment.experiment_id,
                shadow_request_id=shadow_id,
                role=features.role,
                priority=priority,
                primary_context=req_ctx.get() or {},
            )
            loop = asyncio.get_running_loop()
            coro = self._run(job)
            try:
                task = loop.create_task(
                    coro, name=f"experiment:{experiment.experiment_id}", context=context
                )
            except BaseException:
                coro.close()
                raise
        except BaseException:
            if pair_opened:
                self._pairs.discard(shadow_id)
            if dispatch is not None:
                dispatch.release()
            elif target_lease is not None:
                target_lease.release()
            self._in_flight.release(experiment.experiment_id, plan.target_key)
            raise
        task_ref.append(task)
        dispatch.bind_task(task)
        self._shadows[task] = job
        task.add_done_callback(self._shadow_done)
        self.counts["shadowed"] += 1
        return fork

    async def _request_needs(
        self, capture: Capture, route: Any, features: RequestFeatures
    ) -> tuple[list[dict[str, Any]], RequestNeeds]:
        """The messages a request is logged with, and what it asks of the route serving it.

        Raises on a body its own execution would refuse. A Messages request is
        read as the Messages execution reads it: its tools, the media its
        blocks carry (``message_modalities``) and its prompt's tokens with the
        system prompt (``prefill_inputs``), asking no structured output, which
        a route translating to chat is not sent. Its stream mode leaves no
        route out: a request an admission process answers goes there as a
        stream either way, the adapter reading a non-streaming one to its end
        (``OpenAICompatAdapter.chat_completion``).
        """
        if capture.surface == SURFACE_MESSAGES:
            body = dict(capture.body)
            prompt, tools = prefill_inputs(body)
            needs = RequestNeeds(
                tools=bool(tools),
                modalities=message_modalities(body),
                context_tokens=estimate_prefill_tokens(prompt, tools=tools),
                streams=True,
            )
            raw = body.get("messages")
            logged = [m for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []
            return logged, needs
        messages, params = request_messages(capture.surface, capture.body)
        streams = await self._streams_upstream(capture, route, features.stream, params)
        return messages, request_needs(messages, params, streams=streams)

    def _shadow_needs(
        self, capture: Capture, prompt: PromptVariant, needs: RequestNeeds
    ) -> RequestNeeds:
        """What the request asks of its route once its prompt carries *prompt*'s change.

        As *needs*, but with the prompt sized again, the added text included, so a
        target is not sent a prompt past its context window. Changes nothing it
        reads: the user's handler reads the same body next.

        Raises:
            PromptNotEditable: The request has no place for the change.
        """
        if capture.surface == SURFACE_MESSAGES:
            prompt_text, tools = prefill_inputs(
                change_prompt(SURFACE_MESSAGES, capture.body, prompt)
            )
            return dataclasses.replace(
                needs, context_tokens=estimate_prefill_tokens(prompt_text, tools=tools)
            )
        messages, params = request_messages(
            capture.surface, change_prompt(capture.surface, capture.body, prompt)
        )
        return request_needs(messages, params, streams=needs.streams)

    async def _streams_upstream(
        self, capture: Capture, route: Any, requested: bool, params: Mapping[str, Any]
    ) -> bool:
        """Whether the request goes upstream as a stream, as its execution will decide.

        A batch item never streams; a stream asked for always does. Of the
        rest, a Responses request is answered as asked (``ChatOptions.delegated``),
        while a chat or completions request is streamed and buffered when
        ``force_chat_completions_streaming`` is on, or when an engine's admission
        process answers for its model and it asks for no JSON format
        (``ChatOptions.online``).
        """
        if capture.batch is not None:
            return False
        if requested:
            return True
        if capture.surface == "responses":
            return False
        if await self._force_streaming():
            return True
        return requested_format(dict(params)) is None and any(
            getattr(adapter.config, "admission", None) is not None
            for adapter, _weight in getattr(route, "adapters", None) or ()
        )

    def _variant_check(self, experiment: Experiment) -> VariantCheck | None:
        """The experiment's variant judged against the current inventory; None without one."""
        inventory = self._inventory
        if inventory is None or time.monotonic() - self._inventory_at > INVENTORY_STALE_SECONDS:
            return None
        key = (
            experiment.experiment_id,
            experiment.version,
            experiment.created_at,
            experiment.variant,
            experiment.allow_shared_capacity,
        )
        check = self._checks.get(key)
        if check is None:
            check = check_variant(
                self._router,
                experiment,
                inventory,
                text_storage=self._store.persist_text,
                with_warnings=False,
            )
            self._checks[key] = check
        return check

    # -- the shadow -----------------------------------------------------------------

    async def _run(self, job: _Shadow) -> None:
        """Replay the request in shadow, read all of it, and record how it ended."""
        reason = self._stop_reason(job.experiment.experiment_id)
        if reason is not None:
            job.cancel_reason = job.cancel_reason or reason
            self._settle(job, asyncio.CancelledError(reason))
            return
        timeout = asyncio.timeout(job.experiment.caps.timeout_s)
        try:
            async with timeout:
                job.started_at = time.monotonic()
                await replay(job.request, job.services, timeout_probe=timeout.expired)
        except asyncio.CancelledError as exc:
            self._finish(job, timeout, exc)
            raise
        except Exception as exc:
            self._finish(job, timeout, exc)
        else:
            if job.cancel_reason is not None:
                self._finish(job, timeout, asyncio.CancelledError(job.cancel_reason))
            else:
                self._finish(job, timeout, None)

    def _finish(
        self, job: _Shadow, timeout: asyncio.Timeout, failure: BaseException | None
    ) -> None:
        job.timed_out = timeout.expired()
        if not job.settled:
            self._settle(job, failure)

    def _settle(self, job: _Shadow, failure: BaseException | None) -> None:
        """Release the shadow's caps and hand its arm to the pair registry."""
        job.settled = True
        job.dispatch.release()
        experiment_id = job.experiment.experiment_id
        self._in_flight.release(experiment_id, job.target_key)
        try:
            outcome, answer = self._outcome(job, failure)
            verdict = observe.counts_against_target(outcome)
            if verdict is not None:
                self._backoff.record(job.target_key, failed=verdict)
            self._usage.add_cost(experiment_id, outcome.cost_usd, day=_row_day(job.sample))
            outcome = self._digested(outcome, answer, keep_text=job.keep_text)
            self.counts[f"shadow:{outcome.status}"] += 1
        except Exception:
            logger.exception("Experiment %s: reading shadow %s failed", experiment_id, job.key)
            outcome = ShadowOutcome(status=observe.STATUS_ERROR, error_class="unreadable")
        if job.services.logger.extra_rows:
            self.counts["shadow_extra_rows"] += job.services.logger.extra_rows
        self._pairs.add_shadow(job.key, outcome, sample=job.sample)

    def _outcome(
        self, job: _Shadow, failure: BaseException | None
    ) -> tuple[ShadowOutcome, observe.Answer]:
        started_after_ms = (
            None
            if job.started_at is None
            else max(0, int((job.started_at - job.captured_at) * 1000))
        )
        override: observe.Failure | None = None
        if job.timed_out:
            override = observe.Failure(observe.STATUS_TIMEOUT, "timeout")
        elif isinstance(failure, asyncio.CancelledError):
            override = observe.Failure(observe.STATUS_CANCELLED, job.cancel_reason or "cancelled")
        return observe.shadow_outcome(
            job.services.logger.row,
            raised=failure if override is None else None,
            target_error=job.dispatch.target_error,
            override=override,
            started_after_ms=started_after_ms,
            served_model=job.dispatch.plan.target_model,
        )

    def _digested(self, arm: ArmOutcome, answer: observe.Answer, *, keep_text: bool) -> ArmOutcome:
        """*arm* with its answer's length and keyed hash, and the text only if kept."""
        if answer.text is None:
            return arm
        _, digest = self._store.digest(answer.text)
        return dataclasses.replace(
            arm,
            response_chars=answer.chars,
            response_hash=digest,
            response_text=answer.text if keep_text else None,
        )

    def _shadow_done(self, task: asyncio.Task[None]) -> None:
        job = self._shadows.pop(task, None)
        if job is not None and not job.settled:
            # Cancelled before its first step: nothing ran, but its caps and
            # sample are still held.
            self._settle(job, asyncio.CancelledError())
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "Experiment shadow ended with an unexpected error", exc_info=task.exception()
            )

    def _cancel_all(self, reason: str) -> int:
        """Cancel every shadow in flight, recording *reason*; return how many."""
        cancelled = 0
        for task, job in list(self._shadows.items()):
            if not task.done():
                job.cancel_reason = job.cancel_reason or reason
                task.cancel()
                cancelled += 1
        return cancelled

    # -- the user's arm ------------------------------------------------------------

    def observe_log(
        self, fork: ExperimentFork, request_id: str, log_data: Mapping[str, Any]
    ) -> None:
        """Take the user's arm from a row its sampled request logs.

        Called by the request logger, before the row is queued, for every row
        of a request that carries a sample's mark; the first row is the arm.
        """
        key = fork.shadow_request_id
        sample = self._pairs.sample(key)
        if sample is None:
            return
        try:
            arm, answer = observe.row_outcome(log_data)
            arm = self._digested(arm, answer, keep_text=self._store.keeps_text(sample))
        except Exception:
            logger.exception(
                "Experiment %s: reading request %s's row failed", fork.experiment_id, request_id
            )
            arm = ArmOutcome(status_code=_status_of(log_data))
        self._pairs.add_primary(key, arm, primary_request_id=request_id)

    def primary_ended(self, fork: ExperimentFork, *, arm: ArmOutcome | None = None) -> None:
        """The sampled request is over: take *arm* unless its row came, or wait briefly for it.

        Never raises: called from the copy point as the request ends.

        Args:
            fork: The sample's mark.
            arm: How the request ended, when it raised, which some failures do
                without logging a row; taken only when no row came first.
        """
        try:
            self._pairs.primary_ended(
                fork.shadow_request_id, grace_s=PRIMARY_GRACE_SECONDS, arm=arm
            )
        except Exception:
            logger.debug("Experiment %s: ending a sample failed", fork.experiment_id, exc_info=True)

    # -- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        """Start the writer, the watch loop and the refresh loop."""
        if self._tasks:
            return
        self._stopped = False
        self._writer.start()
        self._tasks = [
            asyncio.create_task(
                self._watch_loop(), name="experiment_watch", context=contextvars.Context()
            ),
            asyncio.create_task(
                self._refresh_loop(), name="experiment_refresh", context=contextvars.Context()
            ),
        ]

    async def stop(
        self,
        *,
        grace_s: float = STOP_GRACE_SECONDS,
        writer_timeout_s: float = WRITER_STOP_SECONDS,
    ) -> None:
        """Stop copying, let shadows finish for *grace_s*, then cancel them and store every row."""
        self._stopped = True
        if self._drain_handle is not None:
            self._drain_handle.cancel()
            self._drain_handle = None
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        shadows = list(self._shadows)
        if shadows:
            _done, pending = await asyncio.wait(shadows, timeout=grace_s)
            if pending:
                self._cancel_all("shutdown")
                await asyncio.gather(*pending, return_exceptions=True)
        self._pairs.flush()
        await self._writer.stop(timeout_s=writer_timeout_s)

    def set_draining(self, draining: bool) -> None:
        """Stop copying while a release handoff drains, and cancel shadows after a grace."""
        self._draining = draining
        if self._drain_handle is not None:
            self._drain_handle.cancel()
            self._drain_handle = None
        if not draining or not self._shadows:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._cancel_all("draining")
            return
        self._drain_handle = loop.call_later(DRAIN_GRACE_SECONDS, self._cancel_all, "draining")

    def handoff_report(self) -> dict[str, Any]:
        """What a release handoff waits for: shadows running and rows not yet written.

        Samples still waiting for their user's arm do not hold a handoff up:
        once no request is in flight none will come, and they are written when
        the process stops. Also exposes this worker's live opt-in, config
        validity/freshness, local kill-switch confirmation, and watching state
        so operators can verify per-replica rollback drain.
        """
        running = len(self._shadows)
        unwritten = self._writer.unwritten
        loaded, cached_enabled = self._kill_switch_cached()
        return {
            "runner_configured": True,
            "site_config_valid": site_config_valid(),
            "site_config_fresh": not site_config_stale(),
            "settings_fresh": self.settings_fresh(),
            "snapshot_fresh": self._resolver.ready(),
            "kill_switch_loaded": loaded,
            "kill_switch_off": loaded and cached_enabled is False,
            "feature_enabled": feature_enabled(),
            "enabled": self._enabled(),
            "watching": self.watching(),
            "running": running,
            "pending_pairs": len(self._pairs),
            "unwritten": unwritten,
            "written": self._writer.written,
            "dropped": self._writer.dropped,
            "finished": running == 0 and unwritten == 0,
        }

    def status(self) -> dict[str, Any]:
        """This process's experiments as they stand, for diagnostics."""
        report = self.handoff_report()
        top_level = (
            "runner_configured",
            "site_config_valid",
            "site_config_fresh",
            "settings_fresh",
            "snapshot_fresh",
            "kill_switch_loaded",
            "kill_switch_off",
            "feature_enabled",
            "enabled",
            "watching",
        )
        return {
            **{k: report[k] for k in top_level},
            "draining": self._draining,
            "in_flight": self._in_flight.total,
            "backing_off": self._backoff.backing_off(),
            "inventory_age_s": (
                None if self._inventory is None else round(time.monotonic() - self._inventory_at, 3)
            ),
            "counts": dict(self.counts),
            **{f"handoff_{k}": v for k, v in report.items() if k not in top_level},
        }

    # -- background loops --------------------------------------------------------------

    async def _watch_loop(self) -> None:
        while True:
            await asyncio.sleep(WATCH_INTERVAL_SECONDS)
            try:
                self.watch_once()
            except Exception:
                logger.exception("Experiment watch failed")

    def watch_once(self) -> None:
        """Cancel shadows whose experiment no longer runs, and write overdue samples."""
        if self._shadows:
            if self._config_stale() or not self._resolver.ready():
                self._cancel_all("config_stale")
            elif not self._enabled():
                self._cancel_all("experiments_off")
            else:
                now = datetime.now(UTC)
                for task, job in list(self._shadows.items()):
                    reason = self._stop_reason(job.experiment.experiment_id, now=now)
                    if reason is not None and not task.done():
                        job.cancel_reason = job.cancel_reason or reason
                        task.cancel()
        self._pairs.sweep()

    def _wanted(self) -> bool:
        """Whether this process may copy anything soon: experiments on and one running."""
        if self._stopped or not self._enabled():
            return False
        return bool(self._running_experiments())

    def _running_experiments(self) -> frozenset[str]:
        return frozenset(
            experiment_id
            for experiment_id, record in self._resolver.list_records().items()
            if record.experiment.state == "running"
        )

    async def _refresh_loop(self) -> None:
        spend_due = 0.0
        while True:
            if self._wanted():
                try:
                    await self.refresh_inventory()
                except Exception:
                    logger.warning("Experiment: reading the route inventory failed", exc_info=True)
                # An experiment that has started running since the last read
                # is read now, not up to a minute later: until then this
                # process would count only its own shadows of it.
                if (
                    time.monotonic() >= spend_due
                    or not self._running_experiments() <= self._spend_read_for
                ):
                    try:
                        await self.refresh_spend()
                        spend_due = time.monotonic() + SPEND_INTERVAL_SECONDS
                    except Exception:
                        logger.warning("Experiment: reading today's spend failed", exc_info=True)
            await asyncio.sleep(INVENTORY_INTERVAL_SECONDS)

    async def refresh_inventory(self) -> None:
        """Re-read the route table and who it serves."""
        self._inventory = await load_inventory(
            self._router,
            self._op_store,
            live_table=resolve_active_live_routing_table(self._live, self._router),
        )
        self._inventory_at = time.monotonic()
        self._checks = {}

    async def refresh_spend(self) -> None:
        """Re-read what each running experiment's shadows cost today."""
        mark = self._usage.mark()
        epochs = {
            experiment_id: record.experiment.results_since(mark.at)
            for experiment_id, record in self._resolver.list_records().items()
            if record.experiment.state == "running"
        }
        if epochs:
            totals = await self._store.spend_today(epochs, now=mark.at)
            self._usage.set_totals(totals, mark, experiments=epochs)
        self._spend_read_for = frozenset(epochs)

    def _row_written(self, sample: ExperimentResult) -> None:
        """Note a row written with its shadow's arm: the table's totals hold that shadow now.

        A shadow's arm is written once (``PairRegistry``); a later write of its
        row adds only the user's arm.
        """
        if sample.shadow is not None:
            self._usage.add_written(
                sample.experiment_id, sample.shadow.cost_usd, day=_row_day(sample)
            )


def _shadow_origin(origin: ClientOrigin, ip: ClientIpInfo) -> ClientOrigin:
    """*origin* as a shadow's: no route pin or probe marker, and its address as a value.

    Holding the address, not the means to resolve it, the shadow keeps no
    reference to the user's request.
    """
    trimmed = origin.without("x-route-pin").without("x-probe")
    return dataclasses.replace(trimmed, resolve_ip=lambda: ip)


def _row_day(sample: ExperimentResult) -> date | None:
    """The UTC day *sample*'s row is dated, which its shadow counts toward; None for today."""
    created = sample.created_at
    return created.astimezone(UTC).date() if created is not None else None


def _status_of(log_data: Mapping[str, Any]) -> int | None:
    status = log_data.get("status_code")
    return status if isinstance(status, int) and not isinstance(status, bool) else None


#: Inline media shorter than this is kept: a marker would save next to nothing.
_MIN_OMITTED_MEDIA_CHARS = 1024
#: The start of a base64 data URL, up to its data.
_BASE64_DATA_URL = re.compile(r"data:[^,\s]{0,256};base64,", re.IGNORECASE)
#: Possessive (``*+``): a long value that is not base64 at its end must not be tried again and again.
_BASE64 = re.compile(r"[A-Za-z0-9+/_-]*+={0,2}")
#: How deep a content part is followed for its media (a tool result's image is four deep).
_MAX_PART_DEPTH = 8


def _holds_no_media(part_type: Any) -> bool:
    """Whether a part of this type is text, or a model's own: kept whole."""
    return isinstance(part_type, str) and (
        part_type in ("text", "thinking", "redacted_thinking") or part_type.endswith("tool_use")
    )


def _media_marker(node: dict[str, Any] | list[Any], key: Any, value: str) -> str | None:
    """What stands for *value*, held by *node* under *key*, or None when it is not inline media.

    Media is a base64 data URL, or bare base64 where a part is defined to hold
    it: a file's ``file_data``, a base64 source and an audio part's ``data``. It
    is base64 to its end: a string that goes on in words is text, and is kept.
    """
    if len(value) < _MIN_OMITTED_MEDIA_CHARS or key in ("text", "content"):
        return None
    url = _BASE64_DATA_URL.match(value)
    if url is None and not (
        key == "file_data"
        or (
            key == "data"
            and isinstance(node, dict)
            and (node.get("type") == "base64" or "format" in node)
        )
    ):
        return None
    prefix = url.group() if url else ""
    if not _BASE64.fullmatch(value, len(prefix)):
        return None
    return f"{prefix}[omitted: {len(value)} chars]"


def _without_inline_media(node: Any, depth: int = 0) -> Any:
    """*node*, a message's content or a part of it, with a marker for the data of inline media.

    Text stays as it was sent, a plain-text document's and a tool's included,
    and so do links to media. *node* is not modified; only what changes is copied.
    """
    if depth >= _MAX_PART_DEPTH or not isinstance(node, dict | list):
        return node
    if isinstance(node, dict) and _holds_no_media(node.get("type")):
        return node
    out = node
    for key, value in node.items() if isinstance(node, dict) else enumerate(node):
        if isinstance(value, str):
            # A bare string in the content itself is text.
            new: Any = (_media_marker(node, key, value) if depth else None) or value
        else:
            new = _without_inline_media(value, depth + 1)
        if new is not value:
            if out is node:
                out = node.copy()
            out[key] = new
    return out


def _prompt_text(messages: list[dict[str, Any]]) -> str | None:
    """The prompt as ``api_logs`` keeps it (its messages, as JSON), without inline media.

    A client sends its images again on every turn, and base64 does not compress
    in the database: kept here, they would outweigh every sample's text. The
    request log has them, if it has the request (``primary_request_id``).

    Messages past :data:`LOGGED_CONTENT_MAX_CHARS` are left out: the store
    bounds the text there anyway.
    """
    parts: list[str] = []
    size = 2
    for message in messages:
        try:
            content = message.get("content")
            kept = _without_inline_media(content)
            if kept is not content:
                message = {**message, "content": kept}
            piece = json.dumps(message, ensure_ascii=False, default=str)
        except Exception:
            continue
        parts.append(piece)
        size += len(piece) + 1
        if size > LOGGED_CONTENT_MAX_CHARS:
            break
    with contextlib.suppress(Exception):
        return "[" + ",".join(parts) + "]"
    return None
