"""RouteWise router.

The production ``routewise`` strategy follows the RouteWise paper/simulator
selection semantics:

1. Convert every feasible provider to one effective cost.
2. Solve a cost-budgeted mean-TTFT LP over all feasible providers.
3. Sample one primary provider from the sparse LP mixture.

When ``latency_hedge_mode="probability_target"``, the router may wrap the
selected primary in a delayed ``HedgedAdapter`` using RouteWise checkpoint
probability math. Without a reliable provider cache residency signal, route-time
on-demand effective cost evaluates at cold input pricing (``n_cache = 0``),
while actual post-completion billing and usage telemetry remain cache-aware.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import random
import threading
import time
import uuid
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
from llm_routewise.core import (
    HEDGE_SUCCESS_TARGET,
    BackupCandidate,
    CheckpointBackupDispatch,
    combined_success_probability,
    hedge_checkpoints_for_slo,
    select_probability_backup,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping

    from routing.protocols import RoutingRequestOptions
    from routing.route_table import RouteTableView
    from routing.routers import RoutingObservation
    from serving.adapters.base import BaseAdapter

    from .config import RouteWiseConfig

from routing.backends import LeafBackend
from routing.dispatch import DispatchMismatchError, binding_for_adapter, execution_adapter
from routing.endpoint_health import EndpointHealthRegistry, is_client_error_status
from routing.endpoints import endpoint_id_for_adapter
from routing.observability import TaskTracker, noop_task_tracker
from routing.route_scope import CanonicalEndpointIds, adapter_in_endpoint_scope
from routing.routers import (
    ROUTE_REFUSAL_CIRCUIT_OPEN,
    ROUTE_REFUSAL_NO_CAPACITY,
    ROUTE_REFUSAL_QUOTA_SNAPSHOT_MISSING,
    AllCircuitsOpenError,
    TargetUnavailableError,
    UnsupportedInputModalityError,
    _counts_as_request_refusal,
    adapter_supports_modalities,
    describe_route_refusals,
    exceeds_context_window,
    release_errors,
    request_refusals_end_fallback,
)
from routing.streaming import close_stream, has_non_empty_content
from routing.telemetry import (
    adapter_pricing_snapshot,
    failed_attempt,
    is_uncharged_failure,
    routing_chunk,
)
from serving.adapters import attempt_context
from serving.adapters.key_pool import KeyPoolEmpty
from serving.exceptions import operator_safe_error
from serving.utils.logging import get_logger
from serving.utils.tokens import estimate_prompt_tokens_bounded

_WORKER_COUNT_ENV_KEYS = (
    "WEB_CONCURRENCY",
    "UVICORN_WORKERS",
    "GUNICORN_WORKERS",
)


def _default_worker_count() -> int | None:
    """Fallback worker-count detection using process-wiring env vars."""
    for key in _WORKER_COUNT_ENV_KEYS:
        raw = os.getenv(key)
        if raw is None:
            continue
        try:
            count = int(raw)
        except ValueError:
            continue
        if count > 0:
            return count
    return None


from .candidates import (
    CandidatePricing,
    ConcurrencyPolicy,
    ProviderCandidate as RouteProviderCandidate,
    ProviderType,
    QuotaPolicy,
    QuotaSource,
    build_provider_candidates,
)
from .concurrency import ConcurrencyManager
from .decisions import (
    ProviderReservation,
    RoutingDecision,
    RoutingTrace,
    dedupe_failed_attempts,
)
from .effective_cost import api_request_cost_usd, quota_shadow_price_usd
from .envelope import (
    CostEnvelopeEstimator,
    CostEnvelopeSnapshot,
    EnvelopeNotCalibratedError,
)
from .hedging import HedgedAdapter
from .latency import ProviderProfile
from .lp import LPCandidate, LPSolution, solve_cost_budgeted_mean_ttft
from .predictor import BucketMeanOutputPredictor, BucketMeanPrediction
from .quota import ProviderQuotaSnapshotStore, QuotaFetcherResolver, QuotaPool

logger = get_logger(__name__)


PROBABILITY_TARGET_HEDGE_MODE: str = "probability_target"
RATE_LIMIT_ERROR_PENALTY_MS: float = 60_000.0
_RETRYABLE_ROUTEWISE_STATUS_CODES = frozenset({408, 429})
_PROBE_READBACK_MAX_ROWS = 10_000
_PROBE_SELF_SAMPLE_ID_CAP = 10_000
_AIOHTTP_RETRYABLE_ERRORS = (
    aiohttp.ClientConnectionError,
    aiohttp.ServerConnectionError,
    aiohttp.ServerDisconnectedError,
    aiohttp.ClientError,
)


async def _await_cancelled_child(task: asyncio.Task[Any]) -> None:
    """Await a cancelled child without swallowing cancellation of this task."""
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
    except Exception:
        pass
    # Some maintenance loops intentionally turn their own CancelledError into
    # a normal return.  If cancellation originated from this caller while it
    # was awaiting that loop, asyncio then resumes us normally but leaves the
    # caller's cancellation count set; propagate it before creating any
    # replacement task.
    current = asyncio.current_task()
    if current is not None and current.cancelling():
        raise asyncio.CancelledError


_PROBE_LIMIT_CLAIMS: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()
_PROBE_LIMIT_LOCK = threading.Lock()


def _claim_probe_limit(owner: Any, limit: int) -> None:
    """Register *owner*'s ``routewise_probe_max_concurrency``.

    Called when a router is built, which is before any router can probe, so the
    effective cap is known in full by the time the first slot is granted. A cap
    learned instead at acquisition would arrive too late: a router configured
    for four could take four slots in the window before a router configured for
    one first asked, and slots already granted cannot be recalled.

    The claim is weak and lasts the router's lifetime rather than ending at
    ``stop()``. That is the liveness signal we actually want: ``stop()`` cancels
    the background loop but not a manual ``run_probe_once`` from
    ``/probes/run``, which runs outside the model transition lock, so a
    retirement can land while a probe is still on the wire -- and a probe holds
    a reference to its router, so a router that is collectable is one with no
    probe left to finish. Releasing at ``stop()`` would instead raise the cap
    under that in-flight probe and let a sibling configured higher join it.
    A stale claim only over-serializes probing, which is the safe direction.
    """
    with _PROBE_LIMIT_LOCK:
        _PROBE_LIMIT_CLAIMS[owner] = max(int(limit), 1)


def _effective_probe_limit() -> int:
    """The lowest limit any live router claims; 1 when none has."""
    with _PROBE_LIMIT_LOCK:
        return min(_PROBE_LIMIT_CLAIMS.values(), default=1)


class _ProbeConcurrencyGate:
    """Process-wide cap on RouteWise latency probes in flight.

    ``routewise_probe_max_concurrency`` says how much probe traffic the gateway
    may put on its providers at once, but every RouteWise model builds its own
    router with its own probe loop, so a semaphore owned by one router
    multiplies the configured cap by the number of models. Models that share a
    provider subscription then probe it at the same moment, and the provider
    answers the collision with its own concurrency error -- which lands on
    whichever request happens to be in flight, real traffic included, rather
    than on the probe that caused it.

    One gate per event loop makes the setting mean what it says. Capacity is
    the lowest limit any router claims: routers normally agree, and where they
    disagree the model that wants a single probe is the one whose provider
    cannot take two.

    The guarantee is forward-looking, not retroactive. A router built while
    another is mid-cycle -- an admin strategy change, a runtime model publish --
    lowers the cap for every probe not yet dispatched, and the gate then grants
    nothing further until the overlap has drained to the new limit. It cannot
    shrink the overlap already on the wire, because no client-side action
    un-sends a request that has left; a probe is one 8-token call, so that
    residue is bounded by ``routewise_probe_timeout_sec``.
    """

    def __init__(self) -> None:
        self._active = 0
        self._waiters: OrderedDict[asyncio.Future[None], None] = OrderedDict()

    @property
    def limit(self) -> int:
        """Effective cap across every router that has claimed one."""
        return _effective_probe_limit()

    @property
    def active(self) -> int:
        """Probes currently holding a slot."""
        return self._active

    @contextlib.asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Hold one probe slot for the duration of the block."""
        await self._acquire()
        try:
            yield
        finally:
            self._release()

    async def _acquire(self) -> None:
        if self._active < self.limit:
            self._active += 1
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters[waiter] = None
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                # The slot was handed over before the cancellation landed. Pass
                # it on rather than lose it: a slot that leaks here is gone for
                # the life of the process, and at the default limit of 1 that
                # ends probing altogether.
                self._release()
            else:
                self._waiters.pop(waiter, None)
            raise

    def _release(self) -> None:
        """Hand the slot on, plus any others the current limit now allows.

        The loop condition already admits exactly one waiter per release while
        the cap holds steady. It drains further only when the cap has risen
        since these probes queued -- a retired router's claim expiring -- which
        is the one case where waking a single waiter would leave a whole queued
        cycle serialized at a limit nothing configures any more. A claim expires
        by garbage collection, which has no usable hook and can run on any
        thread, so the refill lands on the next release rather than the instant
        the cap rises.

        Deliberately synchronous: releasing from a ``finally`` that is already
        unwinding a cancellation must not await, or the release is itself
        cancelled and the slot is lost.
        """
        self._active = max(self._active - 1, 0)
        limit = self.limit
        while self._waiters and self._active < limit:
            waiter, _ = self._waiters.popitem(last=False)
            if waiter.done():
                continue
            self._active += 1
            waiter.set_result(None)


_PROBE_GATES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _ProbeConcurrencyGate] = (
    weakref.WeakKeyDictionary()
)


def _probe_concurrency_gate() -> _ProbeConcurrencyGate:
    """Return this event loop's probe gate, creating it on first use.

    Keyed by loop rather than kept as one module-level object because asyncio
    futures belong to the loop that created them, and every ``asyncio.run`` --
    each test included -- brings a fresh loop.
    """
    loop = asyncio.get_running_loop()
    gate = _PROBE_GATES.get(loop)
    if gate is None:
        gate = _ProbeConcurrencyGate()
        _PROBE_GATES[loop] = gate
    return gate


@dataclass(frozen=True)
class FeasibleProviderCandidate:
    """Internal feasible-provider representation used by the provider-mixer LP."""

    endpoint_id: str
    adapter: BaseAdapter
    provider_type: Literal["on_demand", "quota", "concurrency"]
    weight: float
    effective_cost_usd: float
    request_cost_usd: float
    mean_ttft_sec: float
    mean_ttft_source: str
    cost_reason: str
    quota_pool: str | None = None
    concurrency_pool: str | None = None
    quota_used_fraction: float | None = None
    quota_remaining: int | None = None


@dataclass(frozen=True)
class HedgePlan:
    """In-flight checkpoint hedge schedule for one primary dispatch."""

    checkpoints_sec: tuple[float, ...]
    latency_slo_sec: float


@dataclass(frozen=True)
class RouteWiseProbeResult:
    """Result of one active RouteWise latency probe."""

    model_id: str
    endpoint_id: str
    ok: bool
    ttft_ms: float | None
    error: str | None = None


def _int_status(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _exception_status_code(exc: BaseException) -> int | None:
    direct = _int_status(getattr(exc, "status_code", None))
    if direct is not None:
        return direct

    response = getattr(exc, "response", None)
    if response is not None:
        status_code = _int_status(getattr(response, "status_code", None))
        if status_code is not None:
            return status_code
        status = _int_status(getattr(response, "status", None))
        if status is not None:
            return status

    status = _int_status(getattr(exc, "status", None))
    if status is not None:
        return status

    return _int_status(getattr(exc, "code", None))


def _is_routewise_retryable_error(exc: BaseException) -> bool:
    """Return whether RouteWise should re-solve after this provider failure.

    A failure no endpoint is charged with (``is_uncharged_failure``) is always
    re-solved: this gateway refused the attempt before sending it -- no
    outbound slot, no usable key for the caller -- so another candidate may
    well serve it. Those refusals carry no status, and read by status alone
    they ended the request in a 500 or 429 while other candidates sat idle.
    """
    if is_uncharged_failure(exc):
        return True
    status = _exception_status_code(exc)
    if status is not None:
        return status in _RETRYABLE_ROUTEWISE_STATUS_CODES or 500 <= status <= 599
    return isinstance(
        exc,
        (
            *_AIOHTTP_RETRYABLE_ERRORS,
            asyncio.TimeoutError,
            ConnectionError,
            TimeoutError,
        ),
    )


def _primary_failure_starts_backup(exc: BaseException) -> bool:
    """Return whether a hedge sends the request to a backup after its primary failed with ``exc``.

    Not after the primary refused the request as malformed -- the refusals
    FixedRouter's two-refusal bound counts (``_counts_as_request_refusal``) --
    nor as too long for its context window (``exceeds_context_window``), the
    refusal a second endpoint most predictably repeats; RouteWise has no
    window-aware skip to pass over endpoints that could not fit it. The backup
    would be sent the same request and both endpoints billed for its upload and
    tokenization, and RouteWise does not re-solve after either refusal. Every
    other failure starts the backup at once, as before: a 404 or 413 that is
    about the route that answered, say.
    """
    return not (
        isinstance(exc, AllCircuitsOpenError)
        or _counts_as_request_refusal(exc)
        or exceeds_context_window(exc)
    )


def _take_leg_failures(adapter: BaseAdapter) -> list[tuple[str | None, BaseException]]:
    """Take a hedge's failed legs and their errors off it; none for any other adapter."""
    legs = getattr(adapter, "leg_failures", None) if isinstance(adapter, HedgedAdapter) else None
    if not legs:
        return []
    adapter.leg_failures = []
    return legs


def _attempt_failures(
    adapter: BaseAdapter,
    endpoint_id: str,
    exc: BaseException,
) -> list[tuple[str | None, BaseException]]:
    """Return each endpoint one failed attempt reached and how it failed.

    A hedge reports each leg -- its primary and, once sent, its backup -- and
    raises the primary's error for the whole; any other attempt is the one
    endpoint and the error it raised.
    """
    return _take_leg_failures(adapter) or [(endpoint_id, exc)]


def _refused_for_its_content(obs: RoutingObservation) -> bool:
    """Return whether ``obs`` is a failure the upstream blamed on the request itself.

    The breaker's client-error exemption (``is_client_error_status``): such a
    refusal says nothing about how fast the endpoint answers. Recorded in a
    latency profile it became a ``RATE_LIMIT_ERROR_PENALTY_MS`` TTFT sample that
    any caller could add at will, steering the LP and hedging away from an
    endpoint with malformed requests. 408, 429, 5xx and failures without a
    status still count.
    """
    return not obs.success and is_client_error_status(getattr(obs, "status_code", None))


def _row_refused_for_its_content(status_code: Any) -> bool:
    """``_refused_for_its_content`` for a replayed ``api_logs`` row or attempt record."""
    return is_client_error_status(_int_status(status_code))


# Decision-metadata keys the router writes while it executes an attempt. They
# travel with the decision metadata into ``_routing`` and come back on the
# request's observation as ``strategy_metadata["routewise"]``.
#
# ``attempt_ttft_ms`` is the serving attempt's own time to first content,
# measured from when that attempt was dispatched -- for a hedge, from when the
# winning leg started -- and None when it produced none or is not streamed. It
# is the only TTFT RouteWise learns from a request: the serving layer's clock
# starts at request entry and keeps running through gateway work, earlier
# attempts and a hedge's delay, and a non-streaming request has no first token
# at all, only a wall time made mostly of the generation the caller asked for.
#
# ``attempt_completed`` is True once the attempt returned or its stream ended
# without an exception. A failure the serving layer reports after that -- an
# empty completion -- is its verdict on the response, not an endpoint fault.
_ATTEMPT_TTFT_MS_KEY = "attempt_ttft_ms"
_ATTEMPT_COMPLETED_KEY = "attempt_completed"


def _memoized_cdf_ms(profile: ProviderProfile, now: float) -> Callable[[float], float]:
    """Return ``profile``'s CDF in milliseconds at ``now``, remembering each value asked for.

    The hedge math asks a primary for the same two or three values once per
    backup candidate at every checkpoint; this answers each one once.
    """
    cache: dict[float, float] = {}

    def cdf_ms(value_ms: float) -> float:
        value = cache.get(value_ms)
        if value is None:
            value = cache[value_ms] = profile.cdf_at(value_ms / 1000.0, now)
        return value

    return cdf_ms


def _first_content_ms(adapter: Any, attempt_started: float) -> float:
    """Return a serving attempt's time to first content, in milliseconds.

    ``attempt_started`` is the ``time.perf_counter()`` reading taken when the
    attempt was dispatched. A hedge's winner is timed from when its own leg
    started instead: a backup did not exist during the hedge delay, and charging
    it that delay would make the leg that rescued the request look slow.
    """
    if isinstance(adapter, HedgedAdapter):
        leg_ms = adapter.winner_first_content_ms()
        if leg_ms is not None:
            return leg_ms
    return max(0.0, (time.perf_counter() - attempt_started) * 1000.0)


def _routewise_observation_metadata(obs: RoutingObservation) -> Mapping[str, Any]:
    """Return the decision metadata an observation carries back, or an empty mapping."""
    strategy_metadata = getattr(obs, "strategy_metadata", None)
    if not isinstance(strategy_metadata, dict):
        return {}
    routewise = strategy_metadata.get("routewise")
    return routewise if isinstance(routewise, dict) else {}


def _positive_ms(value: Any) -> float | None:
    """Return ``value`` as a positive millisecond count, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if 0.0 < value < float("inf") else None


def _observed_attempt_ttft_ms(obs: RoutingObservation) -> float | None:
    """Return the per-attempt TTFT a successful observation carries, or None.

    The router's own measurement wins whenever the observation brings the
    decision metadata back, None included: a request RouteWise executed without
    a first token (a non-streaming one) is an untimed success, whatever the
    serving layer measured. Only an observation without that metadata -- one
    built outside a RouteWise decision -- falls back to its ``ttft_ms``.
    ``total_latency_ms`` is never a TTFT.
    """
    routewise = _routewise_observation_metadata(obs)
    if _ATTEMPT_TTFT_MS_KEY in routewise:
        return _positive_ms(routewise[_ATTEMPT_TTFT_MS_KEY])
    return _positive_ms(getattr(obs, "ttft_ms", None))


def _failure_is_endpoint_evidence(obs: RoutingObservation) -> bool:
    """Return whether a failed observation says something about the endpoint's latency.

    Left out: a refusal the upstream blamed on the request
    (``_refused_for_its_content``); a failure no endpoint is charged with
    (``RoutingObservation.uncharged``: this gateway refused it before sending,
    so the endpoint it names was never asked); and a terminal failure of an
    attempt the router saw complete -- the serving layer judging a finished
    response unusable, an empty completion above all, which any caller can
    produce with a stop sequence.
    """
    if _refused_for_its_content(obs) or getattr(obs, "uncharged", False) is True:
        return False
    return not (
        getattr(obs, "terminal", True)
        and _routewise_observation_metadata(obs).get(_ATTEMPT_COMPLETED_KEY) is True
    )


# Where a request's prompt-token estimate is kept in its routing context, with
# the messages it was taken from.
_PROMPT_TOKENS_KEY = "prompt_tokens_estimate"


@dataclass
class RouteWiseRuntimeState:
    """Per-model online learning, concurrency pools, and single-owner task state across swaps."""

    predictor: BucketMeanOutputPredictor
    envelope: CostEnvelopeEstimator
    quota_snapshots: ProviderQuotaSnapshotStore
    concurrency_pools: dict[str, ConcurrencyManager] = field(default_factory=dict)
    draining_concurrency_pools: dict[str, ConcurrencyManager] = field(default_factory=dict)
    latency_profiles: dict[str, ProviderProfile] = field(default_factory=dict)
    latency_history_priors_ms: dict[str, float] = field(default_factory=dict)
    probe_sample_watermark_id: int = 0
    probe_self_sample_ids: set[int] = field(default_factory=set)
    active_owner: Any | None = None
    owner_generation: int = 0
    lock: threading.RLock = field(default_factory=threading.RLock)

    def relinquish_owner(self) -> tuple[Any | None, int]:
        """Atomically detach the current active owner and advance ``owner_generation``."""
        with self.lock:
            previous = self.active_owner
            self.active_owner = None
            self.owner_generation += 1
            return previous, self.owner_generation


class RouteWiseRouter:
    """RouteWise router.

    A read-only ``RouteTableView`` supplies model-to-adapter mappings; this
    router only changes the selection policy for models configured with
    ``router: routewise``.
    """

    def __init__(
        self,
        route_table: RouteTableView | None = None,
        config: RouteWiseConfig | None = None,
        params: Any = None,
        health_registry: EndpointHealthRegistry | None = None,
        *,
        dispatch_gate: Any | None = None,
        quota_fetcher_resolver: QuotaFetcherResolver | None = None,
        task_tracker: TaskTracker = noop_task_tracker,
        runtime_state: RouteWiseRuntimeState | None = None,
        stage_runtime_state: bool = False,
        worker_count: int | None = None,
    ) -> None:
        self._health_registry = (
            health_registry if health_registry is not None else EndpointHealthRegistry()
        )
        self._dispatch_gate = dispatch_gate
        self._quota_fetcher_resolver = quota_fetcher_resolver
        self._task_tracker = task_tracker
        self._worker_count = worker_count
        self._staged_runtime_state = bool(stage_runtime_state)
        self._staged_concurrency_limits: dict[str, int] = {}
        self._staged_local_quota_fallbacks: dict[QuotaSource, int] = {}
        self._bundle_lease_source: Callable[[], Any] | None = None

        if config is None and params is not None:
            from .config import RouteWiseConfig as _RWC

            config = _RWC(**params.model_dump())
        if config is None:
            from .config import RouteWiseConfig as _RWC

            config = _RWC()

        self.route_table = route_table
        self.config = config
        if not self._staged_runtime_state:
            # Claimed here for active routers; staged offline candidate builds
            # defer claiming until activation so discarded builds never lower
            # the process-wide probe concurrency cap.
            _claim_probe_limit(self, self.config.routewise_probe_max_concurrency)
        self._rng = random.Random(self.config.random_seed)
        self.reference_api_price = self._parse_reference_api_price(config.reference_api_price)
        self.route_candidates: dict[str, list[RouteProviderCandidate]] = {}
        self._model_routewise_pools: dict[str, str] = {}
        self._endpoint_adapter: dict[str, Any] = {}
        self._endpoint_models: dict[str, set[str]] = {}
        # Canonical model ids with at least one quota route. The envelope is
        # priced into quota candidates only, so models outside this set never
        # need an L/U snapshot; see _select_decision_locked.
        self._quota_bearing_models: set[str] = set()
        # Canonical model ids this router is responsible for. ``None`` means
        # "every model in the attached table" and is only correct for a router
        # that genuinely serves the whole table. The registry narrows this to
        # the one model it built the router for; see attach_route_table.
        self._model_scope: frozenset[str] | None = None

        if runtime_state is None:
            predictor = BucketMeanOutputPredictor(
                default_output=self.config.output_default_tokens,
                min_bucket_samples=self.config.output_min_bucket_samples,
                min_model_samples=self.config.output_min_model_samples,
                min_global_samples=self.config.output_min_global_samples,
            )
            envelope = CostEnvelopeEstimator(
                lower_percentile=self.config.envelope_lower_percentile,
                upper_percentile=self.config.envelope_upper_percentile,
                window_sec=self.config.envelope_window_hours * 3600.0,
                min_samples=self.config.envelope_min_samples,
                max_samples=self.config.envelope_max_samples,
                cache_ttl_sec=self.config.envelope_cache_ttl_sec,
            )
            runtime_state = RouteWiseRuntimeState(
                predictor=predictor,
                envelope=envelope,
                quota_snapshots=ProviderQuotaSnapshotStore(resolver=quota_fetcher_resolver),
                active_owner=None if self._staged_runtime_state else self,
            )
        elif not self._staged_runtime_state:
            with runtime_state.lock:
                runtime_state.active_owner = self

        self._runtime_state = runtime_state
        self.predictor = runtime_state.predictor
        self.envelope = runtime_state.envelope
        self.quota_snapshots = runtime_state.quota_snapshots
        # One resource manager per pool id, built from route-level policies.
        self.quota_pools: dict[str, QuotaPool] = {}
        if self._staged_runtime_state:
            self.concurrency_pools: dict[str, ConcurrencyManager] = dict(
                runtime_state.concurrency_pools
            )
            self._draining_concurrency_pools: dict[str, ConcurrencyManager] = dict(
                runtime_state.draining_concurrency_pools
            )
            self._latency_profiles: dict[str, ProviderProfile] = dict(
                runtime_state.latency_profiles
            )
            self._latency_history_priors_ms: dict[str, float] = dict(
                runtime_state.latency_history_priors_ms
            )
        else:
            self.concurrency_pools = runtime_state.concurrency_pools
            self._draining_concurrency_pools = runtime_state.draining_concurrency_pools
            self._latency_profiles = runtime_state.latency_profiles
            self._latency_history_priors_ms = runtime_state.latency_history_priors_ms
        self._endpoint_concurrency_pool: dict[str, str] = {}
        self._local_quota_fallback_pools: set[str] = set()
        self._local_quota_fallback_limits: dict[QuotaSource, int] = {}
        self._allow_uncalibrated_quota_only = False

        self._route_commit_lock = threading.RLock()
        self._quota_refresh_task: asyncio.Task[None] | None = None
        self._probe_task: asyncio.Task[None] | None = None
        self._probe_task_config: tuple[bool, float] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._probe_task_reconcile_lock = asyncio.Lock()
        self._lifecycle_started = False
        self._maintenance_paused = False
        self._operational_store: Any | None = None
        self._last_probe_results: list[RouteWiseProbeResult] = []
        self._probe_holder_id = f"{os.getpid()}:{uuid.uuid4().hex}"
        self._probe_sample_watermark_id = runtime_state.probe_sample_watermark_id
        self._probe_self_sample_ids: set[int] = runtime_state.probe_self_sample_ids
        # Last LP state retained for tests and diagnostics.
        self._last_lp_statuses: dict[str, str] = {}
        self._last_lp_weights: dict[str, dict[str, float]] = {}
        # Route weightings already warned about; see _warn_on_route_weights.
        self._warned_route_weights: set[tuple[str, tuple[tuple[str, float], ...]]] = set()

        if self.route_table is not None:
            # Avoid dispatching to an overrideable public method before a
            # subclass has finished initializing; this instance is not yet
            # published, but keep the same lock invariant as runtime refresh.
            with self._route_commit_lock:
                self._rebuild_from_route_table()

    @property
    def runtime_state(self) -> RouteWiseRuntimeState:
        """Return the per-model online learning and concurrency state container."""
        return self._runtime_state

    @property
    def dispatch_gate(self) -> Any | None:
        """Return the outbound security dispatch gate, if attached."""
        return self._dispatch_gate

    @dispatch_gate.setter
    def dispatch_gate(self, value: Any | None) -> None:
        self._dispatch_gate = value

    def _current_owner_generation(self) -> int | None:
        with self._runtime_state.lock:
            if self._staged_runtime_state or self._runtime_state.active_owner is not self:
                return None
            return self._runtime_state.owner_generation

    def _is_active_runtime_owner(self, expected_generation: int | None = None) -> bool:
        with self._runtime_state.lock:
            if self._staged_runtime_state or self._runtime_state.active_owner is not self:
                return False
            return (
                expected_generation is None
                or self._runtime_state.owner_generation == expected_generation
            )

    def _commit_concurrency_pools_locked(
        self,
        desired_limits: Mapping[str, int],
    ) -> dict[str, ConcurrencyManager]:
        """Reconcile per-model concurrency pools in place, preserving active in-flight counts."""
        state = self._runtime_state
        state.draining_concurrency_pools = {
            pool_id: manager
            for pool_id, manager in state.draining_concurrency_pools.items()
            if manager.active > 0
        }
        previous_pools = state.concurrency_pools
        new_pools: dict[str, ConcurrencyManager] = {}
        for pool_id, desired_limit in desired_limits.items():
            existing = previous_pools.get(pool_id) or state.draining_concurrency_pools.pop(
                pool_id, None
            )
            if existing is not None:
                if existing.limit != desired_limit:
                    existing.update_limit(desired_limit)
                new_pools[pool_id] = existing
            else:
                new_pools[pool_id] = ConcurrencyManager(desired_limit)
        for pool_id, old_manager in previous_pools.items():
            if pool_id not in new_pools and old_manager.active > 0:
                state.draining_concurrency_pools[pool_id] = old_manager
        state.concurrency_pools = new_pools
        self._draining_concurrency_pools = state.draining_concurrency_pools
        return new_pools

    def activate_runtime_state(self) -> Any | None:
        """Commit staged pool limits and assume single-owner maintenance responsibility."""
        with self._runtime_state.lock, self._route_commit_lock:
            previous_owner = self._runtime_state.active_owner
            self._runtime_state.active_owner = self
            self._runtime_state.owner_generation += 1
            if self._staged_runtime_state:
                self._staged_runtime_state = False
                _claim_probe_limit(self, self.config.routewise_probe_max_concurrency)
                self.quota_snapshots.configure_local_fallbacks(self._staged_local_quota_fallbacks)
                self.concurrency_pools = self._commit_concurrency_pools_locked(
                    self._staged_concurrency_limits
                )
                for endpoint_id in list(self._latency_profiles):
                    live_prof = self._runtime_state.latency_profiles.get(endpoint_id)
                    if live_prof is not None:
                        self._latency_profiles[endpoint_id] = live_prof
                    live_prior = self._runtime_state.latency_history_priors_ms.get(endpoint_id)
                    if live_prior is not None:
                        self._latency_history_priors_ms[endpoint_id] = live_prior
                self._runtime_state.latency_profiles = self._latency_profiles
                self._runtime_state.latency_history_priors_ms = self._latency_history_priors_ms
                self._probe_sample_watermark_id = max(
                    self._probe_sample_watermark_id,
                    self._runtime_state.probe_sample_watermark_id,
                )
            return previous_owner if previous_owner is not self else None

    def _resolve_concurrency_pool(self, pool_id: str | None) -> ConcurrencyManager | None:
        """Return the authoritative per-model ``ConcurrencyManager`` for *pool_id*."""
        if not pool_id or pool_id not in self.concurrency_pools:
            return None
        if self._staged_runtime_state:
            return self.concurrency_pools.get(pool_id)
        with self._runtime_state.lock:
            return (
                self._runtime_state.concurrency_pools.get(pool_id)
                or self._runtime_state.draining_concurrency_pools.get(pool_id)
                or self.concurrency_pools.get(pool_id)
            )

    def _ensure_health(self, endpoint_id: str) -> None:
        self._health_registry.ensure(endpoint_id)

    def _on_success(
        self,
        endpoint_id: str,
        *,
        caller_id: str | None = None,
    ) -> None:
        self._health_registry.record_success(endpoint_id, caller_id=caller_id)

    def _on_failure(
        self,
        endpoint_id: str,
        *,
        reason: str = "error",
        detail: str | None = None,
        exc: BaseException | None = None,
        caller_id: str | None = None,
        caller_label: str | None = None,
    ) -> None:
        self._health_registry.record_failure(
            endpoint_id,
            reason=reason,
            detail=detail,
            exc=exc,
            caller_id=caller_id,
            caller_label=caller_label,
        )

    def get_provider_status(self) -> dict[str, dict[str, Any]]:
        """Return a snapshot of provider availability and circuit state."""
        return self._health_registry.snapshot()

    # ------------------------------------------------------------------
    # Lifecycle / registry binding
    # ------------------------------------------------------------------

    def attach_route_table(
        self,
        route_table: RouteTableView,
        *,
        model_scope: Collection[str] | None = None,
    ) -> None:
        """Bind the shared read-only route table after strategy construction.

        The table is process-wide and carries every model, including ones this
        router does not serve. ``model_scope`` restricts every route-derived
        structure — candidates, endpoint adapters, latency profiles, resource
        pools, quota sources and active probe targets — to those canonical
        model ids.

        The scope is sticky: it is remembered across later re-attachments, so a
        caller that re-binds the full table without knowing about scoping (a
        runtime model publish, say) cannot silently widen this router back to
        the whole fleet. Passing ``None`` keeps the current scope.
        """
        with self._route_commit_lock:
            if model_scope is not None:
                self._model_scope = frozenset(model_scope)
            self.route_table = route_table
            self._last_lp_statuses = {}
            self._last_lp_weights = {}
            self._rebuild_from_route_table()
        self._ensure_quota_refresh_task()

    def attach_operational_store(self, operational_store: Any | None) -> None:
        """Bind the operational store used for persisted probe samples."""
        self._operational_store = operational_store

    def apply_runtime_overrides(
        self,
        *,
        budget_alpha: float | None = None,
        latency_slo_sec: float | None = None,
        routewise_probe_enabled: bool | None = None,
        routewise_probe_interval_sec: float | None = None,
    ) -> None:
        """Apply live RouteWise runtime settings from the admin API.

        Only algorithm knobs are runtime-overridable; resource limits are
        route-level configuration (``quota:`` / ``concurrency:`` blocks).
        """
        with self._route_commit_lock:
            current = self.config
            # Publish one new immutable-by-convention snapshot while decision
            # construction holds the same lock, so one decision cannot mix
            # fields from two settings generations.
            self.config = replace(
                current,
                budget_alpha=(current.budget_alpha if budget_alpha is None else budget_alpha),
                latency_slo_sec=(
                    current.latency_slo_sec if latency_slo_sec is None else latency_slo_sec
                ),
                routewise_probe_enabled=(
                    current.routewise_probe_enabled
                    if routewise_probe_enabled is None
                    else routewise_probe_enabled
                ),
                routewise_probe_interval_sec=(
                    current.routewise_probe_interval_sec
                    if routewise_probe_interval_sec is None
                    else routewise_probe_interval_sec
                ),
            )

    def set_allow_uncalibrated_quota_only(self, allow: bool) -> None:
        """Allow cold start with uncalibrated quota-only routes when a parent router serves locally."""
        self._allow_uncalibrated_quota_only = bool(allow)

    def _rebuild_from_route_table(self) -> None:
        existing_latency_profiles = (
            dict(self._runtime_state.latency_profiles)
            if self._runtime_state.latency_profiles
            else dict(self._latency_profiles)
        )
        existing_latency_history_priors_ms = (
            dict(self._runtime_state.latency_history_priors_ms)
            if self._runtime_state.latency_history_priors_ms
            else dict(self._latency_history_priors_ms)
        )
        self.classified = {}
        self.route_candidates = {}
        self._model_routewise_pools = {}
        self._endpoint_adapter = {}
        self._endpoint_models = {}
        self._quota_bearing_models = set()
        self._latency_profiles = {}
        self._latency_history_priors_ms = {}
        self._classify_all()
        self._validate_routes()
        self._build_resource_pools()
        for model_id, candidates in self.route_candidates.items():
            if any(candidate.provider_type is ProviderType.QUOTA for candidate in candidates):
                self._quota_bearing_models.add(model_id)
            for candidate in candidates:
                adapter = candidate.adapter
                endpoint_id = candidate.endpoint_id
                self._endpoint_adapter[endpoint_id] = adapter
                self._endpoint_models.setdefault(endpoint_id, set()).add(model_id)
                if endpoint_id not in self._latency_profiles:
                    self._latency_profiles[endpoint_id] = existing_latency_profiles.get(
                        endpoint_id
                    ) or ProviderProfile(
                        endpoint_id=endpoint_id,
                        window_sec=self.config.latency_window_sec,
                        max_samples=self.config.latency_max_samples_per_profile,
                    )
                    if endpoint_id in existing_latency_history_priors_ms:
                        self._latency_history_priors_ms[endpoint_id] = (
                            existing_latency_history_priors_ms[endpoint_id]
                        )
        if not self._staged_runtime_state:
            self._runtime_state.latency_profiles = self._latency_profiles
            self._runtime_state.latency_history_priors_ms = self._latency_history_priors_ms

    def refresh_route_table(self) -> None:
        """Rebuild under the decision lock, preserving prior valid state if validation fails.

        A router replaced by a newer bundle does nothing: rebuilding from its own
        older table would overwrite the runtime state it still shares with the owner.
        """
        with self._route_commit_lock:
            if not self._staged_runtime_state and self._runtime_state.active_owner is not self:
                return
            prev_route_candidates = self.route_candidates
            prev_model_pools = self._model_routewise_pools
            prev_endpoint_adapter = self._endpoint_adapter
            prev_endpoint_models = self._endpoint_models
            prev_quota_bearing_models = self._quota_bearing_models
            prev_latency_profiles = self._latency_profiles
            prev_latency_priors = self._latency_history_priors_ms
            prev_quota_pools = self.quota_pools
            prev_concurrency_pools = self.concurrency_pools
            prev_draining_concurrency = dict(self._draining_concurrency_pools)
            prev_concurrency_limits = {
                pool_id: manager.limit
                for pool_id, manager in {
                    **self._draining_concurrency_pools,
                    **self.concurrency_pools,
                }.items()
            }
            prev_endpoint_concurrency_pool = self._endpoint_concurrency_pool
            prev_local_fallback_pools = self._local_quota_fallback_pools
            prev_local_fallback_limits = dict(self._local_quota_fallback_limits)
            try:
                self._rebuild_from_route_table()
            except Exception:
                self.route_candidates = prev_route_candidates
                self._model_routewise_pools = prev_model_pools
                self._endpoint_adapter = prev_endpoint_adapter
                self._endpoint_models = prev_endpoint_models
                self._quota_bearing_models = prev_quota_bearing_models
                self._latency_profiles = prev_latency_profiles
                self._latency_history_priors_ms = prev_latency_priors
                self.quota_pools = prev_quota_pools
                self.concurrency_pools = prev_concurrency_pools
                self._draining_concurrency_pools = prev_draining_concurrency
                for pool_id, limit in prev_concurrency_limits.items():
                    manager = self.concurrency_pools.get(
                        pool_id
                    ) or self._draining_concurrency_pools.get(pool_id)
                    if manager is not None and manager.limit != limit:
                        manager.update_limit(limit)
                self._endpoint_concurrency_pool = prev_endpoint_concurrency_pool
                self._local_quota_fallback_pools = prev_local_fallback_pools
                self._local_quota_fallback_limits = prev_local_fallback_limits
                self.quota_snapshots.configure_local_fallbacks(prev_local_fallback_limits)
                raise
        self._ensure_quota_refresh_task()

    def _ensure_quota_refresh_task(self) -> None:
        """Start the quota refresh loop for a running router that now has a quota source.

        ``start`` schedules the loop only for the quota sources the table held
        then. A quota route added later -- an admin edit, or a config restore
        re-applying persisted routes after the router started -- would never
        get a provider snapshot, and an unready quota pool is skipped: its
        traffic went to paid legs until a restart.
        """
        if (
            not self._lifecycle_started
            or self._maintenance_paused
            or not self._is_active_runtime_owner()
            or not self._quota_sources()
        ):
            return
        task = self._quota_refresh_task
        if task is not None and not task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Not on an event loop: ``start`` schedules the loop instead.
            return
        self._quota_refresh_task = asyncio.create_task(
            self._refresh_quota_snapshots_loop(),
            name="RouteWiseRouter.refresh_quota_snapshots",
        )

    async def start(self) -> bool:
        """Start periodic maintenance tasks.

        Checks quota-bearing pools for a calibrated envelope before any
        background tasks are scheduled. An uncalibrated pool that still has a
        non-quota leg is degraded (its quota provider is masked until traffic
        calibrates the envelope) rather than fatal; only a quota-only pool with
        no fallback raises :class:`EnvelopeNotCalibratedError`, which the server
        bootstrap path propagates so deployment fails fast instead of leaving a
        model unroutable. See :meth:`_validate_envelope_calibration`.

        Returns:
            True when this call is what activated the router, False when it was
            already running. A caller that wraps the router needs that
            distinction to know whether stopping it is its own to do; treating
            an idempotent start as ownership would let a wrapper cancel
            background work the composition root owns.
        """
        async with self._lifecycle_lock:
            self._validate_envelope_calibration()
            already_started = self._lifecycle_started
            self._lifecycle_started = True
            self._maintenance_paused = False
            try:
                if self._is_active_runtime_owner():
                    self._ensure_quota_refresh_task()
                    await self.refresh_probe_task()
            except BaseException:
                if not already_started:
                    # The caller never received ownership. Drain everything this
                    # start created before releasing the lifecycle lock, even if
                    # the caller is cancelled again while cleanup runs.
                    cleanup = asyncio.gather(self._stop_locked(), return_exceptions=True)
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            continue
                    (error,) = cleanup.result()
                    if isinstance(error, BaseException):
                        logger.error("RouteWise startup cleanup failed", exc_info=error)
                raise
        return not already_started

    async def refresh_probe_task(self) -> None:
        """Immediately reconcile the active probe loop with its config snapshot."""
        async with self._probe_task_reconcile_lock:
            config = self.config
            desired_enabled = (
                bool(config.routewise_probe_enabled) and self._is_active_runtime_owner()
            )
            desired = (
                desired_enabled,
                float(config.routewise_probe_interval_sec),
            )
            task = self._probe_task
            if (
                desired[0]
                and task is not None
                and not task.done()
                and self._probe_task_config == desired
            ):
                return
            self._probe_task = None
            self._probe_task_config = None
            if task is not None:
                task.cancel()
                await _await_cancelled_child(task)
            if desired[0] and self._lifecycle_started and not self._maintenance_paused:
                self._probe_task = asyncio.create_task(
                    self._routewise_probe_loop(),
                    name="RouteWiseRouter.active_probe",
                )
                self._probe_task_config = desired

    async def pause_maintenance(self) -> None:
        """Pause periodic probe and quota tasks without stopping or retiring this router."""
        async with self._lifecycle_lock:
            self._maintenance_paused = True
            quota_refresh_task = self._quota_refresh_task
            self._quota_refresh_task = None
            if quota_refresh_task is not None:
                quota_refresh_task.cancel()
                await _await_cancelled_child(quota_refresh_task)

            async with self._probe_task_reconcile_lock:
                probe_task = self._probe_task
                self._probe_task = None
                self._probe_task_config = None
                if probe_task is not None:
                    probe_task.cancel()
                    await _await_cancelled_child(probe_task)

    async def stop(self) -> None:
        """Stop periodic maintenance tasks."""
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        # Mark retirement before awaiting any task cleanup. A concurrent
        # settings refresh can then stop a probe but cannot replace it, and
        # a concurrent start waits until every old maintenance task is gone.
        self._lifecycle_started = False
        quota_refresh_task = self._quota_refresh_task
        self._quota_refresh_task = None
        if quota_refresh_task is not None:
            quota_refresh_task.cancel()
            await _await_cancelled_child(quota_refresh_task)

        async with self._probe_task_reconcile_lock:
            probe_task = self._probe_task
            self._probe_task = None
            self._probe_task_config = None
            if probe_task is not None:
                probe_task.cancel()
                await _await_cancelled_child(probe_task)

    async def refresh_quota_snapshots_once(self) -> None:
        """Refresh provider quota snapshots for configured S_Q candidates."""
        with self._runtime_state.lock:
            owner = self._runtime_state.active_owner
            if owner is not None and owner is not self:
                return
        await self.quota_snapshots.refresh_once(self._quota_sources())

    async def _refresh_quota_snapshots_loop(self) -> None:
        interval = max(1.0, float(self.config.quota_snapshot_refresh_interval_sec))
        try:
            while True:
                if not self._is_active_runtime_owner():
                    return
                try:
                    await self.refresh_quota_snapshots_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "routewise_quota_snapshot_loop_failed",
                        extra={"event": "routewise_quota_snapshot_loop_failed"},
                    )
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            return

    async def _routewise_probe_loop(self) -> None:
        try:
            while True:
                if not self._is_active_runtime_owner():
                    return
                try:
                    await self._run_probe_cycle()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "routewise_probe_loop_failed",
                        extra={"event": "routewise_probe_loop_failed"},
                    )
                interval = max(1.0, float(self.config.routewise_probe_interval_sec))
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            return

    async def _run_probe_cycle(self) -> list[RouteWiseProbeResult]:
        """Run one background probe cycle with DB-backed leader election."""
        owner_gen = self._current_owner_generation()
        if owner_gen is None:
            self._last_probe_results = []
            return []
        await self.sync_probe_samples_once(expected_generation=owner_gen)
        if not self._is_active_runtime_owner(owner_gen):
            self._last_probe_results = []
            return []
        if not await self._try_acquire_probe_lease():
            self._last_probe_results = []
            return []
        if not self._is_active_runtime_owner(owner_gen):
            self._last_probe_results = []
            return []
        return await self.run_probe_once(idle_only=None, expected_generation=owner_gen)

    async def _try_acquire_probe_lease(self) -> bool:
        store = self._operational_store
        if store is None:
            return True
        acquire = getattr(store, "try_acquire_routewise_probe_lease", None)
        if not callable(acquire):
            return True
        interval = max(float(self.config.routewise_probe_interval_sec), 1.0)
        timeout = max(float(self.config.routewise_probe_timeout_sec), 1.0)
        ttl_sec = max(interval * 2.0, timeout + 1.0, 5.0)
        try:
            return bool(
                await acquire(
                    lease_key=self._probe_lease_key(),
                    holder_id=self._probe_holder_id,
                    ttl_sec=ttl_sec,
                )
            )
        except Exception:
            logger.warning(
                "routewise_probe_lease_acquire_failed",
                extra={"event": "routewise_probe_lease_acquire_failed"},
                exc_info=True,
            )
            return False

    def _probe_lease_key(self) -> str:
        model_ids = sorted(
            {
                model_id
                for endpoint_models in self._endpoint_models.values()
                for model_id in endpoint_models
            }
        )
        if model_ids:
            return "routewise-probe:" + ",".join(model_ids)
        return "routewise-probe:endpoints:" + ",".join(sorted(self._endpoint_adapter))

    def _probe_history_start(self) -> dt.datetime | None:
        """Return the oldest probe time the history prior may use, or None for no bound.

        The id watermark is no bound by itself: it starts at 0 when startup
        replayed no rows, and the table keeps older ones.
        """
        lookback_sec = max(
            float(self.config.latency_history_prior_window_sec),
            float(self.config.latency_window_sec),
            1.0,
        )
        try:
            return dt.datetime.now(dt.UTC) - dt.timedelta(seconds=lookback_sec)
        except OverflowError:  # an infinite window, or one longer than the calendar
            return None

    async def sync_probe_samples_once(
        self,
        *,
        expected_generation: int | None = None,
    ) -> dict[str, int]:
        """Replay probe samples persisted by another worker into local memory."""
        owner_gen = (
            expected_generation
            if expected_generation is not None
            else self._current_owner_generation()
        )
        if owner_gen is None or not self._is_active_runtime_owner(owner_gen):
            return {"rows": 0, "applied_rows": 0, "latency_events": 0}
        store = self._operational_store
        if store is None:
            return {"rows": 0, "applied_rows": 0, "latency_events": 0}
        try:
            rows = await store.list_routewise_probe_samples(
                since=self._probe_history_start(),
                after_id=self._probe_sample_watermark_id,
                limit=_PROBE_READBACK_MAX_ROWS,
            )
        except Exception:
            logger.warning(
                "routewise_probe_sample_sync_failed",
                extra={"event": "routewise_probe_sample_sync_failed"},
                exc_info=True,
            )
            return {"rows": 0, "applied_rows": 0, "latency_events": 0}
        if not rows or not self._is_active_runtime_owner(owner_gen):
            return {"rows": 0, "applied_rows": 0, "latency_events": 0}

        max_seen_id = self._probe_sample_watermark_id
        replay_rows: list[Mapping[str, Any]] = []
        for row in sorted(rows, key=lambda item: self._int_or_zero(item.get("id"))):
            sample_id = self._int_or_zero(row.get("id"))
            if sample_id > max_seen_id:
                max_seen_id = sample_id
            if sample_id and sample_id in self._probe_self_sample_ids:
                self._probe_self_sample_ids.discard(sample_id)
                continue
            replay_rows.append(row)

        counts = self.bootstrap_from_probe_rows(replay_rows)
        self._probe_sample_watermark_id = max_seen_id
        self._runtime_state.probe_sample_watermark_id = max(
            self._runtime_state.probe_sample_watermark_id,
            max_seen_id,
        )
        return {
            "rows": len(rows),
            "applied_rows": len(replay_rows),
            "latency_events": counts["latency_events"],
        }

    def set_probe_sample_watermark(self, sample_id: int | None) -> None:
        """Mark persisted probe rows through *sample_id* as already replayed."""
        if sample_id is not None:
            self._probe_sample_watermark_id = max(
                self._probe_sample_watermark_id,
                max(int(sample_id), 0),
            )
            self._runtime_state.probe_sample_watermark_id = max(
                self._runtime_state.probe_sample_watermark_id,
                self._probe_sample_watermark_id,
            )

    async def run_probe_once(
        self,
        *,
        model_id: str | None = None,
        endpoint_id: str | None = None,
        idle_only: bool | None = None,
        expected_generation: int | None = None,
    ) -> list[RouteWiseProbeResult]:
        """Actively probe RouteWise endpoint TTFT and update latency profiles.

        Probes are intentionally tiny (one output token) and bypass quota /
        concurrency reservations; they only warm the latency layer used by the
        LP. Provider failures are recorded as failed latency outcomes so they
        receive the normal RouteWise 60s error penalty.

        ``routewise_probe_max_concurrency`` is enforced across every RouteWise
        router in the process rather than per router, so two models that share
        one provider subscription cannot probe it at the same moment — see
        ``_ProbeConcurrencyGate``. A manual probe from the admin console queues
        behind the background loops for the same reason. The cap covers the
        provider call only; sample recording and persistence happen outside it.

        Endpoints whose catalog entry is ``on_demand: true`` are never probed,
        even when named explicitly via ``endpoint_id`` — see ``_probe_targets``.
        """
        owner_gen = (
            expected_generation
            if expected_generation is not None
            else self._current_owner_generation()
        )
        if owner_gen is None or not self._is_active_runtime_owner(owner_gen):
            self._last_probe_results = []
            return []
        endpoints = self._probe_targets(
            model_id=model_id,
            endpoint_id=endpoint_id,
            idle_only=bool(
                self.config.routewise_probe_idle_only if idle_only is None else idle_only
            ),
        )
        if not endpoints:
            self._last_probe_results = []
            return []

        results = await asyncio.gather(
            *(
                self._probe_endpoint(endpoint, expected_generation=owner_gen)
                for endpoint in endpoints
            )
        )
        if not self._is_active_runtime_owner(owner_gen):
            self._last_probe_results = []
            return []
        self._last_probe_results = [result for result in results if result is not None]
        return list(self._last_probe_results)

    def _probe_targets(
        self,
        *,
        model_id: str | None,
        endpoint_id: str | None,
        idle_only: bool,
    ) -> list[str]:
        now = time.time()
        targets: list[str] = []
        for current_endpoint in sorted(self._endpoint_adapter):
            if endpoint_id and current_endpoint != endpoint_id:
                continue
            if model_id and model_id not in self._endpoint_models.get(current_endpoint, set()):
                continue
            # A catalog-`on_demand` backend (ModelConfig.on_demand — a lazily
            # loaded model on shared GPUs, distinct from RouteWise's
            # `provider_type == "on_demand"` pricing class) is started by its
            # first request, stopped when idle, and refused fast when no GPU is
            # vacant. An active latency probe is exactly the traffic that
            # defeats that design: such an endpoint idles by construction, so
            # `idle_only` selects it on *every* cycle — each probe cold-starts
            # or keeps resident whichever backends win the GPU race (the idle
            # timer never fires) and books the 60s error penalty against the
            # rest for "no vacant GPU" failures the probing itself caused.
            # Liveness for these comes from the gateway's /health polling of
            # the deployment proxy, not per-endpoint generation. Skipped even
            # for an explicit `endpoint_id` request, because a manual probe
            # cold-starts real GPUs all the same. `is True` for the same reason
            # the status monitor checks `=== true`: the flag crosses config
            # boundaries, and anything but the literal True must leave the
            # endpoint probeable.
            if getattr(self._endpoint_adapter[current_endpoint].config, "on_demand", None) is True:
                continue
            if idle_only:
                profile = self._latency_profiles.get(current_endpoint)
                last_seen = profile.last_event_time(now) if profile is not None else None
                idle_threshold = max(float(self.config.routewise_probe_idle_threshold_sec), 0.0)
                if last_seen is not None and now - last_seen < idle_threshold:
                    continue
            targets.append(current_endpoint)
        return targets

    def bind_bundle_lease_source(
        self,
        source: Callable[[], Any] | None,
    ) -> None:
        """Bind active bundle-lease factory for background probes."""
        self._bundle_lease_source = source

    async def _probe_endpoint(
        self,
        endpoint_id: str,
        *,
        expected_generation: int | None = None,
    ) -> RouteWiseProbeResult | None:
        owner_gen = (
            expected_generation
            if expected_generation is not None
            else self._current_owner_generation()
        )
        if owner_gen is None or not self._is_active_runtime_owner(owner_gen):
            return None
        adapter = self._endpoint_adapter.get(endpoint_id)
        if adapter is None:
            return None
        lease_source = self._bundle_lease_source
        probe_bundle_lease = lease_source() if callable(lease_source) else None
        if callable(lease_source) and probe_bundle_lease is None:
            return None
        model_id = sorted(self._endpoint_models.get(endpoint_id) or {adapter.config.id})[0]
        prior_validator = attempt_context.get_attempt_state().send_validator

        def _validate_probe_send(send_adapter: Any, selected_api_key: Any = None) -> None:
            if callable(prior_validator):
                prior_validator(send_adapter, selected_api_key)
            if (
                not self._is_active_runtime_owner(owner_gen)
                or self._endpoint_adapter.get(endpoint_id) is not adapter
            ):
                retired_exc = RuntimeError("probe_adapter_retired")
                retired_exc.uncharged_policy_refusal = True  # type: ignore[attr-defined]
                raise retired_exc
            if self._dispatch_gate is not None:
                self._dispatch_gate.check_attempt(
                    model_id=model_id,
                    endpoint_id=endpoint_id,
                    adapter=send_adapter,
                    selected_api_key=selected_api_key,
                    at_send_time=True,
                )

        try:
            try:
                async with _probe_concurrency_gate().slot():
                    if (
                        not self._is_active_runtime_owner(owner_gen)
                        or self._endpoint_adapter.get(endpoint_id) is not adapter
                    ):
                        return None
                    with attempt_context.push_attempt_state(send_validator=_validate_probe_send):
                        ttft_ms = await asyncio.wait_for(
                            self._measure_probe_ttft_ms(self._leaf_for_adapter(adapter, model_id)),
                            timeout=max(float(self.config.routewise_probe_timeout_sec), 1.0),
                        )
            finally:
                if probe_bundle_lease is not None:
                    probe_bundle_lease.release()
        except Exception as exc:
            if getattr(exc, "uncharged_policy_refusal", False) or not self._is_active_runtime_owner(
                owner_gen
            ):
                return None
            error = self._probe_error_summary(exc)
            result = RouteWiseProbeResult(
                model_id=model_id,
                endpoint_id=endpoint_id,
                ok=False,
                ttft_ms=None,
                error=error,
            )
            self._record_probe_result(result)
            saved_id = await self._persist_probe_result(result)
            if self._is_active_runtime_owner(owner_gen):
                self._remember_self_probe_sample_id(saved_id)
            return result

        if not self._is_active_runtime_owner(owner_gen):
            return None
        result = RouteWiseProbeResult(
            model_id=model_id,
            endpoint_id=endpoint_id,
            ok=True,
            ttft_ms=ttft_ms,
            error=None,
        )
        self._record_probe_result(result)
        saved_id = await self._persist_probe_result(result)
        if self._is_active_runtime_owner(owner_gen):
            self._remember_self_probe_sample_id(saved_id)
        return result

    @staticmethod
    async def _measure_probe_ttft_ms(adapter: BaseAdapter) -> float:
        messages = [{"role": "user", "content": "Write a one-sentence greeting."}]
        start = time.perf_counter()
        stream = adapter.stream_chat_completion(
            messages,
            max_tokens=8,
            temperature=0,
        )
        try:
            async for chunk in stream:
                if has_non_empty_content(chunk):
                    return (time.perf_counter() - start) * 1000.0
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(Exception):
                    await aclose()
        raise RuntimeError("probe_no_content")

    @staticmethod
    def _probe_error_summary(exc: BaseException) -> str:
        detail = (operator_safe_error(exc) or "").strip()
        if not detail:
            detail = exc.__class__.__name__
        if len(detail) > 240:
            detail = detail[:237] + "..."
        return detail

    def _record_probe_result(self, result: RouteWiseProbeResult) -> None:
        profile = self._latency_profiles.get(result.endpoint_id)
        if profile is None:
            return
        now = time.time()
        if result.ok and result.ttft_ms is not None and result.ttft_ms > 0:
            self._record_latency_success(result.endpoint_id, now, result.ttft_ms)
            return
        profile.record(now, -1.0, result.error or "probe_error")

    def _record_latency_success(
        self,
        endpoint_id: str,
        now: float,
        ttft_ms: float,
    ) -> None:
        profile = self._latency_profiles.get(endpoint_id)
        if profile is None or ttft_ms <= 0:
            return
        profile.record(now, ttft_ms, None)
        prior = self._latency_history_priors_ms.get(endpoint_id)
        if prior is None:
            self._latency_history_priors_ms[endpoint_id] = ttft_ms
        else:
            self._latency_history_priors_ms[endpoint_id] = (prior + ttft_ms) / 2.0

    async def _persist_probe_result(self, result: RouteWiseProbeResult) -> int | None:
        store = self._operational_store
        if store is None:
            return None
        try:
            return await store.insert_routewise_probe_sample(
                model_id=result.model_id,
                endpoint_id=result.endpoint_id,
                ttft_ms=result.ttft_ms,
                ok=result.ok,
                error=result.error,
                cost_usd=None,
                checked_at=dt.datetime.now(dt.UTC),
            )
        except Exception:
            logger.warning(
                "routewise_probe_sample_persist_failed",
                extra={
                    "event": "routewise_probe_sample_persist_failed",
                    "endpoint_id": result.endpoint_id,
                },
                exc_info=True,
            )
        return None

    def _remember_self_probe_sample_id(self, sample_id: int | None) -> None:
        if not isinstance(sample_id, int) or isinstance(sample_id, bool):
            return
        if sample_id <= 0:
            return
        self._probe_self_sample_ids.add(sample_id)
        while len(self._probe_self_sample_ids) > _PROBE_SELF_SAMPLE_ID_CAP:
            self._probe_self_sample_ids.pop()

    # ------------------------------------------------------------------
    # Classification and helpers
    # ------------------------------------------------------------------

    def _classify_all(self) -> None:
        route_table = self.route_table
        if route_table is None:
            return
        scope = self._model_scope
        for effective_route in route_table.iter_effective_routes():
            model_id = effective_route.canonical_model_id
            if scope is not None and model_id not in scope:
                # Not this router's model. Classifying it here would put its
                # endpoints into _endpoint_adapter, which is what the active
                # probe loop walks — the router would then send real upstream
                # requests for models it never routes.
                continue
            if model_id in self.route_candidates:
                continue
            candidates = build_provider_candidates(model_id, effective_route.adapters)
            self._warn_on_route_weights(model_id, candidates)
            self.route_candidates[model_id] = candidates
            pools = {candidate.routewise_pool for candidate in candidates}
            if len(pools) == 1:
                self._model_routewise_pools[model_id] = next(iter(pools))
            else:
                self._model_routewise_pools[model_id] = model_id
                if pools:
                    logger.warning(
                        "Model '%s' has multiple routewise_pool values %s; using model_id pool",
                        model_id,
                        sorted(pools),
                    )

    def _warn_on_route_weights(
        self,
        model_id: str,
        candidates: list[RouteProviderCandidate],
    ) -> None:
        """Warn once per weighting when a model's routes are not weighted alike.

        RouteWise does not split traffic by weight: every route weighted above
        0 is a full candidate, so a route weighted for a small share -- a staging
        canary, a last-resort fallback -- can take all of the traffic. The
        admin switch to RouteWise refuses such a weighting; one that arrives
        another way (the model catalog, a weight override, an added route) is
        logged here instead, once for each weighting seen.
        """
        weights = {candidate.weight for candidate in candidates}
        if len(weights) < 2:
            return
        key = (model_id, tuple((c.endpoint_id, c.weight) for c in candidates))
        if key in self._warned_route_weights:
            return
        if len(self._warned_route_weights) >= 1024:
            self._warned_route_weights.clear()
        self._warned_route_weights.add(key)
        heaviest = max(weights)
        logger.warning(
            "RouteWise model '%s' has routes weighted below its heaviest (%s); RouteWise "
            "does not split traffic by weight and may send any share of it to each of "
            "them. Set a route's weight to 0 to keep it out.",
            model_id,
            ", ".join(f"{c.endpoint_id}={c.weight:g}" for c in candidates if c.weight < heaviest),
            extra={"event": "routewise_route_weights_ignored", "model_id": model_id},
        )

    def _build_resource_pools(self) -> None:
        """(Re)build per-pool resource managers from route-level policies.

        Routes sharing a pool id share one manager and must declare identical
        policies; conflicting declarations fail at boot. Quota pools are
        snapshot-backed (provider-reported usage is the truth source), so a
        shared pool id naturally shares the provider's global accounting.
        Concurrency counters are router-scoped.
        """
        quota_specs: dict[str, tuple[QuotaPolicy, QuotaSource | None, str, bool]] = {}
        concurrency_specs: dict[str, tuple[ConcurrencyPolicy, str]] = {}
        self._endpoint_concurrency_pool = {}
        local_quota_fallbacks: dict[QuotaSource, int] = {}
        local_quota_fallback_pools: set[str] = set()
        for candidates in self.route_candidates.values():
            for candidate in candidates:
                if (
                    candidate.provider_type is ProviderType.QUOTA
                    and candidate.quota_pool is not None
                    and candidate.quota_policy is not None
                ):
                    prior = quota_specs.get(candidate.quota_pool)
                    spec = (candidate.quota_policy, candidate.quota_source)
                    uses_local_fallback = self._uses_local_quota_fallback(candidate)
                    if prior is not None and (prior[0], prior[1]) != spec:
                        raise ValueError(
                            f"RouteWise quota_pool {candidate.quota_pool!r} is declared "
                            f"with conflicting quota policies by {prior[2]!r} and "
                            f"{candidate.endpoint_id!r}; routes sharing a pool must "
                            "declare identical quota blocks."
                        )
                    quota_specs[candidate.quota_pool] = (
                        *spec,
                        candidate.endpoint_id,
                        bool(uses_local_fallback or (prior[3] if prior is not None else False)),
                    )
                elif (
                    candidate.provider_type is ProviderType.CONCURRENCY
                    and candidate.concurrency_pool is not None
                    and candidate.concurrency_policy is not None
                ):
                    prior_c = concurrency_specs.get(candidate.concurrency_pool)
                    if prior_c is not None and prior_c[0] != candidate.concurrency_policy:
                        raise ValueError(
                            f"RouteWise concurrency_pool {candidate.concurrency_pool!r} is "
                            f"declared with conflicting limits by {prior_c[1]!r} and "
                            f"{candidate.endpoint_id!r}; routes sharing a pool must "
                            "declare identical concurrency blocks."
                        )
                    concurrency_specs[candidate.concurrency_pool] = (
                        candidate.concurrency_policy,
                        candidate.endpoint_id,
                    )
                    self._endpoint_concurrency_pool[candidate.endpoint_id] = (
                        candidate.concurrency_pool
                    )

        quota_pools: dict[str, QuotaPool] = {}
        for pool_id, (policy, source, endpoint, uses_local_fallback) in quota_specs.items():
            if source is None:  # pragma: no cover - enforced in candidates.py
                raise ValueError(
                    f"RouteWise quota_pool {pool_id!r} ({endpoint!r}) has no quota_source"
                )
            pool_source = source
            if uses_local_fallback:
                pool_source = self._local_quota_source(pool_id)
                local_quota_fallbacks[pool_source] = policy.limit
                local_quota_fallback_pools.add(pool_id)
            # Snapshot pools are stateless wrappers (truth lives in the
            # store), so they are always rebuilt against the current store.
            quota_pools[pool_id] = QuotaPool(
                self.quota_snapshots,
                pool_source,
                policy=policy,
            )
        self.quota_pools = quota_pools
        self._local_quota_fallback_pools = local_quota_fallback_pools
        self._local_quota_fallback_limits = dict(local_quota_fallbacks)
        desired_concurrency_limits = {
            pool_id: policy.limit for pool_id, (policy, _endpoint) in concurrency_specs.items()
        }
        if self._staged_runtime_state:
            self._staged_local_quota_fallbacks = dict(local_quota_fallbacks)
            self._staged_concurrency_limits = dict(desired_concurrency_limits)
            self.concurrency_pools = {
                pool_id: ConcurrencyManager(limit)
                for pool_id, limit in desired_concurrency_limits.items()
            }
            return

        with self._runtime_state.lock:
            self.quota_snapshots.configure_local_fallbacks(local_quota_fallbacks)
            self.concurrency_pools = self._commit_concurrency_pools_locked(
                desired_concurrency_limits
            )

    @staticmethod
    def _uses_local_quota_fallback(candidate: RouteProviderCandidate) -> bool:
        """Whether a quota route should use configured quota.limit as local state."""
        metadata = getattr(candidate.adapter.config, "route_metadata", None)
        if not isinstance(metadata, dict):
            return False
        if metadata.get("local_quota_fallback") is True:
            return True
        route_provider = metadata.get("route_provider")
        upstream_provider = metadata.get("upstream_provider")
        return bool(
            route_provider and upstream_provider and str(route_provider) != str(upstream_provider)
        )

    @staticmethod
    def _local_quota_source(pool_id: str) -> QuotaSource:
        return QuotaSource(
            provider="local",
            usage_label=f"routewise:{pool_id}",
            unit="requests",
        )

    def canonical_model_id(self, model_id: str) -> str:
        """Return the canonical id from the currently bound route table."""
        route_table = self.route_table
        return route_table.canonical_id(model_id) if route_table is not None else model_id

    def preferred_endpoint_for_provider(self, model_id: str, provider: str) -> str | None:
        """Return a candidate endpoint of ``provider`` for a policy target.

        The hybrid layer's scheduling policy may name a provider rather than one
        endpoint; a provider can cover several endpoints, so it still has to be
        resolved before it can be preferred. Resolution reads the candidates the
        last route-table rebuild produced, so it can only return endpoints inside
        the router's own scope -- a policy target outside it resolves to None and
        the caller then runs ordinary selection.

        The returned id is the candidate with the best observed mean TTFT when
        the latency layer has a sample for these endpoints, otherwise the first
        candidate in route order. That is a deterministic resolution, not a
        second sampling step: the LP/targeted dispatch still happens once, in
        :meth:`chat_completion`.
        """
        model_id = self.canonical_model_id(model_id)
        pool = [
            candidate.endpoint_id
            for candidate in (self.route_candidates.get(model_id) or [])
            if getattr(candidate.adapter.config, "provider", None) == provider
        ]
        if not pool:
            return None
        now = time.time()
        return min(
            pool, key=lambda endpoint_id: (self._mean_ttft_sec(endpoint_id, now), endpoint_id)
        )

    def _validate_routes(self) -> None:
        has_stateful_provider = False
        for model_id, candidates in self.route_candidates.items():
            route_has_stateful_provider = any(
                candidate.provider_type in (ProviderType.QUOTA, ProviderType.CONCURRENCY)
                for candidate in candidates
            )
            has_stateful_provider = has_stateful_provider or route_has_stateful_provider
            if not any(
                candidate.provider_type is ProviderType.ON_DEMAND for candidate in candidates
            ):
                logger.warning(
                    "Model '%s' has no on-demand baseline; RouteWise will use "
                    "reference_api_price for L/U if configured. no P_O baseline is configured.",
                    model_id,
                )
        if has_stateful_provider:
            self._validate_stateful_provider_worker_scope()

    def _validate_stateful_provider_worker_scope(self) -> None:
        worker_count = (
            self._worker_count if self._worker_count is not None else _default_worker_count()
        )
        if worker_count is not None and worker_count > 1:
            if self.config.stateful_providers_single_worker_only:
                raise RuntimeError(
                    "RouteWise quota/concurrency providers are process-local in this "
                    "integration and require a single backend worker. Configure "
                    "only on-demand providers for routewise in multi-worker deployments, "
                    "or disable stateful_providers_single_worker_only after adding "
                    "shared quota/concurrency state."
                )
            logger.warning(
                "RouteWise quota/concurrency providers are process-local but worker_count=%d; "
                "quota and concurrency limits will be per-worker.",
                worker_count,
            )

    def _validate_envelope_calibration(self) -> None:
        """Guard quota-bearing pools whose cost envelope is uncalibrated.

        The RouteWise paper requires the quota shadow price to be parameterized
        by a workload-derived ``[L, U]``; there is no seed fallback. A pool that
        contains at least one quota provider therefore cannot price that
        provider until its envelope has samples.

        Rather than crash the whole gateway on a cold start, we degrade: a model
        that still has a non-quota leg (on-demand or concurrency) keeps serving
        on that leg while its quota provider is masked at request time (see
        ``_select_decision``), and the quota leg activates once real traffic
        calibrates the envelope. We only hard-fail for a model whose *only*
        route is the uncalibrated quota pool, because that model would otherwise
        be unroutable. Pure API or pure concurrency models are unaffected.
        """
        degraded: list[tuple[str, str, int]] = []
        unroutable: list[tuple[str, str, int]] = []
        for model_id, candidates in self.route_candidates.items():
            if not any(candidate.provider_type is ProviderType.QUOTA for candidate in candidates):
                continue
            pool = self._routewise_pool(model_id)
            if self.envelope.snapshot(pool) is not None:
                continue
            entry = (pool, model_id, self.envelope.sample_count(pool))
            has_fallback = self._allow_uncalibrated_quota_only or any(
                candidate.provider_type is not ProviderType.QUOTA for candidate in candidates
            )
            (degraded if has_fallback else unroutable).append(entry)

        needed = max(int(self.envelope.min_samples), 1)
        if degraded:
            details = "\n".join(
                f"  - pool='{p}', model='{m}': {n}/{needed} envelope samples in window"
                for p, m, n in degraded
            )
            logger.warning(
                "RouteWise cost envelope is uncalibrated for quota-bearing pools; "
                "masking their quota providers and serving via fallback legs until "
                "real traffic calibrates them (each needs >= %d request-cost samples "
                "within the lookback window):\n%s",
                needed,
                details,
            )
        if unroutable:
            details = "\n".join(
                f"  - pool='{p}', model='{m}': {n}/{needed} envelope samples in window"
                for p, m, n in unroutable
            )
            raise EnvelopeNotCalibratedError(
                "RouteWise refuses to start: cost envelope is uncalibrated for "
                f"quota-only pools with no fallback leg (each needs >= {needed} "
                "request-cost samples within the lookback window). Ensure api_logs "
                "has recent traffic for these models before deploying, add a "
                "non-quota route, or remove their quota providers.\n" + details
            )

    @staticmethod
    def _parse_reference_api_price(raw: dict[str, Any] | None) -> CandidatePricing | None:
        if raw is None:
            return None
        return CandidatePricing.from_raw(raw, context="reference_api_price")

    def _routewise_pool(self, model_id: str) -> str:
        model_id = self.canonical_model_id(model_id)
        return self._model_routewise_pools.get(model_id, model_id)

    def _quota_sources(self) -> list[QuotaSource]:
        sources: dict[QuotaSource, QuotaSource] = {}
        for candidates in self.route_candidates.values():
            for candidate in candidates:
                if (
                    candidate.provider_type is ProviderType.QUOTA
                    and candidate.quota_source is not None
                    and candidate.quota_pool not in self._local_quota_fallback_pools
                ):
                    sources[candidate.quota_source] = candidate.quota_source
        return list(sources.values())

    def _max_tokens_from_context(self, context: dict[str, Any]) -> int | None:
        params = context.get("params")
        if isinstance(params, dict):
            for key in ("max_completion_tokens", "max_tokens"):
                value = params.get(key)
                if value is not None:
                    try:
                        return int(value)
                    except (TypeError, ValueError):
                        return None
        return None

    def _prompt_tokens_from_context(self, context: dict[str, Any]) -> int:
        value = context.get("prompt_tokens")
        if value is None and isinstance(context.get("params"), dict):
            value = context["params"].get("prompt_tokens")
        try:
            tokens = int(value or 0)
        except (TypeError, ValueError):
            tokens = 0
        if tokens > 0:
            return tokens
        # Every solve of the request asks -- the first decision and each
        # re-solve -- on the event loop under the commit lock, and the prompt is
        # caller-sized: an exact count tokenized all of it every time (a
        # quarter of a second at 1 MiB, seconds at 30 MiB). The bounded estimate
        # is exact up to INLINE_ESTIMATE_MAX_CHARS of text and a close sample
        # beyond it, and it is taken once per request.
        messages = context.get("messages")
        memo = context.get(_PROMPT_TOKENS_KEY)
        if isinstance(memo, tuple) and memo[0] is messages:
            return memo[1]
        estimate = estimate_prompt_tokens_bounded(messages or [])
        context[_PROMPT_TOKENS_KEY] = (messages, estimate)
        return estimate

    def _predict_output(
        self,
        model_id: str,
        prompt_tokens: int,
        context: dict[str, Any],
    ) -> BucketMeanPrediction:
        model_id = self.canonical_model_id(model_id)
        return self.predictor.predict(
            model_id,
            prompt_tokens,
            max_tokens=self._max_tokens_from_context(context),
        )

    def _latency_estimate(self, endpoint_id: str, now: float) -> tuple[float, str]:
        prior_ms = self._latency_history_priors_ms.get(endpoint_id)
        if prior_ms is not None and prior_ms > 0:
            base_ms, base_source = prior_ms, "history_prior"
        else:
            base_ms, base_source = self.config.latency_unprofiled_ttft_ms, "fallback"
        profile = self._latency_profiles.get(endpoint_id)
        if profile is not None and profile.total_count(now) > 0:
            mean = profile.mean_with_errors_sec(
                now,
                error_penalty_ms=RATE_LIMIT_ERROR_PENALTY_MS,
                # An untimed success in a window with no timed one starts
                # answering, as far as anyone knows, like the prior says.
                untimed_success_ms=base_ms,
            )
            if mean is not None:
                return mean, "profile"
        return base_ms / 1000.0, base_source

    def _mean_ttft_sec(self, endpoint_id: str, now: float) -> float:
        return self._latency_estimate(endpoint_id, now)[0]

    @staticmethod
    def _api_cost_for_pricing(
        pricing: CandidatePricing,
        *,
        prompt_tokens: int,
        output_tokens: float,
    ) -> float:
        return api_request_cost_usd(
            prompt_tokens=prompt_tokens,
            predicted_output_tokens=output_tokens,
            input_price_per_m=pricing.prompt,
            output_price_per_m=pricing.completion,
        )

    def _reference_candidates(self, model_id: str) -> Iterable[RouteProviderCandidate]:
        """All on-demand routes used by decision metadata and terminal feedback."""
        entries = self.route_candidates.get(self.canonical_model_id(model_id), ())
        return (
            candidate for candidate in entries if candidate.provider_type is ProviderType.ON_DEMAND
        )

    def require_reference_pricing(self, model_id: str, endpoint_scope: Collection[str]) -> None:
        """Check model-wide reference prices before a scoped stream can commit its headers."""
        entries = self.route_candidates.get(self.canonical_model_id(model_id), ())
        # Nimbus may be constrained to local admission, with no cloud attempt possible.
        if not any(c.endpoint_id in endpoint_scope for c in entries):
            return
        for candidate in self._reference_candidates(model_id):
            candidate.effective_pricing()

    def _cheapest_api_cost(
        self,
        model_id: str,
        *,
        prompt_tokens: int,
        output_tokens: float,
    ) -> float | None:
        costs = [
            self._api_cost_for_pricing(
                candidate.effective_pricing(),
                prompt_tokens=prompt_tokens,
                output_tokens=output_tokens,
            )
            for candidate in self._reference_candidates(model_id)
        ]
        return min(costs) if costs else None

    def _reference_api_cost(
        self,
        model_id: str,
        *,
        prompt_tokens: int,
        output_tokens: float,
    ) -> float | None:
        api_cost = self._cheapest_api_cost(
            model_id,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
        )
        if api_cost is not None:
            return api_cost
        if self.reference_api_price is None:
            return None
        return self._api_cost_for_pricing(
            self.reference_api_price,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
        )

    def feasible_endpoints(
        self, model_id: str, endpoint_scope: frozenset[str], *, prompt_tokens: int
    ) -> frozenset[str]:
        """Return the subset of ``endpoint_scope`` feasible right now without reserving capacity."""
        model_id = self.canonical_model_id(model_id)
        with self._route_commit_lock:
            if model_id not in self.route_candidates:
                return frozenset()
            context = {"endpoint_scope": endpoint_scope}
            candidates = self._build_candidates(
                model_id,
                prompt_tokens=prompt_tokens,
                predicted_output_tokens=self._predict_output(
                    model_id, prompt_tokens, context
                ).tokens,
                envelope=self._selection_envelope(model_id),
                now=time.time(),
                context=context,
            )
            return CanonicalEndpointIds(candidate.endpoint_id for candidate in candidates)

    def _selection_envelope(self, model_id: str) -> CostEnvelopeSnapshot | None:
        # Only quota candidates need the rolling cost envelope.
        return (
            self.envelope.snapshot(self._routewise_pool(model_id))
            if model_id in self._quota_bearing_models
            else None
        )

    def _build_candidates(
        self,
        model_id: str,
        *,
        prompt_tokens: int,
        predicted_output_tokens: float,
        envelope: CostEnvelopeSnapshot | None,
        now: float,
        context: dict[str, Any] | None = None,
        admission_refused: set[str] | None = None,
        capacity_refused: set[str] | None = None,
        quota_unread: set[str] | None = None,
        modality_refused: set[str] | None = None,
    ) -> list[FeasibleProviderCandidate]:
        model_id = self.canonical_model_id(model_id)
        # Our cached candidates can predate a newly committed policy. Check
        # the live table before using them, even when a rebuild failed.
        check = getattr(self.route_table, "check_dispatch_allowed", None)
        if check is not None:
            check(model_id)
        entries = self.route_candidates.get(model_id)
        if entries is None:
            raise ValueError(f"RouteWiseRouter has no route for model '{model_id}'")

        candidates: list[FeasibleProviderCandidate] = []
        required_modalities = (
            context.get("required_modalities", frozenset()) if context is not None else frozenset()
        )
        has_modality_match = not required_modalities
        # The caller's restriction, when it expressed one. Checked after the
        # modality filter so an empty result is reported as "nothing feasible"
        # rather than as a modality mismatch it is not.
        endpoint_scope = context.get("endpoint_scope") if context is not None else None
        required_endpoint_id = context.get("required_endpoint_id") if context is not None else None

        for route_candidate in entries:
            adapter = route_candidate.adapter
            # Whether any route accepts the media is a property of the whole
            # model, so it is judged before the range checks below.
            accepts_modalities = adapter_supports_modalities(adapter, required_modalities)
            has_modality_match = has_modality_match or accepts_modalities
            endpoint_id = route_candidate.endpoint_id
            if required_endpoint_id is not None and endpoint_id != required_endpoint_id:
                # An exact dispatch: this endpoint and no other, so the solve
                # never sees a candidate it was forbidden to use.
                continue
            if endpoint_scope is not None and not adapter_in_endpoint_scope(
                adapter, endpoint_scope
            ):
                continue
            if not accepts_modalities:
                # Remembered only for this range, so an empty solve can name the
                # routes the media ruled out instead of hiding them.
                if modality_refused is not None:
                    modality_refused.add(endpoint_id)
                continue
            self._health_registry.ensure(endpoint_id)
            # A query, not a commit: this loop builds the feasible set and the
            # solver picks from it later, so the probe claim belongs to
            # ``_commit_candidate``.
            if not self._health_registry.allow_request(endpoint_id):
                # Remembered, not just skipped: a solve that ends with nothing
                # feasible has to say whether the route is misconfigured or
                # merely unavailable, and those are a 500 and a 503.
                if admission_refused is not None:
                    admission_refused.add(endpoint_id)
                continue

            pricing = route_candidate.effective_pricing()
            request_cost = self._api_cost_for_pricing(
                pricing,
                prompt_tokens=prompt_tokens,
                output_tokens=predicted_output_tokens,
            )

            provider_type: Literal["on_demand", "quota", "concurrency"]
            if route_candidate.provider_type is ProviderType.ON_DEMAND:
                provider_type = "on_demand"
                cost = request_cost
                reason = "cold_api_cost"
            elif route_candidate.provider_type is ProviderType.QUOTA:
                if envelope is None:
                    # No calibrated envelope: skip quota providers rather than
                    # invent a shadow price. Startup validation should
                    # normally have caught this before we got here.
                    logger.warning(
                        "Skipping quota provider %s for model %s: envelope uncalibrated",
                        endpoint_id,
                        model_id,
                    )
                    continue
                quota_pool_id = route_candidate.quota_pool
                quota_pool = self.quota_pools.get(quota_pool_id) if quota_pool_id else None
                if quota_pool is None:
                    continue
                if not quota_pool.ready:
                    # Snapshot-backed pools are skipped until the first provider
                    # snapshot lands rather than priced off invented state.
                    if quota_unread is not None:
                        quota_unread.add(endpoint_id)
                    continue
                if quota_pool.remaining <= 0:
                    if capacity_refused is not None:
                        capacity_refused.add(endpoint_id)
                    continue
                used_fraction = quota_pool.used_fraction
                quota_remaining = quota_pool.remaining
                provider_type = "quota"
                cost = quota_shadow_price_usd(
                    used_fraction=used_fraction,
                    lower=envelope.lower,
                    upper=envelope.upper,
                )
                reason = "quota_shadow_price"
            elif route_candidate.provider_type is ProviderType.CONCURRENCY:
                concurrency_pool_id = route_candidate.concurrency_pool
                concurrency_pool = self._resolve_concurrency_pool(concurrency_pool_id)
                if concurrency_pool is None:
                    continue
                if concurrency_pool.available <= 0:
                    # Configured, just busy: a capacity refusal, not a missing
                    # route and not a provider fault -- nothing was sent.
                    if capacity_refused is not None:
                        capacity_refused.add(endpoint_id)
                    continue
                provider_type = "concurrency"
                cost = 0.0
                reason = "available_concurrency_slot"
            else:
                continue

            if route_candidate.provider_type is not ProviderType.QUOTA:
                quota_pool_id = None
                used_fraction = None
                quota_remaining = None
            if route_candidate.provider_type is not ProviderType.CONCURRENCY:
                concurrency_pool_id = None

            mean_ttft_sec, mean_ttft_source = self._latency_estimate(endpoint_id, now)
            candidates.append(
                FeasibleProviderCandidate(
                    endpoint_id=endpoint_id,
                    adapter=adapter,
                    provider_type=provider_type,
                    weight=route_candidate.weight,
                    effective_cost_usd=cost,
                    request_cost_usd=request_cost,
                    mean_ttft_sec=mean_ttft_sec,
                    mean_ttft_source=mean_ttft_source,
                    cost_reason=reason,
                    quota_pool=quota_pool_id,
                    concurrency_pool=concurrency_pool_id,
                    quota_used_fraction=used_fraction,
                    quota_remaining=quota_remaining,
                )
            )
        if not has_modality_match:
            # ``entries`` holds only routes with a weight above 0, so this is
            # also the model whose media-capable routes are all muted.
            message = (
                f"No route for model {model_id} accepts input modalities "
                f"{sorted(required_modalities)}: filtered out "
                + ", ".join(candidate.endpoint_id for candidate in entries)
            )
            if endpoint_scope is None and required_endpoint_id is None:
                # Judged over the whole model: no enabled route takes the media,
                # which is the request's to change, not an outage to retry. A
                # scoped decision keeps the refusal its caller falls through on.
                raise UnsupportedInputModalityError(
                    message, model_id=model_id, modalities=required_modalities
                )
            raise AllCircuitsOpenError(message)
        return candidates

    @staticmethod
    def _routing_dollar_estimate(candidate: FeasibleProviderCandidate) -> float:
        """Return the decision-time dollar estimate for metadata / hedging cost."""
        return candidate.request_cost_usd

    def _sample_solution(
        self,
        candidates: list[FeasibleProviderCandidate],
        solution: LPSolution,
    ) -> FeasibleProviderCandidate | None:
        by_id = {candidate.endpoint_id: candidate for candidate in candidates}
        total = sum(solution.weights.values())
        if total <= 0:
            return None
        threshold = self._rng.random()
        cumulative = 0.0
        last: FeasibleProviderCandidate | None = None
        for endpoint_id, weight in solution.weights.items():
            candidate = by_id.get(endpoint_id)
            if candidate is None or weight <= 0:
                continue
            last = candidate
            cumulative += weight / total
            if threshold <= cumulative:
                return candidate
        return last

    def _commit_candidate(
        self,
        candidate: FeasibleProviderCandidate,
    ) -> ProviderReservation | None:
        """Claim one dispatch to ``candidate`` from both gatekeepers, or neither.

        ``_build_candidates`` only queries circuit admission, because it runs over
        every route candidate on every solve -- and a single request can solve
        many times, once per retry and once per hedge checkpoint -- while at most
        one candidate per solve is ever dispatched to. This is the point that
        commits, so this is where the half-open probe is claimed.

        Admission is claimed before capacity because a quota reservation is spent
        on commit and deliberately never refunded (see ``_reserve_candidate``);
        spending it for a dispatch the circuit then refuses would burn a scarce
        subscription on a request that never left the process. Nothing leaks the
        other way either: a claim taken for a reservation that then loses its
        race is handed straight back, so a saturated concurrency pool cannot keep
        re-consuming a recovering endpoint's cooldown without ever probing it.

        The returned reservation owns *both* resources. Every unwind RouteWise
        already has -- ``RoutingDecision.release``, the post-commit
        ``except BaseException`` in ``_select_decision_locked``, the hedge leg's
        ``_finish_backup`` -- releases capacity through it, and now returns the
        probe by the same path instead of leaving it to time out.

        Returns None when either gate refuses, which both callers already read as
        "this candidate lost its race" -- drop it and re-solve over the rest.
        """
        claim = self._health_registry.begin_dispatch(candidate.endpoint_id)
        if claim is None:
            return None
        reservation = self._reserve_candidate(candidate)
        if reservation is None:
            self._health_registry.end_dispatch(claim)
            return None

        def _release() -> None:
            reservation.release()
            self._health_registry.end_dispatch(claim)

        return ProviderReservation(_release)

    def _reserve_candidate(
        self,
        candidate: FeasibleProviderCandidate,
    ) -> ProviderReservation | None:
        """Commit one dispatch and return its exact refundable ownership.

        Concurrency release is bound to the concrete pool instance acquired
        here. A later route-table rebuild may replace ``concurrency_pools``;
        looking the pool up again at release time would decrement the wrong
        manager and leak the in-flight slot in the old one.
        """
        if candidate.provider_type == "concurrency":
            pool = self._resolve_concurrency_pool(candidate.concurrency_pool)
            if pool is None or not pool.try_acquire():
                return None
            return ProviderReservation(pool.release)
        if candidate.provider_type == "quota":
            quota_pool = (
                self.quota_pools.get(candidate.quota_pool) if candidate.quota_pool else None
            )
            if quota_pool is None:
                return None
            # Commit at selection time and do not refund on provider failure:
            # fallback is API-only, so refunding would let failed quota attempts
            # become free retries against the same scarce subscription.
            if not quota_pool.consume():
                return None
        return ProviderReservation()

    def _quota_metadata_state(
        self,
        selected: FeasibleProviderCandidate,
    ) -> tuple[float | None, int | None]:
        """Post-commit quota state of the selected candidate's pool, if any."""
        if selected.provider_type == "quota" and selected.quota_pool:
            pool = self.quota_pools.get(selected.quota_pool)
            if pool is not None:
                return pool.used_fraction, pool.remaining
        return None, None

    def _decision_metadata(
        self,
        *,
        api_cost: float | None,
        request_id: str | None,
        prompt_tokens: int,
        prediction: BucketMeanPrediction,
        envelope: CostEnvelopeSnapshot | None,
        candidates: list[FeasibleProviderCandidate],
        solution: LPSolution,
        selected: FeasibleProviderCandidate,
        hedge_plan: HedgePlan | None = None,
    ) -> dict[str, Any]:
        selected_weight = solution.weights.get(selected.endpoint_id, 0.0)
        quota_used_fraction, quota_remaining = self._quota_metadata_state(selected)
        selected_quota_source = (
            getattr(self.quota_pools.get(selected.quota_pool), "source", None)
            if selected.quota_pool
            else None
        )
        selected_concurrency_pool = self._resolve_concurrency_pool(selected.concurrency_pool)
        metadata: dict[str, Any] = {
            "request_id": request_id,
            "timestamp": time.time(),
            "is_streaming": False,
            "selected_provider_type": selected.provider_type,
            "selected_endpoint": selected.endpoint_id,
            "initial_selected_provider_type": selected.provider_type,
            "initial_selected_endpoint": selected.endpoint_id,
            "final_endpoint": selected.endpoint_id,
            "final_provider_type": selected.provider_type,
            "fallback_policy": None,
            "fallback_attempts": 0,
            "fallback_excluded_endpoints": [],
            "selected_effective_cost_usd": selected.effective_cost_usd,
            "selected_mean_ttft_sec": selected.mean_ttft_sec,
            "selected_lp_weight": selected_weight,
            "budget_usd": solution.budget_usd,
            "lp_status": solution.status,
            "lp_weights": dict(solution.weights),
            "candidate_costs_usd": {c.endpoint_id: c.effective_cost_usd for c in candidates},
            "candidate_mean_ttft_sec": {c.endpoint_id: c.mean_ttft_sec for c in candidates},
            "candidate_mean_ttft_sources": {c.endpoint_id: c.mean_ttft_source for c in candidates},
            "candidate_provider_types": {c.endpoint_id: c.provider_type for c in candidates},
            "candidate_quota_remaining": {
                c.endpoint_id: c.quota_remaining
                for c in candidates
                if c.quota_remaining is not None
            },
            "prompt_tokens": prompt_tokens,
            "predicted_output_tokens": prediction.tokens,
            "output_prediction_source": prediction.source,
            "output_prediction_bucket": prediction.bucket,
            "output_prediction_sample_count": prediction.sample_count,
            "api_reference_cost_usd": api_cost,
            "api_cheapest_cost_usd": api_cost,
            "v_t": api_cost if api_cost is not None else 0.0,
            "cache_assumption": "cold",
            "estimated_cached_input_tokens": 0,
            "stateful_providers_single_worker_only": self.config.stateful_providers_single_worker_only,
            "L": envelope.lower if envelope is not None else None,
            "U": envelope.upper if envelope is not None else None,
            "envelope_sample_count": (envelope.sample_count if envelope is not None else 0),
            "quota_pool": selected.quota_pool,
            "quota_source": (
                {
                    "provider": selected_quota_source.provider,
                    "usage_label": selected_quota_source.usage_label,
                    "unit": selected_quota_source.unit,
                }
                if selected_quota_source is not None
                else None
            ),
            "quota_used_fraction": quota_used_fraction,
            "quota_remaining": quota_remaining,
            "quota_committed": 0.0,
            "concurrency_pool": selected.concurrency_pool,
            "sc_active": selected_concurrency_pool.active if selected_concurrency_pool else 0,
            "sc_limit": selected_concurrency_pool.limit if selected_concurrency_pool else 0,
            "sc_committed": selected.provider_type == "concurrency",
            "hedged": False,
            "backup_won": False,
            # --- H6 canonical cross-source fields ---------------------------
            # Aligned with the SIM/REAL PerRequestRecord schema
            # (docs in the RouteWise simulator repo: SCHEMA_UNIFICATION). These
            # are added alongside the prod-native fields above (which the
            # observation/health pipeline still reads) so cross-source parity
            # has one field-name contract. Provider granularity is endpoint-level
            # here vs provider-level in SIM/REAL — that value difference is
            # inherent to the source, not a schema gap.
            "policy": "routewise",
            "primary_provider": selected.endpoint_id,
            "primary_provider_type": selected.provider_type,
            "backup_provider": None,
            "backup_provider_type": None,
            "hedge_triggered": False,
            "hedge_winner": None,
            "hedge_algorithm": "probability_target" if hedge_plan is not None else "disabled",
            "hedge_schedule": "slo_relative_checkpoints" if hedge_plan is not None else None,
            "hedge_delay_ms": None,
            "hedge_success_probability": None,
            "lp_budget_usd": solution.budget_usd,
            # Decision-time dollar estimate at predicted tokens (cold input cost;
            # P_Q/P_C retain the raw API reference because their effective cost
            # is a quota/concurrency shadow price).
            "primary_routing_estimated_cost_usd": self._routing_dollar_estimate(selected),
            "backup_routing_estimated_cost_usd": None,
            "routing_estimated_cost_usd": self._routing_dollar_estimate(selected),
            # lp_weights and lp_status (above) already use canonical names.
        }
        if self.config.decision_metadata_candidate_detail:
            metadata.update(
                {
                    "candidate_request_costs_usd": {
                        c.endpoint_id: c.request_cost_usd for c in candidates
                    },
                    "candidate_cost_reasons": {c.endpoint_id: c.cost_reason for c in candidates},
                    "candidate_quota_used_fraction": {
                        c.endpoint_id: c.quota_used_fraction
                        for c in candidates
                        if c.quota_used_fraction is not None
                    },
                }
            )
        return metadata

    def _select_hedge_plan(
        self,
        *,
        selected: FeasibleProviderCandidate,
        now: float,
    ) -> HedgePlan | None:
        """Return the checkpoint schedule for probability-target hedging."""
        config = self.config
        if config.latency_hedge_mode != PROBABILITY_TARGET_HEDGE_MODE:
            return None

        checkpoints = hedge_checkpoints_for_slo(config.latency_slo_sec * 1000.0)
        return (
            HedgePlan(
                checkpoints_sec=checkpoints,
                latency_slo_sec=config.latency_slo_sec,
            )
            if checkpoints
            else None
        )

    def _select_checkpoint_backup(
        self,
        *,
        model_id: str,
        trace: RoutingTrace,
        metadata: dict[str, Any],
        context: dict[str, Any] | None,
        prompt_tokens: int,
        predicted_output_tokens: float,
        envelope: CostEnvelopeSnapshot | None,
        selected: FeasibleProviderCandidate,
        checkpoints_sec: tuple[float, ...],
        latency_slo_sec: float,
        elapsed_sec: float,
        checkpoint_ts: float,
    ) -> CheckpointBackupDispatch | None:
        """Select and reserve a backup at one in-flight checkpoint."""
        with self._route_commit_lock:
            return self._select_checkpoint_backup_locked(
                model_id=model_id,
                trace=trace,
                metadata=metadata,
                context=context,
                prompt_tokens=prompt_tokens,
                predicted_output_tokens=predicted_output_tokens,
                envelope=envelope,
                selected=selected,
                checkpoints_sec=checkpoints_sec,
                latency_slo_sec=latency_slo_sec,
                elapsed_sec=elapsed_sec,
                checkpoint_ts=checkpoint_ts,
            )

    def _select_checkpoint_backup_locked(
        self,
        *,
        model_id: str,
        trace: RoutingTrace,
        metadata: dict[str, Any],
        context: dict[str, Any] | None,
        prompt_tokens: int,
        predicted_output_tokens: float,
        envelope: CostEnvelopeSnapshot | None,
        selected: FeasibleProviderCandidate,
        checkpoints_sec: tuple[float, ...],
        latency_slo_sec: float,
        elapsed_sec: float,
        checkpoint_ts: float,
    ) -> CheckpointBackupDispatch | None:
        primary_profile = self._latency_profiles.get(selected.endpoint_id)
        if primary_profile is None:
            return None

        candidates = self._build_candidates(
            model_id,
            prompt_tokens=prompt_tokens,
            predicted_output_tokens=predicted_output_tokens,
            envelope=envelope,
            now=checkpoint_ts,
            context=context,
        )
        candidates = [
            candidate
            for candidate in candidates
            if candidate.endpoint_id not in trace.excluded_endpoint_ids
        ]
        # One read of the primary's CDF per value for this checkpoint: every
        # backup candidate, and the look ahead below, ask for the same ones.
        primary_cdf_ms = _memoized_cdf_ms(primary_profile, checkpoint_ts)
        current = self._select_hedge_candidate_at_elapsed(
            primary_profile=primary_profile,
            candidates=candidates,
            selected=selected,
            now=checkpoint_ts,
            elapsed_sec=elapsed_sec,
            latency_slo_sec=latency_slo_sec,
            primary_cdf_ms=primary_cdf_ms,
        )
        if current is None:
            return None

        scheduled_checkpoint = any(
            abs(checkpoint - elapsed_sec) <= 1e-9 for checkpoint in checkpoints_sec
        )
        # Primary failure asks for an immediate backup at an arbitrary elapsed
        # time; only scheduled checkpoints should defer to a later checkpoint.
        #
        # Deferring means "a later checkpoint could still hedge", and only the
        # next checkpoint needs asking. For one snapshot of the profiles,
        # a candidate's combined success probability never rises with elapsed
        # time: it is ``1 - p_violate(t) * (1 - B(slo - t))``, where
        # ``p_violate(t) = (1 - F(slo)) / (1 - F(t))`` grows as the primary's CDF
        # F does and the backup's ``B(slo - t)`` shrinks as its time runs out.
        # A candidate feasible at any later checkpoint is therefore feasible at
        # the next one, so the full scan this replaced -- every later checkpoint
        # times every candidate, on the event loop under the commit lock --
        # decided exactly the same thing.
        if scheduled_checkpoint:
            for future_elapsed in checkpoints_sec:
                if future_elapsed <= elapsed_sec + 1e-9:
                    continue
                future = self._select_hedge_candidate_at_elapsed(
                    primary_profile=primary_profile,
                    candidates=candidates,
                    selected=selected,
                    now=checkpoint_ts,
                    elapsed_sec=future_elapsed,
                    latency_slo_sec=latency_slo_sec,
                    primary_cdf_ms=primary_cdf_ms,
                )
                if future is not None:
                    return None
                break

        backup = current.provider
        # Only now, at the one exit that actually hands out a second adapter:
        # everything above -- the re-run candidate build, the deferral to a later
        # checkpoint, the profile-less skip in
        # ``_select_hedge_candidate_at_elapsed`` -- can drop a candidate without
        # dispatching to it, and a probe spent there would never be reported on.
        # Same ordering as the primary: bind before committing, so an unusable
        # backup costs no quota.
        routing_opts = context.get("routing_options") if context is not None else None
        caller_role = routing_opts.caller_role if routing_opts is not None else None
        model_role_exempt = routing_opts.model_role_exempt if routing_opts is not None else False
        caller_id = routing_opts.caller_id if routing_opts is not None else None
        caller_label = routing_opts.caller_label if routing_opts is not None else None
        backup_leaf = self._leaf_for_adapter(
            backup.adapter,
            model_id,
            caller_role=caller_role,
            model_role_exempt=model_role_exempt,
        )
        try:
            backup_leaf._check_dispatch(
                list((context or {}).get("messages") or ()),
                (context or {}).get("params") or {},
            )
        except KeyPoolEmpty as refusal:
            # Logged, never charged, as when a primary is chosen.
            self._on_failure(
                backup.endpoint_id,
                exc=refusal,
                caller_id=caller_id,
                caller_label=caller_label,
            )
            return None
        except (TargetUnavailableError, AllCircuitsOpenError):
            return None
        reservation = self._commit_candidate(backup)
        if reservation is None:
            return None

        try:
            self._record_hedge_dispatch(
                metadata,
                backup=backup,
                elapsed_sec=elapsed_sec,
                success_probability=current.success_probability,
            )
            return CheckpointBackupDispatch(
                backup=backup_leaf,
                elapsed_sec=elapsed_sec,
                success_probability=current.success_probability,
                release=reservation.release,
            )
        except BaseException:
            # ``HedgedAdapter._start_backup_at`` swallows whatever this raises,
            # so nothing downstream would ever release a commit made above it.
            reservation.release()
            raise

    def _select_hedge_candidate_at_elapsed(
        self,
        *,
        primary_profile: ProviderProfile,
        candidates: list[FeasibleProviderCandidate],
        selected: FeasibleProviderCandidate,
        now: float,
        elapsed_sec: float,
        latency_slo_sec: float,
        primary_cdf_ms: Callable[[float], float] | None = None,
    ) -> BackupCandidate[FeasibleProviderCandidate] | None:
        if primary_cdf_ms is None:
            primary_cdf_ms = _memoized_cdf_ms(primary_profile, now)
        backup_candidates: list[BackupCandidate[FeasibleProviderCandidate]] = []
        for candidate in candidates:
            if candidate.endpoint_id == selected.endpoint_id:
                continue
            profile = self._latency_profiles.get(candidate.endpoint_id)
            if profile is None:
                continue
            success_probability = combined_success_probability(
                primary_cdf_ms,
                lambda value_ms, backup_profile=profile: backup_profile.cdf_at(
                    value_ms / 1000.0, now
                ),
                elapsed_ms=elapsed_sec * 1000.0,
                slo_ms=latency_slo_sec * 1000.0,
                dispatch_overhead_ms=0.0,
            )
            backup_candidates.append(
                BackupCandidate(
                    provider=candidate,
                    success_probability=success_probability,
                    marginal_cost=self._routing_dollar_estimate(candidate),
                    true_mean_ms=candidate.mean_ttft_sec * 1000.0,
                    success_target=HEDGE_SUCCESS_TARGET,
                )
            )
        return select_probability_backup(backup_candidates)

    def _record_hedge_dispatch(
        self,
        meta: dict[str, Any],
        *,
        backup: FeasibleProviderCandidate,
        elapsed_sec: float,
        success_probability: float,
    ) -> None:
        meta["backup_provider"] = backup.endpoint_id
        meta["backup_provider_type"] = backup.provider_type
        meta["hedge_delay_ms"] = elapsed_sec * 1000.0
        meta["hedge_success_probability"] = success_probability
        backup_cost = self._routing_dollar_estimate(backup)
        meta["backup_routing_estimated_cost_usd"] = backup_cost
        primary_cost = meta.get("primary_routing_estimated_cost_usd")
        if primary_cost is not None:
            meta["routing_estimated_cost_usd"] = float(primary_cost) + backup_cost
        else:
            meta["routing_estimated_cost_usd"] = backup_cost

    def _apply_hedge_execution_metadata(self, decision: RoutingDecision) -> None:
        """Update request-local metadata after a HedgedAdapter has run."""
        adapter = decision.adapter
        if not isinstance(adapter, HedgedAdapter):
            return

        meta = decision.metadata
        hedge_triggered = bool(getattr(adapter, "hedge_triggered", False))
        backup_won = bool(getattr(adapter, "backup_won", False))
        meta["hedged"] = hedge_triggered
        meta["hedge_triggered"] = hedge_triggered
        meta["backup_won"] = backup_won
        if hedge_triggered and getattr(adapter, "hedge_delay_sec", None) is not None:
            meta["hedge_delay_ms"] = float(adapter.hedge_delay_sec) * 1000.0
        if hedge_triggered and getattr(adapter, "hedge_success_probability", None) is not None:
            meta["hedge_success_probability"] = adapter.hedge_success_probability
        if hedge_triggered:
            meta["hedge_winner"] = "backup" if backup_won else "primary"
        else:
            meta["backup_provider"] = None
            meta["backup_provider_type"] = None
            meta["hedge_winner"] = None
        failed_attempts = getattr(adapter, "failed_attempts", None)
        if failed_attempts:
            existing = meta.get("failed_attempts")
            meta["failed_attempts"] = dedupe_failed_attempts(
                [
                    *(existing if isinstance(existing, list) else []),
                    *failed_attempts,
                ]
            )
        self._record_hedge_explorer_samples(adapter)

    def _record_hedge_explorer_samples(self, adapter: HedgedAdapter) -> None:
        if not bool(getattr(adapter, "hedge_triggered", False)):
            return
        ttfts = getattr(adapter, "leg_first_content_ttft_ms", None)
        if not isinstance(ttfts, dict) or not ttfts:
            return
        winner_endpoint = str(endpoint_id_for_adapter(adapter))
        now = time.time()
        for endpoint_id, ttft_ms in ttfts.items():
            if endpoint_id == winner_endpoint:
                continue
            try:
                ttft = float(ttft_ms)
            except (TypeError, ValueError):
                continue
            self._record_latency_success(str(endpoint_id), now, ttft)

    @staticmethod
    def _ensure_response_routing(
        response: dict[str, Any],
        adapter: BaseAdapter,
        *,
        failed_attempts: list[dict[str, Any]],
    ) -> None:
        """Ensure a non-stream response has routing metadata for the winning adapter."""
        if "_routing" not in response:
            response["_routing"] = {
                "provider": adapter.config.provider,
                "base_url": adapter.config.base_url,
            }
        routing = response["_routing"]
        if not isinstance(routing, dict):
            routing = {}
            response["_routing"] = routing
        routing.setdefault("provider", adapter.config.provider)
        routing.setdefault("base_url", adapter.config.base_url)
        routing.setdefault("endpoint_id", getattr(adapter.config, "endpoint_id", None))
        if "pricing" not in routing:
            routing["pricing"] = adapter_pricing_snapshot(adapter)
        if failed_attempts:
            routing["fallback"] = True
            routing["fallback_policy"] = "routewise_resolve"
            routing["failed_attempts"] = dedupe_failed_attempts(failed_attempts)

    def _no_decision_error(
        self,
        model_id: str,
        trace: RoutingTrace,
        *,
        required_endpoint_id: str | None = None,
        required_modalities: frozenset[str] | None = None,
        endpoint_scope: frozenset[str] | None = None,
    ) -> Exception:
        """Say *why* the solve came back empty, in the terms the client needs.

        A bare ValueError here maps to a 500 and reads, to an operator, as a
        catalog mistake -- which is right only when the model genuinely has
        no usable route. A provider recovery produces the same empty solve for a
        wholly transient reason: every endpoint is open, or one is being probed
        and this caller is not the prober. That is the condition FixedRouter
        raises ``AllCircuitsOpenError`` for, mapped to 503 so the client backs
        off and retries instead of chasing a phantom misconfiguration.

        An exact dispatch adds a third case: the caller named one endpoint, it is
        configured, and it cannot be dispatched *right now* -- its circuit is
        open, its probe is held, its capacity is spent, or its provider's quota
        usage has not been read yet. That is ``TargetUnavailableError``, which
        says "nothing was sent, try the next candidate" instead of "the
        deployment is wrong" or "an upstream failed".
        An endpoint that is not configured for this model at all is still the
        configuration error the ValueError describes.

        A decision over the whole model (no ``endpoint_scope``, no
        ``required_endpoint_id``) whose media no enabled route accepts is
        ``UnsupportedInputModalityError``, as ``_build_candidates`` raises it:
        the request's to change, answered 400, and never a retryable 503.

        Whichever type is chosen, the message names every endpoint the solve
        passed over with its reason -- an open circuit, spent capacity, a quota
        not read yet, or input modalities the route does not accept -- so one
        refused endpoint cannot hide the others: a busy local server is not
        reported as missing just because a cloud endpoint's circuit is open.
        """
        detail = self._no_decision_detail(model_id, trace, required_modalities)
        if required_endpoint_id is not None and required_endpoint_id in {
            candidate.endpoint_id for candidate in self.route_candidates.get(model_id, ())
        }:
            return TargetUnavailableError(
                f"endpoint {required_endpoint_id!r} is configured for model {model_id} but "
                f"cannot be dispatched right now: {detail}"
            )
        if (
            required_modalities
            and required_endpoint_id is None
            and endpoint_scope is None
            and not any(
                adapter_supports_modalities(candidate.adapter, required_modalities)
                for candidate in self.route_candidates.get(self.canonical_model_id(model_id), ())
            )
        ):
            return UnsupportedInputModalityError(
                f"No enabled route for model {model_id} accepts input modalities "
                f"{sorted(required_modalities)}: {detail}",
                model_id=model_id,
                modalities=required_modalities,
            )
        if trace.admission_refused:
            return AllCircuitsOpenError(f"No admissible route for model {model_id}: {detail}")
        if trace.capacity_refused:
            return TargetUnavailableError(
                f"no candidate for model {model_id} has capacity right now: {detail}"
            )
        if trace.quota_unread:
            return TargetUnavailableError(
                f"no candidate for model {model_id} can be dispatched right now: {detail}"
            )
        if trace.modality_refused:
            return ValueError(f"No route configured for model {model_id}: {detail}")
        return ValueError(f"No route configured for model {model_id}")

    def _no_decision_detail(
        self,
        model_id: str,
        trace: RoutingTrace,
        required_modalities: frozenset[str] | None,
    ) -> str:
        """Return each endpoint the latest solve passed over, with its reason.

        Listed in route order, the order the model catalog lists them in;
        an endpoint a route refresh has since removed sorts after the rest.
        """
        order = {
            candidate.endpoint_id: index
            for index, candidate in enumerate(
                self.route_candidates.get(self.canonical_model_id(model_id), ())
            )
        }

        def in_route_order(endpoint_ids: set[str]) -> list[str]:
            return sorted(
                endpoint_ids,
                key=lambda endpoint_id: (order.get(endpoint_id, len(order)), endpoint_id),
            )

        reasons = dict.fromkeys(trace.capacity_refused, ROUTE_REFUSAL_NO_CAPACITY)
        reasons.update(dict.fromkeys(trace.quota_unread, ROUTE_REFUSAL_QUOTA_SNAPSHOT_MISSING))
        reasons.update(dict.fromkeys(trace.admission_refused, ROUTE_REFUSAL_CIRCUIT_OPEN))
        return describe_route_refusals(
            [(endpoint_id, reasons[endpoint_id]) for endpoint_id in in_route_order(set(reasons))],
            required_modalities=required_modalities,
            modality_filtered=in_route_order(trace.modality_refused),
        )

    def _select_decision(
        self,
        model_id: str,
        context: dict[str, Any],
        trace: RoutingTrace | None = None,
    ) -> RoutingDecision | None:
        model_id = self.canonical_model_id(model_id)
        request_id = context.get("request_id")
        if trace is None:
            trace = RoutingTrace(
                request_id=str(request_id) if request_id else None,
            )
        elif trace.request_id is None and request_id:
            trace.request_id = str(request_id)

        with self._route_commit_lock:
            if model_id not in self.route_candidates:
                if self._model_scope is not None and model_id in self._model_scope:
                    return None
                raise ValueError(f"RouteWiseRouter has no route for model '{model_id}'")
            return self._select_decision_locked(model_id, context, trace)

    def _select_decision_locked(
        self,
        model_id: str,
        context: dict[str, Any],
        trace: RoutingTrace,
    ) -> RoutingDecision | None:
        prompt_tokens = self._prompt_tokens_from_context(context)
        prediction = self._predict_output(model_id, prompt_tokens, context)
        envelope = self._selection_envelope(model_id)
        now = time.time()

        admission_refused: set[str] = set()
        capacity_refused: set[str] = set()
        quota_unread: set[str] = set()
        modality_refused: set[str] = set()
        candidates = self._build_candidates(
            model_id,
            prompt_tokens=prompt_tokens,
            predicted_output_tokens=prediction.tokens,
            envelope=envelope,
            now=now,
            context=context,
            admission_refused=admission_refused,
            capacity_refused=capacity_refused,
            quota_unread=quota_unread,
            modality_refused=modality_refused,
        )
        trace.admission_refused = admission_refused
        trace.capacity_refused = capacity_refused
        trace.quota_unread = quota_unread
        trace.modality_refused = modality_refused
        excluded_endpoint_ids = trace.excluded_endpoint_ids
        if excluded_endpoint_ids:
            candidates = [
                candidate
                for candidate in candidates
                if candidate.endpoint_id not in excluded_endpoint_ids
            ]
        if not candidates:
            return None

        # If a selected concurrency/quota candidate loses a race while
        # committing, remove it and re-solve with the remaining candidates.
        while candidates:
            lp_candidates = [
                LPCandidate(c.endpoint_id, c.effective_cost_usd, c.mean_ttft_sec)
                for c in candidates
            ]
            solution = solve_cost_budgeted_mean_ttft(
                lp_candidates,
                alpha=self.config.budget_alpha,
            )
            self._last_lp_statuses[model_id] = solution.status
            self._last_lp_weights[model_id] = dict(solution.weights)
            selected = self._sample_solution(candidates, solution)
            if selected is None:
                return None
            # Built before the commit, deliberately: a binding this router cannot
            # honor is a composition error, and releasing a reservation does not
            # refund quota that commit already spent.
            execution = execution_adapter(selected.adapter, context.get("routing_options"))
            if execution is not selected.adapter:
                # The binding applies to a different object than the candidate the
                # reservation would be taken from. That is the same endpoint whose
                # route now resolves a replacement -- a refresh landed between the
                # plan and this solve -- so committing would spend the *current*
                # candidate's capacity while the I/O ran on the adapter bound
                # earlier, letting one account's limit pay for another account's
                # request. Refused rather than reconciled.
                #
                # A preference that the router replaced with a different endpoint
                # does not reach here: ``execution_adapter`` leaves a non-required
                # binding inapplicable to that candidate and returns the candidate
                # itself, so the ordinary substitution still runs and is admitted
                # and executed as the candidate it chose.
                raise DispatchMismatchError(
                    f"the dispatch is bound to the adapter resolved at plan time, but "
                    f"selection now resolves a different adapter for "
                    f"{selected.endpoint_id!r}; admission and execution would draw on "
                    f"different capacity"
                )
            routing_opts = context.get("routing_options")
            caller_role = routing_opts.caller_role if routing_opts is not None else None
            model_role_exempt = (
                routing_opts.model_role_exempt if routing_opts is not None else False
            )
            caller_id = routing_opts.caller_id if routing_opts is not None else None
            caller_label = routing_opts.caller_label if routing_opts is not None else None
            leaf = self._leaf_for_adapter(
                execution,
                model_id,
                caller_role=caller_role,
                model_role_exempt=model_role_exempt,
            )
            try:
                leaf._check_dispatch(
                    list(context.get("messages") or ()),
                    context.get("params") or {},
                )
            except (TargetUnavailableError, KeyPoolEmpty) as refusal:
                if isinstance(refusal, KeyPoolEmpty):
                    # Logged, never charged. No attempt follows that would log
                    # it, and the key-pool exhaustion burst rule counts these.
                    self._on_failure(
                        selected.endpoint_id,
                        exc=refusal,
                        caller_id=caller_id,
                        caller_label=caller_label,
                    )
                admission_refused.add(selected.endpoint_id)
                candidates = [c for c in candidates if c.endpoint_id != selected.endpoint_id]
                if not candidates:
                    return None
                continue
            # A scoped solve can omit an on-demand endpoint that still supplies
            # the model-wide reference. Resolve it before the non-refundable
            # quota commit, even for callers that bypass HTTP preflight.
            api_cost = self._reference_api_cost(
                model_id,
                prompt_tokens=prompt_tokens,
                output_tokens=prediction.tokens,
            )
            reservation = self._commit_candidate(selected)
            if reservation is not None:
                try:
                    hedge_plan = self._select_hedge_plan(
                        selected=selected,
                        now=now,
                    )
                    metadata = self._decision_metadata(
                        api_cost=api_cost,
                        request_id=trace.request_id,
                        prompt_tokens=prompt_tokens,
                        prediction=prediction,
                        envelope=envelope,
                        candidates=candidates,
                        solution=solution,
                        selected=selected,
                        hedge_plan=hedge_plan,
                    )
                    trace.begin_decision(metadata)
                    decision = RoutingDecision(
                        adapter=leaf,
                        reservation=reservation,
                        metadata=metadata,
                        trace=trace,
                    )
                    if hedge_plan is not None:
                        # The decision owns the adapter, and the adapter this function:
                        # naming the decision here would keep both, and the prompt,
                        # until a full garbage collection.
                        def _select_checkpoint_backup_for_request(
                            elapsed_sec: float,
                            checkpoint_ts: float,
                            *,
                            metadata: dict[str, Any] = metadata,
                            selected: FeasibleProviderCandidate = selected,
                            checkpoints_sec: tuple[float, ...] = hedge_plan.checkpoints_sec,
                            latency_slo_sec: float = hedge_plan.latency_slo_sec,
                        ) -> CheckpointBackupDispatch | None:
                            return self._select_checkpoint_backup(
                                model_id=model_id,
                                trace=trace,
                                metadata=metadata,
                                context=context,
                                prompt_tokens=prompt_tokens,
                                predicted_output_tokens=prediction.tokens,
                                envelope=envelope,
                                selected=selected,
                                checkpoints_sec=checkpoints_sec,
                                latency_slo_sec=latency_slo_sec,
                                elapsed_sec=elapsed_sec,
                                checkpoint_ts=checkpoint_ts,
                            )

                        request_bundle_lease = (
                            routing_opts.bundle_lease if routing_opts is not None else None
                        ) or attempt_context.get_bundle_lease()
                        fork_bundle_lease = (
                            request_bundle_lease.fork
                            if callable(getattr(request_bundle_lease, "fork", None))
                            else None
                        )
                        decision.adapter = HedgedAdapter(
                            primary=leaf,
                            event_sink=self._health_registry,
                            hedge_checkpoints_sec=hedge_plan.checkpoints_sec,
                            checkpoint_backup_selector=_select_checkpoint_backup_for_request,
                            # The decision owns the primary's capacity until the
                            # primary's leg ends without ending the request; the
                            # hedge then takes the release over (exactly once).
                            primary_release_handoff=reservation.hand_off,
                            backup_after_primary_failure=_primary_failure_starts_backup,
                            fork_bundle_lease=fork_bundle_lease,
                            task_tracker=self._task_tracker,
                            caller_id=caller_id,
                            caller_label=caller_label,
                        )
                    return decision
                except BaseException:
                    # Construction happens after a provider commit. Keep the
                    # ownership lexical even if metadata or hedge setup fails.
                    reservation.release()
                    raise
            # A failed commit is one of the two refusals the build filter
            # reports, just observed a moment later. ``_commit_candidate`` hands
            # a granted claim straight back, so a circuit that refuses now is
            # what refused the commit. One that still admits granted the claim,
            # and the reservation lost its race instead: a slot or the last
            # quota unit went to another request after the build saw it free.
            # Nothing was sent upstream, so neither case is a provider failure.
            if not self._health_registry.allow_request(selected.endpoint_id):
                admission_refused.add(selected.endpoint_id)
            else:
                capacity_refused.add(selected.endpoint_id)
            candidates = [c for c in candidates if c.endpoint_id != selected.endpoint_id]
            if not candidates:
                return None
        return None

    def _leaf_for_adapter(
        self,
        adapter: Any,
        model_id: str,
        *,
        caller_role: str | None = None,
        model_role_exempt: bool = False,
    ) -> LeafBackend:
        """Return the leaf that executes one already-chosen endpoint.

        Taken at the point a candidate is committed to, so the binding names the
        endpoint about to run. Execution then calls that adapter object directly:
        a route edit cannot redirect a request that is already in flight, and the
        reservation this router holds stays the one that gets released.
        """
        return LeafBackend.for_binding(
            binding_for_adapter(adapter, model_id=model_id),
            dispatch_gate=self._dispatch_gate,
            caller_role=caller_role,
            model_role_exempt=model_role_exempt,
        )

    def record_observation(self, obs: RoutingObservation) -> None:
        """Update output predictor, latency profile, and L/U envelope."""
        model_id = self.canonical_model_id(obs.model_id)
        if obs.completion_tokens > 0:
            self.predictor.update(model_id, obs.prompt_tokens, obs.completion_tokens)

        if obs.endpoint_id and obs.endpoint_id in self._latency_profiles:
            self._record_latency_outcome(obs)

        if obs.prompt_tokens > 0 and obs.completion_tokens > 0:
            sample_cost = self._reference_api_cost(
                model_id,
                prompt_tokens=obs.prompt_tokens,
                output_tokens=obs.completion_tokens,
            )
            if sample_cost is not None:
                self.envelope.observe(self._routewise_pool(model_id), sample_cost)

        logger.debug(
            "RouteWise observation: model=%s endpoint=%s completion_tokens=%d success=%s",
            model_id,
            obs.endpoint_id,
            obs.completion_tokens,
            obs.success,
        )

    def _record_latency_outcome(self, obs: RoutingObservation) -> None:
        """Feed one observed attempt into its endpoint's latency profile.

        A success with a per-attempt TTFT is a timed sample; one without -- a
        non-streaming response -- is an untimed success, which keeps the error
        share honest without moving the latency estimate. A failure is an error
        sample only when it is evidence about the endpoint
        (``_failure_is_endpoint_evidence``).
        """
        endpoint_id = obs.endpoint_id
        now = time.time()
        if obs.success:
            ttft_ms = _observed_attempt_ttft_ms(obs)
            if ttft_ms is not None:
                self._record_latency_success(endpoint_id, now, ttft_ms)
            else:
                self._latency_profiles[endpoint_id].record(now, -1.0, None)
            return
        if _failure_is_endpoint_evidence(obs):
            self._latency_profiles[endpoint_id].record(now, -1.0, "error")

    def bootstrap_from_log_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        include_latency: bool = True,
        include_envelope: bool = True,
        envelope_model_overrides: Mapping[str, str] | None = None,
    ) -> dict[str, int]:
        """Warm latency profiles and the cost envelope from historical api_logs rows.

        ``envelope_model_overrides`` maps donor model ids to the model whose
        envelope their rows should seed: the donor row contributes only its
        token counts, priced with the target model's routes and observed into
        the target model's pool (``envelope_bootstrap_donor_models``).
        """
        counts = {
            "rows": 0,
            "latency_events": 0,
            "failed_attempts": 0,
            "envelope_samples": 0,
            "latency_prior_samples": 0,
        }
        prior_samples: dict[str, list[float]] = {}
        for row in rows:
            counts["rows"] += 1
            ts = self._timestamp_sec(row.get("timestamp"))
            if ts is None:
                continue

            model_id = self.canonical_model_id(str(row.get("model_id") or ""))
            if include_latency:
                endpoint_id = self._string_or_none(row.get("endpoint_id")) or self._string_or_none(
                    row.get("provider")
                )
                success = self._is_success_status(row.get("status_code"), row.get("error"))
                failed_attempts = self._bootstrap_failed_attempts(row)

                # Replayed under the same rule as a live observation
                # (``_failure_is_endpoint_evidence``), so a restart does not
                # bring back the samples the live path leaves out.
                if (
                    endpoint_id
                    and endpoint_id in self._latency_profiles
                    and (
                        success
                        or not (
                            _row_refused_for_its_content(row.get("status_code"))
                            or self._row_ended_uncharged(endpoint_id, failed_attempts)
                        )
                    )
                ):
                    latency_ms = self._bootstrap_latency_ms(row, success)
                    error_type = None if success else self._bootstrap_error_type(row)
                    self._latency_profiles[endpoint_id].record(ts, latency_ms, error_type)
                    counts["latency_events"] += 1
                    if success and latency_ms > 0:
                        prior_samples.setdefault(endpoint_id, []).append(latency_ms)
                        counts["latency_prior_samples"] += 1

                for attempt in failed_attempts:
                    failed_endpoint = (
                        self._string_or_none(attempt.get("endpoint_id"))
                        or self._string_or_none(attempt.get("base_url"))
                        or self._string_or_none(attempt.get("provider"))
                    )
                    if not failed_endpoint or failed_endpoint not in self._latency_profiles:
                        continue
                    if _row_refused_for_its_content(attempt.get("status_code")):
                        continue
                    if attempt.get("uncharged") is True:
                        continue
                    error_type = self._string_or_none(attempt.get("error_type")) or "error"
                    self._latency_profiles[failed_endpoint].record(ts, -1.0, error_type)
                    counts["failed_attempts"] += 1

            if include_envelope:
                prompt_tokens = self._int_or_zero(row.get("prompt_tokens"))
                completion_tokens = self._int_or_zero(row.get("completion_tokens"))
                if prompt_tokens > 0 and completion_tokens > 0:
                    target_model = (envelope_model_overrides or {}).get(model_id, model_id)
                    sample_cost = self._reference_api_cost(
                        target_model,
                        prompt_tokens=prompt_tokens,
                        output_tokens=completion_tokens,
                    )
                    if sample_cost is not None:
                        self.envelope.observe(
                            self._routewise_pool(target_model),
                            sample_cost,
                            now=ts,
                        )
                        counts["envelope_samples"] += 1
        for endpoint_id, samples in prior_samples.items():
            if samples:
                self._latency_history_priors_ms[endpoint_id] = sum(samples) / len(samples)
        return counts

    def bootstrap_from_probe_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
    ) -> dict[str, int]:
        """Warm latency profiles and history priors from persisted probe rows.

        A row older than the live window feeds only the prior.
        """
        counts = {"rows": 0, "latency_events": 0, "latency_prior_samples": 0}
        now = time.time()
        prior_samples: dict[str, list[float]] = {}
        for row in rows:
            counts["rows"] += 1
            ts = self._timestamp_sec(row.get("checked_at"))
            if ts is None:
                continue
            endpoint_id = self._string_or_none(row.get("endpoint_id"))
            if endpoint_id is None or endpoint_id not in self._latency_profiles:
                continue
            profile = self._latency_profiles[endpoint_id]
            # The profile prunes from its oldest-first head, so a row already
            # outside the window would linger behind a newer live sample.
            in_live_window = ts >= now - profile.window_sec
            ok = bool(row.get("ok"))
            ttft_ms = None
            try:
                raw_ttft = row.get("ttft_ms")
                ttft_ms = float(raw_ttft) if raw_ttft is not None else None
            except (TypeError, ValueError):
                ttft_ms = None
            if ok and ttft_ms is not None and ttft_ms > 0:
                prior_samples.setdefault(endpoint_id, []).append(ttft_ms)
                counts["latency_prior_samples"] += 1
                if in_live_window:
                    profile.record(ts, ttft_ms, None)
                    counts["latency_events"] += 1
            elif not ok and in_live_window:
                error_type = self._string_or_none(row.get("error")) or "probe_error"
                profile.record(ts, -1.0, error_type)
                counts["latency_events"] += 1
        for endpoint_id, samples in prior_samples.items():
            if samples:
                self._latency_history_priors_ms[endpoint_id] = sum(samples) / len(samples)
        return counts

    @staticmethod
    def _timestamp_sec(value: Any) -> float | None:
        if isinstance(value, (int, float)):
            return float(value)
        timestamp = getattr(value, "timestamp", None)
        if callable(timestamp):
            try:
                return float(timestamp())
            except (TypeError, ValueError, OSError, OverflowError):
                return None
        return None

    @staticmethod
    def _string_or_none(value: Any) -> str | None:
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _int_or_zero(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _is_success_status(cls, status_code: Any, error: Any) -> bool:
        code = cls._int_or_zero(status_code)
        return code > 0 and code < 400 and not error

    @classmethod
    def _bootstrap_latency_ms(cls, row: Mapping[str, Any], success: bool) -> float:
        """Return the TTFT a replayed row contributes, or -1.0 for none.

        The same rule as a live observation (``_observed_attempt_ttft_ms``): the
        router's per-attempt measurement when the row's metadata carries one,
        otherwise the logged TTFT, and never ``latency_ms`` -- a non-streaming
        row's wall time is mostly the generation its caller asked for. A
        success with neither replays as an untimed success.
        """
        if not success:
            return -1.0
        for key in (_ATTEMPT_TTFT_MS_KEY, "ttft_ms"):
            ttft_ms = _positive_ms(row.get(key))
            if ttft_ms is not None:
                return ttft_ms
        return -1.0

    @classmethod
    def _bootstrap_error_type(cls, row: Mapping[str, Any]) -> str:
        error = cls._string_or_none(row.get("error"))
        if error:
            return error[:120]
        return "error"

    @staticmethod
    def _row_ended_uncharged(
        endpoint_id: str,
        failed_attempts: tuple[Mapping[str, Any], ...],
    ) -> bool:
        """Return whether a failed row's own final attempt was an uncharged failure.

        A RouteWise request lists the attempt that ended it among its failed
        attempts as well as naming its endpoint, and that record carries the
        ``uncharged`` marker the live observation was given.
        """
        for attempt in reversed(failed_attempts):
            endpoint = attempt.get("endpoint_id") or attempt.get("base_url")
            if endpoint == endpoint_id:
                return attempt.get("uncharged") is True
        return False

    @staticmethod
    def _bootstrap_failed_attempts(row: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
        attempts = row.get("failed_attempts")
        if not isinstance(attempts, (list, tuple)):
            return ()
        seen: set[tuple[str | None, str | None, str | None]] = set()
        result: list[Mapping[str, Any]] = []
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            endpoint = (
                attempt.get("endpoint_id") or attempt.get("base_url") or attempt.get("provider")
            )
            key = (
                endpoint if isinstance(endpoint, str) else None,
                attempt.get("error_type") if isinstance(attempt.get("error_type"), str) else None,
                attempt.get("error") if isinstance(attempt.get("error"), str) else None,
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(attempt)
        return tuple(result)

    # ------------------------------------------------------------------
    # Execution overrides: S_C slot lifecycle
    # ------------------------------------------------------------------

    async def _execute_adapter(
        self,
        decision: RoutingDecision,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        caller_id: str | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        adapter = decision.adapter
        original_config = getattr(adapter, "config", None)
        try:
            endpoint_id = endpoint_id_for_adapter(adapter)
            # No priority override here, deliberately: see the note on
            # _execute_stream_adapter.
            # A non-streaming response has no first token to time: what the call
            # takes is mostly the generation the caller asked for.
            decision.metadata[_ATTEMPT_TTFT_MS_KEY] = None
            with attempt_context.push_attempt_state(
                model=model_id,
                provider=adapter.config.provider,
            ):
                self._ensure_health(endpoint_id)
                result = await adapter.chat_completion(messages, **params)
                # HedgedAdapter reports every leg outcome, including the winner,
                # directly to the shared registry. Counting the composite here
                # would inflate availability and reset the breaker twice.
                if not getattr(adapter, "reports_leg_outcomes", False):
                    # A composite adapter may replace its config with the leg
                    # that actually served, so resolve the endpoint after the call.
                    self._on_success(endpoint_id_for_adapter(adapter), caller_id=caller_id)
            decision.metadata[_ATTEMPT_COMPLETED_KEY] = True
            if getattr(adapter, "config", None) is not original_config:
                decision.metadata["backup_won"] = True
            return result
        finally:
            # Single call site: _record_hedge_explorer_samples appends a
            # latency sample per invocation, so calling this in both try and
            # finally double-recorded the losing leg's TTFT on success.
            self._apply_hedge_execution_metadata(decision)
            decision.release()

    async def _execute_stream_adapter(
        self,
        decision: RoutingDecision,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        caller_id: str | None = None,
        **params: Any,
    ) -> AsyncIterator[Any]:
        adapter = decision.adapter
        original_config = getattr(adapter, "config", None)
        stream: AsyncIterator[Any] | None = None
        try:
            endpoint_id = endpoint_id_for_adapter(adapter)
            # Deliberately no priority override, in either execution
            # path. A priority ranks a request by the *un-cached* prefill it
            # imposes, and that discount comes from the per-caller prompt-size
            # memory in FixedRouter's PrefillLoadTracker -- which this router
            # neither owns nor feeds, because #1267 wired prefill accounting
            # into FixedRouter only. Publishing the raw prompt size instead
            # would stamp every warm long-context continuation as an elephant
            # and have the upstream schedule it last and preempt it: worse than
            # publishing nothing, which simply leaves an sglang backend using
            # its own default priority for these models, exactly as before.
            #
            # So `priority_scheduling: true` is inert for a model on
            # `router: routewise`. Giving RouteWise its own prefill accounting
            # is what would fix it, and that is a larger change than this.
            with attempt_context.push_attempt_state(
                model=model_id,
                provider=adapter.config.provider,
            ):
                self._ensure_health(endpoint_id)
                first = True
                decision.metadata[_ATTEMPT_TTFT_MS_KEY] = None
                attempt_started = time.perf_counter()
                stream = adapter.stream_chat_completion(messages, **params)
                async for chunk in stream:
                    if first and has_non_empty_content(chunk):
                        first = False
                        decision.metadata[_ATTEMPT_TTFT_MS_KEY] = _first_content_ms(
                            adapter, attempt_started
                        )
                        # HedgedAdapter already records the winning leg. For
                        # other adapters, resolve the endpoint after first output
                        # in case the adapter swapped its serving config.
                        if not getattr(adapter, "reports_leg_outcomes", False):
                            self._on_success(endpoint_id_for_adapter(adapter), caller_id=caller_id)
                    yield chunk
                decision.metadata[_ATTEMPT_COMPLETED_KEY] = True
        finally:
            try:
                # Closed here, in this task, before the reservation goes: a
                # caller that leaves mid-stream would otherwise leave the
                # adapter's stream -- a hedge's legs, and the backup's capacity
                # with them -- to the event loop's async-generator finalizer,
                # which runs at some later point, in another context.
                await close_stream(stream)
            finally:
                if getattr(adapter, "config", None) is not original_config:
                    decision.metadata["backup_won"] = True
                self._apply_hedge_execution_metadata(decision)
                decision.release()

    # ------------------------------------------------------------------
    # chat_completion / stream_chat_completion: merge decision metadata
    # ------------------------------------------------------------------

    @staticmethod
    def _attach_decision_info(routing: dict[str, Any], decision_info: dict[str, Any]) -> None:
        final_endpoint = routing.get("endpoint_id")
        if isinstance(final_endpoint, str) and final_endpoint:
            decision_info["final_endpoint"] = final_endpoint
        final_provider = routing.get("provider")
        if isinstance(final_provider, str) and final_provider:
            decision_info["final_provider"] = final_provider
        decision_info.setdefault("final_provider_type", decision_info.get("selected_provider_type"))
        routing["routewise"] = decision_info
        failed_attempts = decision_info.get("failed_attempts")
        if not isinstance(failed_attempts, list) or not failed_attempts:
            return
        existing = routing.get("failed_attempts")
        routing["failed_attempts"] = dedupe_failed_attempts(
            [
                *(existing if isinstance(existing, list) else []),
                *failed_attempts,
            ]
        )

    async def chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Run a non-streaming RouteWise chat completion."""
        self._validate_routing_options(routing_options, params)
        if not params.get("request_id"):
            params["request_id"] = f"req-{uuid.uuid4().hex[:12]}"
        request_id = params["request_id"]
        context = {
            "messages": messages,
            "params": params,
            "request_id": request_id,
            "required_modalities": (
                routing_options.required_modalities if routing_options is not None else frozenset()
            ),
            # A caller that owns the candidate order narrows this decision before
            # it is made. ``endpoint_scope`` is the range it granted (endpoint ids
            # and/or provider labels) and ``required_endpoint_id`` is the one
            # endpoint an exact dispatch committed to. Both unset -- which is what
            # every existing ``router: routewise`` request does -- leaves the
            # decision over the full candidate pool exactly as before.
            "endpoint_scope": (
                routing_options.endpoint_scope if routing_options is not None else None
            ),
            "required_endpoint_id": (
                routing_options.preferred_endpoint_id
                if routing_options is not None and routing_options.require_target
                else None
            ),
            "routing_options": routing_options,
        }
        caller_id = routing_options.caller_id if routing_options is not None else None
        caller_label = routing_options.caller_label if routing_options is not None else None
        trace = RoutingTrace(request_id=str(request_id))
        decision: RoutingDecision | None = None
        last_attempted: BaseAdapter | None = None
        last_error: BaseException | None = None
        failures: list[tuple[str | None, BaseException]] = []

        try:
            while True:
                next_decision = self._select_decision(model_id, context, trace)
                if next_decision is None:
                    if last_error is not None:
                        raise last_error
                    raise self._no_decision_error(
                        model_id,
                        trace,
                        required_endpoint_id=context.get("required_endpoint_id"),
                        required_modalities=context.get("required_modalities"),
                        endpoint_scope=context.get("endpoint_scope"),
                    )

                decision = next_decision
                primary = decision.adapter
                last_attempted = primary
                try:
                    resp = await self._execute_adapter(
                        decision, model_id, messages, caller_id=caller_id, **params
                    )
                    self._ensure_response_routing(
                        resp,
                        primary,
                        failed_attempts=trace.failed_attempts,
                    )
                    if isinstance(resp, dict) and "_routing" in resp:
                        self._attach_decision_info(resp["_routing"], decision.metadata)
                    return resp
                except AllCircuitsOpenError as exc:
                    prior_err = getattr(exc, "prior_upstream_error", None)
                    if isinstance(prior_err, Exception):
                        endpoint_id = endpoint_id_for_adapter(primary)
                        if not getattr(primary, "reports_leg_outcomes", False):
                            self._on_failure(
                                endpoint_id,
                                reason=prior_err.__class__.__name__,
                                detail=operator_safe_error(prior_err),
                                exc=prior_err,
                                caller_id=caller_id,
                                caller_label=caller_label,
                            )
                        trace.record_failed_attempt(failed_attempt(primary, prior_err))
                    raise
                except Exception as exc:
                    last_error = exc
                    endpoint_id = endpoint_id_for_adapter(primary)
                    # A HedgedAdapter already recorded each failed leg in its
                    # registry under the leg's endpoint_id; recording the
                    # composite failure here as well would give the primary
                    # endpoint two failure samples for one request.
                    if not getattr(primary, "reports_leg_outcomes", False):
                        self._on_failure(
                            endpoint_id,
                            reason=exc.__class__.__name__,
                            detail=operator_safe_error(exc),
                            # Pass the exception so the registry can skip the
                            # breaker on a client (4xx) error — otherwise one
                            # user's bad request opens the circuit for every
                            # user.
                            exc=exc,
                            caller_id=caller_id,
                            caller_label=caller_label,
                        )
                    attempt = failed_attempt(primary, exc)
                    trace.record_failed_attempt(attempt)
                    failures.extend(_attempt_failures(primary, endpoint_id, exc))
                    if (
                        self.config.fallback_mode != "policy"
                        or not _is_routewise_retryable_error(exc)
                        # FixedRouter's bound: once two endpoints have refused
                        # the request as malformed -- a hedge's backup leg
                        # included -- the rest would too.
                        or request_refusals_end_fallback(model_id, failures)
                    ):
                        raise
                    trace.record_fallback(
                        decision,
                        attempt,
                        fallback_policy="routewise_resolve",
                    )
                    trace.excluded_endpoint_ids.add(endpoint_id)
                    continue
        except BaseException as exc:
            routing = getattr(exc, "_routing", None)
            if not isinstance(routing, dict):
                adapter = last_attempted
                routing = {
                    "provider": adapter.config.provider if adapter is not None else "router",
                    "base_url": adapter.config.base_url if adapter is not None else "",
                    "endpoint_id": (
                        getattr(adapter.config, "endpoint_id", None)
                        if adapter is not None
                        else None
                    ),
                }
                exc._routing = routing  # type: ignore[attr-defined]
            if trace.failed_attempts:
                routing.setdefault("failed_attempts", trace.failed_attempts)
            if decision is not None:
                trace.apply_to(decision.metadata)
                self._attach_decision_info(routing, decision.metadata)
            raise
        finally:
            if decision is not None:
                decision.release()
                failures.extend(_take_leg_failures(decision.adapter))
            # Their tracebacks hold this frame; kept, they would keep the whole
            # request until a full garbage collection.
            last_error = None
            release_errors(error for _, error in failures)
            failures.clear()

    async def stream_chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> AsyncIterator[Any]:
        """Run a streaming RouteWise chat completion."""
        self._validate_routing_options(routing_options, params)
        if not params.get("request_id"):
            params["request_id"] = f"req-{uuid.uuid4().hex[:12]}"
        request_id = params["request_id"]
        context = {
            "messages": messages,
            "params": params,
            "request_id": request_id,
            "required_modalities": (
                routing_options.required_modalities if routing_options is not None else frozenset()
            ),
            # A caller that owns the candidate order narrows this decision before
            # it is made. ``endpoint_scope`` is the range it granted (endpoint ids
            # and/or provider labels) and ``required_endpoint_id`` is the one
            # endpoint an exact dispatch committed to. Both unset -- which is what
            # every existing ``router: routewise`` request does -- leaves the
            # decision over the full candidate pool exactly as before.
            "endpoint_scope": (
                routing_options.endpoint_scope if routing_options is not None else None
            ),
            "required_endpoint_id": (
                routing_options.preferred_endpoint_id
                if routing_options is not None and routing_options.require_target
                else None
            ),
            "routing_options": routing_options,
        }
        caller_id = routing_options.caller_id if routing_options is not None else None
        caller_label = routing_options.caller_label if routing_options is not None else None
        trace = RoutingTrace(request_id=str(request_id))
        decision: RoutingDecision | None = None
        last_attempted: BaseAdapter | None = None
        last_error: BaseException | None = None
        failures: list[tuple[str | None, BaseException]] = []
        chunks_yielded = False
        done_chunk: str | None = None

        try:
            while True:
                next_decision = self._select_decision(model_id, context, trace)
                if next_decision is None:
                    if last_error is not None:
                        raise last_error
                    raise self._no_decision_error(
                        model_id,
                        trace,
                        required_endpoint_id=context.get("required_endpoint_id"),
                        required_modalities=context.get("required_modalities"),
                        endpoint_scope=context.get("endpoint_scope"),
                    )

                decision = next_decision
                primary = decision.adapter
                last_attempted = primary
                try:
                    yield routing_chunk(
                        primary,
                        fallback=bool(trace.failed_attempts),
                        failed_attempts=trace.failed_attempts,
                    )
                    decision.metadata["is_streaming"] = True
                    attempt_stream = self._execute_stream_adapter(
                        decision,
                        model_id,
                        messages,
                        caller_id=caller_id,
                        **params,
                    )
                    try:
                        async for chunk in attempt_stream:
                            if isinstance(chunk, str) and chunk.strip() == "data: [DONE]":
                                done_chunk = chunk
                                continue
                            yield chunk
                            chunks_yielded = True
                    finally:
                        # A caller that leaves stops this generator at the
                        # yield above; close the attempt now, in this task, so
                        # its stream and reservation are released here and
                        # not by the event loop's finalizer later.
                        await close_stream(attempt_stream)

                    decision.metadata["is_streaming"] = True
                    routing: dict[str, Any] = {}
                    if trace.failed_attempts:
                        routing["fallback"] = True
                        routing["fallback_policy"] = "routewise_resolve"
                        routing["failed_attempts"] = trace.failed_attempts
                    self._attach_decision_info(routing, decision.metadata)
                    yield {
                        "choices": [],
                        "_routing": routing,
                    }

                    if done_chunk:
                        yield done_chunk
                    return
                except AllCircuitsOpenError as exc:
                    prior_err = getattr(exc, "prior_upstream_error", None)
                    if isinstance(prior_err, Exception):
                        endpoint_id = endpoint_id_for_adapter(primary)
                        if not getattr(primary, "reports_leg_outcomes", False):
                            self._on_failure(
                                endpoint_id,
                                reason=prior_err.__class__.__name__,
                                detail=operator_safe_error(prior_err),
                                exc=prior_err,
                                caller_id=caller_id,
                                caller_label=caller_label,
                            )
                        trace.record_failed_attempt(failed_attempt(primary, prior_err))
                    raise
                except Exception as exc:
                    last_error = exc
                    endpoint_id = endpoint_id_for_adapter(primary)
                    # A HedgedAdapter records race-time leg failures in its
                    # registry under the leg's endpoint_id; recording those
                    # here as well would double-count them. But hedge outcome
                    # recording stops at the race: a failure AFTER the winner
                    # started streaming (chunks_yielded) is not recorded there.
                    # By then the hedged adapter's config points at the winner, so
                    # endpoint_id attributes it correctly.
                    if chunks_yielded or not getattr(primary, "reports_leg_outcomes", False):
                        self._on_failure(
                            endpoint_id,
                            reason="stream_exception",
                            detail=operator_safe_error(exc),
                            # Pass the exception so the registry can skip the
                            # breaker on a client (4xx) error — otherwise one
                            # user's bad request opens the circuit for every
                            # user.
                            exc=exc,
                            caller_id=caller_id,
                            caller_label=caller_label,
                        )
                    attempt = failed_attempt(primary, exc)
                    trace.record_failed_attempt(attempt)
                    failures.extend(_attempt_failures(primary, endpoint_id, exc))
                    if (
                        chunks_yielded
                        or self.config.fallback_mode != "policy"
                        or not _is_routewise_retryable_error(exc)
                        # FixedRouter's bound, as on the non-streaming path.
                        or request_refusals_end_fallback(model_id, failures)
                    ):
                        raise
                    trace.record_fallback(
                        decision,
                        attempt,
                        fallback_policy="routewise_resolve",
                    )
                    trace.excluded_endpoint_ids.add(endpoint_id)
                    continue
        except BaseException as exc:
            routing = getattr(exc, "_routing", None)
            if not isinstance(routing, dict):
                adapter = last_attempted
                routing = {
                    "provider": adapter.config.provider if adapter is not None else "router",
                    "base_url": adapter.config.base_url if adapter is not None else "",
                    "endpoint_id": (
                        getattr(adapter.config, "endpoint_id", None)
                        if adapter is not None
                        else None
                    ),
                }
                exc._routing = routing  # type: ignore[attr-defined]
            if trace.failed_attempts:
                routing.setdefault("failed_attempts", trace.failed_attempts)
            if decision is not None:
                trace.apply_to(decision.metadata)
                self._attach_decision_info(routing, decision.metadata)
            raise
        finally:
            if decision is not None:
                decision.release()
                failures.extend(_take_leg_failures(decision.adapter))
            # Their tracebacks hold this frame; kept, they would keep the whole
            # request until a full garbage collection.
            last_error = None
            release_errors(error for _, error in failures)
            failures.clear()

    @staticmethod
    def _validate_routing_options(
        routing_options: RoutingRequestOptions | None,
        params: dict[str, Any],
    ) -> None:
        """Consume router controls locally and fail fast on invalid dispatch."""
        if "pin_provider" in params:
            raise TypeError("pin_provider moved to routing_options=RoutingRequestOptions(...)")
        if routing_options is not None and routing_options.pin_provider is not None:
            raise ValueError("pinned requests must be dispatched through the shared FixedRouter")
