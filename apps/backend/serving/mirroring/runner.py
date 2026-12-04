"""Forking copies of sampled requests, and pairing each with the user's request.

:class:`TrafficMirror` is the data plane of one process. ``execute_chat`` asks
:meth:`TrafficMirror.watches` whether any running test copies the model a
request was routed to; only then does it build a :class:`ForkRequest` and call
:meth:`TrafficMirror.maybe_fork`, after every check the request had to pass
and before the user's request is sent. The fork is synchronous: it samples,
filters and checks the caps, then either starts the copy as a task of its own
or records why it did not, and returns the tag the user's ``api_logs`` row
carries. It never awaits and never raises.

The copy runs in a fresh context (:mod:`serving.mirroring.context`), outside
the request's cancel scopes, with the test's own timeout. In route mode it
runs on exactly one route, through a :class:`~routing.backends_leaf.LeafBackend`
that touches no routing state; in router mode it goes through the target
model's own router, which learns from it as from any request, and the copy's
routing observation is sent to that router. Nothing waits for a copy, and
every way a copy can end becomes its arm of the row.

The user's arm comes from the row the request logs: the request logger hands
each payload to :meth:`TrafficMirror.observe_log` before queueing it. The
pair registry (:mod:`serving.mirroring.pairs`) completes each row and the
results writer (:mod:`serving.mirroring.writer`) stores it.

A watch loop cancels copies within about a second of their test stopping or
mirroring being switched off, and writes the samples whose user's arm never
came. A refresh loop re-reads the route inventory every 10 seconds and the
day's spend every minute, while mirroring is on and a test runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from routing import prefill_load
from routing.backends_leaf import LeafBackend
from routing.dispatch import binding_for_adapter
from routing.endpoint_health import http_status_of
from routing.protocols import RoutingRequestOptions
from routing.telemetry import adapter_pricing_snapshot, is_uncharged_failure
from serving.adapters.engine_admission import admission_context
from serving.config.traffic_mirrors import (
    MAX_IN_FLIGHT_KEY,
    MIRRORING_ENABLED_KEY,
    SHARED_CAPACITY_MAX_IN_FLIGHT,
    inactive_reason,
)
from serving.mirroring import observe
from serving.mirroring.caps import DailyUsage, InFlight, TargetBackoff
from serving.mirroring.context import (
    copy_priority,
    mirror_context,
    namespaced,
    new_mirror_request_id,
)
from serving.mirroring.filters import DEFAULT_ROLE, RequestFeatures, prompt_chars, rejection
from serving.mirroring.pairs import PairRegistry
from serving.mirroring.sampler import is_sampled, unit_key, weighted_pick
from serving.mirroring.targets import (
    Inventory,
    RequestNeeds,
    Route,
    TargetCheck,
    build_inventory,
    capability_gap,
    check_target,
    load_inventory,
)
from serving.mirroring.writer import ResultWriter
from serving.protocols.structured_output import requested_format
from serving.servers.middleware.timeout import longest_request_seconds
from serving.servers.streaming_response import close_body
from serving.storage.bounded_log import LOGGED_CONTENT_MAX_CHARS
from serving.storage.traffic_mirror_store import ArmOutcome, MirrorOutcome, MirrorSample
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.token_utils import normalize_usage

if TYPE_CHECKING:
    from collections.abc import Mapping

    from serving.config.traffic_mirrors import TrafficMirrorResolver, TrafficMirrorTest
    from serving.storage.traffic_mirror_store import TrafficMirrorStore

logger = get_logger(__name__)

#: Copies one process runs at once when the setting cannot be read.
DEFAULT_MAX_IN_FLIGHT = 8
#: How long a batch item's attempt may run (``SchedulerTimings.attempt_timeout_seconds``).
BATCH_ATTEMPT_SECONDS = 3600.0
#: How long a sample waits for its user's arm when no stream cap bounds the request.
UNCAPPED_PRIMARY_WAIT_SECONDS = 6 * 3600.0
#: How much longer than its user's request may run a sample waits for that request's row.
PRIMARY_WAIT_MARGIN_SECONDS = 60.0
#: How often in-flight copies are checked against their tests, and overdue samples written.
WATCH_INTERVAL_SECONDS = 1.0
#: How often the route inventory is re-read while mirroring runs.
INVENTORY_INTERVAL_SECONDS = 10.0
#: An inventory older than this is not trusted: nothing is sampled until the next read.
INVENTORY_STALE_SECONDS = 60.0
#: How often the day's spend is re-read from the results table.
SPEND_INTERVAL_SECONDS = 60.0
#: How long in-flight copies may finish once a release handoff starts draining.
DRAIN_GRACE_SECONDS = 5.0
#: How long in-flight copies may finish when the process stops.
STOP_GRACE_SECONDS = 2.0
#: How long the writer may take to store what is queued when the process stops.
WRITER_STOP_SECONDS = 5.0
#: Failures to fork are logged at most this often, in seconds.
_FAILURE_LOG_INTERVAL = 60.0


def primary_wait_seconds() -> float:
    """How long a sample waits for its user's arm before it is written as it stands.

    As long as the user's request may run under the current settings, plus a
    minute for its row to be logged: its response must start within
    ``REQUEST_TIMEOUT_SECONDS`` and may then stream for
    ``STREAM_REQUEST_TIMEOUT_SECONDS``, and a batch item's attempt may take an
    hour. Six hours when the stream cap is removed. The copy's arm needs no
    wait: it is written when the copy ends, completing the row if the sample
    was written without it.
    """
    longest = longest_request_seconds()
    if longest is None:
        longest = UNCAPPED_PRIMARY_WAIT_SECONDS
    return max(longest, BATCH_ATTEMPT_SECONDS) + PRIMARY_WAIT_MARGIN_SECONDS


@dataclass(frozen=True, slots=True, kw_only=True)
class ForkRequest:
    """One request as the fork reads it; built only when a test watches its model."""

    #: The user's request id, which its ``api_logs`` row carries.
    request_id: str
    #: The canonical model the request was routed to.
    source_model: str
    #: ``chat``, ``completions`` or ``responses``.
    surface: str
    messages: list[dict[str, Any]]
    #: The parameters the user's router is called with, ``routing_options`` aside.
    params: Mapping[str, Any]
    #: Whether the user's request streams upstream (after any forced streaming).
    stream: bool
    #: The account the request is attributed to; None for an anonymous caller.
    user_id: str | None
    credential_owner_id: str | None = None
    role: str | None = None
    project_id: str | None = None
    organization_id: str | None = None
    research_consent_at: datetime | None = None
    affinity_key: str | None = None
    session_id: str | None = None
    #: ``interactive`` or ``batch``.
    source: str = "interactive"
    required_modalities: frozenset[str] = frozenset()
    #: The user's request context, read for its pricing instant and arrival time.
    primary_context: Mapping[str, Any] = field(default_factory=dict)
    #: When the request arrived; a research consent must not postdate it.
    received_at: datetime | None = None


@dataclass(slots=True, eq=False)
class _Copy:
    """One copy in flight, and what its row needs once it ends."""

    test: TrafficMirrorTest
    #: The user's request id: the pair registry's key.
    key: str
    mirror_id: str
    sample: MirrorSample
    #: What the backoff and the per-target cap count the copy against.
    target_key: str
    #: The route a route-mode copy runs on; None in router mode.
    route: Route | None
    #: The router a router-mode copy goes through; None in route mode.
    router: Any
    messages: list[dict[str, Any]]
    params: dict[str, Any]
    stream: bool
    required_modalities: frozenset[str]
    prefill_tokens: int
    #: What the request asks of a route behind an admission process.
    asks: dict[str, Any]
    #: The copy's session, in the test's namespace.
    session_id: str | None
    #: When the request was forked, on the monotonic clock.
    forked_at: float
    keep_text: bool
    sent_at: float | None = None
    pricing: dict[str, Any] | None = None
    observer: observe.StreamObserver | None = None
    reply: Any = None
    #: Why the runner cancelled it, when it did.
    cancel_reason: str | None = None
    #: Whether its own timeout ended it.
    timed_out: bool = False
    settled: bool = False


class TrafficMirror:
    """The copies of one process: forked, run, paired with their users' requests and stored."""

    def __init__(
        self,
        *,
        resolver: TrafficMirrorResolver,
        store: TrafficMirrorStore,
        runtime_settings: Any,
        router: Any,
        model_router_registry: Any = None,
        op_store: Any = None,
        completions_logger: Any = None,
    ) -> None:
        """Mirror the tests *resolver* holds, storing their rows in *store*.

        Args:
            resolver: The mirror tests, as this process last read them.
            store: The results table.
            runtime_settings: The runtime settings, for the kill switch and the
                global in-flight cap; None reads both as their defaults (off).
            router: The shared router: the route inventory, and the router of a
                model whose own is the shared Fixed one.
            model_router_registry: The per-model routers, or None when every
                model routes through *router*.
            op_store: The operational store, for the models' role overrides.
            completions_logger: Sends a router-mode copy's routing observation.
        """
        self._resolver = resolver
        self._store = store
        self._settings = runtime_settings
        self._router = router
        self._registry = model_router_registry
        self._op_store = op_store
        self._completions_logger = completions_logger
        self._usage = DailyUsage()
        #: The running tests the last read of the day's spend covered.
        self._spend_read_for: frozenset[str] = frozenset()
        self._writer = ResultWriter(store, on_written=self._row_written)
        self._pairs = PairRegistry(self._writer.put)
        self._in_flight = InFlight()
        self._backoff = TargetBackoff()
        self._copies: dict[asyncio.Task[None], _Copy] = {}
        self._inventory: Inventory | None = None
        self._inventory_at = -float("inf")
        self._checks: dict[tuple[Any, ...], TargetCheck] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._drain_handle: asyncio.TimerHandle | None = None
        self._draining = False
        self._stopped = False
        self._failure_logged_at = -float("inf")
        #: What happened to the requests that reached the fork, by kind.
        self.counts: Counter[str] = Counter()

    # -- settings -------------------------------------------------------------

    def _enabled(self) -> bool:
        """Whether the kill switch is on, as last loaded; off until it was loaded."""
        get_cached = getattr(self._settings, "get_cached", None)
        if not callable(get_cached):
            return False
        found, value = get_cached(MIRRORING_ENABLED_KEY)
        return bool(found) and value is True

    def _max_in_flight(self) -> int:
        get_cached = getattr(self._settings, "get_cached", None)
        if callable(get_cached):
            found, value = get_cached(MAX_IN_FLIGHT_KEY)
            if found and isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        return DEFAULT_MAX_IN_FLIGHT

    def _accepting(self) -> bool:
        return not self._stopped and not self._draining

    @property
    def running(self) -> tuple[asyncio.Task[None], ...]:
        """The copies in flight."""
        return tuple(self._copies)

    # -- the fork ---------------------------------------------------------------

    def watches(self, model_id: str) -> bool:
        """Whether a running test may copy a request routed to *model_id*.

        A few dictionary reads: called for every request that gets this far.
        """
        if not self._accepting() or not self._enabled():
            return False
        return bool(self._resolver.tests_for_model(model_id, now=datetime.now(UTC)))

    def maybe_fork(self, request: ForkRequest) -> dict[str, Any] | None:
        """Sample *request* and start its copy, or record why none was started.

        Never awaits and never raises: whatever goes wrong here leaves the
        user's request as it was.

        Returns:
            The tag for the user's ``api_logs`` metadata (``traffic_mirror``)
            when a test sampled the request, whether or not a copy was sent;
            None when none did.
        """
        try:
            return self._fork(request)
        except Exception:
            self.counts["fork_error"] += 1
            now = time.monotonic()
            if now - self._failure_logged_at >= _FAILURE_LOG_INTERVAL:
                self._failure_logged_at = now
                logger.exception(
                    "traffic mirror: forking request %s failed; the request is unaffected",
                    request.request_id,
                )
            return None

    def _fork(self, request: ForkRequest) -> dict[str, Any] | None:
        if not self._accepting() or not self._enabled():
            return None
        now = datetime.now(UTC)
        tests = self._resolver.tests_for_model(request.source_model, now=now)
        if not tests:
            return None
        features: RequestFeatures | None = None
        for test in tests:
            unit = unit_key(
                test.sample_by,
                request_id=request.request_id,
                caller=request.user_id,
                affinity_key=request.affinity_key,
                session_id=request.session_id,
            )
            if not is_sampled(test.rate, test.salt, unit):
                continue
            if features is None:
                features = RequestFeatures(
                    role=request.role or DEFAULT_ROLE,
                    user_id=request.user_id,
                    project_id=request.project_id,
                    organization_id=request.organization_id,
                    research_consent_at=request.research_consent_at,
                    received_at=request.received_at or now,
                    stream=request.stream,
                    source=request.source,
                    prompt_chars=prompt_chars(request.messages),
                )
            if rejection(test.filters, features) is not None:
                continue
            return self._start(test, request, unit, features, now)
        return None

    def _start(
        self,
        test: TrafficMirrorTest,
        request: ForkRequest,
        unit: str,
        features: RequestFeatures,
        now: datetime,
    ) -> dict[str, Any] | None:
        """Start the copy of a sampled request, or open its sample as declined."""
        if self._pairs.full or request.request_id in self._pairs:
            self.counts["registry_full"] += 1
            return None
        check = self._target_check(test)
        if check is None:
            # No route inventory to judge the target by yet: not a sample.
            self.counts["no_inventory"] += 1
            return None
        params = request.params
        prefill = prefill_load.estimate_prefill_tokens(
            request.messages,
            tools=params.get("tools"),
            response_format=params.get("response_format"),
        )
        needs = RequestNeeds(
            tools=bool(params.get("tools")),
            structured_output=requested_format(dict(params)) is not None,
            modalities=frozenset(request.required_modalities),
            context_tokens=prefill,
        )
        route, router, target_key, reason = self._target_for(test, check, unit, needs)
        if reason is None and self._backoff.remaining(target_key) > 0:
            reason = "backoff"
        if reason is None:
            reason = self._usage.exhausted(test)
        if reason is None:
            reason = self._in_flight.try_acquire(
                test.test_id,
                target_key,
                total_limit=self._max_in_flight(),
                test_limit=test.effective_max_in_flight,
                target_limit=SHARED_CAPACITY_MAX_IN_FLIGHT if test.allow_shared_capacity else None,
            )

        priority = copy_priority(test.priority, prefill)
        sample = MirrorSample(
            test_id=test.test_id,
            primary_request_id=request.request_id,
            source_model=request.source_model,
            surface=request.surface,
            mirror_mode=test.target.mode,
            mirror_target_model=test.target.model,
            stream=request.stream,
            mirror_route_id=route.route_id if route is not None else None,
            request_source=request.source,
            user_id=request.user_id,
            credential_owner_id=request.credential_owner_id,
            role=features.role,
            prompt_chars=features.prompt_chars,
            store_text=test.store_text,
            metadata={
                "test_version": test.version,
                "priority": test.priority,
                "upstream_priority": priority,
            },
            created_at=now,
        )
        keep_text = self._store.keeps_text(sample)
        if keep_text:
            sample = dataclasses.replace(sample, prompt_text=_prompt_text(request.messages))
        wait_s = primary_wait_seconds()

        if reason is not None:
            sample = dataclasses.replace(sample, decline_reason=reason)
            if not self._pairs.open_declined(request.request_id, sample, wait_s=wait_s):
                self.counts["registry_full"] += 1
                return None
            self.counts[f"declined:{reason}"] += 1
            return {"test_id": test.test_id, "declined": reason}

        mirror_id = new_mirror_request_id()
        sample = dataclasses.replace(sample, mirror_request_id=mirror_id)
        if not self._pairs.open(request.request_id, sample, wait_s=wait_s):
            self._in_flight.release(test.test_id, target_key)
            self.counts["registry_full"] += 1
            return None
        self._usage.add_copy(test.test_id, day=_row_day(sample))
        session_id = namespaced(test.test_id, request.session_id)
        copy_params = {
            key: value for key, value in params.items() if key not in ("routing_options",)
        }
        copy_params["request_id"] = mirror_id
        copy_params["stream"] = request.stream
        if session_id is not None:
            copy_params["session_id"] = session_id
        else:
            copy_params.pop("session_id", None)
        job = _Copy(
            test=test,
            key=request.request_id,
            mirror_id=mirror_id,
            sample=sample,
            target_key=target_key,
            route=route,
            router=router,
            messages=list(request.messages),
            params=copy_params,
            stream=request.stream,
            required_modalities=frozenset(request.required_modalities),
            prefill_tokens=prefill,
            asks={
                name: params[name]
                for name in ("tools", "tool_choice", "parallel_tool_calls", "response_format")
                if params.get(name) is not None
            },
            session_id=session_id,
            forked_at=time.monotonic(),
            keep_text=keep_text,
        )
        context = mirror_context(
            test_id=test.test_id,
            mirror_request_id=mirror_id,
            role=request.role,
            affinity_key=request.affinity_key,
            priority=priority,
            primary_context=request.primary_context,
        )
        task = asyncio.get_running_loop().create_task(
            self._run(job), name=f"traffic_mirror:{test.test_id}", context=context
        )
        self._copies[task] = job
        task.add_done_callback(self._copy_done)
        self.counts["forked"] += 1
        return {"test_id": test.test_id, "mirror_request_id": mirror_id}

    def _target_check(self, test: TrafficMirrorTest) -> TargetCheck | None:
        """The test's target judged against the current inventory; None without one."""
        inventory = self._inventory
        if inventory is None or time.monotonic() - self._inventory_at > INVENTORY_STALE_SECONDS:
            return None
        key = (test.test_id, test.version, test.created_at, test.target, test.allow_shared_capacity)
        check = self._checks.get(key)
        if check is None:
            check = check_target(
                self._router,
                test,
                inventory,
                text_storage=self._store.persist_text,
                with_warnings=False,
            )
            self._checks[key] = check
        return check

    def _target_for(
        self, test: TrafficMirrorTest, check: TargetCheck, unit: str, needs: RequestNeeds
    ) -> tuple[Route | None, Any, str, str | None]:
        """Where the copy goes: ``(route, router, target key, decline reason)``."""
        if test.target.mode == "router":
            target_key = f"router:{test.target.model}"
            if check.problem is not None:
                return None, None, target_key, "target_unavailable"
            router = self._target_router(test.target.model)
            if router is None:
                return None, None, target_key, "target_unavailable"
            if all(capability_gap(route.adapter, needs) for route in check.routes):
                return None, router, target_key, "capability"
            return None, router, target_key, None
        if check.problem is not None or not check.routes:
            return None, None, f"model:{test.target.model}", "target_unavailable"
        if test.target.route_id is not None:
            route = check.routes[0]
            reason = "capability" if capability_gap(route.adapter, needs) else None
            return route, None, route.endpoint_id, reason
        capable = [route for route in check.routes if not capability_gap(route.adapter, needs)]
        picked = weighted_pick(test.salt, unit, [(route, route.weight) for route in capable])
        if picked is None:
            return None, None, f"model:{test.target.model}", "capability"
        return picked, None, picked.endpoint_id, None

    def _target_router(self, model_id: str) -> Any:
        """The live router of *model_id*, never one built for the copy."""
        registry = self._registry
        if registry is None:
            return self._router
        try:
            router = registry.get_cached_router(model_id)
            if router is not None:
                return router
            if registry.get_router_name(model_id) == "fixed":
                return self._router
        except Exception:
            return None
        return None

    # -- the copy ---------------------------------------------------------------

    async def _run(self, job: _Copy) -> None:
        """Send the copy, read all of it, and record how it ended."""
        timeout = asyncio.timeout(job.test.caps.timeout_s)
        try:
            async with timeout:
                await self._send(job)
        except asyncio.CancelledError as exc:
            self._finish(job, timeout, exc)
            raise
        except Exception as exc:
            self._finish(job, timeout, exc)
        else:
            self._finish(job, timeout, None)

    def _finish(self, job: _Copy, timeout: asyncio.Timeout, failure: BaseException | None) -> None:
        job.timed_out = timeout.expired()
        if not job.settled:
            self._settle(job, failure, time.monotonic())

    async def _send(self, job: _Copy) -> None:
        test = job.test
        if job.route is not None:
            adapter = job.route.adapter
            req_ctx.update(
                {"model": job.route.model_id, "provider": getattr(adapter.config, "provider", None)}
            )
            job.pricing = _pricing_of(adapter)
            if getattr(adapter.config, "admission", None) == "nimbus":
                terms = self._admission_terms(job)
                if terms is not None:
                    req_ctx.update(admission_context(terms))
            leaf = LeafBackend.for_binding(
                binding_for_adapter(adapter, model_id=job.route.model_id), name="traffic_mirror"
            )
            job.sent_at = time.monotonic()
            if job.stream:
                await self._read_stream(
                    job, leaf.stream_chat_completion(job.messages, **job.params)
                )
            else:
                job.reply = await leaf.chat_completion(job.messages, **job.params)
            return
        params = dict(job.params)
        if job.required_modalities:
            params["routing_options"] = RoutingRequestOptions(
                required_modalities=job.required_modalities
            )
        job.sent_at = time.monotonic()
        if job.stream:
            await self._read_stream(
                job, job.router.stream_chat_completion(test.target.model, job.messages, **params)
            )
        else:
            job.reply = await job.router.chat_completion(test.target.model, job.messages, **params)

    async def _read_stream(self, job: _Copy, chunks: Any) -> None:
        """Read every frame of the copy's stream and close it, whatever happens."""
        observer = job.observer = observe.StreamObserver()
        try:
            async for frame in chunks:
                observer.feed(frame)
        finally:
            await close_body(chunks, quiet=True)

    def _admission_terms(self, job: _Copy) -> Any:
        """The terms for the admission process at a route-mode copy's route, if any.

        Planned by the target model's own nimbus router, as the user's requests
        to that route are; a route whose model has none is sent no terms, which
        the adapter reads as no cloud time to beat.
        """
        route = job.route
        if route is None or self._registry is None:
            return None
        router = self._registry.get_cached_router(route.model_id)
        plan = getattr(router, "surface_plan", None)
        if not callable(plan):
            return None
        return plan(
            route.model_id,
            job.prefill_tokens,
            asks=job.asks,
            required_modalities=job.required_modalities,
            session_id=job.session_id,
            request_id=job.mirror_id,
        ).terms

    def _settle(self, job: _Copy, failure: BaseException | None, ended_at: float) -> None:
        """Release the copy's caps and hand its arm to the pair registry."""
        job.settled = True
        test = job.test
        self._in_flight.release(test.test_id, job.target_key)
        try:
            outcome, answer = self._outcome(job, failure, ended_at)
            verdict = observe.counts_against_target(outcome)
            if verdict is not None:
                self._backoff.record(job.target_key, failed=verdict)
            self._usage.add_cost(test.test_id, outcome.cost_usd, day=_row_day(job.sample))
            outcome = self._digested(outcome, answer, keep_text=job.keep_text)
            self.counts[f"copy:{outcome.status}"] += 1
        except Exception:
            logger.exception("traffic mirror: reading copy %s failed", job.mirror_id)
            outcome = MirrorOutcome(status=observe.STATUS_ERROR, error_class="unreadable")
        else:
            if job.router is not None:
                # Apart from reading the copy: a router that fails to take the
                # observation must not cost the row what the copy did.
                try:
                    self._observe_router(job, failure, outcome)
                except Exception:
                    logger.warning(
                        "traffic mirror: router observation for copy %s failed",
                        job.mirror_id,
                        exc_info=True,
                    )
        self._pairs.add_mirror(job.key, outcome, sample=job.sample)

    def _outcome(
        self, job: _Copy, failure: BaseException | None, ended_at: float
    ) -> tuple[MirrorOutcome, observe.Answer]:
        started_after_ms = (
            None if job.sent_at is None else max(0, int((job.sent_at - job.forked_at) * 1000))
        )
        route = job.route
        endpoint_id = route.endpoint_id if route is not None else None
        served = route.model_id if route is not None else job.test.target.model
        if failure is None and job.sent_at is not None:
            if job.observer is not None:
                return observe.mirror_stream_outcome(
                    job.observer,
                    sent_at=job.sent_at,
                    ended_at=ended_at,
                    endpoint_id=endpoint_id,
                    served_model_id=served,
                    pricing=job.pricing,
                    started_after_ms=started_after_ms,
                )
            return observe.mirror_reply_outcome(
                job.reply,
                sent_at=job.sent_at,
                ended_at=ended_at,
                endpoint_id=endpoint_id,
                served_model_id=served,
                pricing=job.pricing,
                started_after_ms=started_after_ms,
            )
        if failure is None:
            # Returned without sending: nothing reads as an answer.
            failure = RuntimeError("the copy was not sent")
        if job.observer is not None and job.sent_at is not None:
            outcome, answer = observe.mirror_stream_outcome(
                job.observer,
                sent_at=job.sent_at,
                ended_at=ended_at,
                endpoint_id=endpoint_id,
                served_model_id=served,
                pricing=job.pricing,
                started_after_ms=started_after_ms,
                failure=observe.classify_failure(failure),
                error=observe.describe_error(failure),
            )
        else:
            outcome = observe.mirror_failure_outcome(
                failure,
                sent_at=job.sent_at,
                ended_at=ended_at,
                endpoint_id=endpoint_id,
                served_model_id=served,
                started_after_ms=started_after_ms,
            )
            answer = observe.Answer(text=None, chars=None)
        if outcome.status == observe.STATUS_CANCELLED and job.cancel_reason is not None:
            outcome = dataclasses.replace(outcome, error_class=job.cancel_reason)
        return outcome, answer

    def _digested(
        self, arm: ArmOutcome, answer: observe.Answer, *, keep_text: bool
    ) -> ArmOutcome | MirrorOutcome:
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

    def _observe_router(
        self, job: _Copy, failure: BaseException | None, outcome: MirrorOutcome
    ) -> None:
        """Tell a router-mode copy's router how it went, as the user's requests do.

        Not for a copy the runner cancelled or its own timeout cut short: the
        user's requests report nothing for a cancellation either.
        """
        if self._completions_logger is None:
            return
        if isinstance(failure, asyncio.CancelledError) or job.timed_out:
            return
        model = job.test.target.model
        if failure is None:
            if job.observer is not None:
                routing: Any = job.observer.routing or None
                usage = normalize_usage(job.observer.usage) or {}
                success = job.observer.first_output_at is not None
                body = None
            else:
                reply = job.reply if isinstance(job.reply, dict) else {}
                routing = reply.get("_routing")
                usage = normalize_usage(reply.get("usage")) or {}
                success = True
                body = job.reply if isinstance(job.reply, dict) else None
            self._completions_logger.record_routing_observation(
                job.router,
                model,
                routing,
                request_id=job.mirror_id,
                ttft_ms=None if outcome.ttft_ms is None else float(outcome.ttft_ms),
                total_latency_ms=float(outcome.latency_ms or 0),
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                success=success,
                cached_tokens=outcome.cache_read_tokens,
                response_body=body,
            )
            return
        routing = getattr(failure, "_routing", None)
        if routing is None and job.observer is not None:
            routing = job.observer.routing or None
        self._completions_logger.record_routing_observation(
            job.router,
            model,
            routing,
            request_id=job.mirror_id,
            ttft_ms=None if outcome.ttft_ms is None else float(outcome.ttft_ms),
            total_latency_ms=float(outcome.latency_ms or 0),
            prompt_tokens=0,
            completion_tokens=0,
            success=False,
            status_code=http_status_of(failure),
            uncharged=is_uncharged_failure(failure),
        )

    def _copy_done(self, task: asyncio.Task[None]) -> None:
        job = self._copies.pop(task, None)
        if job is not None and not job.settled:
            # Cancelled before its first step: nothing ran, but its caps and
            # sample are still held.
            self._settle(job, asyncio.CancelledError(), time.monotonic())
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "traffic mirror copy ended with an unexpected error",
                exc_info=task.exception(),
            )

    def _cancel_all(self, reason: str) -> int:
        """Cancel every copy in flight, recording *reason*; return how many."""
        cancelled = 0
        for task, job in list(self._copies.items()):
            if not task.done():
                job.cancel_reason = job.cancel_reason or reason
                task.cancel()
                cancelled += 1
        return cancelled

    # -- the user's arm ------------------------------------------------------------

    def observe_log(self, request_id: str, log_data: Mapping[str, Any]) -> None:
        """Take the user's arm from the row its request logs, if the request was sampled.

        Called by the request logger for every row it is given, before the row
        is queued; must stay cheap for a request that was not sampled.
        """
        sample = self._pairs.sample(request_id)
        if sample is None:
            return
        try:
            arm, answer = observe.primary_outcome(log_data)
            arm = self._digested(arm, answer, keep_text=self._store.keeps_text(sample))
        except Exception:
            logger.exception("traffic mirror: reading request %s's row failed", request_id)
            arm = ArmOutcome(status_code=_status_of(log_data))
        self._pairs.add_primary(request_id, arm)

    def note_primary_unlogged(
        self,
        request_id: str,
        *,
        status_code: int,
        error: str | None = None,
        latency_ms: int | None = None,
    ) -> None:
        """Take the user's arm for a request that ended without logging a row."""
        if request_id not in self._pairs:
            return
        self._pairs.add_primary(
            request_id,
            ArmOutcome(status_code=status_code, error=error, latency_ms=latency_ms),
        )

    # -- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        """Start the writer, the watch loop and the refresh loop."""
        if self._tasks:
            return
        self._stopped = False
        self._writer.start()
        self._tasks = [
            asyncio.create_task(
                self._watch_loop(), name="traffic_mirror_watch", context=contextvars.Context()
            ),
            asyncio.create_task(
                self._refresh_loop(), name="traffic_mirror_refresh", context=contextvars.Context()
            ),
        ]

    async def stop(
        self,
        *,
        grace_s: float = STOP_GRACE_SECONDS,
        writer_timeout_s: float = WRITER_STOP_SECONDS,
    ) -> None:
        """Stop forking, let copies finish for *grace_s*, then cancel them and store every row."""
        self._stopped = True
        if self._drain_handle is not None:
            self._drain_handle.cancel()
            self._drain_handle = None
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        copies = list(self._copies)
        if copies:
            _done, pending = await asyncio.wait(copies, timeout=grace_s)
            if pending:
                self._cancel_all("shutdown")
                await asyncio.gather(*pending, return_exceptions=True)
        self._pairs.flush()
        await self._writer.stop(timeout_s=writer_timeout_s)

    def set_draining(self, draining: bool) -> None:
        """Stop forking while a release handoff drains, and cancel copies after a grace."""
        self._draining = draining
        if self._drain_handle is not None:
            self._drain_handle.cancel()
            self._drain_handle = None
        if not draining or not self._copies:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._cancel_all("draining")
            return
        self._drain_handle = loop.call_later(DRAIN_GRACE_SECONDS, self._cancel_all, "draining")

    def handoff_report(self) -> dict[str, Any]:
        """What a release handoff waits for: copies running and rows not yet written.

        Samples still waiting for their user's arm do not hold a handoff up:
        once no request is in flight none will come, and they are written when
        the process stops.
        """
        running = len(self._copies)
        unwritten = self._writer.unwritten
        return {
            "running": running,
            "pending_pairs": len(self._pairs),
            "unwritten": unwritten,
            "written": self._writer.written,
            "dropped": self._writer.dropped,
            "finished": running == 0 and unwritten == 0,
        }

    def status(self) -> dict[str, Any]:
        """This process's mirroring as it stands, for diagnostics."""
        return {
            "enabled": self._enabled(),
            "draining": self._draining,
            "in_flight": self._in_flight.total,
            "backing_off": self._backoff.backing_off(),
            "inventory_age_s": (
                None if self._inventory is None else round(time.monotonic() - self._inventory_at, 3)
            ),
            "counts": dict(self.counts),
            **{f"handoff_{k}": v for k, v in self.handoff_report().items()},
        }

    # -- background loops --------------------------------------------------------------

    async def _watch_loop(self) -> None:
        while True:
            await asyncio.sleep(WATCH_INTERVAL_SECONDS)
            try:
                self.watch_once()
            except Exception:
                logger.exception("traffic mirror watch failed")

    def watch_once(self) -> None:
        """Cancel copies whose test no longer runs, and write overdue samples."""
        if self._copies:
            if not self._enabled():
                self._cancel_all("mirroring_off")
            elif not self._resolver.ready():
                self._cancel_all("config_stale")
            else:
                now = datetime.now(UTC)
                for task, job in list(self._copies.items()):
                    record = self._resolver.get_record(job.test.test_id)
                    if record is None:
                        reason: str | None = "test_deleted"
                    else:
                        inactive = inactive_reason(record.test, now)
                        reason = None if inactive is None else f"test_{inactive}"
                    if reason is not None and not task.done():
                        job.cancel_reason = job.cancel_reason or reason
                        task.cancel()
        self._pairs.sweep()

    def _wanted(self) -> bool:
        """Whether this process may copy anything soon: mirroring on and a test running."""
        if self._stopped or not self._enabled():
            return False
        return bool(self._running_tests())

    def _running_tests(self) -> frozenset[str]:
        return frozenset(
            test_id
            for test_id, record in self._resolver.list_records().items()
            if record.test.state == "running"
        )

    async def _refresh_loop(self) -> None:
        spend_due = 0.0
        while True:
            if self._wanted():
                try:
                    await self.refresh_inventory()
                except Exception:
                    logger.warning(
                        "traffic mirror: reading the route inventory failed", exc_info=True
                    )
                # A test that has started running since the last read is read
                # now, not up to a minute later: until then this process would
                # count only its own copies of it.
                if (
                    time.monotonic() >= spend_due
                    or not self._running_tests() <= self._spend_read_for
                ):
                    try:
                        await self.refresh_spend()
                        spend_due = time.monotonic() + SPEND_INTERVAL_SECONDS
                    except Exception:
                        logger.warning(
                            "traffic mirror: reading today's spend failed", exc_info=True
                        )
            await asyncio.sleep(INVENTORY_INTERVAL_SECONDS)

    async def refresh_inventory(self) -> None:
        """Re-read the route table and who it serves."""
        if self._op_store is None:
            inventory = build_inventory(self._router, {})
        else:
            inventory = await load_inventory(self._router, self._op_store)
        self._inventory = inventory
        self._inventory_at = time.monotonic()
        self._checks = {}

    async def refresh_spend(self) -> None:
        """Re-read what each running test's copies cost today."""
        mark = self._usage.mark()
        epochs = {
            test_id: record.test.results_since(mark.at)
            for test_id, record in self._resolver.list_records().items()
            if record.test.state == "running"
        }
        if epochs:
            totals = await self._store.spend_today(epochs, now=mark.at)
            self._usage.set_totals(totals, mark, tests=epochs)
        self._spend_read_for = frozenset(epochs)

    def _row_written(self, sample: MirrorSample) -> None:
        """Note a row written with its copy's arm: the table's totals hold that copy now.

        A copy's arm is written once (``PairRegistry``); a later write of its row
        adds only the user's arm.
        """
        if sample.mirror is not None:
            self._usage.add_written(sample.test_id, sample.mirror.cost_usd, day=_row_day(sample))


def _row_day(sample: MirrorSample) -> date | None:
    """The UTC day *sample*'s row is dated, which its copy counts toward; None for today."""
    created = sample.created_at
    return created.astimezone(UTC).date() if created is not None else None


def _pricing_of(adapter: Any) -> dict[str, Any] | None:
    """The route's price now, or None when it cannot be read."""
    try:
        return adapter_pricing_snapshot(adapter)
    except Exception:
        return None


def _status_of(log_data: Mapping[str, Any]) -> int | None:
    status = log_data.get("status_code")
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def _prompt_text(messages: list[dict[str, Any]]) -> str | None:
    """The prompt as ``api_logs`` keeps it (its messages, as JSON), serialized only so far.

    Messages past :data:`LOGGED_CONTENT_MAX_CHARS` are left out: the store
    bounds the text there anyway.
    """
    parts: list[str] = []
    size = 2
    for message in messages:
        try:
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
