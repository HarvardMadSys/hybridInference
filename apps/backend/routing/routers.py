"""Routing strategies for request distribution.

Provides:
- FixedRouter: Weighted random routing with automatic fallback
- RouteConfig, RoutingObservation, ProviderPinError
"""

from __future__ import annotations

import asyncio
import heapq
import os
import random
import re
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Container, Iterable, Sequence

    from routing.protocols import RoutingRequestOptions
    from serving.adapters.base import BaseAdapter

from routing._flags import parse_routing_flag
from routing.backends import LeafBackend
from routing.dispatch import EndpointBinding, binding_for_adapter, execution_adapter
from routing.endpoint_health import (
    DispatchClaim,
    EndpointHealthRegistry,
    _http_status_of,
    failed_handling_request,
    failure_may_lose_prefix_cache,
)
from routing.endpoints import endpoint_id_for_adapter, is_lab_route, route_id_for_adapter
from routing.engine_wait import EngineWaitExpired, FirstTokenWatch
from routing.offload import (
    OFFLOAD_LAST_RESORT,
    FallbackOrder,
    OffloadPolicy,
    abandoned_for_offload,
)
from routing.prefill_load import (
    PrefillLease,
    PrefillLoadTracker,
    _parse_non_negative_int,
    conversation_fingerprint,
    estimate_prefill_tokens,
    priority_for_prefill,
    prompt_anchor,
)
from routing.route_scope import adapter_in_endpoint_scope as matches_endpoint_scope
from routing.route_table import EffectiveRoute, RouteTableSnapshot
from routing.streaming import (
    PRE_CONTENT_BUFFER_MAX_BYTES,
    chunk_buffer_size,
    close_stream,
    has_non_empty_content,
)
from routing.telemetry import adapter_pricing_snapshot, failed_attempt, routing_chunk
from serving.adapters import attempt_context
from serving.adapters.upstream_limiter import EngineDeclined, EngineHold
from serving.exceptions import operator_safe_error
from serving.utils.logging import get_logger

logger = get_logger(__name__)

# ============================================================================
# Exceptions
# ============================================================================


class ProviderPinError(ValueError):
    """Raised when a pinned provider is not found or disabled for a model."""


class AllCircuitsOpenError(RuntimeError):
    """Raised when all provider circuits are open (full outage)."""


class UnsupportedInputModalityError(ValueError):
    """Raised when no enabled route of a model accepts the media a request carries.

    A property of the request against the model's routes as configured, not an
    outage: nothing here recovers on its own, so the same request fails the
    same way until an administrator enables a route that takes its media. The
    serving layer answers it 400, where :class:`AllCircuitsOpenError` is a 503
    that tells the client to retry.

    Raised only by a selection over the model's whole route -- no dispatch
    scope and no required target -- when the request's media leave no
    candidate, or leave only routes at weight 0. A scoped selection (a pool of
    a composition, a batch item's range, an exact dispatch) raises
    ``AllCircuitsOpenError`` or ``TargetUnavailableError`` instead, because its
    caller may still find the media's route elsewhere.

    ``str()`` names the endpoints the selection passed over, for operators. A
    client is told only what ``model_id`` and ``modalities`` say.
    """

    def __init__(
        self,
        message: str = "",
        *,
        model_id: str = "",
        modalities: Iterable[str] = (),
    ) -> None:
        super().__init__(message)
        self.model_id = model_id
        self.modalities = frozenset(modalities)


# Why a selection passed over one endpoint on a model's route. A selection that
# ends with nothing admitted names each endpoint with its reason, because "every
# circuit is open" is only one way to get there: an operator who reads a muted
# route as a tripped breaker, or never hears of a route the request's media
# ruled out, goes looking for the wrong fault.
#
# - circuit_open: circuit admission refused it (open, or its half-open probe is
#   already held by another request).
# - weight_0: its runtime weight is 0 (admin-disabled, overridden to 0, or
#   configured at 0), so automatic selection never draws it.
# - excluded: this request was already refused a dispatch claim for it and
#   passed it over.
# - no_capacity: the concurrency pool or quota it draws from has nothing left.
# - quota_snapshot_missing: its provider's quota usage has not been read yet.
ROUTE_REFUSAL_CIRCUIT_OPEN = "circuit_open"
ROUTE_REFUSAL_WEIGHT_0 = "weight_0"
ROUTE_REFUSAL_EXCLUDED = "excluded"
ROUTE_REFUSAL_NO_CAPACITY = "no_capacity"
ROUTE_REFUSAL_QUOTA_SNAPSHOT_MISSING = "quota_snapshot_missing"


def describe_route_refusals(
    refused: Sequence[tuple[str, str]],
    *,
    required_modalities: frozenset[str] | None = None,
    modality_filtered: Sequence[str] = (),
) -> str:
    """Return the "why nothing was admitted" detail of a selection error.

    ``refused`` pairs each endpoint that reached admission with its
    ``ROUTE_REFUSAL_*`` reason, in route order. ``modality_filtered`` names the
    endpoints the request's ``required_modalities`` removed before admission.
    They never reached it, so they are listed apart -- left out, an image
    request whose image-capable routes are all open reads as if the model had
    no other route at all.
    """
    detail = ", ".join(f"{endpoint_id}={reason}" for endpoint_id, reason in refused)
    if not detail:
        detail = "no candidate reached admission"
    if modality_filtered:
        detail += (
            f"; filtered out for input modalities {sorted(required_modalities or ())}: "
            + ", ".join(modality_filtered)
        )
    return detail


class TargetUnavailableError(RuntimeError):
    """Raised when a dispatch required an endpoint that cannot be used right now.

    Distinct from a dispatch failure: nothing was sent upstream, so there is no
    upstream fault to report and no health sample to record. The circuit is open,
    or a concurrent request holds the endpoint's half-open probe. A caller that
    planned one candidate per attempt -- the hybrid layer does -- reads this as
    "skip this candidate and keep going", which is what the single router's own
    fallback loop does when a claim is refused.
    """


@runtime_checkable
class ManagedRouter(Protocol):
    """Router with async lifecycle hooks managed by application bootstrap."""

    async def start(self) -> bool:
        """Start router-owned background work.

        Returns True when this call activated the router and False when it was
        already running, so a wrapper can tell whether stopping it is its own
        to do.
        """
        ...

    async def stop(self) -> None:
        """Stop router-owned background work."""
        ...


# ============================================================================
# Data Classes
# ============================================================================


@dataclass
class RouteConfig:
    """Weighted adapter list for a model."""

    adapters: list[tuple[BaseAdapter, float]]
    raw_adapters: list[tuple[BaseAdapter, float, str]] | None = None
    canonical_model_id: str | None = None
    admin_only: bool = False
    required_role: str = "free"
    published: bool = True
    # The stored local engine is waiting on DNS. Keep Nimbus cloud policy active.
    nimbus_local_pending: bool = False
    # A committed Nimbus policy cannot yet be enforced by this worker.
    nimbus_policy_blocked: bool = False


@dataclass(kw_only=True)
class RoutingObservation:
    """Observation from a completed request, for online learning routers.

    RouteWiseRouter overrides record_observation() to update its cost model;
    FixedRouter ignores observations (no-op). All fields are keyword-only so
    request correlation, terminal disposition, and strategy-owned metadata stay
    explicit at construction sites. Supplied ``strategy_metadata`` is borrowed
    from its caller; observations and router consumers treat it as read-only.
    """

    model_id: str
    endpoint_id: str
    ttft_ms: float | None
    total_latency_ms: float
    token_count: int
    success: bool
    request_id: str | None = None
    terminal: bool = True
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int | None = None
    """Authoritative observed cache usage from the provider.

    - ``None``: provider did not report cache info, or usage is unavailable
      (e.g. client disconnect before final usage). No positive or negative
      evidence should be manufactured from this state.
    - ``0``: provider explicitly reported no cache reuse for this request.
    - ``>0``: provider reported cache reuse.

    This value must NOT be synthesized: if the provider did not report usage,
    leave it as ``None``. ``None`` and ``0`` MUST remain distinct.
    """
    strategy_metadata: dict[str, Any] = field(default_factory=dict)
    status_code: int | None = None
    """HTTP status the failed attempt was answered with, if it carried one.

    ``None`` for a success and for a failure with no status (a timeout, a
    connection error). Lets a learning router tell a request refused for its
    own content (``routing.endpoint_health.is_client_error_status``) from an
    endpoint that is slow, overloaded or down.
    """
    uncharged: bool = False
    """Whether the failure is one no endpoint is charged with.

    True when nothing was sent -- no outbound slot, no usable key -- or the
    endpoint answered exactly as designed (``routing.telemetry
    .is_uncharged_failure``). The breaker leaves such a failure out, and a
    learning router must too: it says nothing about the endpoint it names.
    """


@dataclass(slots=True)
class _Affinity:
    """Per-user provider pin for one model. Times are monotonic.

    ``expires_at`` slides forward on every honored request, but never past
    ``created_at + AFFINITY_MAX_AGE_SECONDS`` (see ``_affinity_expiry``).
    """

    endpoint_id: str
    expires_at: float
    created_at: float = field(default_factory=time.monotonic)


# ============================================================================
# Helpers
# ============================================================================


AFFINITY_TTL_SECONDS: float = 300.0
AFFINITY_SWEEP_THRESHOLD: int = 1000
AFFINITY_SWEEP_INTERVAL_SECONDS: float = 60.0
AFFINITY_MAX_ENTRIES: int = 50_000
AFFINITY_ENABLED: bool = True

# Longest a pin may live, however busy its caller. The sliding TTL alone lets a
# caller that never goes five minutes without a request keep its endpoint
# indefinitely, so route weights -- an admin override included -- govern only
# fresh draws: a caller moved by a failover or a backlog re-pick stays where it
# landed. In production an endpoint overridden to 1% was still serving a third
# of its model's traffic two days after the last restart. A day bounds how long
# a pin can outlive the weights that chose it, at the cost of one re-draw per
# busy caller per day, and a cold prefix only when the draw moves it. Pins age
# from when they were made, so the re-draws spread across the day instead of
# landing together. 0 turns the cap off.
AFFINITY_MAX_AGE_SECONDS: float = float(24 * 60 * 60)


@dataclass(frozen=True, slots=True)
class AffinitySettings:
    """Typed configuration for per-caller session affinity."""

    enabled: bool = True
    max_age_seconds: float = float(24 * 60 * 60)


def load_affinity_settings_from_lookup(
    lookup: Callable[[str], str | None],
) -> AffinitySettings:
    """Build :class:`AffinitySettings` from a ``key -> raw str | None`` lookup."""
    return AffinitySettings(
        enabled=parse_routing_flag(lookup("ROUTING_AFFINITY_ENABLED"), default=True),
        max_age_seconds=float(
            _parse_non_negative_int(
                "ROUTING_AFFINITY_MAX_AGE_SEC",
                lookup("ROUTING_AFFINITY_MAX_AGE_SEC"),
                24 * 60 * 60,
            )
        ),
    )


def apply_affinity_settings(settings: AffinitySettings) -> None:
    """Apply *settings* to the module-level affinity knobs."""
    global AFFINITY_ENABLED, AFFINITY_MAX_AGE_SECONDS
    AFFINITY_ENABLED = settings.enabled
    AFFINITY_MAX_AGE_SECONDS = settings.max_age_seconds


def _load_affinity_settings_from_env() -> AffinitySettings:
    """Read initial ``ROUTING_AFFINITY_*`` values from the environment."""
    env_values = {
        "ROUTING_AFFINITY_ENABLED": os.getenv("ROUTING_AFFINITY_ENABLED"),
        "ROUTING_AFFINITY_MAX_AGE_SEC": os.getenv("ROUTING_AFFINITY_MAX_AGE_SEC"),
    }
    return load_affinity_settings_from_lookup(env_values.get)


apply_affinity_settings(_load_affinity_settings_from_env())


def _affinity_expiry(created_at: float, now: float) -> float:
    """Return when a pin made at ``created_at`` and used at ``now`` expires.

    Args:
        created_at: Monotonic time the pin was made.
        now: Monotonic time of the request that made or renewed it.

    Returns:
        ``now`` plus the sliding TTL, capped at the pin's maximum age.
    """
    expires_at = now + AFFINITY_TTL_SECONDS
    if AFFINITY_MAX_AGE_SECONDS > 0:
        expires_at = min(expires_at, created_at + AFFINITY_MAX_AGE_SECONDS)
    return expires_at


# Why a route's effective weight stops matching the weight its configuration
# asked for. Reported separately, never merged, because each names a different
# owner and a different remediation -- see ``FixedRouter.get_route_exclusions``.
#: A ``provider_weight_overrides`` row set this (model, endpoint) pair's weight.
EXCLUSION_WEIGHT_OVERRIDE = "weight_override"
#: A ``disabled_providers`` row zeroes every adapter carrying that provider label.
EXCLUSION_PROVIDER_DISABLED = "provider_disabled"
#: A ``provider_route_states`` row disabled (or removed) this one route.
EXCLUSION_ROUTE_DISABLED = "route_disabled"
#: ``RoutingManager`` reweighted the route from ``ROUTING_POLICY``'s local/remote
#: split. Only reachable where no weight-override resolver is attached: with one,
#: selection reads the registration weights and the manager's pass is inert.
EXCLUSION_ROUTING_YAML = "routing_yaml"
#: No runtime mechanism is involved: the model registry itself declares weight 0.
EXCLUSION_CONFIGURED_ZERO = "configured_zero"
#: A lab route (``routing.endpoints.is_lab_route``) serves batch work only, so
#: automatic selection of anything else never picks it. Configuration, like a
#: registry zero: undone by taking ``lab_machine`` off the catalog route.
EXCLUSION_BATCH_ONLY = "batch_only"

#: Tolerance for comparing two weight shares. The configured and effective sides
#: are normalized by separate divisions, so an unchanged route can land a few
#: ULPs apart; without a tolerance every even split would be reported as
#: diverged.
_WEIGHT_SHARE_EPSILON = 1e-9


def _shares_differ(left: float, right: float) -> bool:
    """Return whether two normalized weight shares differ meaningfully."""
    return abs(left - right) > _WEIGHT_SHARE_EPSILON


def _weight_shares(weights: Sequence[float]) -> list[float]:
    """Return weights as shares of their own total, or all-zero when it is zero.

    Reporting only. Registration weights and selection weights live on different
    scales (see ``FixedRouter.describe_route_weights``); this is what makes the
    two comparable without either side having to be renormalized in place.
    """
    total = sum(weights)
    if total <= 0:
        return [0.0 for _ in weights]
    return [float(weight) / total for weight in weights]


# HTTP statuses that describe the *request the client sent*, as opposed to the
# state of whichever route happened to answer it. Only these may displace the
# primary route's error when a request is reported to the caller — see
# ``_select_surfaced_error``.
#
# Deliberately excluded, though they are all 4xx:
#   401 / 403 / 407 — a rejected credential is this gateway's own
#       misconfiguration, not anything in the caller's payload. 403 is also what
#       several providers return for "you've reached your concurrent request
#       limit", which clears on its own within seconds.
#   408 / 429 — upstream slowness and overload.
# Promoting any of those over a primary transport failure would relabel a
# recoverable capacity blip on one route as a terminal, non-retryable client
# error, and would tell users their key was revoked when it was not.
_REQUEST_DESCRIBING_STATUSES = frozenset({400, 404, 413, 422})


@dataclass(frozen=True)
class _RouteAttempt:
    """One dispatched route and the exception it raised.

    ``failed_attempt()`` renders an attempt down to a dict of strings and drops
    the exception object, so the ``failed_attempts`` telemetry list it builds
    cannot answer "which of these should the caller actually be told about?".
    This keeps the exceptions themselves, in dispatch order, alongside it.

    ``offload`` is why the attempt went to the model's offload route (the
    success path's ``_routing["offload"]``), ``None`` for any other route.

    ``route`` is the route adapter the attempt was dispatched as: the primary,
    or the candidate ``FallbackOrder`` handed out. A retry shares it with the
    attempt it retries. ``adapter`` can be a binding's adapter instead, and an
    admin edit can put a new adapter behind the same endpoint id mid-request,
    so neither of those identifies a retry.

    ``sent`` is whether the request had left the gateway when the attempt
    failed (``_DispatchReport``): only then can its failure be the endpoint
    failing on the request (``_failed_on_request``).
    """

    adapter: BaseAdapter
    error: BaseException
    offload: str | None = None
    route: BaseAdapter | None = None
    sent: bool = False


def _describes_request(exc: BaseException) -> bool:
    """Return whether ``exc`` reports something wrong with the request itself.

    Borrows ``endpoint_health``'s status extraction rather than duck-typing the
    exception again here: the breaker already decides what counts as a client
    error from the same attributes, and two readers that disagree about where an
    upstream's status lives would classify the same failure two ways.
    """
    return _http_status_of(exc) in _REQUEST_DESCRIBING_STATUSES


def select_surfaced_error(errors: Sequence[BaseException]) -> int:
    """Return the index of the error the caller should be told about.

    ``errors[0]`` is the primary attempt and stays the default: a request is
    normally reported the way the route chosen for it reported it. That default
    is overridden in exactly one case -- the primary's failure says nothing about
    the request while a later attempt's does. See
    ``_REQUEST_DESCRIBING_STATUSES`` for why only those statuses qualify.
    """
    if _describes_request(errors[0]):
        return 0
    for index, error in enumerate(errors[1:], start=1):
        if _describes_request(error):
            return index
    return 0


def _select_surfaced_error(attempts: Sequence[_RouteAttempt]) -> _RouteAttempt:
    """Choose which of several failed attempts the caller is told about.

    ``attempts[0]`` is the primary pick and remains the default: a request is
    normally reported the way the route chosen for it reported it, and every
    other attempt is preserved either way as ``failed_attempts`` telemetry.

    That default is overridden in exactly one case — the primary's failure says
    nothing about the request while some fallback's does. A dead endpoint raises
    a bare ``ClientConnectorError`` carrying no HTTP status at all, which the
    classifier in ``completions_stream`` defaults to 500 and renders as
    "Internal server error": a *retryable* status for a request that can never
    succeed, hiding the 400 a live route had already returned explaining what is
    malformed in the payload. Which of the two answers a user got came down to
    the weighted coin flip at selection time.

    Only request-describing statuses can win that way; see
    ``_REQUEST_DESCRIBING_STATUSES`` for why a fallback's 403 or 429 must not.
    """
    return attempts[select_surfaced_error([attempt.error for attempt in attempts])]


def drop_tracebacks(
    errors: Iterable[BaseException | None], *, keep: Container[int] = frozenset()
) -> None:
    """Drop the tracebacks of these errors, and of the errors that led to them.

    For errors nothing reports any more: see :func:`release_errors` for what a
    traceback keeps. Those whose ids are in *keep* stay as they are.
    """
    links = [*errors]
    while links:
        link = links.pop()
        if link is not None and link.__traceback__ is not None and id(link) not in keep:
            link.__traceback__ = None
            links += (link.__cause__, link.__context__)


def release_errors(errors: Iterable[BaseException]) -> None:
    """Drop the tracebacks of failed attempts' errors, but not of one the request ends with.

    A traceback keeps every frame its error passed through, with the prompt in
    some of them, and the HTTP library can keep an error in one of those frames:
    a cycle that would hold the request until a full garbage collection. The error
    a request ends with, and those that led to it, are left to the log. The surface
    that answers with it drops them after that (:func:`drop_tracebacks`).
    """
    ending = sys.exception()
    keep: set[int] = set()
    links = [ending if isinstance(ending, Exception) else None]
    while links:
        link = links.pop()
        if link is not None and id(link) not in keep:
            keep.add(id(link))
            links += (link.__cause__, link.__context__)
    drop_tracebacks(errors, keep=keep)


def _reported_attempts(attempts: Sequence[_RouteAttempt]) -> list[_RouteAttempt]:
    """Return ``attempts`` with each one cut short for the offload route replaced by its retry.

    The router abandons an attempt for the offload route (``abandoned_for_offload``)
    before its route has answered. If the offload route then fails, the fallback
    loop sends the request back to that route (``FallbackOrder``). That retry is
    the route's answer, so it takes the abandoned attempt's place in dispatch
    order. A primary that was cut short and then failed on its retry therefore
    stays the default error surfaced, with its own error instead of the router's
    deadline. An abandoned attempt with no retry is left where it is.

    A retry is matched by the route adapter both attempts were dispatched as
    (``_RouteAttempt.route``), not by endpoint id. A route an admin edit puts in
    the original's place mid-request can share the endpoint id, and the loop
    tries it as an ordinary fallback before the retry.
    """
    reported: list[_RouteAttempt] = []
    later = list(attempts)
    while later:
        attempt = later.pop(0)
        if attempt.route is not None and abandoned_for_offload(attempt.error):
            for position, retry in enumerate(later):
                if retry.route is attempt.route:
                    attempt = later.pop(position)
                    break
        reported.append(attempt)
    return reported


def _offload_marker(attempts: Sequence[_RouteAttempt]) -> tuple[str | None, str | None]:
    """Return ``(offload, offload_endpoint_id)`` for an attempt sent to the offload route.

    ``(None, None)`` when no attempt went there. See :func:`_mark_offload`.
    """
    for attempt in attempts:
        if attempt.offload is not None:
            return attempt.offload, endpoint_id_for_adapter(attempt.adapter)
    return None, None


def _attribute_cancelled_chat(
    exc: asyncio.CancelledError,
    adapter: BaseAdapter,
    endpoint_id: str,
    failed_attempts: list[dict[str, Any]] | None = None,
) -> None:
    """Keep the executing route's price for settlement without recording a failure."""
    routing = {
        "provider": adapter.config.provider,
        "endpoint_id": endpoint_id,
        "pricing": adapter_pricing_snapshot(adapter),
    }
    if failed_attempts:
        routing.update(fallback=True, failed_attempts=failed_attempts)
    exc._routing = routing  # type: ignore[attr-defined]


def _mark_offload(routing: dict[str, Any], attempts: Sequence[_RouteAttempt]) -> None:
    """Mark a routing block if its request was sent to the offload route.

    A request sent to its offload route was offloaded, whichever route answers
    it. A response the offload route served says so on its own block. When the
    offload route failed, the block the request ends with describes another
    route: the one that served it next, or the one whose error is reported,
    usually the primary's (``_select_surfaced_error``). So the block gets the
    attempt's ``offload`` reason, and names the offload route as
    ``offload_endpoint_id``. Without them the request log reads as if the
    offload route was never tried, and the admin count of offloaded requests
    misses the request. ``setdefault``, so a block built further upstream keeps
    what it already says.
    """
    reason, endpoint_id = _offload_marker(attempts)
    if reason is not None:
        routing.setdefault("offload", reason)
        routing.setdefault("offload_endpoint_id", endpoint_id)


@dataclass(frozen=True, slots=True)
class DispatchWalk:
    """What one dispatch did on its way through the route, kept on the error it raises.

    The router tries candidates one after another and raises one of their
    errors (``_select_surfaced_error``). A caller that composes pools decides its
    next step from the others too, so the error carries them all, each as the
    endpoint ids it concerns, in dispatch order.

    Attributes:
        sent: The attempts whose request left this gateway for the upstream
            (``_DispatchReport.sent``), whatever the upstream then answered.
        refused: The attempts the upstream refused as a malformed request
            (``counts_as_request_refusal``), which count toward the bound on
            how many routes such a request is sent to.
    """

    sent: tuple[str, ...] = ()
    refused: tuple[str, ...] = ()


#: The attribute :class:`DispatchWalk` is kept under on the error a walk raises.
_DISPATCH_WALK = "_dispatch_walk"


def dispatch_walk(exc: BaseException) -> DispatchWalk | None:
    """Return the walk recorded on the error a dispatch raised, or None.

    None for an error no walk ended with: one raised before any candidate was
    tried, or one a dispatch re-raised at once -- a pin, a caller that owns the
    candidate order, a stream already committed.
    """
    walk = getattr(exc, _DISPATCH_WALK, None)
    return walk if isinstance(walk, DispatchWalk) else None


def _raise_surfaced_error(
    attempts: Sequence[_RouteAttempt],
    failed_attempts: list[dict[str, Any]],
) -> NoReturn:
    """Raise the error the caller is told about, once every route has failed.

    Guarantees the raised exception carries ``_routing``. The error-log path
    reads ``exc._routing`` to attribute the failure to a real upstream; with it
    absent, ``completions_stream`` falls back to the provider it last saw on the
    wire — the final fallback *attempted*, not the one being reported — or to
    the ``"router"`` sentinel, which the provider-performance aggregations drop
    outright, taking cost accounting with them. The primary's error is given a
    block by its caller before fallback even begins, but a fallback's error has
    none, so surfacing one without this would reintroduce exactly the
    misattribution that block exists to prevent.

    Raises rather than returning the exception so the ``raise`` happens inside
    the caller's ``except`` block: Python then chains implicitly, giving the
    surfaced fallback error the primary's failure as its ``__context__`` and
    leaving a re-raised primary error's chain untouched. Returning it and
    writing ``raise ... from primary_error`` at the call site would instead
    claim a direct causal link that does not exist (two routes failed
    independently) and, when the primary is the one selected, make it its own
    cause.

    An attempt cut short for the offload route is represented by its retry, if
    it had one (``_reported_attempts``).

    The error raised carries the whole walk (:class:`DispatchWalk`).
    """
    walk = DispatchWalk(
        sent=tuple(
            endpoint_id_for_adapter(attempt.adapter) for attempt in attempts if attempt.sent
        ),
        refused=tuple(
            endpoint_id_for_adapter(attempt.adapter)
            for attempt in attempts
            if counts_as_request_refusal(attempt.error)
        ),
    )
    reported = _reported_attempts(attempts)
    selected = _select_surfaced_error(reported)
    exc = selected.error
    routing = getattr(exc, "_routing", None)
    if isinstance(routing, dict):
        # ``failed_attempts`` is stored by reference, so the primary's block
        # already reflects every attempt appended after it was built; a block
        # attached further upstream (a nested router, an adapter) does not.
        routing.setdefault("failed_attempts", failed_attempts)
    else:
        routing = {
            "provider": selected.adapter.config.provider,
            "base_url": selected.adapter.config.base_url,
            "endpoint_id": endpoint_id_for_adapter(selected.adapter),
            "failed_attempts": failed_attempts,
        }
        exc._routing = routing  # type: ignore[attr-defined]
    if selected is not reported[0]:
        # Same marker the success path puts on a response served by a fallback,
        # and it matters more here: this block's provider is the route that
        # produced the status being reported, not the route the request was
        # actually sent to. Without it an ``api_logs`` row reads as if routing
        # had picked this endpoint. ``setdefault`` so a block built further
        # upstream keeps whatever it already decided.
        routing.setdefault("fallback", True)
    _mark_offload(routing, attempts)
    setattr(exc, _DISPATCH_WALK, walk)
    try:
        raise exc
    finally:
        # The traceback holds this frame; see ``FixedRouter.chat_completion``.
        del exc, selected, reported


# How upstreams word "this prompt does not fit the model's context window".
# Matched on the provider's own text because no status sets it apart from any
# other malformed request -- SGLang, vLLM and OpenAI all answer it with a 400:
#   SGLang     "The input (605732 tokens) is longer than the model's context
#              length (262144 tokens)." / "Requested token count exceeds the
#              model's maximum context length of 262144 tokens. ..."
#   vLLM       "This model's maximum context length is 131072 tokens. ..." /
#              "The decoder prompt (length 140000) is longer than the maximum
#              model length of 131072. ..."
#   OpenAI     code ``context_length_exceeded``
#   Anthropic  "prompt is too long: 208000 tokens > 200000 maximum"
#   Gemini     "The input token count (1100000) exceeds the maximum number of
#              tokens allowed (1048576)."
#   Moonshot   "Your request exceeded model token limit: 262144"
#   xAI        "This model's maximum prompt length is 131072 but the request
#              contains 140000 tokens."
# The prose is spelled with a space on purpose: the snake_case parameter name
# appears in unrelated 400s ("Unrecognized request argument supplied:
# context_length"), so only OpenAI's full error code is matched in that form.
_CONTEXT_WINDOW_REFUSAL_RE = re.compile(
    r"context length|context window|context_length_exceeded"
    r"|maximum (?:model|prompt) length|prompt is too long"
    r"|input token count\b.{0,40}\bexceeds|model token limit",
    re.IGNORECASE,
)


def exceeds_context_window(exc: BaseException) -> bool:
    """Return whether ``exc`` is an upstream refusing a prompt too long for its window.

    Of all the request-describing failures this is the one a second route can
    be predicted to repeat. Most 400s are the answering server's own verdict --
    one SGLang build rejects a tool schema another accepts -- so trying the next
    route stays worthwhile. Whether a prompt fits is a matter of its length and
    the route's window, and every route's window is in its config.

    Public because any router that walks candidates after a failure needs the
    same answer. The text is read from ``error_body``, where ``serving.http``
    keeps a failed response's body, and from the message, where an in-band
    stream error frame carries it.
    """
    if not _describes_request(exc):
        return False
    body = getattr(exc, "error_body", None)
    texts = (body, str(exc)) if isinstance(body, str) else (str(exc),)
    return any(_CONTEXT_WINDOW_REFUSAL_RE.search(text) for text in texts)


def _configured_context_window(adapter: BaseAdapter) -> int | None:
    """Return the context window ``adapter``'s route is configured with, if usable."""
    window = getattr(adapter.config, "context_length", None)
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        return None
    return window


def _widest_refused_window(
    refused_window: int | None, adapter: BaseAdapter, exc: BaseException
) -> int | None:
    """Fold one failed attempt into the widest configured window that refused the prompt."""
    if not exceeds_context_window(exc):
        return refused_window
    window = _configured_context_window(adapter)
    if window is None:
        return refused_window
    return window if refused_window is None else max(refused_window, window)


def _window_cannot_fit(adapter: BaseAdapter, refused_window: int | None) -> bool:
    """Return whether ``adapter``'s window is no wider than one that refused the prompt.

    False when either window is unknown. The rule behind it is
    ``_skips_for_context_window``'s; this is the same test without its log line,
    for a caller asking about a route it is not about to pass over.
    """
    if refused_window is None:
        return False
    window = _configured_context_window(adapter)
    return window is not None and window <= refused_window


def _serves_caller(adapter: BaseAdapter, *, caller_role: str | None = None) -> bool:
    """Return whether ``adapter`` holds a key the current caller may spend right now.

    Asked of the adapter itself (``has_capacity_for_role``), with the caller's
    role from ``RoutingRequestOptions.caller_role`` (absent for an unrestricted
    internal caller), so the answer is the one ``KeyPool.acquire`` will give: a
    key reserved above the caller's tier does not count, and neither does one in
    cooldown. An adapter without the method reserves nothing.
    """
    has_capacity = getattr(adapter, "has_capacity_for_role", None)
    if not callable(has_capacity):
        return True
    return bool(has_capacity(caller_role if isinstance(caller_role, str) and caller_role else None))


def _skips_for_context_window(
    model_id: str, adapter: BaseAdapter, refused_window: int | None
) -> bool:
    """Return whether fallback should pass over ``adapter`` because the prompt cannot fit it.

    ``refused_window`` is the widest configured window among the routes that have
    already refused this prompt as too long. A route whose window is no wider
    would refuse it too, but only after receiving and tokenizing the whole
    prompt: on a long-context model that is hundreds of thousands of tokens and
    seconds of upstream work per attempt, repeated for every route and every
    client retry. A wider route may still fit the prompt and is tried. When
    either window is unknown nothing is skipped, as before this rule existed.
    A skipped route was never contacted, so it gets no health sample and no
    ``failed_attempts`` entry.
    """
    if not _window_cannot_fit(adapter, refused_window):
        return False
    window = _configured_context_window(adapter)
    endpoint_id = endpoint_id_for_adapter(adapter)
    logger.info(
        "Skipping fallback %s for %s: its %d-token context window is no wider "
        "than the %d-token window that refused the prompt",
        endpoint_id,
        model_id,
        window,
        refused_window,
        extra={
            "event": "context_window_fallback_skipped",
            "model_id": model_id,
            "endpoint_id": endpoint_id,
            "context_length": window,
            "refused_context_length": refused_window,
        },
    )
    return True


# How many routes may refuse one request as malformed before fallback stops.
#
# A refusal of the payload (``_REQUEST_REFUSAL_STATUSES``) is usually the
# answering server's own verdict -- one SGLang build rejects a tool schema
# another accepts -- which is why the walk goes on after the first one. Once a
# second route has refused the same request, the rest are very likely to refuse
# it too, and walking on sent every malformed request to every weighted route: a
# fallback weighted at 1%, a canary, another gateway, each received all of the
# model's malformed traffic, and paid a full upload and tokenization for each.
# Two independent verdicts end the walk, and the request is reported with the
# error ``_select_surfaced_error`` picks, as before.
#
# A context-window refusal does not count: ``_skips_for_context_window`` already
# passes over every route whose window could not fit the prompt, and keeps the
# wider ones, which can.
_REQUEST_REFUSAL_LIMIT = 2

# The request-describing statuses that count toward that bound: a verdict on the
# payload itself. A 404 and a 413 stay request-describing for the error the
# caller is told about (``_select_surfaced_error``), but are usually about the
# route that answered: a 404 names a model that server does not serve -- an
# on-demand deployment not loaded, a ``provider_model_id`` set wrong for that
# route -- and a 413 is often one route's proxy body limit. Counted, two such
# routes ended the walk before a healthy one was tried, and as 4xx answers they
# are never charged to the breaker either, so nothing steered requests off them.
_REQUEST_REFUSAL_STATUSES = frozenset({400, 422})


def counts_as_request_refusal(exc: BaseException) -> bool:
    """Return whether ``exc`` refuses the request as malformed, its length aside.

    Public for a caller that counts refusals toward the same bound itself
    (:func:`refusals_reach_limit`).
    """
    return _http_status_of(exc) in _REQUEST_REFUSAL_STATUSES and not exceeds_context_window(exc)


# RouteWise reads it by its earlier name.
_counts_as_request_refusal = counts_as_request_refusal


def request_refusals_end_fallback(
    model_id: str, failures: Sequence[tuple[str | None, BaseException]]
) -> bool:
    """Return whether enough routes refused the request as malformed to stop trying others.

    ``failures`` pairs each failed attempt's endpoint id with its error, in
    dispatch order. Logs ``request_refusal_fallback_stopped`` when it returns
    True. Public because every router that walks candidates after a failure
    needs the same bound; see ``_REQUEST_REFUSAL_LIMIT`` for the policy.
    """
    return refusals_reach_limit(
        model_id,
        [endpoint_id for endpoint_id, error in failures if counts_as_request_refusal(error)],
    )


def refusals_reach_limit(model_id: str, refused: Sequence[str | None]) -> bool:
    """Return whether this many routes refusing the request as malformed ends the walk.

    ``refused`` names each route that refused it, once per attempt. The bound of
    :func:`request_refusals_end_fallback`, for a caller that counted the
    refusals itself -- across the walks of several pools, say
    (``DispatchWalk.refused``). Logs ``request_refusal_fallback_stopped`` when it
    returns True.
    """
    if len(refused) < _REQUEST_REFUSAL_LIMIT:
        return False
    logger.info(
        "Stopping fallback for %s: %d routes refused the request as malformed",
        model_id,
        len(refused),
        extra={
            "event": "request_refusal_fallback_stopped",
            "model_id": model_id,
            "endpoint_ids": refused,
        },
    )
    return True


def _stops_after_request_refusals(model_id: str, attempts: Sequence[_RouteAttempt]) -> bool:
    """Return whether FixedRouter's fallback walk ends after ``attempts``."""
    return request_refusals_end_fallback(
        model_id,
        [(endpoint_id_for_adapter(attempt.adapter), attempt.error) for attempt in attempts],
    )


# How many more routes one request may try once an endpoint has failed on it.
#
# A 5xx, or a connection dropped once open, after the request had left the
# gateway (``_failed_on_request``) is what an engine that crashed, ran out of
# memory or restarted on the request looks like -- and a request that does that
# to one engine will do it to the next. Walked on without a bound, such a
# request was replayed on every route of its model and charged to every
# breaker: three of them opened every circuit for a cooldown, and every other
# caller of the model got a 503. Two more routes still cover the ordinary
# failover -- one route down and another healthy, or two down and a third
# healthy -- while bounding how many engines one request reaches. Each such
# failure after the first is also kept off its breaker (``_charges_breaker``).
_ROUTES_AFTER_ENDPOINT_FAULT = 2


def _failed_on_request(attempt: _RouteAttempt) -> bool:
    """Return whether ``attempt`` failed at an endpoint its request had reached."""
    return attempt.sent and failed_handling_request(attempt.error)


def _charges_breaker(earlier: Sequence[_RouteAttempt], attempt: _RouteAttempt) -> bool:
    """Return whether a failed attempt is charged to its endpoint's breaker.

    A request charges at most one breaker for failing on the endpoints it
    reached: once one endpoint has failed on it, the next one failing the same
    way is likely the request, not the endpoint, and charging each let a few
    such requests open every circuit of a model. Every other failure is charged
    as before, so a route that is simply down still opens its own circuit.
    """
    return not (_failed_on_request(attempt) and any(_failed_on_request(a) for a in earlier))


def _stops_after_endpoint_fault(model_id: str, attempts: Sequence[_RouteAttempt]) -> bool:
    """Return whether the walk ends: enough routes tried since an endpoint failed on the request.

    Logs ``endpoint_fault_fallback_stopped`` when it returns True. See
    ``_ROUTES_AFTER_ENDPOINT_FAULT`` for the policy.
    """
    first = next((i for i, attempt in enumerate(attempts) if _failed_on_request(attempt)), None)
    if first is None or len(attempts) - first - 1 < _ROUTES_AFTER_ENDPOINT_FAULT:
        return False
    logger.info(
        "Stopping fallback for %s: %d routes tried after an endpoint failed on the request",
        model_id,
        len(attempts) - first - 1,
        extra={
            "event": "endpoint_fault_fallback_stopped",
            "model_id": model_id,
            "endpoint_ids": [endpoint_id_for_adapter(attempt.adapter) for attempt in attempts],
            "fault_endpoint_id": endpoint_id_for_adapter(attempts[first].adapter),
        },
    )
    return True


class _PrimaryOffload(NamedTuple):
    """How one request's primary attempt relates to its model's offload route.

    Attributes:
        reason: ``_routing["offload"]`` for a primary that *is* the offload route.
        deadline: The outbound-queue deadline for a primary that could still be
            offloaded, as ``attempt_context``'s ``queue_deadline`` carries it.
        policy: The model's offload policy for a primary this router may still
            offload. With ``deadline`` set too, the primary's stream gets its
            first-token wait from it (``routing.engine_wait``).
    """

    reason: str | None = None
    deadline: float | None = None
    policy: OffloadPolicy | None = None


# ============================================================================
# FixedRouter
# ============================================================================


def adapter_supports_modalities(adapter: BaseAdapter, required: frozenset[str] | None) -> bool:
    """Return True if the adapter's route accepts every required input modality.

    ``required`` is the set of non-text modalities a request needs (e.g.
    ``{"image"}``). Each route inherits the model-level ``input_modalities``
    unless a route-level override narrows it, so this lets the router skip a
    fallback that cannot accept the media even when the model as a whole
    advertises that modality.
    """
    if not required:
        return True
    supported = set(getattr(adapter.config, "input_modalities", None) or ["text"])
    return required <= supported


def adapter_in_endpoint_scope(adapter: BaseAdapter, scope: frozenset[str] | None) -> bool:
    """Return whether ``adapter`` is inside an explicit endpoint/provider set.

    ``None`` means "no scope declared" and admits everything. An empty set
    admits nothing, which is the right reading for a backend that was told it
    owns no endpoint here.
    """
    return scope is None or matches_endpoint_scope(adapter, scope)


def _schedules_by_priority(adapter: BaseAdapter) -> bool:
    """Return whether ``adapter`` sends the scheduling priority this router publishes.

    Only a route declared to run sglang priority scheduling
    (``ModelConfig.priority_scheduling``) puts it on the upstream request
    (``OpenAICompatAdapter._apply_upstream_priority``). For any other endpoint
    the priority, and the prompt anchor that exists only to compute it, are work
    nobody reads.
    """
    return bool(getattr(getattr(adapter, "config", None), "priority_scheduling", False))


class _PromptAnchor:
    """One request's prompt anchor, computed the first time an attempt needs it.

    The anchor is stored with the prefix hint so that a later turn can prove it
    contains this prompt, and the only reader of that proof is the priority of
    a dispatch to the same endpoint (``FixedRouter._dispatch_priority``). It
    costs a pass over the whole prompt -- about 10 ms for a 3 MB history -- so a
    request whose attempts reach no priority-scheduling endpoint never computes
    it, and its hints carry none: the strict check then refuses to discount
    against them, the direction that forgoes a discount rather than grants one.
    """

    __slots__ = ("_anchor", "_computed", "_messages")

    def __init__(self, messages: Sequence[dict[str, Any]] | None) -> None:
        self._messages = messages
        self._anchor: tuple[int, str] | None = None
        self._computed = False

    def for_endpoint(self, adapter: BaseAdapter) -> tuple[int, str] | None:
        """Return the anchor to store with a lease on ``adapter``'s endpoint, or None.

        Never raises: it runs where the caller holds a dispatch claim and a
        prefill lease that only its ``try`` returns. A prompt that cannot be
        anchored is stored without one, which forgoes the discount.
        """
        if not _schedules_by_priority(adapter):
            return None
        if not self._computed:
            self._computed = True
            try:
                self._anchor = prompt_anchor(self._messages)
            except Exception:
                logger.warning("prompt anchor failed; storing the hint without one", exc_info=True)
        return self._anchor


class _DispatchReport:
    """What the serving layer reports about one attempt's request, for this router.

    Pushed via ``attempt_context`` as ``dispatch_watch`` around every attempt, streaming
    or not. ``serving.adapters.dispatch_watch`` reports when the request waits in
    the gateway (``on_queued``: a remote-media fetch, an outbound slot), when it
    leaves it (``on_sent``) and when the upstream starts answering
    (``on_first_token``). Each report is passed on to the attempt's first-token
    watch (``routing.engine_wait``), when it has one.

    The attempt's prefill lease counts against other callers' affinity ceiling
    only while its request is out of the gateway
    (``PrefillLoadTracker.mark_dispatched``). Counted from selection, a request
    held here up to half a minute moved every caller pinned to its endpoint onto
    a cold one, without ever reaching the engine.

    ``sent`` is whether the request was out of the gateway when the report last
    heard. ``watch`` is the attempt's first-token watch, or None.
    """

    __slots__ = ("_lease", "_tracker", "sent", "watch")

    def __init__(self, tracker: PrefillLoadTracker, watch: FirstTokenWatch | None = None) -> None:
        self._tracker = tracker
        self.watch = watch
        self._lease: PrefillLease | None = None
        self.sent = False

    def attach(self, lease: PrefillLease | None) -> None:
        """Report on ``lease`` from now on, as dispatched if the request already left."""
        self._lease = lease
        if self.sent:
            self._tracker.mark_dispatched(lease)

    def on_queued(self) -> None:
        """The request waits in the gateway: its lease stops counting against others."""
        self.sent = False
        self._tracker.mark_dispatched(self._lease, dispatched=False)
        if self.watch is not None:
            self.watch.on_queued()

    def on_sent(self) -> None:
        """The request has left the gateway: its lease counts against others."""
        self.sent = True
        self._tracker.mark_dispatched(self._lease)
        if self.watch is not None:
            self.watch.on_sent()

    def on_first_token(self) -> None:
        """The upstream has started answering; only a first-token watch cares."""
        if self.watch is not None:
            self.watch.on_first_token()


class FixedRouter:
    """Weighted random routing with automatic fallback.

    Drop-in replacement for FixedRouter. Selects adapters via weighted
    random selection and tries remaining adapters on failure.

    Args:
        params: Optional Pydantic ``FixedParams`` (passed by the strategy
            registry).  ``None`` keeps existing call-site behavior.
            ``params.local_fraction`` is currently informational; the existing
            weighted-random selection over ``routes`` is unchanged.
    """

    def __init__(
        self,
        params: Any = None,
        weight_override_resolver: Any | None = None,
        disabled_provider_resolver: Any | None = None,
        health_registry: EndpointHealthRegistry | None = None,
        offload_policy_resolver: Any | None = None,
        route_state_resolver: Any | None = None,
        *,
        dispatch_gate: Any | None = None,
        prefill_load: PrefillLoadTracker | None = None,
        affinity_owner: FixedRouter | None = None,
    ) -> None:
        self._health_registry = (
            health_registry if health_registry is not None else EndpointHealthRegistry()
        )
        self._dispatch_gate = dispatch_gate
        self._lock = threading.RLock()
        self._affinity_owner: FixedRouter = affinity_owner if affinity_owner is not None else self
        self._affinity: OrderedDict[tuple[str, str], _Affinity] = OrderedDict()
        # Renewed pins capped by AFFINITY_MAX_AGE_SECONDS expire ahead of
        # younger entries in LRU order; track them in a min-heap so they are
        # reclaimed in O(log K) before capacity eviction touches any live pin.
        self._early_affinity_expiries: list[tuple[float, tuple[str, str]]] = []
        self._early_affinity_tracked: dict[tuple[str, str], float] = {}
        self._last_affinity_sweep: float | None = None
        self.routes: dict[str, RouteConfig] = {}
        # Embedding models never enter ``routes`` (the weighted selection
        # table): /v1/embeddings dispatches to their adapter directly. This
        # holds their access gate (required_role / admin_only) so the
        # model-level declaration is not dead config on that surface.
        self.embedding_routes: dict[str, RouteConfig] = {}
        # Keep the validated params accessible for future use (e.g. honoring
        # local_fraction in adapter selection).  Today FixedRouter ignores it
        # because per-route weights already encode local-vs-remote balance.
        self.params = params
        self.weight_override_resolver = weight_override_resolver
        # Admin kill switch: adapters whose provider is disabled are forced to
        # weight 0 so the existing ``weight > 0`` gates in selection and every
        # fallback loop skip them without any per-call-site change.
        self.disabled_provider_resolver = disabled_provider_resolver
        # Per-route admin disable (``serving.config.route_states``), applied the
        # same way: a disabled route gets weight 0 and every gate skips it.
        self.route_state_resolver = route_state_resolver
        # Per-model queue-offload routes (``routing.offload.OffloadPolicySource``).
        # None means no model has one, and every path below behaves as it did
        # before offload existed.
        self.offload_policy_resolver = offload_policy_resolver
        # In-flight prefill per endpoint. Weighted-random balances request
        # counts, which lets one mega-prefill monopolize a replica while its
        # siblings idle; this is the signal that lets selection see that.
        self._prefill_load = prefill_load if prefill_load is not None else PrefillLoadTracker()
        # Divergence set last announced by ``log_route_weight_divergence``.
        # None (not an empty set) means "never reported", which is what lets a
        # gateway with no overrides boot silently.
        self._logged_weight_divergence: frozenset[tuple[Any, ...]] | None = None

    @property
    def dispatch_gate(self) -> Any | None:
        """Return the outbound security dispatch gate, if attached."""
        return self._dispatch_gate

    @dispatch_gate.setter
    def dispatch_gate(self, value: Any | None) -> None:
        self._dispatch_gate = value

    @property
    def prefill_load(self) -> PrefillLoadTracker:
        """Return the per-endpoint in-flight prefill tracker."""
        return self._prefill_load

    @property
    def endpoint_health_registry(self) -> EndpointHealthRegistry:
        """Return the process-scoped endpoint-health collaborator."""
        return self._health_registry

    @staticmethod
    def _resolve_pin_provider(
        routing_options: RoutingRequestOptions | None,
        params: dict[str, Any],
    ) -> str | None:
        """Resolve the explicit pin without forwarding router controls upstream."""
        if "pin_provider" in params:
            # A router control in the upstream parameters would be sent to the
            # provider; the pin travels in routing_options only.
            raise TypeError("pin_provider belongs in routing_options")
        return routing_options.pin_provider if routing_options is not None else None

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
        charge: bool = True,
        caller_id: str | None = None,
        caller_label: str | None = None,
    ) -> None:
        # An endpoint failing with a 5xx or with no answer at all may have lost
        # its prefix cache (restart, OOM, a container replaced under the same
        # id), so the hints describing it stop being evidence. See
        # PrefillLoadTracker.forget_endpoint. Every other failure leaves them:
        # an endpoint that answered a 4xx is up with its cache intact, and so is
        # one this request never reached (a key-pool refusal) or left waiting
        # -- in this gateway's own outbound queue, or at an engine that had not
        # started it. Forgetting on those let one caller's malformed request
        # wipe every caller's hints for the endpoint, and with an offload route
        # would blind prefill-aware selection exactly when the endpoint is
        # busiest.
        if failure_may_lose_prefix_cache(exc):
            self._prefill_load.forget_endpoint(endpoint_id)
        if not charge:
            # The request's earlier attempt was charged for failing the same
            # way (``_charges_breaker``); the hints above are still forgotten,
            # since this endpoint may have restarted all the same.
            logger.info(
                "repeat_fault_skip_breaker",
                extra={
                    "event": "repeat_fault_skip_breaker",
                    "endpoint_id": endpoint_id,
                    "reason": reason,
                    "detail": detail,
                },
            )
            return
        self._health_registry.record_failure(
            endpoint_id,
            reason=reason,
            detail=detail,
            exc=exc,
            caller_id=caller_id,
            caller_label=caller_label,
        )

    _EARLY_EXPIRY_COMPACT_MIN: int = 1024

    def _compact_early_expiries_locked(self) -> None:
        """Rebuild the early-expiry heap once stale entries outnumber live ones."""
        if not self._early_affinity_tracked:
            self._early_affinity_expiries.clear()
            return
        if len(self._early_affinity_expiries) > max(
            2 * len(self._early_affinity_tracked), self._EARLY_EXPIRY_COMPACT_MIN
        ):
            self._early_affinity_expiries = [
                (exp_at, key) for key, exp_at in self._early_affinity_tracked.items()
            ]
            heapq.heapify(self._early_affinity_expiries)

    def _track_early_expiry_locked(
        self,
        key: tuple[str, str],
        expires_at: float,
        now: float,
    ) -> None:
        """Index any pin expiring ahead of the sliding ``AFFINITY_TTL_SECONDS`` window.

        Both newly created pins (e.g. after lowering ``AFFINITY_MAX_AGE_SECONDS``
        at runtime) and renewed pins approaching their max-age cap go through
        this path so they are reclaimed before capacity eviction drops a live pin.
        """
        if expires_at < now + AFFINITY_TTL_SECONDS:
            if self._early_affinity_tracked.get(key) != expires_at:
                self._early_affinity_tracked[key] = expires_at
                heapq.heappush(self._early_affinity_expiries, (expires_at, key))
                self._compact_early_expiries_locked()
        else:
            self._untrack_early_expiry_locked(key)

    def _untrack_early_expiry_locked(self, key: tuple[str, str]) -> None:
        """Remove *key* from the live early-expiry index and compact if needed."""
        if self._early_affinity_tracked.pop(key, None) is not None:
            self._compact_early_expiries_locked()

    def _drop_affinity(
        self,
        model_id: str,
        endpoint_id: str,
        *,
        affinity_key: str | None = None,
    ) -> None:
        """Drop the current request's pin for ``model_id`` if it names ``endpoint_id``.

        ``endpoint_id`` is the endpoint that failed. A pin on another one was
        passed over for backlog and is kept, as its endpoint did not fail.
        No-op if ``affinity_key`` is missing or no entry exists.
        """
        if not affinity_key:
            return
        owner = self._affinity_owner
        with owner._lock:
            key = (affinity_key, model_id)
            entry = owner._affinity.get(key)
            if entry is None or entry.endpoint_id != endpoint_id:
                return
            del owner._affinity[key]
            owner._untrack_early_expiry_locked(key)

    def _maybe_sweep_affinity_locked(self, now: float) -> None:
        """Drop expired affinity entries. Caller must hold self._lock.

        Normal sliding-TTL pins expire in LRU order because every hit renews
        ``expires_at`` and moves the pin to the tail, so peeling expired
        entries from the head is O(1) amortized. Pins capped by
        ``AFFINITY_MAX_AGE_SECONDS`` (created after a hot-reload or renewed
        near max age) can expire earlier than older pins ahead of them; those
        are indexed in ``_early_affinity_expiries`` so they are reclaimed in
        O(log K) before capacity eviction ever drops a live pin. A periodic
        full scan (at most once per ``AFFINITY_SWEEP_INTERVAL_SECONDS`` above
        ``AFFINITY_SWEEP_THRESHOLD``) handles any direct table mutations.
        """
        untracked = False
        while self._affinity:
            head_key, oldest = next(iter(self._affinity.items()))
            if oldest.expires_at > now:
                break
            self._affinity.popitem(last=False)
            if self._early_affinity_tracked.pop(head_key, None) is not None:
                untracked = True
        while self._early_affinity_expiries and self._early_affinity_expiries[0][0] <= now:
            exp_at, exp_key = heapq.heappop(self._early_affinity_expiries)
            if self._early_affinity_tracked.get(exp_key) == exp_at:
                self._early_affinity_tracked.pop(exp_key, None)
                untracked = True
            current = self._affinity.get(exp_key)
            if current is not None and current.expires_at <= now:
                del self._affinity[exp_key]
        if untracked:
            self._compact_early_expiries_locked()
        if len(self._affinity) <= AFFINITY_SWEEP_THRESHOLD:
            return
        if (
            self._last_affinity_sweep is not None
            and 0.0 <= now - self._last_affinity_sweep < AFFINITY_SWEEP_INTERVAL_SECONDS
        ):
            return
        self._last_affinity_sweep = now
        expired = [k for k, a in self._affinity.items() if a.expires_at <= now]
        if expired:
            for k in expired:
                del self._affinity[k]
                self._early_affinity_tracked.pop(k, None)
            self._compact_early_expiries_locked()

    # -- queue-wait offload (see routing.offload) ---------------------------

    def _offload_target(
        self,
        model_id: str,
        route: RouteConfig,
        adapters: Sequence[tuple[BaseAdapter, float]],
    ) -> tuple[BaseAdapter, OffloadPolicy] | None:
        """Return the model's offload adapter and policy, if ``adapters`` holds it.

        ``adapters`` is the range the caller is choosing from, already narrowed
        to the dispatch scope and the request's modalities, so an offload route
        outside it is simply unavailable to this request. So is one whose
        effective weight is zero: a weight override of 0 and the provider kill
        switch both mean "send nothing here", and an offload is still sending.
        """
        source = self.offload_policy_resolver
        if source is None:
            return None
        try:
            policy = source.get_offload_policy(route.canonical_model_id or model_id)
        except Exception:
            # Offload refines ordinary routing; a broken policy source must not
            # turn into a failed request, for the same reason the prefill-aware
            # draw in ``_weighted_draw`` degrades instead of raising.
            logger.error(
                f"Offload policy lookup failed for model {model_id}; routing without it",
                exc_info=True,
            )
            return None
        if policy is None:
            return None
        for adapter, weight in adapters:
            if weight > 0 and route_id_for_adapter(adapter) == policy.route_id:
                return adapter, policy
        return None

    def _dispatch_range(
        self,
        model_id: str,
        route: RouteConfig,
        *,
        endpoint_scope: frozenset[str] | None,
        required_modalities: frozenset[str] | None,
        batch: bool = False,
    ) -> list[tuple[BaseAdapter, float]]:
        """Return the effective adapters one request may dispatch to, in route order.

        The dispatch scope bounds fallback as well as selection: a backend that
        owns one execution domain must not walk out of it when its preferred
        attempt fails. Selection narrows its own list; the fallback loop and the
        offload lookup read the raw route, so they need the same gate, and the
        same modality filter that keeps media off a route that cannot take it.
        ``batch`` is the request's ``RoutingRequestOptions.batch``.
        """
        return [
            (adapter, weight)
            for adapter, weight in self._get_effective_adapters(model_id, route, batch=batch)
            if adapter_in_endpoint_scope(adapter, endpoint_scope)
            and adapter_supports_modalities(adapter, required_modalities)
        ]

    def _request_offload_target(
        self,
        model_id: str,
        *,
        pin_provider: str | None,
        endpoint_scope: frozenset[str] | None,
        required_modalities: frozenset[str] | None,
        prefill_tokens: int,
        batch: bool = False,
    ) -> tuple[BaseAdapter, OffloadPolicy] | None:
        """Return the offload target visible to one request's dispatch range.

        A pinned request has no offload: the caller named one endpoint and a
        silent switch would be the same misleading result a fallback would be.
        Nor does a prompt over the route's max input (``OffloadPolicy.takes_input``).
        """
        if pin_provider or self.offload_policy_resolver is None:
            return None
        route = self.routes.get(model_id)
        if route is None:
            return None
        target = self._offload_target(
            model_id,
            route,
            self._dispatch_range(
                model_id,
                route,
                endpoint_scope=endpoint_scope,
                required_modalities=required_modalities,
                batch=batch,
            ),
        )
        if target is None or not target[1].takes_input(prefill_tokens):
            return None
        return target

    def _queue_deadline(
        self,
        offload: BaseAdapter | None,
        policy: OffloadPolicy | None,
        *,
        refused_window: int | None = None,
        caller_role: str | None = None,
    ) -> float | None:
        """Return the outbound-queue deadline for an attempt that could offload.

        ``None`` -- no deadline of its own, so the limiter's acquire timeout
        applies -- unless the request still has an offload route to go to, that
        route holds a key this caller may spend (``_serves_caller``), its
        circuit would admit it, and its context window is wider than
        ``refused_window``, the widest one that has already refused this prompt
        as too long. Leaving a queue only helps when the request has somewhere
        to go; abandoning its place in line for an offload route that would
        refuse it, or that the fallback loop would pass over, just costs the
        wait already spent.
        """
        if offload is None or policy is None:
            return None
        if _window_cannot_fit(offload, refused_window):
            return None
        if not _serves_caller(offload, caller_role=caller_role):
            return None
        if not self._health_registry.allow_request(endpoint_id_for_adapter(offload)):
            return None
        return time.monotonic() + policy.wait_seconds

    def _primary_offload(
        self,
        model_id: str,
        primary: BaseAdapter,
        *,
        pin_provider: str | None,
        allow_fallback: bool,
        endpoint_scope: frozenset[str] | None,
        required_modalities: frozenset[str] | None,
        prefill_tokens: int,
        batch: bool = False,
        caller_role: str | None = None,
    ) -> _PrimaryOffload:
        """Return how a request's primary attempt relates to its offload route.

        ``reason`` is :data:`OFFLOAD_LAST_RESORT` when selection had only the
        offload route left, so the response can say why it served. ``deadline``
        is the queue deadline for a primary that could still be offloaded, and
        ``policy`` the one its stream is watched under. A caller that owns the
        candidate order (``allow_fallback`` off) gets neither: this router will
        not walk on to the offload route on its behalf. Nor does a prompt over
        the route's max input, which can never be offloaded.

        Never raises. It runs between admission and the attempt, where the
        caller holds a dispatch claim and a prefill lease it has not yet
        entered the ``try`` that returns them; an offload lookup is not worth a
        stranded claim, so a failure here routes the request without offload.
        """
        try:
            target = self._request_offload_target(
                model_id,
                pin_provider=pin_provider,
                endpoint_scope=endpoint_scope,
                required_modalities=required_modalities,
                prefill_tokens=prefill_tokens,
                batch=batch,
            )
            if target is None:
                return _PrimaryOffload()
            offload, policy = target
            if offload is primary:
                return _PrimaryOffload(reason=OFFLOAD_LAST_RESORT)
            if not allow_fallback:
                return _PrimaryOffload()
            return _PrimaryOffload(
                deadline=self._queue_deadline(offload, policy, caller_role=caller_role),
                policy=policy,
            )
        except Exception:
            logger.error(
                f"Offload resolution failed for model {model_id}; routing without it",
                exc_info=True,
            )
            return _PrimaryOffload()

    def _fallback_order(
        self,
        model_id: str,
        primary: BaseAdapter,
        *,
        endpoint_scope: frozenset[str] | None,
        required_modalities: frozenset[str] | None,
        prefill_tokens: int,
        batch: bool = False,
    ) -> tuple[FallbackOrder, OffloadPolicy | None]:
        """Return the rest of the route, in the order this request should try it.

        The same candidates the fallback loop has always walked -- every other
        route in declaration order, minus weight-0 routes and routes outside the
        dispatch scope or the request's modalities -- with the offload route, if
        the model has a usable one, placed by :class:`FallbackOrder` instead. A
        prompt over the offload route's max input does not get it at all, not
        even last.
        """
        route = self.routes.get(model_id)
        if route is None:
            # Removed while this request was upstream (an admin deleted the
            # model's last route): nothing to fall back to, so the primary's
            # own error is the one the request ends with.
            return FallbackOrder([], None), None
        candidates = self._dispatch_range(
            model_id,
            route,
            endpoint_scope=endpoint_scope,
            required_modalities=required_modalities,
            batch=batch,
        )
        target = self._offload_target(model_id, route, candidates)
        if target is not None and not target[1].takes_input(prefill_tokens):
            candidates = [entry for entry in candidates if entry[0] is not target[0]]
            target = None
        offload, policy = target if target is not None else (None, None)
        if offload is primary:
            # The primary already was the offload route: it was chosen because
            # nothing else was admissible, and it has now failed like any other.
            offload = None
        ordinary = [adapter for adapter, weight in candidates if adapter != primary and weight > 0]
        return FallbackOrder(ordinary, offload), policy

    @staticmethod
    def _log_offload(
        model_id: str,
        adapter: BaseAdapter,
        reason: str,
        policy: OffloadPolicy | None,
        failed_attempts: Sequence[dict[str, Any]],
    ) -> None:
        """Record that a request is being sent to its model's offload route."""
        logger.info(
            "route_offload",
            extra={
                "event": "route_offload",
                "model_id": model_id,
                "endpoint_id": endpoint_id_for_adapter(adapter),
                "reason": reason,
                "wait_seconds": policy.wait_seconds if policy is not None else None,
                "after_endpoint_id": (
                    failed_attempts[-1].get("endpoint_id") if failed_attempts else None
                ),
            },
        )

    # -- engine waits (see routing.engine_wait) -----------------------------

    @staticmethod
    def _watch_for(
        adapter: BaseAdapter,
        policy: OffloadPolicy | None,
        deadline: float | None,
    ) -> FirstTokenWatch | None:
        """Return the first-token watch for one streaming attempt, or None.

        Only an attempt that could still be offloaded -- the same condition as
        its queue ``deadline`` -- is watched: with nowhere left to go, the
        request waits as long as the engine needs. The watch is this attempt's
        alone, and nothing it sees outlives the attempt: the next request to the
        same endpoint gets a watch, and a wait, of its own.
        """
        if policy is None or deadline is None:
            return None
        return FirstTokenWatch(endpoint_id_for_adapter(adapter), wait_seconds=policy.wait_seconds)

    def _engine_queue_limit(self, model_id: str) -> int | None:
        """Return the engine queue limit the model's stored offload policy sets, or None.

        Read from the policy itself, not from whether this request could be
        offloaded. A pinned request, one whose caller owns the candidate order,
        one whose primary is the offload route and one too long to offload still
        reach the model's engines, and an engine's line only holds its limit if
        it counts every stream it is sent. Never raises, like
        ``_primary_offload``: it runs where a stranded claim would cost more
        than a missing hold.
        """
        try:
            source = self.offload_policy_resolver
            route = self.routes.get(model_id)
            if source is None or route is None:
                return None
            policy = source.get_offload_policy(route.canonical_model_id or model_id)
            return policy.engine_queue_limit if policy is not None else None
        except Exception:
            logger.error(
                f"Engine queue limit lookup failed for model {model_id}; routing without it",
                exc_info=True,
            )
            return None

    @staticmethod
    def _hold_for(engine_queue_limit: int | None) -> EngineHold | None:
        """Return one streaming attempt's place in line for a local engine, or None.

        Every streaming attempt of a model whose offload policy sets an engine
        queue limit gets one, whether or not it could be offloaded itself: one
        that could not still waits behind the requests that came first. The
        limiter applies it only to a local engine (``upstream_limiter``), and
        the place is this attempt's alone, like its watch.
        """
        if engine_queue_limit is None:
            return None
        return EngineHold(engine_queue_limit)

    @staticmethod
    async def _await_first_token(stream: AsyncIterator[Any], watch: FirstTokenWatch) -> list[Any]:
        """Return what an attempt streams up to and including its first token.

        Everything before the first token -- a role-only delta, an empty
        keep-alive -- is held back rather than yielded. Once a chunk reaches the
        client the stream is committed to this attempt and can no longer move to
        the offload route; the held chunks go out with the first token instead.
        A stream that ends before any token is returned whole.

        The deadline ends early when the adapter reports the upstream's first
        output (``FirstTokenWatch.on_first_token``): output it holds back, such
        as a tool call it buffers whole, is the engine answering, and the wait
        for it to reach this loop has no deadline.

        What is held is bounded, as the hedge race's buffer is
        (``routing.streaming.PRE_CONTENT_BUFFER_MAX_BYTES``). Once the chunks
        held reach that many bytes this stops holding and returns them, without
        a first token: they go out, which commits the stream to this attempt,
        and the wait ends -- an upstream that has streamed that much is
        answering, and the caller records the first token when it comes.

        Raises:
            EngineWaitExpired: The watch's deadline passed first. The attempt's
                stream has been unwound by then, which closes its connection and
                aborts the request at the engine.
        """
        held: list[Any] = []
        held_bytes = 0
        try:
            async with watch.deadline() as deadline:
                watch.arm(deadline)
                while True:
                    try:
                        chunk = await stream.__anext__()
                    except StopAsyncIteration:
                        break
                    held.append(chunk)
                    if has_non_empty_content(chunk):
                        break
                    held_bytes += chunk_buffer_size(chunk)
                    if held_bytes >= PRE_CONTENT_BUFFER_MAX_BYTES:
                        logger.warning(
                            "first_token_hold_cap_reached",
                            extra={
                                "event": "first_token_hold_cap_reached",
                                "endpoint_id": watch.endpoint_id,
                                "held_bytes": held_bytes,
                                "limit_bytes": PRE_CONTENT_BUFFER_MAX_BYTES,
                            },
                        )
                        break
        except TimeoutError:
            # Only the watch's own deadline becomes an offload: a TimeoutError the
            # adapter raised is that attempt's failure, and a client hanging up as
            # the deadline passes stays a cancellation, never an offload request
            # nobody reads.
            if not watch.expired():
                raise
            raise EngineWaitExpired(watch.endpoint_id, watch.wait_seconds) from None
        finally:
            watch.stop()
        return held

    def get_provider_status(self) -> dict[str, dict[str, Any]]:
        """Return a snapshot of provider availability, circuit state and exclusions.

        The exclusion half is merged in -- and endpoints that appear *only* as
        excluded are added to the map -- because a zero-weighted route is never
        dispatched to, so it never reaches the health registry at all. Without
        it a model down to its last live route reads here exactly like a model
        that only ever had one: the health snapshot can only describe endpoints
        traffic has already been sent to.
        """
        status = self._health_registry.snapshot()
        for fact in self.get_route_exclusions():
            entry = status.setdefault(fact["endpoint_id"], {})
            models = entry.setdefault("excluded_from_models", [])
            if fact["model_id"] not in models:
                models.append(fact["model_id"])
            reasons = entry.setdefault("exclusion_reasons", [])
            for reason in fact["reasons"]:
                if reason not in reasons:
                    reasons.append(reason)
        for entry in status.values():
            # One endpoint can be excluded from several models for several
            # reasons; sort so the payload is stable across calls (and so tests
            # do not depend on dict iteration order).
            if "excluded_from_models" in entry:
                entry["excluded_from_models"].sort()
                entry["exclusion_reasons"].sort()
        return status

    def describe_route_weights(self) -> list[dict[str, Any]]:
        """Explain every published route's effective weight and what changed it.

        One entry per (model, endpoint) pair, carrying the weight the model
        registry asked for, the weight routing actually uses, and the mechanism
        behind any difference. Both weights are reported as **shares of the
        model's route table** -- each side normalized over that model's routes --
        because the two are kept on different scales internally (registration
        weights before normalization, selection weights after), and a report that
        mixed the scales would flag every multi-route model as diverged.

        This *mirrors* ``_get_effective_adapters`` instead of calling it, since
        it also reports which of the runtime mechanisms set each weight.
        ``test_describe_route_weights_agrees_with_selection`` pins the mirror
        against drift.
        """
        disabled_resolver = self.disabled_provider_resolver
        route_states = self.route_state_resolver
        facts: list[dict[str, Any]] = []
        for model_id, route in self._published_routes_snapshot():
            overrides = self._weight_override_snapshot(model_id)
            # What the model registry asked for, before anything at runtime.
            registered = route.raw_adapters or [
                (adapter, weight, endpoint_id_for_adapter(adapter))
                for adapter, weight in route.adapters
            ]
            # Where selection starts from, mirroring ``_get_effective_adapters``:
            # the pre-normalization registration weights when a readable override
            # resolver can rewrite them, otherwise the live normalized list --
            # which is also the one ``RoutingManager.apply()`` mutates in place.
            if overrides is None or not route.raw_adapters:
                baseline = [
                    (adapter, weight, endpoint_id_for_adapter(adapter))
                    for adapter, weight in route.adapters
                ]
                overrides = {}
            else:
                baseline = list(route.raw_adapters)
            # Keyed by adapter, not by position: ``RoutingManager.apply()``
            # rebuilds ``route.adapters`` covered-first, so it can reorder the
            # list relative to ``raw_adapters``.
            registered_shares = _weight_shares([weight for _, weight, _ in registered])
            registered_share = {
                adapter: share
                for (adapter, _weight, _endpoint_id), share in zip(
                    registered, registered_shares, strict=False
                )
            }
            baseline_share = _weight_shares([weight for _, weight, _ in baseline])
            effective_weights: list[float] = []
            per_route_reasons: list[list[str]] = []
            for index, (adapter, base_weight, endpoint_id) in enumerate(baseline):
                configured = registered_share.get(adapter, 0.0)
                reasons: list[str] = []
                # Attribution is by *mechanism*, never by comparing the route's
                # own configured and effective shares. Zeroing one route raises
                # every sibling's share, and blaming the survivor for the share
                # it inherited is how a report turns one operator action into a
                # line per route.
                if configured <= 0:
                    reasons.append(EXCLUSION_CONFIGURED_ZERO)
                elif _shares_differ(baseline_share[index], configured):
                    # Selection's starting weights are not the registry's, and
                    # no runtime override has been applied yet: what rewrote
                    # them is RoutingManager applying ROUTING_POLICY's local/remote
                    # split. Unreachable with a weight resolver attached, where
                    # selection reads the registration weights and the manager's
                    # pass is inert.
                    reasons.append(EXCLUSION_ROUTING_YAML)
                weight = float(base_weight)
                override = overrides.get(endpoint_id)
                if override is not None and float(override) != weight:
                    weight = float(override)
                    reasons.append(EXCLUSION_WEIGHT_OVERRIDE)
                if disabled_resolver is not None and disabled_resolver.is_disabled(
                    adapter.config.provider
                ):
                    weight = 0.0
                    reasons.append(EXCLUSION_PROVIDER_DISABLED)
                if route_states is not None and route_states.is_excluded(
                    model_id, route_id_for_adapter(adapter)
                ):
                    weight = 0.0
                    reasons.append(EXCLUSION_ROUTE_DISABLED)
                if is_lab_route(adapter):
                    weight = 0.0
                    reasons.append(EXCLUSION_BATCH_ONLY)
                effective_weights.append(weight)
                per_route_reasons.append(reasons)
            effective_share = _weight_shares(effective_weights)
            for index, (adapter, _base_weight, endpoint_id) in enumerate(baseline):
                facts.append(
                    {
                        "model_id": model_id,
                        "endpoint_id": endpoint_id,
                        "provider": adapter.config.provider,
                        "base_url": adapter.config.base_url,
                        "configured_weight": registered_share.get(adapter, 0.0),
                        "effective_weight": effective_share[index],
                        "reasons": per_route_reasons[index],
                    }
                )
        return facts

    def get_route_exclusions(self) -> list[dict[str, Any]]:
        """Return the published routes automatic selection can never pick.

        A zero effective weight is skipped both by weighted selection and by
        every fallback loop (``if adapter == primary or weight <= 0``), so these
        routes are configured capacity that does not exist. The cause labels are
        kept separate rather than merged into one "disabled" flag: a
        ``provider_weight_overrides`` row is per (model, endpoint) and is undone
        in the admin console's routing-weights view, a ``disabled_providers``
        row is a provider-wide kill switch undone in the providers view, a
        ``routing_yaml`` split is undone in ``ROUTING_POLICY``, and a weight of
        0 in the model registry is undone in ``MODEL_CATALOG``.
        Different owners, different fixes.
        """
        return [fact for fact in self.describe_route_weights() if fact["effective_weight"] <= 0]

    def log_route_weight_divergence(self) -> None:
        """Log every route whose effective weight differs from its configured one.

        Called once at startup and again after each override / disabled-provider
        reload, so an operator reading the boot log can see the runtime weight
        table rather than having to query the operational store to discover that
        a model with six configured routes has one live one.

        Self-deduplicating on the divergence set: the routing refresh calls this
        every time it applied a change, and a weight that has been zero for 71
        days must not print a line per change.
        """
        # A route the registry itself weights at zero is configuration, not
        # divergence, so it is reported by ``get_route_exclusions`` but never
        # announced here -- the boot log would otherwise carry a permanent line
        # for every deliberately parked route. So is a lab route, which the
        # catalog declares batch-only.
        diverged = [
            fact
            for fact in self.describe_route_weights()
            if set(fact["reasons"]) - {EXCLUSION_CONFIGURED_ZERO, EXCLUSION_BATCH_ONLY}
        ]
        signature = frozenset(
            (
                fact["model_id"],
                fact["endpoint_id"],
                fact["effective_weight"],
                tuple(fact["reasons"]),
            )
            for fact in diverged
        )
        with self._lock:
            previous = self._logged_weight_divergence
            if signature == previous:
                return
            self._logged_weight_divergence = signature
        if not diverged:
            # ``previous`` is None on the first call, so a gateway that boots
            # with no overrides at all stays silent instead of announcing that
            # nothing changed.
            if previous:
                logger.info(
                    "route_weight_divergence_cleared",
                    extra={"event": "route_weight_divergence_cleared"},
                )
            return
        for fact in diverged:
            zeroed = fact["effective_weight"] <= 0
            # A route zeroed at runtime is removed capacity and is what the
            # RCA had to find by hand; a route merely re-weighted is still
            # routable, so it is reported but not as a warning.
            log = logger.warning if zeroed else logger.info
            # The verb says what happened to the weight, never which mechanism
            # did it -- "overridden" is also the name of one of the four causes,
            # so a provider-disabled route announced as "overridden" would send
            # an operator to the wrong admin tab. The cause is in the brackets.
            log(
                "Route %s at runtime: %s via %s is %.4g (config: %.4g) [%s]",
                "zeroed" if zeroed else "re-weighted",
                fact["model_id"],
                fact["endpoint_id"],
                fact["effective_weight"],
                fact["configured_weight"],
                ", ".join(fact["reasons"]) or "unknown",
                extra={
                    "event": "route_weight_zeroed" if zeroed else "route_weight_overridden",
                    "model_id": fact["model_id"],
                    "endpoint_id": fact["endpoint_id"],
                    "provider": fact["provider"],
                    "configured_weight": fact["configured_weight"],
                    "effective_weight": fact["effective_weight"],
                    "reason": ", ".join(fact["reasons"]) or "unknown",
                },
            )

    def _published_routes_snapshot(self) -> list[tuple[str, RouteConfig]]:
        """Return one (canonical model id, route) pair per published route.

        Aliases share a ``RouteConfig`` by reference, so reporting per route key
        would list the same endpoints once per alias.
        """
        with self._lock:
            items = list(self.routes.items())
        seen_canonical_ids: set[str] = set()
        snapshot: list[tuple[str, RouteConfig]] = []
        for route_key, route in items:
            if not route.published:
                continue
            canonical_model_id = route.canonical_model_id or route_key
            if canonical_model_id in seen_canonical_ids:
                continue
            seen_canonical_ids.add(canonical_model_id)
            snapshot.append((canonical_model_id, route))
        return snapshot

    def _weight_override_snapshot(self, model_id: str) -> dict[str, float] | None:
        """Return one model's weight overrides, or ``None`` when no resolver is attached."""
        resolver = self.weight_override_resolver
        if resolver is None:
            return None
        return dict(resolver.get_snapshot_for_model(model_id))

    def record_observation(self, obs: RoutingObservation) -> None:
        """Ignore observations because fixed routing has no online-learning state."""
        return None

    def iter_effective_routes(self) -> tuple[EffectiveRoute, ...]:
        """Return a stable effective-route snapshot built under the route lock."""
        with self._lock:
            return self._effective_routes_locked()

    def effective_route_for_model(self, model_id: str) -> EffectiveRoute | None:
        """Return the entry ``iter_effective_routes`` has for ``model_id``, or None.

        Finds the entry as that scan does, not with ``routes[model_id]``: an
        alias two models claim, or a removed canonical key, would name a
        different one. Only this entry's weights are computed.
        """
        with self._lock:
            canonical_model_id = self.canonical_id(model_id)
            for route_key, route in self.routes.items():
                if (
                    route.published
                    and (route.canonical_model_id or route_key) == canonical_model_id
                ):
                    return EffectiveRoute(
                        route_key=route_key,
                        canonical_model_id=canonical_model_id,
                        adapters=tuple(self._get_effective_adapters(route_key, route)),
                    )
        return None

    def snapshot_for_transition(self, model_id: str) -> RouteTableSnapshot:
        """Capture published routes plus one staged canonical model privately."""
        with self._lock:
            routes = self._effective_routes_locked(include_unpublished_model_id=model_id)
            canonical_ids = {
                route_key: route.canonical_model_id or route_key
                for route_key, route in self.routes.items()
                if route.published or (route.canonical_model_id or route_key) == model_id
            }
        return RouteTableSnapshot(routes, canonical_ids)

    def _effective_routes_locked(
        self,
        *,
        include_unpublished_model_id: str | None = None,
    ) -> tuple[EffectiveRoute, ...]:
        snapshot: list[EffectiveRoute] = []
        seen_canonical_ids: set[str] = set()
        for route_key, route in self.routes.items():
            canonical_model_id = route.canonical_model_id or route_key
            if not route.published and canonical_model_id != include_unpublished_model_id:
                continue
            if canonical_model_id in seen_canonical_ids:
                continue
            seen_canonical_ids.add(canonical_model_id)
            snapshot.append(
                EffectiveRoute(
                    route_key=route_key,
                    canonical_model_id=canonical_model_id,
                    adapters=tuple(self._get_effective_adapters(route_key, route)),
                )
            )
        return tuple(snapshot)

    def canonical_id(self, model_id: str) -> str:
        """Resolve aliases through the route table without exposing mutable routes."""
        with self._lock:
            route = self.routes.get(model_id)
            return route.canonical_model_id if route and route.canonical_model_id else model_id

    def check_dispatch_allowed(self, model_id: str) -> None:
        """Refuse dispatch while a committed model policy cannot be enforced here."""
        route = self.routes.get(model_id)
        if route is not None and route.nimbus_policy_blocked:
            raise AllCircuitsOpenError(f"Waiting for the Nimbus policy for model {model_id}")
        if self._dispatch_gate is not None:
            check_entry = getattr(self._dispatch_gate, "check_model_entry", None)
            if callable(check_entry):
                check_entry(model_id)

    def _eligible_under_dispatch_gate(self, model_id: str, adapter: BaseAdapter) -> bool:
        """Check non-request-specific security gate policies for *adapter*."""
        gate = self._dispatch_gate
        if gate is None:
            return True
        disabled_provs = getattr(gate, "disabled_providers", ())
        if adapter.config.provider in disabled_provs:
            return False
        policy_fn = getattr(gate, "policy_for", None)
        if not callable(policy_fn):
            return True
        policy = policy_fn(model_id)
        if policy is None:
            return True
        if getattr(policy, "retired", False):
            return False
        rid = route_id_for_adapter(adapter)
        epid = endpoint_id_for_adapter(adapter)
        if rid in getattr(policy, "disabled_route_ids", ()):
            return False
        if epid in getattr(policy, "zero_weight_endpoint_ids", ()):
            return False
        allowed_rids = getattr(policy, "allowed_route_ids", None)
        return allowed_rids is None or rid in allowed_rids

    def route_admin_exclusion(self, model_id: str | None, adapter: BaseAdapter) -> str | None:
        """Why an administrator took *adapter* out of *model_id*'s routing, or None.

        ``provider_disabled``: its provider is disabled for every model.
        ``route_disabled``: the route is disabled or removed for this model.
        Either forces the route's weight to 0, so a weight of 0 alone does not
        tell a route taken out of service from one simply given no share.
        """
        resolver = self.disabled_provider_resolver
        if resolver is not None and resolver.is_disabled(adapter.config.provider):
            return EXCLUSION_PROVIDER_DISABLED
        route_states = self.route_state_resolver
        if (
            model_id is not None
            and route_states is not None
            and route_states.is_excluded(model_id, route_id_for_adapter(adapter))
        ):
            return EXCLUSION_ROUTE_DISABLED
        return None

    def _apply_disabled_providers(
        self,
        adapters: list[tuple[BaseAdapter, float]],
        model_id: str | None = None,
        *,
        batch: bool = False,
    ) -> list[tuple[BaseAdapter, float]]:
        """Force weight 0 for adapters whose provider or route is admin-disabled.

        A lab route gets weight 0 too unless ``batch`` says the caller is a batch
        dispatch (``RoutingRequestOptions.batch``): it serves batch work only, so
        interactive selection, every fallback loop and every other reader of
        the effective weights (RouteWise's and the hybrid layer's snapshot, the
        admin console's last-usable-route guard, experiments' route table) skips
        it through the same ``weight > 0`` gates. The flag is passed, never read
        from the request context, so a reader that does not say it is batch work
        cannot pick one.
        """
        zero_lab_routes = not batch and any(is_lab_route(adapter) for adapter, _ in adapters)
        if (
            self.disabled_provider_resolver is None
            and (self.route_state_resolver is None or model_id is None)
            and not zero_lab_routes
        ):
            return adapters
        return [
            (
                adapter,
                0.0
                if self.route_admin_exclusion(model_id, adapter)
                or (zero_lab_routes and is_lab_route(adapter))
                else weight,
            )
            for adapter, weight in adapters
        ]

    def _get_effective_adapters(
        self, model_id: str, route: RouteConfig, *, batch: bool = False
    ) -> list[tuple[BaseAdapter, float]]:
        """Return raw route weights with runtime overrides applied when available.

        ``batch`` keeps lab routes' weights for a batch dispatch
        (``_apply_disabled_providers``); every other caller sees them as 0.
        """
        resolver = self.weight_override_resolver
        raw_adapters = route.raw_adapters
        override_model_id = route.canonical_model_id or model_id
        if resolver is None or not raw_adapters:
            return self._apply_disabled_providers(route.adapters, override_model_id, batch=batch)

        overrides = resolver.get_snapshot_for_model(override_model_id)
        return self._apply_disabled_providers(
            [
                (adapter, float(overrides.get(endpoint_id, raw_weight)))
                for adapter, raw_weight, endpoint_id in raw_adapters
            ],
            override_model_id,
            batch=batch,
        )

    def register_route(
        self,
        model_id: str,
        adapters_with_weights: list[tuple[BaseAdapter, float]],
        *,
        aliases: list[str] | None = None,
        admin_only: bool = False,
        required_role: str = "free",
        published: bool = True,
    ) -> None:
        """Register a weighted route for a model.

        Args:
            model_id: Model identifier (canonical).
            adapters_with_weights: List of (adapter, weight) tuples.
                Weights will be normalized to sum to 1.0.
            aliases: Optional alias model IDs that share the same RouteConfig.
                Updates to the canonical route automatically apply to aliases.
            admin_only: If True, only admin users may access this route.
                Deprecated: use required_role="admin" instead.
            required_role: Minimum role required to access this model
                (free/pro/internal/admin).
            published: Whether request selection may use this route. Runtime
                model creation stages an unpublished route until its durable
                strategy transition commits.
        """
        total_weight = sum(weight for _, weight in adapters_with_weights)
        if total_weight <= 0:
            return
        raw_adapters = [
            (adapter, float(weight), endpoint_id_for_adapter(adapter))
            for adapter, weight in adapters_with_weights
        ]
        normalized = [(adapter, weight / total_weight) for adapter, weight in adapters_with_weights]
        # Backward compat: admin_only=True implies required_role="admin"
        effective_role = required_role
        if admin_only and effective_role == "free":
            effective_role = "admin"
        route_cfg = RouteConfig(
            adapters=normalized,
            raw_adapters=raw_adapters,
            canonical_model_id=model_id,
            admin_only=admin_only,
            required_role=effective_role,
            published=published,
        )
        with self._lock:
            self.routes[model_id] = route_cfg
            for alias in aliases or []:
                self.routes[alias] = route_cfg  # shared reference, not a copy

    def register_embedding_route(
        self,
        model_id: str,
        adapters_with_weights: list[tuple[BaseAdapter, float]],
        *,
        aliases: list[str] | None = None,
        admin_only: bool = False,
        required_role: str = "free",
    ) -> None:
        """Record the access gate for an embedding model.

        Embedding models bypass the weighted FixedRouter, so they get no
        entry in ``routes`` — where the chat surface reads a route's
        ``required_role`` / ``admin_only``. Registered there anyway, the
        model-level declaration would be dead config and /v1/embeddings
        would serve any authenticated caller regardless of the declared
        tier. The gate is stored here instead, per identifier (canonical +
        aliases sharing one entry, as they share a chat route), for the
        embeddings surface to enforce through the shared model-access
        check. Not part of weighted selection: nothing dispatches through
        this table.

        Args:
            model_id: Model identifier (canonical).
            adapters_with_weights: The model's routes; only the first
                adapter's config id is read, as the canonical model id the
                access check keys overrides and denylists by.
            aliases: Alias model IDs that share the model's gate.
            admin_only: Deprecated: use required_role="admin" instead.
            required_role: Minimum role required to call the model
                (free/pro/internal/admin).
        """
        # Backward compat: admin_only=True implies required_role="admin"
        # Recorded unconditionally — unlike register_route there is no weight
        # normalization to protect, and skipping the record on zero-weight
        # routes would serve such a model ungated.
        effective_role = required_role
        if admin_only and effective_role == "free":
            effective_role = "admin"
        route_cfg = RouteConfig(
            adapters=list(adapters_with_weights),
            canonical_model_id=model_id,
            admin_only=admin_only,
            required_role=effective_role,
        )
        with self._lock:
            self.embedding_routes[model_id] = route_cfg
            for alias in aliases or []:
                self.embedding_routes[alias] = route_cfg  # shared reference, not a copy

    def accepts_input_modalities(
        self,
        model_id: str,
        required_modalities: frozenset[str] | None,
        *,
        batch: bool = False,
    ) -> bool:
        """Return whether an enabled route of ``model_id`` accepts every required modality.

        Enabled means a runtime weight above 0, so an admin-disabled route, one
        configured or overridden to 0, and a lab route outside batch work
        (``batch``) do not count. Circuit state is not read: an open circuit
        recovers, and the request it refuses is told to retry, while a request
        this returns False for cannot be served as sent. That is the rule
        ``_select_adapter`` raises :class:`UnsupportedInputModalityError` by,
        exposed for a surface that checks before it dispatches, as
        ``/v1/messages`` does.
        """
        if not required_modalities:
            return True
        route = self.routes.get(model_id)
        if not route or not route.published or not route.adapters:
            return False
        return any(
            weight > 0 and adapter_supports_modalities(adapter, required_modalities)
            for adapter, weight in self._get_effective_adapters(model_id, route, batch=batch)
        )

    def eligible_adapters(
        self,
        model_id: str,
        *,
        endpoint_scope: frozenset[str] | None = None,
        size_prompt: Callable[[BaseAdapter], int] | None = None,
        batch: bool = False,
    ) -> list[tuple[BaseAdapter, float]]:
        """Return the adapters automatic routing may dispatch to, in route order.

        Applies the same two admission rules ``_select_adapter`` uses: an
        adapter whose provider is admin-disabled carries a runtime weight of 0,
        and an adapter whose circuit is open is not admitted. Exposed for
        surfaces that pick an adapter themselves instead of calling into the
        router -- ``/v1/messages`` forwards an Anthropic-native body this router
        has no method for -- so their pick honors the same rules.

        Returns an empty list when the model has no route, the route is
        unpublished, or nothing is admitted; that last case is what
        ``_select_adapter`` reports as ``AllCircuitsOpenError``.

        A model's offload route (``routing.offload``) is moved to the end of the
        list: it takes no ordinary traffic, so a surface taking the first usable
        entry reaches it only when nothing ahead of it can serve.

        ``size_prompt`` returns the request's estimated prompt tokens
        (``estimate_prefill_tokens``) as the adapter it is given would be sent
        them: a surface whose body depends on the route's wire format sizes it
        for the offload route's. A prompt over the offload route's max input
        leaves the route out of the list instead of at its end. It is called
        only when the route has a max input, so a surface that has not sized its
        prompt yet pays for it only when the answer matters; without it, the
        route is listed last whatever the request's size.

        ``batch`` is ``RoutingRequestOptions.batch`` for a surface that picks for
        a batch item: only then are lab routes listed.
        """
        route = self.routes.get(model_id)
        if not route or not route.published or not route.adapters or route.nimbus_policy_blocked:
            return []
        if self._dispatch_gate is not None:
            tb = getattr(self._dispatch_gate, "transition_block_for", None)
            if callable(tb) and tb(model_id) is not None:
                return []
        effective = self._get_effective_adapters(model_id, route, batch=batch)
        with self._lock:
            snapshot = list(effective)
        eligible = [
            (adapter, weight)
            for adapter, weight in snapshot
            if weight > 0
            and adapter_in_endpoint_scope(adapter, endpoint_scope)
            and self._eligible_under_dispatch_gate(model_id, adapter)
            and self._health_registry.allow_request(endpoint_id_for_adapter(adapter))
        ]
        target = self._offload_target(model_id, route, eligible)
        if target is None:
            return eligible
        offload, policy = target
        ordinary = [entry for entry in eligible if entry[0] is not offload]
        if (
            policy.max_input_tokens is not None
            and size_prompt is not None
            and not policy.takes_input(size_prompt(offload))
        ):
            return ordinary
        return ordinary + [entry for entry in eligible if entry[0] is offload]

    def select_adapter(
        self,
        model_id: str,
        *,
        required_modalities: frozenset[str] | None = None,
        prefill_tokens: int = 0,
        preferred_endpoint_id: str | None = None,
        endpoint_scope: frozenset[str] | None = None,
        use_affinity: bool = True,
        batch: bool = False,
        affinity_key: str | None = None,
    ) -> BaseAdapter | None:
        """Return the adapter automatic routing would choose, without dispatching.

        This is the one selection algorithm in the package: the hybrid layer's
        global policy asks this to learn which endpoint a set of weights picks,
        and the execution path asks it again -- over a range the policy may have
        narrowed -- when it commits. Neither copy exists, and no dispatch claim
        is taken here, so asking is free of side effects.

        Args:
            model_id: Model identifier.
            required_modalities: Non-text input modalities the request needs.
            prefill_tokens: Estimated prompt size, used to steer away from
                saturated endpoints.
            preferred_endpoint_id: A target the caller wants honored if this
                route can serve it. Unlike ``pin_provider`` it does not turn the
                selection into a single-candidate dispatch: the result is still
                an ordinary selection subject to the caller's fallback loop.
            endpoint_scope: Candidate range, as for a dispatch.
            use_affinity: Whether the caller's affinity pin is followed and
                updated (``RoutingRequestOptions.affinity``).
            batch: Whether lab routes may be chosen
                (``RoutingRequestOptions.batch``).
            affinity_key: Caller identity for sticky affinity and warm-prefix
                accounting, or ``None`` when unavailable.

        Returns:
            Selected adapter or None if no route configured / no match.
        """
        return self._select_adapter(
            model_id,
            required_modalities=required_modalities,
            prefill_tokens=prefill_tokens,
            preferred_endpoint_id=preferred_endpoint_id,
            endpoint_scope=endpoint_scope,
            use_affinity=use_affinity,
            batch=batch,
            affinity_key=affinity_key,
        )

    def preferred_endpoint_for_provider(
        self,
        model_id: str,
        provider: str,
        *,
        required_modalities: frozenset[str] | None = None,
        prefill_tokens: int = 0,
    ) -> str | None:
        """Return one admitted endpoint of ``provider``, or None if it has none.

        A provider label can cover several endpoints, so a policy target naming
        a provider still has to be resolved to one of them before it can be
        preferred. Resolution runs through the ordinary selection rather than
        picking the first route entry, so weights, circuit admission and the
        prefill-aware draw decide among the provider's endpoints exactly as they
        would have without a target.
        """
        route = self.routes.get(model_id)
        if not route or not route.published or not route.adapters:
            return None
        effective = self._get_effective_adapters(model_id, route)
        candidates = [
            endpoint_id_for_adapter(adapter)
            for adapter, _weight in effective
            if adapter.config.provider == provider
        ]
        if not candidates:
            return None
        try:
            for endpoint_id in candidates:
                selected = self._select_adapter(
                    model_id,
                    required_modalities=required_modalities,
                    prefill_tokens=prefill_tokens,
                    preferred_endpoint_id=endpoint_id,
                )
                if selected is None:
                    continue
                # ``_select_adapter`` degrades to an ordinary draw when the
                # preferred endpoint is not admitted, so it can hand back a
                # candidate of some other provider. This method promises one of
                # ``provider``'s own endpoints, so an unhonored preference is
                # reported as "no admitted candidate" rather than as a target the
                # caller never named.
                resolved = endpoint_id_for_adapter(selected)
                if resolved == endpoint_id:
                    return resolved
        except (AllCircuitsOpenError, UnsupportedInputModalityError):
            return None
        return None

    def _select_adapter(
        self,
        model_id: str,
        *,
        pin_provider: str | None = None,
        required_modalities: frozenset[str] | None = None,
        prefill_tokens: int = 0,
        exclude: set[str] | None = None,
        preferred_endpoint_id: str | None = None,
        endpoint_scope: frozenset[str] | None = None,
        require_target: bool = False,
        fingerprint: str | None = None,
        use_affinity: bool = True,
        batch: bool = False,
        affinity_key: str | None = None,
    ) -> BaseAdapter | None:
        """Select an adapter using weighted random selection with optional affinity.

        Args:
            model_id: Model identifier.
            pin_provider: Optional provider/endpoint_id to pin to. Overrides
                affinity and disables fallback at the call site.
            required_modalities: Non-text input modalities the request needs.
                Routes that do not declare all of them are excluded so media is
                never dispatched to a route that cannot handle it.
            prefill_tokens: Estimated prompt size, used to steer away from
                endpoints already saturated with prefill and to keep concurrent
                mega-prefills spread across replicas. Zero keeps the historical
                pure weighted-random behavior.
            exclude: Endpoint ids this request has already been refused a
                dispatch claim for, so a reselection does not hand back the
                endpoint whose half-open probe another caller is holding.
            preferred_endpoint_id: Target to honor when this route can serve it.
                Preferred over affinity (the caller asked for it now), but unlike
                ``pin_provider`` it stays a normal selection: the caller's
                fallback loop still applies if this attempt fails, and an
                out-of-range target degrades to ordinary selection instead of
                failing the request.
            endpoint_scope: Candidate range for this dispatch. Narrows the route
                before modality filtering and before the health/affinity gates,
                so ``exclude`` and the fallback loop inherit the same range.
            require_target: When True, ``preferred_endpoint_id`` is the only
                endpoint this selection may return. An endpoint that is not
                admissible raises :class:`TargetUnavailableError` instead of
                being replaced by the ordinary draw, so a caller that planned one
                candidate per attempt is told which candidate it lost.
            fingerprint: This request's conversation, so the prefill-aware draw
                judges a mega-prefill the way the dispatch's lease will count it.
            use_affinity: Whether the caller's affinity pin is followed and
                updated (``RoutingRequestOptions.affinity``). ``False`` leaves the
                pin untouched; the prefill-aware draw still knows the caller.
            batch: Whether lab routes keep their weight
                (``RoutingRequestOptions.batch``); otherwise they weigh 0.
            affinity_key: The caller the affinity pin and the warm-prefix
                discount belong to, when known.

        Returns:
            Selected adapter or None if no route configured / no match.

        Raises:
            UnsupportedInputModalityError: A selection over the whole route (no
                ``endpoint_scope``, no ``require_target``) found no route with a
                weight above 0 that accepts ``required_modalities``. A scoped
                selection raises ``AllCircuitsOpenError`` for the same case.
            AllCircuitsOpenError: No candidate is admissible right now.
            TargetUnavailableError: ``require_target`` and the target is not
                admissible.
        """
        route = self.routes.get(model_id)
        if not route or not route.published or not route.adapters:
            return None

        self.check_dispatch_allowed(model_id)

        # A selection over the model's whole route says what the model can do
        # with this request's media; a scoped one only what its range can, and
        # its caller may still find the media's route outside that range.
        whole_route = endpoint_scope is None and not require_target
        effective = self._get_effective_adapters(model_id, route, batch=batch)
        if endpoint_scope is not None:
            # A backend that owns one execution domain narrows the route here,
            # so its fallback candidates are inside the domain too.
            effective = [
                (adapter, weight)
                for adapter, weight in effective
                if adapter_in_endpoint_scope(adapter, endpoint_scope)
            ]
        # Endpoints the request's media ruled out, kept so an empty selection
        # below can say they exist instead of leaving them unmentioned.
        modality_filtered: list[str] = []
        if required_modalities:
            supported: list[tuple[BaseAdapter, float]] = []
            for adapter, weight in effective:
                if adapter_supports_modalities(adapter, required_modalities):
                    supported.append((adapter, weight))
                else:
                    modality_filtered.append(endpoint_id_for_adapter(adapter))
            effective = supported
            if not effective:
                message = (
                    f"No route for model {model_id} accepts input modalities "
                    f"{sorted(required_modalities)}: filtered out " + ", ".join(modality_filtered)
                )
                if whole_route:
                    raise UnsupportedInputModalityError(
                        message, model_id=model_id, modalities=required_modalities
                    )
                raise AllCircuitsOpenError(message)
        if endpoint_scope is not None and not effective:
            raise AllCircuitsOpenError(
                f"No route for model {model_id} inside the dispatch scope: {sorted(endpoint_scope)}"
            )

        if pin_provider:
            for adapter, weight in effective:
                if weight <= 0:
                    continue
                eid = endpoint_id_for_adapter(adapter)
                if adapter.config.provider == pin_provider or eid == pin_provider:
                    return adapter
            return None

        with self._lock:
            snapshot = list(effective)

        # ``allow_request`` is asked of every candidate here and answers for at
        # most one dispatch, so it must stay a pure query -- the commit, and the
        # half-open probe claim that goes with it, happen in
        # ``_select_and_claim_adapter`` once this returns. Each endpoint passed
        # over keeps the reason of the first gate that refused it, for the error
        # below: a weight-0 route must not be reported as an open circuit.
        allowed: list[tuple[BaseAdapter, float]] = []
        refused: list[tuple[str, str]] = []
        for adapter, weight in snapshot:
            endpoint_id = endpoint_id_for_adapter(adapter)
            # Spelled ``not weight > 0`` rather than ``weight <= 0`` so a NaN
            # weight stays out of the draw, as the positive-weight filter has
            # always kept it.
            if not weight > 0:
                refused.append((endpoint_id, ROUTE_REFUSAL_WEIGHT_0))
            elif endpoint_id in (exclude or ()):
                refused.append((endpoint_id, ROUTE_REFUSAL_EXCLUDED))
            elif not self._health_registry.allow_request(endpoint_id):
                refused.append((endpoint_id, ROUTE_REFUSAL_CIRCUIT_OPEN))
            else:
                allowed.append((adapter, weight))

        if not allowed:
            detail = describe_route_refusals(
                refused,
                required_modalities=required_modalities,
                modality_filtered=modality_filtered,
            )
            # Every route that takes the media is muted: configuration, which
            # recovers only when an administrator changes it, not an outage a
            # retry can wait out. An open circuit or a held probe among them
            # keeps the 503, since that route may come back on its own.
            if (
                whole_route
                and required_modalities
                and all(reason == ROUTE_REFUSAL_WEIGHT_0 for _endpoint_id, reason in refused)
            ):
                raise UnsupportedInputModalityError(
                    f"No enabled route for model {model_id} accepts input modalities "
                    f"{sorted(required_modalities)}: {detail}",
                    model_id=model_id,
                    modalities=required_modalities,
                )
            raise AllCircuitsOpenError(f"No admissible route for model {model_id}: {detail}")

        # The offload route is held back for requests another route could not
        # seat, so selection -- the draw, affinity and a preferred target alike --
        # sees it only when it is the last candidate standing. Everything below
        # then works on the reduced list, which is also what drops an affinity
        # pin left on the offload route by an earlier last-resort pick. A prompt
        # over the route's max input does not see it even then.
        target = self._offload_target(model_id, route, snapshot)
        if target is not None:
            ordinary = [
                (adapter, weight) for adapter, weight in allowed if adapter is not target[0]
            ]
            if not ordinary and not target[1].takes_input(prefill_tokens):
                raise AllCircuitsOpenError(
                    f"No route for model {model_id} can take this request: only its offload "
                    f"route is admissible, and the prompt (about {prefill_tokens} tokens) is "
                    f"over that route's max input of {target[1].max_input_tokens} tokens"
                )
            if ordinary:
                allowed = ordinary

        effective_affinity_key: str | None = (affinity_key or None) if AFFINITY_ENABLED else None
        # The key whose pin this selection follows and records: none for a
        # dispatch that must leave the caller's pin alone, which still hands the
        # caller's key to the prefill-aware draw below.
        pin_key = effective_affinity_key if use_affinity else None

        # Set when a pin is passed over for backlog, so this selection does not
        # simply hand the caller straight back to the endpoint it was moved off.
        avoid_endpoint_id: str | None = None
        # A required target outranks affinity. Affinity remembers what served
        # this conversation last, and honoring it here would hand back an
        # endpoint the caller has explicitly ruled out for this dispatch -- the
        # planned candidate would be silently replaced by the one the plan has
        # already left behind. The entry is left alone rather than dropped: it is
        # still the right answer for the next ordinary selection.
        if pin_key and not require_target:
            owner = self._affinity_owner
            key = (pin_key, model_id)
            with owner._lock:
                now = time.monotonic()
                entry = owner._affinity.get(key)
                if entry is not None and entry.expires_at > now:
                    for adapter, _w in allowed:
                        if endpoint_id_for_adapter(adapter) == entry.endpoint_id:
                            if self._prefill_load.should_keep_affinity(
                                entry.endpoint_id, affinity_key=pin_key
                            ):
                                new_expires = _affinity_expiry(entry.created_at, now)
                                entry.expires_at = new_expires
                                owner._affinity.move_to_end(key)
                                owner._track_early_expiry_locked(key, new_expires, now)
                                return adapter
                            avoid_endpoint_id = entry.endpoint_id
                            break
                    else:
                        del owner._affinity[key]
                        owner._untrack_early_expiry_locked(key)
                elif entry is not None:
                    del owner._affinity[key]
                    owner._untrack_early_expiry_locked(key)
        # The pin a backlog passed over is kept, not overwritten by this
        # request's pick: the caller goes back to the endpoint holding its prefix
        # once the queue there drains, which is what ``should_keep_affinity``
        # promises. Re-pinning moved every caller on an endpoint to a cold one
        # for good each time another caller's large prompt passed through it.
        if avoid_endpoint_id is not None:
            pin_key = None

        # A caller-supplied target outranks affinity: it was asked for now,
        # while affinity only remembers what served this conversation last. It
        # is still an ordinary selection -- the caller's fallback loop applies
        # if this endpoint fails -- so it differs from ``pin_provider``, which
        # collapses the route to one candidate and disables fallback.
        if preferred_endpoint_id:
            targeted = [
                (adapter, weight)
                for adapter, weight in allowed
                if endpoint_id_for_adapter(adapter) == preferred_endpoint_id
            ]
            if targeted:
                return self._record_affinity_and_return(
                    model_id,
                    self._weighted_draw(
                        model_id,
                        targeted,
                        prefill_tokens=prefill_tokens,
                        affinity_key=effective_affinity_key,
                        avoid_endpoint_id=None,
                        fingerprint=fingerprint,
                    ),
                    pin_key,
                )
            if require_target:
                # Falling through would hand back a different endpoint: the
                # caller asked for this one, and a substituted candidate can
                # reorder a plan that has already tried the substitute.
                raise TargetUnavailableError(
                    f"endpoint {preferred_endpoint_id!r} is not admissible for model {model_id}"
                )

        chosen = self._weighted_draw(
            model_id,
            allowed,
            prefill_tokens=prefill_tokens,
            affinity_key=effective_affinity_key,
            avoid_endpoint_id=avoid_endpoint_id,
            fingerprint=fingerprint,
        )
        return self._record_affinity_and_return(model_id, chosen, pin_key)

    def _record_affinity_and_return(
        self,
        model_id: str,
        chosen: BaseAdapter,
        affinity_key: str | None,
    ) -> BaseAdapter:
        """Remember ``chosen`` for this conversation and return it."""
        if affinity_key:
            owner = self._affinity_owner
            key = (affinity_key, model_id)
            with owner._lock:
                now = time.monotonic()
                expires_at = _affinity_expiry(now, now)
                owner._affinity[key] = _Affinity(
                    endpoint_id=endpoint_id_for_adapter(chosen),
                    expires_at=expires_at,
                    created_at=now,
                )
                owner._affinity.move_to_end(key)
                owner._track_early_expiry_locked(key, expires_at, now)
                owner._maybe_sweep_affinity_locked(now)
                while len(owner._affinity) > AFFINITY_MAX_ENTRIES:
                    evicted_key, _ = owner._affinity.popitem(last=False)
                    owner._untrack_early_expiry_locked(evicted_key)
        return chosen

    def _weighted_draw(
        self,
        model_id: str,
        allowed: list[tuple[BaseAdapter, float]],
        *,
        prefill_tokens: int,
        affinity_key: str | None,
        avoid_endpoint_id: str | None,
        fingerprint: str | None = None,
    ) -> BaseAdapter:
        """Draw one adapter from ``allowed`` by weight, prefill-aware.

        Extracted so the preferred-target branch and ordinary selection run the
        *same* draw, including its degrade-to-weighted-draw guard.
        """
        total_allowed = sum(w for _, w in allowed)
        pool = (
            [(a, w / total_allowed) for a, w in allowed]
            if abs(total_allowed - 1.0) > 1e-9
            else allowed
        )

        # Prefill-aware selection is an optimization over a plain weighted draw,
        # so its internal errors must not be fatal. This call sits outside the
        # try/except that owns adapter fallback (see chat_completion and
        # stream_chat_completion), which means an exception raised here is
        # terminal: no fallback adapter is tried, no _on_failure is recorded, and
        # the request is logged under the "router" sentinel with no upstream
        # attribution. An IndexError in select_index reached production exactly
        # that way and failed ~700 requests a day for 18 days. Degrade to the
        # weighted draw the tracker is an improvement on, and log loudly.
        try:
            index = self._prefill_load.select_index(
                [endpoint_id_for_adapter(adapter) for adapter, _w in pool],
                [weight for _a, weight in pool],
                prefill_tokens,
                random.random,
                affinity_key,
                avoid_endpoint_id,
                fingerprint=fingerprint,
            )
        except Exception:
            logger.error(
                f"Prefill-aware selection failed for model {model_id}; "
                f"falling back to a weighted draw over {len(pool)} route(s)",
                exc_info=True,
            )
            # Still honor the dropped pin: handing the caller straight back to
            # the endpoint it was just moved off is the one outcome selection
            # had already ruled out.
            candidates = [
                i
                for i, (adapter, _w) in enumerate(pool)
                if endpoint_id_for_adapter(adapter) != avoid_endpoint_id
            ] or list(range(len(pool)))
            # allowed[] is filtered on weight > 0, so these are all positive;
            # the guard is here because a fallback path must never itself raise.
            fallback_weights = [max(pool[i][1], 0.0) for i in candidates]
            index = (
                random.choices(candidates, weights=fallback_weights)[0]
                if sum(fallback_weights) > 0
                else random.choice(candidates)
            )
        return pool[index][0]

    def _select_and_claim_adapter(
        self,
        model_id: str,
        *,
        pin_provider: str | None = None,
        required_modalities: frozenset[str] | None = None,
        prefill_tokens: int = 0,
        preferred_endpoint_id: str | None = None,
        endpoint_scope: frozenset[str] | None = None,
        require_target: bool = False,
        fingerprint: str | None = None,
        use_affinity: bool = True,
        batch: bool = False,
        affinity_key: str | None = None,
    ) -> tuple[BaseAdapter | None, DispatchClaim | None]:
        """Select an adapter and claim the dispatch slot for its endpoint.

        ``_select_adapter`` filters on a pure ``allow_request``, which cannot
        tell two concurrent callers apart: on a half-open circuit both would be
        handed the same recovering endpoint, which is the stampede the probe
        exists to prevent. The claim is therefore taken here, once, on the single
        adapter selection actually committed to -- covering every path an adapter
        leaves ``_select_adapter`` by, affinity and a scheduling policy's
        preferred target included.

        A refused claim means another request holds the probe, not that the
        endpoint is out: drop it for *this* selection only and reselect over the
        rest. The loop is bounded by the route size because each pass excludes at
        least one more endpoint id, and an emptied pool raises
        ``AllCircuitsOpenError`` from ``_select_adapter`` exactly as a fully open
        route already does.

        Returns the claim alongside the adapter because the caller owes it back:
        every dispatch path here releases it in a ``finally``, which is the only
        unwind a cancelled coroutine or an abandoned SSE generator still runs.

        An explicit pin bypasses admission entirely, as it always has, so it
        neither consults nor spends a probe -- and holds no claim to release,
        which is what keeps pinned traffic from freeing somebody else's.

        ``require_target`` makes the preferred endpoint the only acceptable
        candidate: when it cannot be admitted, or when its probe is already held,
        this raises :class:`TargetUnavailableError` rather than reselecting over
        the rest -- reselecting is how a planned candidate silently becomes a
        different one.
        """
        if pin_provider:
            return (
                self._select_adapter(
                    model_id,
                    pin_provider=pin_provider,
                    required_modalities=required_modalities,
                    prefill_tokens=prefill_tokens,
                    endpoint_scope=endpoint_scope,
                    fingerprint=fingerprint,
                    use_affinity=use_affinity,
                    batch=batch,
                    affinity_key=affinity_key,
                ),
                None,
            )

        route = self.routes.get(model_id)
        attempts = len(route.adapters) if route and route.adapters else 1

        exclude: set[str] = set()
        # A scheduling policy's preferred endpoint is tried first, exactly once,
        # and as an ordinary dispatch: it takes the same half-open probe claim as
        # any other automatic pick. Only ``pin_provider`` -- returned above --
        # overrides admission. Skipping the claim here would let every
        # concurrent request into an endpoint whose circuit is recovering, which
        # is the stampede the probe exists to prevent, and the preference is the
        # normal path rather than an exception: a policy that can name an
        # endpoint names one on every request.
        if preferred_endpoint_id and attempts > 0:
            preferred = self._select_adapter(
                model_id,
                required_modalities=required_modalities,
                prefill_tokens=prefill_tokens,
                preferred_endpoint_id=preferred_endpoint_id,
                endpoint_scope=endpoint_scope,
                require_target=require_target,
                fingerprint=fingerprint,
                use_affinity=use_affinity,
                batch=batch,
                affinity_key=affinity_key,
            )
            if preferred is not None:
                preferred_endpoint = endpoint_id_for_adapter(preferred)
                claim = self._health_registry.begin_dispatch(preferred_endpoint)
                if claim is not None:
                    return preferred, claim
                if require_target:
                    # Another request holds this endpoint's probe. The caller
                    # named one candidate per attempt, so reselecting here would
                    # dispatch an endpoint its plan has not reached yet.
                    raise TargetUnavailableError(
                        f"endpoint {preferred_endpoint!r} is already probed for model {model_id}"
                    )
                # Otherwise drop the preference for this selection only and let
                # the ordinary loop reselect over the rest, which is what a
                # refused claim does for every other candidate.
                exclude.add(preferred_endpoint)

        for _ in range(attempts):
            adapter = self._select_adapter(
                model_id,
                required_modalities=required_modalities,
                prefill_tokens=prefill_tokens,
                exclude=exclude,
                endpoint_scope=endpoint_scope,
                fingerprint=fingerprint,
                use_affinity=use_affinity,
                batch=batch,
                affinity_key=affinity_key,
            )
            if adapter is None:
                return None, None
            endpoint_id = endpoint_id_for_adapter(adapter)
            claim = self._health_registry.begin_dispatch(endpoint_id)
            if claim is not None:
                return adapter, claim
            exclude.add(endpoint_id)
        # Every endpoint on the route refused a claim. Same disposition as an
        # all-open route: the caller's request cannot be placed right now.
        raise AllCircuitsOpenError(
            f"No admissible route for model {model_id}: "
            + describe_route_refusals(
                [(endpoint_id, ROUTE_REFUSAL_EXCLUDED) for endpoint_id in sorted(exclude)]
            )
        )

    def bind_execution(
        self,
        adapter: BaseAdapter,
        routing_options: RoutingRequestOptions | None,
        model_id: str,
        claim: DispatchClaim | None,
    ) -> LeafBackend:
        """Return the leaf one attempt executes through, releasing ``claim`` on refusal.

        A binding this router cannot honor is a composition error, so it must not
        reach the failure accounting -- but the selection already took a dispatch
        claim for this endpoint, and a claim that is never handed back keeps a
        recovering endpoint out of rotation until its deadline. Releasing it here
        is the only unwind this path has.
        """
        try:
            caller_role = routing_options.caller_role if routing_options is not None else None
            model_role_exempt = (
                routing_options.model_role_exempt if routing_options is not None else False
            )
            return self._leaf_for(
                self.binding_for(execution_adapter(adapter, routing_options), model_id),
                caller_role=caller_role,
                model_role_exempt=model_role_exempt,
            )
        except BaseException:
            self._health_registry.end_dispatch(claim)
            raise

    def binding_for(self, adapter: BaseAdapter, model_id: str) -> EndpointBinding:
        """Return the execution binding for an adapter this router has committed to.

        Taken after selection and admission, so the binding names the endpoint
        that is about to run rather than one that might be chosen. It holds the
        adapter itself: execution then runs exactly that object, and a route edit
        cannot redirect a request that is already in flight.
        """
        return binding_for_adapter(adapter, model_id=model_id)

    def _leaf_for(
        self,
        binding: EndpointBinding,
        *,
        caller_role: str | None = None,
        model_role_exempt: bool = False,
    ) -> LeafBackend:
        """Return the leaf that executes ``binding``."""
        return LeafBackend.for_binding(
            binding,
            dispatch_gate=self._dispatch_gate,
            caller_role=caller_role,
            model_role_exempt=model_role_exempt,
        )

    def _acquire_lease(
        self,
        adapter: BaseAdapter,
        prefill_tokens: int,
        affinity_key: str | None,
        fingerprint: str | None,
        anchor: tuple[int, str] | None = None,
    ) -> PrefillLease:
        """Charge one attempt's prefill to ``adapter``'s endpoint, pending dispatch.

        Taken inside the routing transaction, so a concurrent selection sees it
        and spreads. It counts against other callers' affinity ceiling only once
        the attempt's ``_DispatchReport`` hears the request leave the gateway,
        and never for more than the route's context window.
        """
        return self._prefill_load.acquire(
            endpoint_id_for_adapter(adapter),
            prefill_tokens,
            affinity_key=affinity_key,
            fingerprint=fingerprint,
            anchor=anchor,
            dispatched=False,
            context_window=_configured_context_window(adapter),
        )

    def _dispatch_priority(
        self,
        execution: BaseAdapter,
        endpoint_id: str,
        prefill_tokens: int,
        affinity_key: str | None,
        fingerprint: str | None = None,
        messages: Sequence[dict[str, Any]] | None = None,
    ) -> int | None:
        """Scheduling priority for one dispatch, ranked on *this* endpoint's work.

        ``None`` when ``execution`` does not schedule by priority
        (``_schedules_by_priority``): its adapter never sends the value, and
        computing it walks the prompt against the stored anchor for nothing.

        Deliberately the un-cached estimate rather than the prompt size: the
        fleet runs above 90% prefix-cache hit, so ranking on the total would
        stamp a warm 500k-token continuation -- a few thousand delta tokens of
        actual prefill -- as an elephant and have the upstream schedule it last
        and preempt it, which is the opposite of what its cost deserves.

        Priority does NOT agree with routing by construction. ``uncached_estimate``
        is read at three strictnesses, deliberately: this method passes
        ``fingerprint`` *and* ``messages``, so a fork that shares only the
        opening fails the anchor check; the elephant verdict -- ``acquire``'s
        count and the ``select_index`` gate that has to predict it -- passes
        ``fingerprint`` alone, enough to keep one caller's unrelated
        conversations from inheriting each other's prefix on admission; the load
        ``acquire`` charges passes neither, because a mis-estimated *load* skews
        one draw and self-corrects. So priority and the elephant count can still
        disagree about a fork or a retry.

        Per endpoint, because the discount is: a prefix resident on the replica
        the caller has been talking to is not resident on a fallback that has
        never seen this conversation, and that fallback really is facing the
        cold prefill.
        """
        if not _schedules_by_priority(execution):
            return None
        return priority_for_prefill(
            self._prefill_load.uncached_estimate(
                endpoint_id,
                prefill_tokens,
                affinity_key,
                fingerprint=fingerprint,
                messages=messages,
            )
        )

    async def chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """Execute chat completion with automatic fallback.

        Args:
            model_id: Model identifier.
            messages: Chat messages in OpenAI format.
            routing_options: Router-owned controls such as an explicit provider pin
                and required input modalities.
            **params: Additional parameters for the adapter.

        Returns:
            Chat completion response with routing metadata.

        Raises:
            ValueError: If no route configured for model.
        """
        pin_provider = self._resolve_pin_provider(routing_options, params)
        preferred_endpoint_id = (
            routing_options.preferred_endpoint_id if routing_options is not None else None
        )
        endpoint_scope = routing_options.endpoint_scope if routing_options is not None else None
        allow_fallback = routing_options.allow_fallback if routing_options is not None else True
        require_target = routing_options.require_target if routing_options is not None else False
        use_affinity = routing_options.affinity if routing_options is not None else True
        batch = routing_options.batch if routing_options is not None else False
        caller_role = routing_options.caller_role if routing_options is not None else None
        model_role_exempt = (
            routing_options.model_role_exempt if routing_options is not None else False
        )
        affinity_key = (
            (routing_options.affinity_key or None) if routing_options is not None else None
        )
        caller_id = routing_options.caller_id if routing_options is not None else None
        caller_label = routing_options.caller_label if routing_options is not None else None
        required_modalities = (
            routing_options.required_modalities if routing_options is not None else frozenset()
        )
        prefill_tokens = estimate_prefill_tokens(
            messages,
            tools=params.get("tools"),
            response_format=params.get("response_format"),
        )
        # Which conversation this is, so a caller's unrelated prompt cannot
        # inherit another's warm-prefix discount (see _dispatch_priority).
        fingerprint = conversation_fingerprint(
            messages,
            tools=params.get("tools"),
            response_format=params.get("response_format"),
        )
        # Proof, for the next turn, that it really contains this prompt -- for
        # the attempts whose endpoint reads it (see _PromptAnchor).
        anchors = _PromptAnchor(messages)
        primary = None
        primary_claim = None
        lease = None
        try:
            with self._prefill_load.routing_transaction():
                primary, primary_claim = self._select_and_claim_adapter(
                    model_id,
                    pin_provider=pin_provider,
                    required_modalities=required_modalities,
                    prefill_tokens=prefill_tokens,
                    preferred_endpoint_id=preferred_endpoint_id,
                    endpoint_scope=endpoint_scope,
                    require_target=require_target,
                    fingerprint=fingerprint,
                    use_affinity=use_affinity,
                    batch=batch,
                    affinity_key=affinity_key,
                )
                if primary is not None:
                    lease = self._acquire_lease(primary, prefill_tokens, affinity_key, fingerprint)
        except BaseException:
            if primary_claim is not None:
                self._health_registry.end_dispatch(primary_claim)
            raise
        if not primary:
            if pin_provider:
                raise ProviderPinError(
                    f"Pinned provider '{pin_provider}' not found for model {model_id}"
                )
            raise ValueError(f"No route configured for model {model_id}")
        # The adapter this dispatch runs comes from the caller's binding when it
        # committed to one, and the leaf is built here -- before the attempt --
        # so a binding that cannot be honored is refused as a composition error
        # instead of being recorded as a provider failure.
        try:
            leaf = self.bind_execution(primary, routing_options, model_id, primary_claim)
        except BaseException:
            self._prefill_load.release(lease)
            raise
        execution = leaf.adapter
        # Read only where the hint is written, at release; set here, outside the
        # routing transaction every request's selection waits on, because it is
        # a pass over the whole prompt.
        lease.anchor = anchors.for_endpoint(execution)
        # A response that arrives whole has no first token to watch.
        primary_report = _DispatchReport(self._prefill_load)
        primary_report.attach(lease)
        primary_plan = self._primary_offload(
            model_id,
            primary,
            pin_provider=pin_provider,
            allow_fallback=allow_fallback,
            endpoint_scope=endpoint_scope,
            required_modalities=required_modalities,
            prefill_tokens=prefill_tokens,
            batch=batch,
            caller_role=caller_role,
        )
        # Emptied on every exit: an attempt's error holds this frame through its
        # traceback, so a frame that kept the errors would keep the whole request
        # until a full garbage collection.
        attempts: list[_RouteAttempt] = []
        try:
            endpoint_id = endpoint_id_for_adapter(primary)
            if primary_plan.reason is not None:
                self._log_offload(model_id, primary, primary_plan.reason, primary_plan.policy, ())
            with attempt_context.push_attempt_state(
                model=model_id,
                provider=execution.config.provider,
                priority=self._dispatch_priority(
                    execution, endpoint_id, prefill_tokens, affinity_key, fingerprint, messages
                ),
                queue_deadline=primary_plan.deadline,
                dispatch_watch=primary_report,
                # A response that arrives whole has no first token to give
                # its place at the engine up on.
                engine_hold=None,
            ):
                self._ensure_health(endpoint_id)
                try:
                    resp = await leaf.chat_completion(messages, **params)
                    # A returned response proves this endpoint finished
                    # prefilling this prompt, which is what makes its prefix
                    # safe to remember.
                    self._prefill_load.release(lease, prefill_confirmed=True)
                finally:
                    self._prefill_load.release(lease)
                self._on_success(endpoint_id, caller_id=caller_id)
            # Preserve adapter-set _routing if present;
            # only set default routing if the adapter didn't provide one.
            if "_routing" not in resp:
                resp["_routing"] = {
                    "provider": execution.config.provider,
                    "base_url": execution.config.base_url,
                }
            # Always inject endpoint_id so observation keys match latency profiles.
            resp["_routing"].setdefault("endpoint_id", endpoint_id_for_adapter(primary))
            if "pricing" not in resp["_routing"]:
                resp["_routing"]["pricing"] = adapter_pricing_snapshot(execution)
            if primary_plan.reason is not None:
                resp["_routing"].setdefault("offload", primary_plan.reason)
            return resp
        except asyncio.CancelledError as exc:
            if primary_report.sent:
                _attribute_cancelled_chat(exc, execution, endpoint_id)
            raise
        except AllCircuitsOpenError as circuit_exc:
            prior_err = getattr(circuit_exc, "prior_upstream_error", None)
            if isinstance(prior_err, Exception):
                self._on_failure(
                    endpoint_id_for_adapter(primary),
                    reason="chat_exception",
                    detail=operator_safe_error(prior_err),
                    exc=prior_err,
                    caller_id=caller_id,
                    caller_label=caller_label,
                )
                prior_failed = [failed_attempt(execution, prior_err)]
                prior_attempts = [
                    _RouteAttempt(
                        primary,
                        prior_err,
                        primary_plan.reason,
                        primary,
                        primary_report.sent,
                    )
                ]
                if not hasattr(circuit_exc, "_routing"):
                    circuit_exc._routing = {  # type: ignore[attr-defined]
                        "provider": execution.config.provider,
                        "base_url": execution.config.base_url,
                        "endpoint_id": endpoint_id_for_adapter(primary),
                        "failed_attempts": prior_failed,
                    }
                if isinstance(getattr(circuit_exc, "_routing", None), dict):
                    _mark_offload(circuit_exc._routing, prior_attempts)  # type: ignore[attr-defined]
            raise
        except Exception as primary_error:
            # Record failure for primary endpoint before attempting fallback
            self._on_failure(
                endpoint_id_for_adapter(primary),
                reason="chat_exception",
                detail=operator_safe_error(primary_error),
                exc=primary_error,
                caller_id=caller_id,
                caller_label=caller_label,
            )
            failed_attempts = [failed_attempt(execution, primary_error)]
            # Kept in step with ``failed_attempts`` because that list holds only
            # rendered strings; ``_raise_surfaced_error`` below needs the exception
            # objects to decide which failure the caller is told about.
            attempts.append(
                _RouteAttempt(
                    primary, primary_error, primary_plan.reason, primary, primary_report.sent
                )
            )
            # Attach routing to the surfaced error so the error-log path can
            # attribute the failure to the real upstream instead of the "router"
            # sentinel — mirrors the success-path resp["_routing"] injection.
            # Covers the pin-mode re-raise below; the all-providers-failed exit
            # may surface a fallback's error instead, and ``_raise_surfaced_error``
            # attaches that one's block. ``failed_attempts`` is stored by
            # reference either way, so whichever block is surfaced reflects every
            # fallback attempt appended after this point.
            if not hasattr(primary_error, "_routing"):
                primary_error._routing = {  # type: ignore[attr-defined]
                    "provider": execution.config.provider,
                    "base_url": execution.config.base_url,
                    "endpoint_id": endpoint_id_for_adapter(primary),
                    "failed_attempts": failed_attempts,
                }
            primary_routing = getattr(primary_error, "_routing", None)
            if isinstance(primary_routing, dict):
                # A primary that is the offload route was offloaded however
                # the request ends.
                _mark_offload(primary_routing, attempts)
            # Pin mode: never fallback — the caller explicitly requested this
            # provider, so a silent switch would produce misleading results.
            if pin_provider:
                raise primary_error
            # Whoever walks the fallbacks, the next request must not come back to
            # the endpoint that failed. An admission decline is no failure of it.
            if use_affinity and not isinstance(primary_error, EngineDeclined):
                self._drop_affinity(
                    model_id,
                    endpoint_id_for_adapter(primary),
                    affinity_key=affinity_key,
                )
            if not allow_fallback:
                # The caller owns the candidate order and dispatches one attempt
                # per candidate, so walking the rest of the route here would try
                # candidates out of the order it planned -- and would try the
                # same candidate twice, once here and once from the caller.
                raise primary_error
            refused_window = _widest_refused_window(None, primary, primary_error)
            # Every other route in declaration order, bounded by the dispatch
            # scope and the request's modalities exactly as selection was. The
            # model's offload route, if any, is ordered by outcome instead: next
            # after an attempt that ended in the gateway queue, else last. A
            # route cut short for it is tried once more at the very end.
            order, offload_policy = self._fallback_order(
                model_id,
                primary,
                endpoint_scope=endpoint_scope,
                required_modalities=required_modalities,
                prefill_tokens=prefill_tokens,
                batch=batch,
            )
            order.record_failure(primary_error, primary)
            while (candidate := order.next()) is not None:
                adapter, offload_reason = candidate
                # The offload route included: a window that cannot fit the
                # prompt is no more use to an offload than to any fallback.
                if _skips_for_context_window(model_id, adapter, refused_window):
                    continue
                endpoint_id = endpoint_id_for_adapter(adapter)
                # Resolved before the claim so a binding this router cannot honor
                # costs no admission slot.
                execution = execution_adapter(adapter, routing_options)
                leaf = self._leaf_for(
                    self.binding_for(execution, model_id),
                    caller_role=caller_role,
                    model_role_exempt=model_role_exempt,
                )
                if adapter is primary:
                    # The primary's retry, after it was cut short for an offload
                    # route that failed. Its first attempt is off the wire, so
                    # the claim it took goes back first; held, a half-open probe
                    # would refuse this request its own retry.
                    self._health_registry.end_dispatch(primary_claim)
                    primary_claim = None
                # Fallback is still automatic routing, so it must honor the
                # same shared circuit eligibility as the initial selection.
                # Explicit pinning returned above and remains the sole circuit
                # override. This is a dispatch point, not an enumeration: the
                # loop calls the adapter in this same iteration, so it claims
                # the half-open probe rather than merely querying admission.
                fallback_claim = self._health_registry.begin_dispatch(endpoint_id)
                if fallback_claim is None:
                    continue
                if offload_reason is not None:
                    self._log_offload(
                        model_id, adapter, offload_reason, offload_policy, failed_attempts
                    )
                fallback_report = _DispatchReport(self._prefill_load)
                try:
                    with attempt_context.push_attempt_state(
                        model=model_id,
                        provider=execution.config.provider,
                        priority=self._dispatch_priority(
                            execution,
                            endpoint_id,
                            prefill_tokens,
                            affinity_key,
                            fingerprint,
                            messages,
                        ),
                        # The offload attempt queues normally: there is
                        # nowhere left to send it.
                        queue_deadline=(
                            None
                            if offload_reason is not None
                            else self._queue_deadline(
                                order.offload_pending,
                                offload_policy,
                                refused_window=refused_window,
                                caller_role=caller_role,
                            )
                        ),
                        dispatch_watch=fallback_report,
                        engine_hold=None,
                    ):
                        self._ensure_health(endpoint_id)
                        # Before the transaction: a pass over the whole prompt.
                        fallback_anchor = anchors.for_endpoint(execution)
                        with self._prefill_load.routing_transaction():
                            lease = self._acquire_lease(
                                adapter, prefill_tokens, affinity_key, fingerprint, fallback_anchor
                            )
                        fallback_report.attach(lease)
                        try:
                            resp = await leaf.chat_completion(messages, **params)
                            self._prefill_load.release(lease, prefill_confirmed=True)
                        finally:
                            self._prefill_load.release(lease)
                        self._on_success(endpoint_id, caller_id=caller_id)
                    if "_routing" not in resp:
                        resp["_routing"] = {
                            "provider": execution.config.provider,
                            "base_url": execution.config.base_url,
                            "fallback": True,
                        }
                    resp["_routing"].setdefault("endpoint_id", endpoint_id_for_adapter(adapter))
                    if "pricing" not in resp["_routing"]:
                        resp["_routing"]["pricing"] = adapter_pricing_snapshot(execution)
                    resp["_routing"].setdefault("failed_attempts", failed_attempts)
                    if offload_reason is not None:
                        resp["_routing"].setdefault("offload", offload_reason)
                    # Or the offload route failed before this route served.
                    _mark_offload(resp["_routing"], attempts)
                    return resp
                except asyncio.CancelledError as exc:
                    if fallback_report.sent:
                        _attribute_cancelled_chat(exc, execution, endpoint_id, failed_attempts)
                    raise
                except AllCircuitsOpenError as circuit_exc:
                    prior_err = getattr(circuit_exc, "prior_upstream_error", None)
                    if isinstance(prior_err, Exception):
                        attempt = _RouteAttempt(
                            execution,
                            prior_err,
                            offload_reason,
                            adapter,
                            fallback_report.sent,
                        )
                        self._on_failure(
                            endpoint_id,
                            reason="chat_exception",
                            detail=operator_safe_error(prior_err),
                            exc=prior_err,
                            charge=_charges_breaker(attempts, attempt),
                            caller_id=caller_id,
                            caller_label=caller_label,
                        )
                        failed_attempts.append(failed_attempt(execution, prior_err))
                        attempts.append(attempt)
                        if not hasattr(circuit_exc, "_routing"):
                            circuit_exc._routing = {  # type: ignore[attr-defined]
                                "provider": execution.config.provider,
                                "base_url": execution.config.base_url,
                                "endpoint_id": endpoint_id,
                                "fallback": True,
                                "failed_attempts": failed_attempts,
                            }
                        if isinstance(getattr(circuit_exc, "_routing", None), dict):
                            _mark_offload(circuit_exc._routing, attempts)  # type: ignore[attr-defined]
                    raise
                except Exception as fallback_error:
                    attempt = _RouteAttempt(
                        execution, fallback_error, offload_reason, adapter, fallback_report.sent
                    )
                    self._on_failure(
                        endpoint_id,
                        reason="chat_exception",
                        detail=operator_safe_error(fallback_error),
                        exc=fallback_error,
                        charge=_charges_breaker(attempts, attempt),
                        caller_id=caller_id,
                        caller_label=caller_label,
                    )
                    failed_attempts.append(failed_attempt(execution, fallback_error))
                    attempts.append(attempt)
                    del attempt
                    refused_window = _widest_refused_window(refused_window, adapter, fallback_error)
                    order.record_failure(fallback_error, adapter)
                    if _stops_after_request_refusals(
                        model_id, attempts
                    ) or _stops_after_endpoint_fault(model_id, attempts):
                        break
                    continue
                finally:
                    self._health_registry.end_dispatch(fallback_claim)
            _raise_surfaced_error(attempts, failed_attempts)
        finally:
            # Every exit, cancellation included: a claim the request keeps is a
            # cooldown the endpoint spends invisible to selection. Released after
            # the fallback loop rather than inside it because the loop revisits
            # ``primary`` only for its retry, which hands the claim back itself --
            # holding it that long costs nothing, and an early release would let
            # a second probe start while this one is still on the wire.
            self._health_registry.end_dispatch(primary_claim)
            release_errors(attempt.error for attempt in attempts)
            attempts.clear()

    async def stream_chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> AsyncIterator[Any]:
        """Stream chat completion with automatic fallback.

        Args:
            model_id: Model identifier.
            messages: Chat messages in OpenAI format.
            routing_options: Router-owned controls such as an explicit provider pin
                and required input modalities.
            **params: Additional parameters for the adapter.

        Yields:
            SSE chunks from the adapter.

        Raises:
            ValueError: If no route configured for model.
        """
        pin_provider = self._resolve_pin_provider(routing_options, params)
        preferred_endpoint_id = (
            routing_options.preferred_endpoint_id if routing_options is not None else None
        )
        endpoint_scope = routing_options.endpoint_scope if routing_options is not None else None
        allow_fallback = routing_options.allow_fallback if routing_options is not None else True
        require_target = routing_options.require_target if routing_options is not None else False
        use_affinity = routing_options.affinity if routing_options is not None else True
        batch = routing_options.batch if routing_options is not None else False
        caller_role = routing_options.caller_role if routing_options is not None else None
        model_role_exempt = (
            routing_options.model_role_exempt if routing_options is not None else False
        )
        affinity_key = (
            (routing_options.affinity_key or None) if routing_options is not None else None
        )
        caller_id = routing_options.caller_id if routing_options is not None else None
        caller_label = routing_options.caller_label if routing_options is not None else None
        required_modalities = (
            routing_options.required_modalities if routing_options is not None else frozenset()
        )
        prefill_tokens = estimate_prefill_tokens(
            messages,
            tools=params.get("tools"),
            response_format=params.get("response_format"),
        )
        # Which conversation this is, so a caller's unrelated prompt cannot
        # inherit another's warm-prefix discount (see _dispatch_priority).
        fingerprint = conversation_fingerprint(
            messages,
            tools=params.get("tools"),
            response_format=params.get("response_format"),
        )
        # Proof, for the next turn, that it really contains this prompt -- for
        # the attempts whose endpoint reads it (see _PromptAnchor).
        anchors = _PromptAnchor(messages)
        primary = None
        primary_claim = None
        lease = None
        try:
            with self._prefill_load.routing_transaction():
                primary, primary_claim = self._select_and_claim_adapter(
                    model_id,
                    pin_provider=pin_provider,
                    required_modalities=required_modalities,
                    prefill_tokens=prefill_tokens,
                    preferred_endpoint_id=preferred_endpoint_id,
                    endpoint_scope=endpoint_scope,
                    require_target=require_target,
                    fingerprint=fingerprint,
                    use_affinity=use_affinity,
                    batch=batch,
                    affinity_key=affinity_key,
                )
                if primary is not None:
                    lease = self._acquire_lease(primary, prefill_tokens, affinity_key, fingerprint)
        except BaseException:
            if primary_claim is not None:
                self._health_registry.end_dispatch(primary_claim)
            raise
        if not primary:
            if pin_provider:
                raise ProviderPinError(
                    f"Pinned provider '{pin_provider}' not found for model {model_id}"
                )
            raise ValueError(f"No route configured for model {model_id}")
        try:
            leaf = self.bind_execution(primary, routing_options, model_id, primary_claim)
        except BaseException:
            self._prefill_load.release(lease)
            raise
        execution = leaf.adapter
        # As in chat_completion: outside the routing transaction.
        lease.anchor = anchors.for_endpoint(execution)
        primary_plan = self._primary_offload(
            model_id,
            primary,
            pin_provider=pin_provider,
            allow_fallback=allow_fallback,
            endpoint_scope=endpoint_scope,
            required_modalities=required_modalities,
            prefill_tokens=prefill_tokens,
            batch=batch,
            caller_role=caller_role,
        )
        # For every stream of this request, whatever its offload plan says.
        engine_queue_limit = self._engine_queue_limit(model_id)
        chunks_yielded = False
        # The latest attempt's upstream stream; closed when this generator ends.
        stream: AsyncIterator[Any] | None = None
        primary_report = _DispatchReport(self._prefill_load)
        primary_report.attach(lease)
        # Emptied on every exit, as in chat_completion.
        attempts: list[_RouteAttempt] = []
        try:
            primary_endpoint_id = endpoint_id_for_adapter(primary)
            if primary_plan.reason is not None:
                self._log_offload(model_id, primary, primary_plan.reason, primary_plan.policy, ())
            primary_watch = self._watch_for(primary, primary_plan.policy, primary_plan.deadline)
            primary_report.watch = primary_watch
            with attempt_context.push_attempt_state(
                model=model_id,
                provider=execution.config.provider,
                priority=self._dispatch_priority(
                    execution,
                    primary_endpoint_id,
                    prefill_tokens,
                    affinity_key,
                    fingerprint,
                    messages,
                ),
                queue_deadline=primary_plan.deadline,
                dispatch_watch=primary_report,
                engine_hold=self._hold_for(engine_queue_limit),
            ):
                # Emit synthetic _routing chunk so completions.py can recover
                # the upstream provider/base_url/endpoint_id for DB logging.
                # Without this, attempt context pushed inside this block is
                # invisible to the parent coroutine when the stream is consumed
                # via an asyncio.create_task reader, and api_logs ends up with
                # provider="router" and cost_usd=NULL.
                first = True
                stream = aiter(leaf.stream_chat_completion(messages, **params))
                # Charged before the first yield so the lease brackets the whole
                # upstream interaction: a generator abandoned after the routing
                # chunk still unwinds through this method's finally.
                yield routing_chunk(execution, offload=primary_plan.reason)
                if primary_watch is not None:
                    held = await self._await_first_token(stream, primary_watch)
                    if held and has_non_empty_content(held[-1]):
                        # The loop below's first-token bookkeeping, for a
                        # first token that arrived while it was being awaited.
                        first = False
                        self._on_success(primary_endpoint_id, caller_id=caller_id)
                        self._prefill_load.release(lease, prefill_confirmed=True)
                    for chunk in held:
                        yield chunk
                        chunks_yielded = True
                async for chunk in stream:
                    if first and has_non_empty_content(chunk):
                        # Providers may emit keep-alives or empty terminal chunks.
                        first = False
                        # Consider first non-empty token as a success signal for availability.
                        self._on_success(primary_endpoint_id, caller_id=caller_id)
                        # First token means the prompt is resident and this
                        # endpoint is decoding, not prefilling. Holding the
                        # lease for the whole stream would let a long cheap
                        # decode read as prefill pressure and push traffic away
                        # from an endpoint that is no longer busy prefilling.
                        self._prefill_load.release(lease, prefill_confirmed=True)
                    yield chunk
                    chunks_yielded = True
            return
        except AllCircuitsOpenError as circuit_exc:
            prior_err = getattr(circuit_exc, "prior_upstream_error", None)
            if isinstance(prior_err, Exception):
                self._prefill_load.release(lease)
                self._on_failure(
                    endpoint_id_for_adapter(primary),
                    reason="stream_exception",
                    detail=operator_safe_error(prior_err),
                    exc=prior_err,
                    caller_id=caller_id,
                    caller_label=caller_label,
                )
                prior_failed = [failed_attempt(execution, prior_err)]
                prior_attempts = [
                    _RouteAttempt(
                        primary,
                        prior_err,
                        primary_plan.reason,
                        primary,
                        primary_report.sent,
                    )
                ]
                if not hasattr(circuit_exc, "_routing"):
                    circuit_exc._routing = {  # type: ignore[attr-defined]
                        "provider": execution.config.provider,
                        "base_url": execution.config.base_url,
                        "endpoint_id": endpoint_id_for_adapter(primary),
                        "failed_attempts": prior_failed,
                    }
                if isinstance(getattr(circuit_exc, "_routing", None), dict):
                    _mark_offload(circuit_exc._routing, prior_attempts)  # type: ignore[attr-defined]
            raise
        except Exception as primary_error:
            # Primary is done either way; release before the fallback attempts
            # so its backlog does not shadow it for the rest of this request.
            self._prefill_load.release(lease)
            self._on_failure(
                endpoint_id_for_adapter(primary),
                reason="stream_exception",
                detail=operator_safe_error(primary_error),
                exc=primary_error,
                caller_id=caller_id,
                caller_label=caller_label,
            )
            failed_attempts = [failed_attempt(execution, primary_error)]
            # Kept in step with ``failed_attempts`` because that list holds only
            # rendered strings; ``_raise_surfaced_error`` below needs the exception
            # objects to decide which failure the caller is told about.
            attempts.append(
                _RouteAttempt(
                    primary, primary_error, primary_plan.reason, primary, primary_report.sent
                )
            )
            # Attach routing to the surfaced error so the error-log path can
            # attribute the failure to the real upstream. Unlike the
            # non-streaming twin below, this generator never gets a chance to
            # set resp["_routing"] on success, so the consumer instead tracks
            # provider via in-band routing_chunk SSE events -- but those are
            # emitted before each fallback attempt even starts (so routing
            # metadata is visible across the asyncio.create_task reader
            # boundary), and the consumer keeps overwriting its provider with
            # the latest one seen. When every attempt fails without yielding
            # content, that leaves the last (lowest-priority) fallback
            # attributed instead of the attempt whose error is what's actually
            # surfaced below. Setting exc._routing here mirrors
            # chat_completion's pattern and takes priority over the consumer's
            # SSE-derived guess. Covers the two re-raise points below that are
            # pinned to primary (pin mode, and a stream already committed to
            # primary); the all-providers-failed exit may surface a fallback's
            # error instead, and ``_raise_surfaced_error`` attaches that one's
            # block. failed_attempts is stored by reference either way, so
            # whichever block is surfaced reflects every fallback attempt
            # appended after this point.
            if not hasattr(primary_error, "_routing"):
                primary_error._routing = {  # type: ignore[attr-defined]
                    "provider": execution.config.provider,
                    "base_url": execution.config.base_url,
                    "endpoint_id": endpoint_id_for_adapter(primary),
                    "failed_attempts": failed_attempts,
                }
            primary_routing = getattr(primary_error, "_routing", None)
            if isinstance(primary_routing, dict):
                # A primary that is the offload route was offloaded however
                # the request ends.
                _mark_offload(primary_routing, attempts)
            # Pin mode: never fallback — re-raise immediately.
            if pin_provider:
                raise primary_error
            # Whoever walks the fallbacks, the next request must not come back to
            # the endpoint that failed. An admission decline is no failure of it.
            if use_affinity and not isinstance(primary_error, EngineDeclined):
                self._drop_affinity(
                    model_id,
                    endpoint_id_for_adapter(primary),
                    affinity_key=affinity_key,
                )
            if not allow_fallback:
                # The caller owns the candidate order and dispatches one attempt
                # per candidate, so walking the rest of the route here would try
                # candidates out of the order it planned -- and would try the
                # same candidate twice, once here and once from the caller.
                raise primary_error
            # Once any chunk has been yielded to the client the SSE stream
            # has committed to a single provider. Falling back here would
            # produce a corrupt response: duplicate role/system events from
            # the second provider, mid-message provider switch, and
            # mismatched token-usage totals. Re-raise instead so the caller
            # closes the stream — the partial response is the lesser harm.
            if chunks_yielded:
                raise primary_error
            refused_window = _widest_refused_window(None, primary, primary_error)
            # Same candidates, same order, same offload placement, same retry
            # of a route cut short for it and same context-window skip as the
            # non-streaming loop -- see ``_fallback_order``.
            order, offload_policy = self._fallback_order(
                model_id,
                primary,
                endpoint_scope=endpoint_scope,
                required_modalities=required_modalities,
                prefill_tokens=prefill_tokens,
                batch=batch,
            )
            order.record_failure(primary_error, primary)
            while (candidate := order.next()) is not None:
                adapter, offload_reason = candidate
                if _skips_for_context_window(model_id, adapter, refused_window):
                    continue
                adapter_endpoint_id = endpoint_id_for_adapter(adapter)
                # Resolved before the claim, for the same reason as the
                # non-streaming loop: an unusable binding costs no probe slot.
                execution = execution_adapter(adapter, routing_options)
                leaf = self._leaf_for(
                    self.binding_for(execution, model_id),
                    caller_role=caller_role,
                    model_role_exempt=model_role_exempt,
                )
                if adapter is primary:
                    # The primary's retry: its claim goes back first, as in the
                    # non-streaming loop.
                    self._health_registry.end_dispatch(primary_claim)
                    primary_claim = None
                # Synthetic routing chunks are emitted only after circuit
                # admission so an open automatic fallback is never exposed as
                # an attempted upstream. Explicit pinning returned above. The
                # claim is taken here because this loop dispatches in the same
                # iteration, and handed back by this generator's outermost
                # ``finally`` -- the one unwind a client disconnect still runs.
                fallback_claim = self._health_registry.begin_dispatch(adapter_endpoint_id)
                if fallback_claim is None:
                    continue
                if offload_reason is not None:
                    self._log_offload(
                        model_id, adapter, offload_reason, offload_policy, failed_attempts
                    )
                fallback_report = _DispatchReport(self._prefill_load)
                try:
                    # The offload attempt queues normally and is not watched:
                    # there is nowhere left to send it.
                    queue_deadline = (
                        None
                        if offload_reason is not None
                        else self._queue_deadline(
                            order.offload_pending,
                            offload_policy,
                            refused_window=refused_window,
                            caller_role=caller_role,
                        )
                    )
                    fallback_watch = self._watch_for(adapter, offload_policy, queue_deadline)
                    fallback_report.watch = fallback_watch
                    with attempt_context.push_attempt_state(
                        model=model_id,
                        provider=execution.config.provider,
                        priority=self._dispatch_priority(
                            execution,
                            adapter_endpoint_id,
                            prefill_tokens,
                            affinity_key,
                            fingerprint,
                            messages,
                        ),
                        queue_deadline=queue_deadline,
                        dispatch_watch=fallback_report,
                        engine_hold=self._hold_for(engine_queue_limit),
                    ):
                        first = True
                        # Before the transaction: a pass over the whole prompt.
                        fallback_anchor = anchors.for_endpoint(execution)
                        with self._prefill_load.routing_transaction():
                            lease = self._acquire_lease(
                                adapter, prefill_tokens, affinity_key, fingerprint, fallback_anchor
                            )
                        fallback_report.attach(lease)
                        stream = aiter(leaf.stream_chat_completion(messages, **params))
                        # This attempt's reason when it is the offload route,
                        # else that of an offload route that failed before it:
                        # the request was offloaded whichever route answers.
                        earlier_offload, earlier_offload_endpoint = _offload_marker(attempts)
                        yield routing_chunk(
                            execution,
                            fallback=True,
                            failed_attempts=failed_attempts,
                            offload=offload_reason or earlier_offload,
                            offload_endpoint_id=earlier_offload_endpoint,
                        )
                        if fallback_watch is not None:
                            held = await self._await_first_token(stream, fallback_watch)
                            if held and has_non_empty_content(held[-1]):
                                first = False
                                self._on_success(adapter_endpoint_id, caller_id=caller_id)
                                self._prefill_load.release(lease, prefill_confirmed=True)
                            for chunk in held:
                                yield chunk
                                chunks_yielded = True
                        async for chunk in stream:
                            if first and has_non_empty_content(chunk):
                                first = False
                                self._on_success(adapter_endpoint_id, caller_id=caller_id)
                                self._prefill_load.release(lease, prefill_confirmed=True)
                            yield chunk
                            chunks_yielded = True
                    return
                except AllCircuitsOpenError as circuit_exc:
                    prior_err = getattr(circuit_exc, "prior_upstream_error", None)
                    if isinstance(prior_err, Exception):
                        attempt = _RouteAttempt(
                            execution,
                            prior_err,
                            offload_reason,
                            adapter,
                            fallback_report.sent,
                        )
                        self._on_failure(
                            adapter_endpoint_id,
                            reason="stream_exception",
                            detail=operator_safe_error(prior_err),
                            exc=prior_err,
                            charge=_charges_breaker(attempts, attempt),
                            caller_id=caller_id,
                            caller_label=caller_label,
                        )
                        failed_attempts.append(failed_attempt(execution, prior_err))
                        attempts.append(attempt)
                        if not hasattr(circuit_exc, "_routing"):
                            circuit_exc._routing = {  # type: ignore[attr-defined]
                                "provider": execution.config.provider,
                                "base_url": execution.config.base_url,
                                "endpoint_id": adapter_endpoint_id,
                                "fallback": True,
                                "failed_attempts": failed_attempts,
                            }
                        if isinstance(getattr(circuit_exc, "_routing", None), dict):
                            _mark_offload(circuit_exc._routing, attempts)  # type: ignore[attr-defined]
                    raise
                except Exception as fallback_error:
                    attempt = _RouteAttempt(
                        execution, fallback_error, offload_reason, adapter, fallback_report.sent
                    )
                    self._on_failure(
                        adapter_endpoint_id,
                        reason="stream_exception",
                        detail=operator_safe_error(fallback_error),
                        exc=fallback_error,
                        charge=_charges_breaker(attempts, attempt),
                        caller_id=caller_id,
                        caller_label=caller_label,
                    )
                    failed_attempts.append(failed_attempt(execution, fallback_error))
                    attempts.append(attempt)
                    del attempt
                    # Once this fallback provider's bytes reached the client the
                    # SSE stream has committed to it (same invariant as the
                    # primary path above). Re-raise instead of splicing yet
                    # another provider into the same response.
                    if chunks_yielded:
                        # With the block the primary gets for the same
                        # re-raise, so the error log names this attempt, and
                        # says so when it was the offload route that broke.
                        if not hasattr(fallback_error, "_routing"):
                            fallback_error._routing = {  # type: ignore[attr-defined]
                                "provider": execution.config.provider,
                                "base_url": execution.config.base_url,
                                "endpoint_id": adapter_endpoint_id,
                                "fallback": True,
                                "failed_attempts": failed_attempts,
                            }
                        fallback_routing = getattr(fallback_error, "_routing", None)
                        if isinstance(fallback_routing, dict):
                            _mark_offload(fallback_routing, attempts)
                        raise
                    refused_window = _widest_refused_window(refused_window, adapter, fallback_error)
                    order.record_failure(fallback_error, adapter)
                    if _stops_after_request_refusals(
                        model_id, attempts
                    ) or _stops_after_endpoint_fault(model_id, attempts):
                        break
                    continue
                finally:
                    # Covers the attempt that never reached a first token.
                    self._prefill_load.release(lease)
                    # Per attempt, not once at the end: the loop overwrites
                    # ``fallback_claim`` on every iteration, so a claim left for
                    # the outer unwind would be the last one only, and every
                    # earlier attempt's probe would sit out its whole deadline.
                    self._health_registry.end_dispatch(fallback_claim)
            _raise_surfaced_error(attempts, failed_attempts)
        finally:
            # Backstop for every exit this generator has: an upstream error
            # before the first token, and — the case that actually leaks in
            # production — a client disconnect, which closes the generator
            # mid-stream and would otherwise strand the lease forever, making
            # the endpoint look permanently busy to every later request.
            self._prefill_load.release(lease)
            # Same unwind, same reason, for the probe: GeneratorExit and
            # CancelledError miss the ``except Exception`` above, and a stream
            # that yields nothing but keep-alives never records a success, so
            # this is the only release an abandoned probe gets. Without it one
            # hung-up client costs a *healthy* single-route model a full cooldown
            # of 503s.
            self._health_registry.end_dispatch(primary_claim)
            release_errors(attempt.error for attempt in attempts)
            attempts.clear()
            # A caller that stops between chunks leaves the stream suspended, not
            # ended. Closing it here ends the upstream request and gives back its
            # outbound slot at once; dropping it would leave both to the event
            # loop, some time later.
            await close_stream(stream)
