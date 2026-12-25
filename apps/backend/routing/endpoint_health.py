"""Endpoint health, passive availability, and circuit-breaker state."""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import aiohttp

from routing.engine_wait import EngineWaitExpired
from routing.observability import (
    EndpointHealthAlertSink,
    NullHealthAlertSink,
    TaskTracker,
    noop_task_tracker,
)
from routing.usage_limit import MIN_ALERT_GAP, detect_usage_limit
from serving.adapters.key_pool import KeyPoolEmpty, KeyPoolExhausted, KeyPoolRoleRestricted
from serving.adapters.upstream_limiter import UpstreamSaturated
from serving.exceptions import (
    UpstreamModelQueued,
    UpstreamRequestTimedOut,
    UpstreamStreamIdleError,
    operator_safe_error,
)
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

# Keep the established logger namespace during this behavior-preserving
# extraction so existing log filters continue to see circuit events.
logger = get_logger("routing.routers")

# Strong references to fire-and-forget Slack alert tasks. asyncio holds only
# weak refs to scheduled tasks, so without this set the GC may cancel an alert
# mid-flight (e.g. when the breaker that scheduled it is dropped). Tasks
# remove themselves via add_done_callback once they finish.
_ALERT_TASKS: set[asyncio.Task[bool]] = set()

# Bound on the number of distinct callers tracked per circuit breaker for a
# single failure streak. Caps memory when a long outage spans many callers;
# callers already being tracked keep accumulating their failure counts.
_MAX_TRACKED_CALLERS = 50
# How many of the hardest-hit callers to name explicitly in the circuit-open alert.
_CALLERS_IN_ALERT = 10

# What the tracked list *is*: whose requests were failing while the streak ran.
# That is blast radius, and only sometimes cause. It used to be published as
# "offending_users", which asserts cause unconditionally -- a staging endpoint
# dropping SSE streams mid-response paged with eleven names under "Offending
# Users" when every one of them was a casualty, and the first move it invited
# was to go looking at those accounts.
#
# By construction the list leans the wrong way for blame: genuine client errors
# never reach the breaker at all (see ``client_error_skip_breaker``), so the
# callers who *can* appear are disproportionately ones whose requests were
# killed by something they did not send. Rather than drop the list -- knowing
# who was hit, and how hard, is what sizes an incident -- name it for what it is.
#
# Deliberately no cause verdict rides along, not even for a usage limit. The
# counter cannot support one: ``on_success`` clears it, so for a spent plan
# quota the callers who spent it are erased and only those who arrived after
# exhaustion remain. A verdict computed here would name a set chosen to exclude
# the actual cause -- the same inversion, restated as a sentence. The streak's
# ``upstream_error`` carries the cause reading; this field carries the reach.
#
# The count is an upper bound on harm, not a measure of it: a failure is
# recorded against the endpoint before fallback is attempted, so a caller named
# here may still have been served a complete response by another endpoint.

# One caller cannot open a circuit that is serving everybody else.
#
# A breaker counts failures, and on its own a failure cannot say whether the
# endpoint broke or the request did. Most request faults announce themselves as
# a 4xx and never reach the breaker (``client_error_skip_breaker``), but not all
# of them do: a prompt the engine falls over on comes back as a 5xx or a dropped
# connection, a generation that outruns a timeout as no status at all. And the
# caller whose request it was sends it again -- coding agents retry exactly
# those failures, after a short backoff. Three of them were enough to open the
# circuit, and on a model whose only live route was that endpoint every other
# caller got ``AllCircuitsOpenError`` for a cooldown, then again whenever the
# same caller's next retry took the half-open probe and failed it: one account
# could keep a model off the air for everyone.
#
# So the breaker tells callers apart, by the identity ``_caller_key`` reads. A
# caller's failure on an endpoint counts, as before. Until the endpoint next
# serves that caller, and for at most ``CIRCUIT_CALLER_WINDOW_SECONDS`` after
# that counted failure, its further failures there are skipped if the endpoint
# has served somebody else since: an endpoint that served others in between
# has said something about that caller, not about itself. A skipped failure is
# logged as ``caller_repeat_skip_breaker`` and leaves availability, the streak
# and the circuit alone, as a client error does. Once the window is up the
# caller's next failure counts again, so it is heard at most once a window.
#
# The evidence has to come after the counted failure. A success from before it
# says nothing about whether the endpoint is up now, and taking it as evidence
# would excuse every failure for a window after an outage began. An outage
# serves nobody, so every failure in it counts, whoever sends it: the circuit
# opens, and a failed half-open probe reopens it, as fast as they always did.
# The exception is a caller whose failure the endpoint had already served
# others around before the outage, whose repeats stay skipped: a probe it
# fails passes to the next caller. Equally, a caller's failures with nobody
# served in between all count -- a burst from one caller looks, from here,
# like the start of an outage -- though they cannot open the circuit until
# somebody else's failure joins them (next comment). A failure with no caller
# attached always counts, and so does a credential rejection, which is never
# the caller's (``_AUTH_MISCONFIG_STATUSES``).
#
# Bound on the callers one endpoint remembers as charged and not yet served
# since. Past it the oldest is forgotten, which only makes that caller's next
# failure count again -- what every failure did before callers were told apart.
_MAX_CHARGED_CALLERS = 1024

# Nor can one caller open a circuit with nobody else around.
#
# The rule above needs somebody else to be served, and a quiet endpoint serves
# nobody else: a local model with one active user. There a caller retrying a
# request the engine fails on still opened the circuit on its third try -- with
# nobody served in between, every failure counted -- and whoever arrived next
# got ``AllCircuitsOpenError`` for a cooldown, then again whenever that caller's
# next retry took the half-open probe and failed it.
#
# So a failure that stands alone does not open the circuit. It stands alone when
# it is a caller's (``_caller_key``), that caller's request could have caused it
# (``_request_may_be_at_fault``), and no other source has a counted failure on
# the endpoint since the endpoint's last success or within
# ``CIRCUIT_CALLER_WINDOW_SECONDS``. It still extends the run of consecutive
# failures, so the first failure from anyone else on top of it opens the circuit
# at once: an endpoint that fails everyone who tries is down however few try. It
# does not reach availability, which its run would otherwise leave sagging under
# the floor, where one unrelated failure from anyone would open the circuit. It
# is logged as ``lone_caller_hold_breaker``.
#
# No request could have caused a credential rejection, a rate limit on the
# gateway's account or a connection that was never made, and a failure with no
# caller attached is nobody's request. Each of those can open the circuit on its
# own, as before, so an engine that is down still leaves rotation on its third
# refused connection whoever is calling. ``CIRCUIT_CALLER_WINDOW_SECONDS=0``
# stops telling callers apart here too: every counted failure can open the
# circuit.
#
# Upstream statuses that limit the gateway's account, which every caller
# shares, so no one request can have caused them.
_ACCOUNT_LIMIT_STATUSES = frozenset({429})

# Upstream statuses that can only mean the *gateway's* configured credential was
# rejected, whoever the provider is. The client's own credential is validated by
# serving.servers.auth before routing, so by the time an adapter runs the only
# credential in play is the one this deployment configured (a
# catalog route's ``api_keys``). 401 (WWW-Authenticate) and 407 (Proxy-Authenticate) are
# unambiguous credential challenges, so an outage here is 100% fatal for every
# user until an operator fixes the key — never a per-request client mistake.
#
# 403 is deliberately NOT here, even though a gateway-owned endpoint's 403 is the
# same class of fault. Remote providers overload 403 for per-request rejections —
# content policy, safety blocks, region/IP restrictions — where the upstream is
# healthy and correctly refused one prompt, so escalating those would reinstate
# the "one user's bad request opens the circuit for everyone" cascade the
# client-error exemption exists to prevent. Scoping the escalation to
# gateway-owned endpoints needs an ownership signal, and the only one available
# at this call site is the ``endpoint_id`` string, which cannot carry it:
#
# - ``serving.servers.registry._make_provider_id`` stamps ``:local-<port>`` only
#   for hosts in its four-entry ``_LOCAL_HOSTS`` set, so a gateway-owned server on
#   the LAN (``http://10.0.0.5:8000`` -> ``:10-api``) reads as remote.
# - Conversely the identifier is not authoritative: admin runtime routes carry a
#   ``route_id`` that ``_runtime_route_id_for_target`` only checks against other
#   providers' generated forms, so any value that ends in ``:local-<digits>``
#   would be honoured here as gateway-owned whatever its base_url.
#
# Deriving ownership from the endpoint's base_url instead would mean threading it
# (or an explicit ownership flag) through ``record_failure`` at every router,
# RouteWise, and hedging call site — new plumbing on the failure path to widen an
# escalation whose absence is tolerated: 402 and 403 are key-specific for
# ``KeyPool``, so an endpoint answering either to everyone mutes its keys and
# then fails with ``KeyPoolExhausted`` — a local precondition refusal (nothing
# was sent) that endpoint health never counts (see ``record_failure``). The
# mutes keep the account quiet while they last, every upstream status lands in
# ``api_logs``, and the key-pool exhaustion burst rule pages, per endpoint, when
# the refusals pile up. So 402/403 keep the client-error exemption, and only the
# unambiguous credential challenges escalate.
_AUTH_MISCONFIG_STATUSES = frozenset({401, 407})

# Cooldown for the upstream-auth page. Matches the circuit-open alert so a
# persistent misconfiguration re-pages on the same cadence.
_AUTH_ALERT_COOLDOWN_SEC = 300

# Minimum spacing between an endpoint's plan-usage pages, in seconds. Same floor
# the parser applies to its suppression deadlines, held here as the epoch-clock
# comparison the breaker needs.
_MIN_ALERT_GAP_SEC = MIN_ALERT_GAP.total_seconds()

# The ``state_changes.circuit_open`` block of the alert rules, installed at startup
# by ``serving.servers.bootstrap`` and read here on every page. Four fields
# matter to this module:
#
# ``page_on_usage_limit`` — whether a subscription usage-limit trip pages at
#   all. A deployment that runs on subscription plans exhausts them as a matter
#   of course: the page names nothing an operator can act on — no key rotation
#   or restart shortens the provider's window — and the endpoint re-arms itself
#   when it resets, so such a deployment can drop the page entirely. Default
#   True keeps the one-page-per-outage behaviour. Non-usage-limit trips page
#   regardless — this gate is scoped to outages the parser recognizes as a plan
#   window running dry.
# ``enabled`` — whether the circuit-open page is raised at all.
# ``cooldown_sec`` — the spacing between repeats of one provider's page, which
#   until now was a literal 300 here and ignored whatever the alert rules asked for.
# ``settle_sec`` — how long a circuit must stay closed before its incident
#   closes and "Recovered" is posted, so a flapping endpoint is one incident.

# Title of the upstream-auth page. Shared by the firing and resolving edges so
# the recovery card reads as the same incident ("Recovered: <title>").
_AUTH_ALERT_TITLE = "Upstream rejected gateway credential"

# Minimum spacing between *scheduling* upstream-auth pages for one endpoint. The
# condition fails 100% of requests, so without this every request would schedule a
# send and pay ``alert_slack``'s snooze lookup only to be dropped by the cooldown
# above. Deliberately far shorter than that cooldown so a page dropped by an
# unreachable sink is retried in seconds rather than after five minutes.
_AUTH_ALERT_SCHEDULE_INTERVAL_SEC = 5.0


def _auth_alert_key(endpoint_id: str) -> str:
    """Return the transition/dedupe key for one endpoint's upstream-auth incident.

    One key per endpoint: a wrong key on one local proxy must not mute or resolve
    another endpoint's rejection. Shared by the firing and resolving edges, since
    the tracker matches them by key. It is also what orders them: ``alert_slack``
    serializes per dedupe key, so one endpoint's page and its recovery cannot
    overtake each other while another endpoint's outage still pages immediately.
    """
    return f"upstream_auth:{endpoint_id}"


def _reason_str(s: str) -> str:
    return s if s and len(s) < 64 else "error"


def _iso_utc(epoch: float) -> str:
    """Render an epoch-seconds instant as an ISO-8601 UTC string."""
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def http_status_of(exc: BaseException) -> int | None:
    """Best-effort extract of an upstream HTTP status code from an exception.

    Adapters surface upstream HTTP errors as exceptions that carry the status on
    one of a few attributes depending on the client library (aiohttp's
    ``ClientResponseError`` uses ``.status``; others use ``.status_code`` or
    ``.code``). Duck-type rather than importing the HTTP client into the routing
    layer. Returns ``None`` when no status is present (e.g. a timeout or
    connection error, which is a genuine upstream fault).
    """
    for attr in ("status", "status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    # httpx / requests carry the status on a nested response object.
    response = getattr(exc, "response", None)
    if response is not None:
        for attr in ("status_code", "status"):
            val = getattr(response, attr, None)
            if isinstance(val, int) and 100 <= val <= 599:
                return val
    return None


# The name this module and ``routing.routers`` read it by.
_http_status_of = http_status_of


def _is_auth_misconfig(status: int | None) -> bool:
    """Return whether ``status`` means this gateway's own credential was rejected.

    Such a rejection is not a client error: the caller never supplies the
    upstream credential, so no request the user could have sent would have
    succeeded. It is a deployment-wide fault and must reach the breaker and an
    operator, which is why it is excluded from the client-error exemption below.

    Provider-independent by construction — see ``_AUTH_MISCONFIG_STATUSES`` for
    why only the unambiguous credential challenges qualify.
    """
    return status is not None and status in _AUTH_MISCONFIG_STATUSES


def is_client_error_status(status: int | None) -> bool:
    """Return whether an upstream ``status`` blames the request rather than the endpoint.

    The breaker's client-error exemption, read off a status alone so that a
    status carried away from its exception (``RoutingObservation.status_code``,
    a ``failed_attempts`` record) is classified the same way.
    """
    if status is None or not (400 <= status < 500):
        return False
    # 408 and 429 signal upstream slowness/overload, not a malformed request.
    if status in (408, 429):
        return False
    # Auth statuses reject the gateway's credential, not the user's request.
    return not _is_auth_misconfig(status)


def _is_client_error(exc: BaseException) -> bool:
    """Return whether ``exc`` is a client error that must not trip the breaker."""
    return is_client_error_status(_http_status_of(exc))


def _uncharged_failure_event(exc: BaseException) -> str | None:
    """Return the log event of a failure no endpoint is charged with, or None.

    Each of these ends an attempt without saying anything against the endpoint:
    nothing was sent, or the endpoint answered exactly as it is meant to.
    ``EndpointHealthRegistry.record_failure`` keeps them out of the breaker, and
    :func:`failure_may_lose_prefix_cache` reads the same classification, so the
    two cannot disagree about which failures are the endpoint's.
    """
    if isinstance(exc, KeyPoolRoleRestricted):
        # The endpoint holds no key this caller's *tier* may spend, but it is
        # still serving the tiers that own those keys — nothing was even sent
        # upstream. Counting it would let a burst of lower-tier traffic open
        # the circuit and strip reserved capacity from the callers it was
        # reserved for, re-tripping on every half-open probe. Filtered here
        # rather than per-router so the FixedRouter, RouteWise and hedging
        # paths all inherit it.
        return "role_restricted_skip_breaker"
    if isinstance(exc, KeyPoolEmpty):
        # The endpoint's pool holds no key at all, typically because the
        # provider's last key, or the one key the route pins, was deleted or
        # disabled. Nothing was sent, so it says nothing about the endpoint,
        # and charging it would open the circuit and hold the route out for a
        # cooldown after it holds a key again.
        # A label of its own so operators can tell a missing key from muted
        # ones; the key-pool exhaustion burst rule counts both.
        return "key_pool_empty_skip_breaker"
    if isinstance(exc, KeyPoolExhausted):
        # Every key this endpoint could use is muted (the tail of a provider
        # 429/auth storm), removed, or already tried by this request, so
        # ``acquire()`` refused before anything was sent. The pool's own
        # mutes are what keep traffic off a struggling provider while they
        # last, and the failures that did the muting were counted when they
        # happened, so a real outage still opens the circuit from its own
        # evidence. Charging the echo instead let one muted key pool open
        # the circuit on every route sharing the provider's keys — streams
        # died in ``AllCircuitsOpenError`` and every half-open probe
        # re-tripped while the mutes outlived the cooldown (issue #1440:
        # 462 dead streams in a 59h prod window). Filtered here rather than
        # per-router so the FixedRouter, RouteWise and hedging paths all
        # inherit it, mirroring the role-restricted case above.
        return "key_pool_exhausted_skip_breaker"
    if isinstance(exc, UpstreamSaturated):
        # This gateway declined to open another concurrent request against
        # the provider account behind this endpoint (see
        # ``serving.adapters.upstream_limiter``). Nothing was sent, so the
        # endpoint answered nothing and must not be charged for it — the
        # same reading as the role-restricted case above, for a limit this
        # process imposed on itself rather than one the vendor imposed.
        #
        # Counting it would also be self-amplifying in a way a real upstream
        # failure is not. One bucket is shared by every endpoint on that
        # account, so a burst on one model would open the circuit on models
        # that never sent a byte; and an endpoint whose circuit is open is
        # skipped entirely, which is the opposite of what a concurrency
        # limiter is for — the point is to keep using the endpoint at a rate
        # it accepts. The request still fails over: the router's fallback
        # chain runs off the exception, not off this accounting.
        return "gateway_throttle_skip_breaker"
    if isinstance(exc, EngineWaitExpired):
        # The router cancelled this attempt because the engine had not
        # started it within the model's offload wait (``routing.engine_wait``),
        # and sent the request to the offload route. A queued request is not a
        # failure of the engine: it is busy, and the next request is still
        # sent to it. Counting it here would open the circuit on a burst of
        # load and hold the endpoint out for a cooldown long after its queue
        # drained.
        return "engine_wait_skip_breaker"
    if isinstance(exc, UpstreamModelQueued):
        # An on-demand deployment answered that the model is queued for
        # capacity (a cluster job waiting for a node). The endpoint is
        # working as designed, and while the job waits every request gets
        # this answer, so counting it would hold the circuit open, and page,
        # for as long as the queue does.
        return "model_queued_skip_breaker"
    if isinstance(exc, UpstreamRequestTimedOut):
        # The proxy in front of an on-demand deployment gave up on this one
        # request after its fixed per-request timeout, while the backend went
        # on serving the rest: a request asking for a long generation outruns
        # it. That is evidence about the request, not the endpoint. Counting it
        # let one caller's long generations open the circuit for every caller
        # of the model. A backend whose job has ended is reported by the proxy
        # as ``model_queued``, and a refused or dropped connection still counts.
        return "upstream_timeout_skip_breaker"
    if getattr(exc, "uncharged_policy_refusal", False) is True:
        # The outbound gate blocked the attempt before it was sent: the route,
        # its provider or the chosen key was taken out of service, or the
        # model's policy forbids it. Asked last, because the adapters put the
        # same mark on a refusal of their own key pool or account limit, and
        # those must keep the names above: the key-pool exhaustion burst rule
        # counts by them.
        return "security_policy_skip_breaker"
    return None


def failure_may_lose_prefix_cache(exc: BaseException | None) -> bool:
    """Return whether a failed attempt can mean its endpoint lost its prefix cache.

    A restart, an OOM or a container replaced under the same endpoint id empties
    the engine's radix cache, and from outside each looks like a 5xx or like no
    answer at all: a refused or reset connection, a disconnect, a timeout. Those
    are the failures this is true for, together with one that carries no
    exception to classify.

    False for the other failures no endpoint is charged with
    (``_uncharged_failure_event``: nothing was sent, or the engine is busy) and
    for every 4xx. An endpoint that answered with a status is up and holds what
    it held, so a client's malformed request, a 429 or a rejected credential is
    no evidence about its cache -- forgetting on one let any caller wipe every
    other caller's warm-prefix hints for that endpoint.
    """
    if exc is None:
        return True
    if isinstance(exc, UpstreamModelQueued):
        # Answered as designed, so the breaker leaves it alone, but the answer
        # is that the model is not running: whatever its engine had cached went
        # with the job that stopped.
        return True
    if _uncharged_failure_event(exc) is not None:
        return False
    status = _http_status_of(exc)
    return status is None or status >= 500


# Failures that mean the request never reached the endpoint: the connection was
# refused, could not be resolved or handshaken, or was not made within the
# connect bounds every upstream call carries (``serving.http.connect_bounded``).
_NEVER_REACHED_ENDPOINT: tuple[type[BaseException], ...] = (
    aiohttp.ClientConnectorError,
    aiohttp.ConnectionTimeoutError,
    ConnectionRefusedError,
)


def failed_handling_request(exc: BaseException) -> bool:
    """Return whether ``exc`` reads as an endpoint failing on a request it had received.

    A 5xx answer, or a connection that dropped once it was open -- a reset, a
    disconnect, a truncated body: what an engine that crashed, ran out of
    memory or restarted on the request looks like from outside, as well as an
    endpoint that would have failed any request. A router that walks on after
    such a failure cannot tell the two apart from one attempt, which is why the
    caller pairs this with whether the request had left the gateway, and bounds
    what one request may do on the strength of it.

    False for a failure to connect at all (``ClientConnectorError``: the request
    never reached the endpoint), for a timeout or a stalled stream (the endpoint
    is slow, not failing on the request), for every 4xx, and for every failure
    no endpoint is charged with (``_uncharged_failure_event``).
    """
    if _uncharged_failure_event(exc) is not None:
        return False
    status = _http_status_of(exc)
    if status is not None:
        return status >= 500
    return not isinstance(exc, (*_NEVER_REACHED_ENDPOINT, TimeoutError, UpstreamStreamIdleError))


def _request_may_be_at_fault(exc: BaseException | None, status: int | None) -> bool:
    """Return whether the request that met this failure could have caused it.

    False for a credential rejection (the gateway's key, never the caller's), a
    rate limit on the gateway's account, which every caller shares, and a
    connection that was refused or never made in time, so the request never
    reached the endpoint (``_NEVER_REACHED_ENDPOINT``). Anything else might be
    the request's doing: an engine can answer one prompt with a 5xx, crash or
    drop the connection on it, or take longer generating it than a timeout or
    the stream-idle ceiling allows -- the reason ``UpstreamRequestTimedOut`` is
    not charged at all.

    That last reading is not the opposite of :func:`failed_handling_request`,
    which asks another question: whether the endpoint *failed on* a request it
    had received, the signature of an engine a request crashes. A timeout is
    not that -- the endpoint was slow -- but whether the slowness was the
    request's or the endpoint's, one failure cannot say. See the module comment
    above ``_ACCOUNT_LIMIT_STATUSES``.
    """
    if _is_auth_misconfig(status) or status in _ACCOUNT_LIMIT_STATUSES:
        return False
    return not isinstance(exc, _NEVER_REACHED_ENDPOINT)


def _detail_str(s: str | None, *, limit: int = 500) -> str | None:
    """Normalize an upstream error message for inclusion in alerts."""
    if not s:
        return None
    if len(s) > limit * 2:
        s = s[: limit * 2]
    cleaned = " ".join(s.split())
    if not cleaned:
        return None
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def _fire_and_forget(coro: Any, *, task_tracker: TaskTracker = noop_task_tracker) -> bool:
    """Schedule an alert delivery without holding up the failing request.

    Keeps a strong reference for the task's lifetime (asyncio holds only weak
    ones) and closes the coroutine when there is no loop to run it on, so a sync
    caller — a unit test, or teardown — does not leak a never-awaited coroutine.

    Returns whether the delivery was actually scheduled, so a caller that set up
    state for the send (the breaker's in-flight guard) can roll it back.

    A *running* loop is required explicitly rather than inferred from
    ``ensure_future`` raising, because it does not raise whenever a loop object is
    merely current: it attaches the task to a loop nothing will ever run, and in
    the main thread ``asyncio.get_event_loop()`` will even create that loop
    (DeprecationWarning "There is no current event loop") instead of raising. The
    schedule then reports success while the delivery silently never happens, and
    the caller's rollback is skipped.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        return False
    task = loop.create_task(coro)
    _ALERT_TASKS.add(task)
    task.add_done_callback(_ALERT_TASKS.discard)
    task_tracker(task, name="alert_send")
    return True


def _monotonic() -> float:
    """Return the clock caller attribution reads.

    A seam so tests can age it: patching ``time.monotonic`` itself would move
    the event loop's clock as well.
    """
    return time.monotonic()


def _caller_key(caller_id: str | None = None) -> str | None:
    """An opaque, stable name for the caller behind one request.

    The caller is the account, not the key it presented, because one account may
    hold many keys. Hashed and cut short here: enough to tell callers apart in a
    log line and count them (``client_error_burst``), and in the breaker
    (``counts_caller_failure``), without naming the account.
    """
    if not caller_id:
        return None
    return hashlib.sha256(caller_id.encode()).hexdigest()[:12]


def _caller_str(caller_label: str | None = None) -> str | None:
    """Normalize a caller display label for the affected-caller list."""
    if not caller_label:
        return None
    normalized = " ".join(str(caller_label).split())
    return normalized or None


@dataclass(frozen=True, slots=True)
class EndpointHealthSettings:
    """Optional configuration overrides for endpoint health and circuit breakers.

    Fields left as ``None`` fall back to live environment variables (when unset
    in the applied store), explicit constructor kwargs, and hardcoded defaults.
    """

    ewma_alpha: float | None = None
    failure_threshold: int | None = None
    cooldown_seconds: float | None = None
    min_availability: float | None = None
    caller_window_seconds: float | None = None


_APPLIED_HEALTH_SETTINGS: EndpointHealthSettings | None = None


def load_endpoint_health_settings_from_lookup(
    lookup: Callable[[str], str | None],
) -> EndpointHealthSettings:
    """Build :class:`EndpointHealthSettings` from a ``key -> raw str | None`` lookup."""
    raw_alpha = lookup("ROUTER_HEALTH_EWMA_ALPHA")
    raw_threshold = lookup("CIRCUIT_FAILURE_THRESHOLD")
    raw_cooldown = lookup("CIRCUIT_COOLDOWN_SECONDS")
    raw_min_availability = lookup("CIRCUIT_MIN_AVAILABILITY")
    raw_caller_window = lookup("CIRCUIT_CALLER_WINDOW_SECONDS")
    return EndpointHealthSettings(
        ewma_alpha=float(raw_alpha) if raw_alpha is not None else None,
        failure_threshold=int(raw_threshold) if raw_threshold is not None else None,
        cooldown_seconds=float(raw_cooldown) if raw_cooldown is not None else None,
        min_availability=(
            float(raw_min_availability) if raw_min_availability is not None else None
        ),
        caller_window_seconds=(float(raw_caller_window) if raw_caller_window is not None else None),
    )


def apply_endpoint_health_settings(settings: EndpointHealthSettings | None) -> None:
    """Install *settings* as applied overrides, or clear back to env reads when ``None``."""
    global _APPLIED_HEALTH_SETTINGS
    _APPLIED_HEALTH_SETTINGS = settings


def _read_env_health_settings() -> EndpointHealthSettings:
    """Read raw endpoint health thresholds from the environment."""
    env_values = {
        "ROUTER_HEALTH_EWMA_ALPHA": os.getenv("ROUTER_HEALTH_EWMA_ALPHA"),
        "CIRCUIT_FAILURE_THRESHOLD": os.getenv("CIRCUIT_FAILURE_THRESHOLD"),
        "CIRCUIT_COOLDOWN_SECONDS": os.getenv("CIRCUIT_COOLDOWN_SECONDS"),
        "CIRCUIT_MIN_AVAILABILITY": os.getenv("CIRCUIT_MIN_AVAILABILITY"),
        "CIRCUIT_CALLER_WINDOW_SECONDS": os.getenv("CIRCUIT_CALLER_WINDOW_SECONDS"),
    }
    return load_endpoint_health_settings_from_lookup(env_values.get)


def _active_health_settings() -> EndpointHealthSettings:
    """Return active health settings, honoring applied overrides then live env."""
    applied = _APPLIED_HEALTH_SETTINGS
    env = _read_env_health_settings()
    if applied is None:
        return env
    return EndpointHealthSettings(
        ewma_alpha=applied.ewma_alpha if applied.ewma_alpha is not None else env.ewma_alpha,
        failure_threshold=(
            applied.failure_threshold
            if applied.failure_threshold is not None
            else env.failure_threshold
        ),
        cooldown_seconds=(
            applied.cooldown_seconds
            if applied.cooldown_seconds is not None
            else env.cooldown_seconds
        ),
        min_availability=(
            applied.min_availability
            if applied.min_availability is not None
            else env.min_availability
        ),
        caller_window_seconds=(
            applied.caller_window_seconds
            if applied.caller_window_seconds is not None
            else env.caller_window_seconds
        ),
    )


class _ProviderHealth:
    """Track provider availability via exponentially weighted counters."""

    def __init__(self, provider: str, alpha: float | None = None) -> None:
        self.provider = provider
        settings = _active_health_settings()
        self.alpha = (
            settings.ewma_alpha
            if settings.ewma_alpha is not None
            else (alpha if alpha is not None else 0.1)
        )
        self.ewma_success = 1.0
        self.ewma_total = 1.0
        # HTTP status of the most recent recorded failure, or None when no
        # failure has been recorded (or the failure carried no status, e.g. a
        # timeout). Sticky across recovery: purely a diagnostic breadcrumb,
        # ``consecutive_auth_rejections`` is what says whether it is still true.
        self.last_error_status: int | None = None
        # Number of gateway-credential rejections since the last *accepted*
        # request. Non-zero means every request to this endpoint is being
        # refused for a reason no user can affect, which is what /health/deep
        # reports as degraded. Only a success clears it (see ``note_failure``).
        self.consecutive_auth_rejections = 0
        self._lock = threading.Lock()

    def record(self, success: bool) -> bool:
        """Record an outcome; return whether it ended a credential-rejection run.

        That return is the upstream-auth incident's one healthy edge: the caller
        turns it into the ``resolved`` transition that closes the page, exactly
        as ``_CircuitBreaker.on_success`` closes ``circuit_open``.
        """
        inc_s = 1.0 if success else 0.0
        with self._lock:
            self.ewma_success = (1 - self.alpha) * self.ewma_success + self.alpha * inc_s
            self.ewma_total = (1 - self.alpha) * self.ewma_total + self.alpha
            if success and self.consecutive_auth_rejections:
                # A single accepted request proves the credential works again.
                self.consecutive_auth_rejections = 0
                return True
            return False

    def note_failure(self, *, status: int | None, auth_misconfig: bool) -> int:
        """Record the failing status; return the credential-rejection run length.

        A failure never ends the run — only ``record(True)`` does, because only an
        accepted request is evidence that the credential works. No failure is:

        - One with no HTTP status never reached the upstream's auth layer at all,
          and that is the *expected* steady state of a real all-keys-rejected
          outage rather than an edge case: 401 is a key-specific status for
          ``KeyPool``, so the rejections mute every key and subsequent requests
          raise ``KeyPoolExhausted`` from ``acquire()`` before anything is sent.
          Connection resets and timeouts have the same shape.
        - One carrying some *other* status is no proof either: nothing here can
          tell an upstream that authenticated the request and then failed from a
          proxy or load balancer that answered before auth was ever evaluated.

        Treating either as recovery would announce "Recovered" in the middle of
        the outage — and for a muted key pool, precisely during its worst part. So
        this mirrors ``circuit_open``, whose only healthy edge is
        ``_CircuitBreaker.on_success``.
        """
        with self._lock:
            if status is not None:
                self.last_error_status = status
            if auth_misconfig:
                self.consecutive_auth_rejections += 1
            return self.consecutive_auth_rejections

    @property
    def availability(self) -> float:
        if self.ewma_total <= 0:
            return 1.0
        return max(0.0, min(1.0, self.ewma_success / self.ewma_total))


@dataclass(frozen=True, slots=True)
class DispatchClaim:
    """One caller's right to send one request to an endpoint, and to hand it back.

    Handed out by :meth:`EndpointHealthRegistry.begin_dispatch` and returned to
    :meth:`EndpointHealthRegistry.end_dispatch`. ``probe_token`` names the
    half-open probe slot this claim holds, or None when the circuit was closed
    and admission cost nothing.

    Ownership is what makes releasing safe. The tempting shortcut -- let any
    recorded outcome for the endpoint hand the slot back -- is wrong in both
    directions. Not every request that reaches an endpoint went through
    admission: an explicit provider pin bypasses it by design, and a request let
    through while the circuit was still closed can still be in flight a cooldown
    later. Their outcomes would free a probe that is still running, and the next
    caller would join it, and the next: the stampede this exists to prevent. Nor
    does every probe produce an outcome -- a 4xx is exempted from the breaker,
    and an abandoned stream records nothing at all -- so an outcome is neither
    necessary nor sufficient evidence that a dispatch has ended.

    The token is minted here rather than taken from the request id, which
    ``RequestIdMiddleware`` copies verbatim from a client-supplied header: a
    caller cannot forge one, because a caller never sees one.
    """

    endpoint_id: str
    probe_token: int | None = None


class _CircuitState:
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class _CircuitBreaker:
    """Simple circuit breaker per endpoint."""

    def __init__(
        self,
        provider: str,
        *,
        failure_threshold: int | None = None,
        cooldown_seconds: float | None = None,
        min_availability: float | None = None,
        caller_window_seconds: float | None = None,
        alert_sink: EndpointHealthAlertSink | None = None,
        task_tracker: TaskTracker | None = None,
    ) -> None:
        self.provider = provider
        self._alert_sink: EndpointHealthAlertSink = (
            alert_sink if alert_sink is not None else NullHealthAlertSink()
        )
        self._task_tracker: TaskTracker = (
            task_tracker if task_tracker is not None else noop_task_tracker
        )
        self.state = _CircuitState.CLOSED
        settings = _active_health_settings()
        self.failure_threshold = (
            settings.failure_threshold
            if settings.failure_threshold is not None
            else (failure_threshold if failure_threshold is not None else 3)
        )
        self.cooldown_seconds = (
            settings.cooldown_seconds
            if settings.cooldown_seconds is not None
            else (cooldown_seconds if cooldown_seconds is not None else 30.0)
        )
        self.min_availability = (
            settings.min_availability
            if settings.min_availability is not None
            else (min_availability if min_availability is not None else 0.7)
        )
        # How long after a caller's counted failure its repeats can be skipped,
        # when this endpoint has served somebody else since; 0 counts every
        # failure. See the module comment above ``_MAX_CHARGED_CALLERS``.
        self.caller_window_seconds = (
            settings.caller_window_seconds
            if settings.caller_window_seconds is not None
            else (caller_window_seconds if caller_window_seconds is not None else 60.0)
        )
        # The endpoint's most recent successes for its two most recently served
        # callers, newest first, as ``(caller, _monotonic() instant)``. Two are
        # enough to answer "served anyone other than this caller, and when" for
        # every caller. A None caller is a success with no identity attached (an
        # internal probe, say), which is somebody else to every caller.
        self._served: list[tuple[str | None, float]] = []
        # Callers with a failure here that counted and no success here since, by
        # the ``_monotonic()`` instant of that failure, oldest first. Bounded by
        # ``_MAX_CHARGED_CALLERS``.
        self._charged_callers: dict[str, float] = {}
        # The endpoint's most recent counted failures for their two most recent
        # sources, newest first, as ``(source, _monotonic() instant)``: the
        # caller, or None for a failure that is no caller's. Two answer "has
        # anyone other than this caller failed here, and when" for every caller,
        # as ``_served`` does for successes. See ``stands_alone``.
        self._failed: list[tuple[str | None, float]] = []
        self.consecutive_failures = 0
        self.last_opened: float | None = None
        # ``time.perf_counter()`` instant at which the live half-open probe claim
        # lapses (None = no claim held). Half-open admits one probe at a time, and
        # the claim is handed back by the dispatch that took it; the deadline is
        # the backstop for a dispatch that never unwinds at all -- a generator
        # Starlette never iterates, a thread that dies -- so a missing release
        # costs one cooldown of delay rather than wedging the endpoint out of the
        # pool forever. Budgeted at ``cooldown_seconds`` so recovery latency is
        # governed by the one knob that already governs it, and so a zero cooldown
        # degenerates to the unconditional admission this breaker had before
        # probes existed.
        self._probe_deadline: float | None = None
        # Which claim the live slot belongs to (None = free). Compared on release
        # so a straggler from an already-lapsed claim, or a caller that was never
        # admitted through ``begin_dispatch`` at all, cannot hand back the probe
        # a different request is still running. Monotonic per breaker, never
        # reused, and never exposed outside the process.
        self._probe_token: int | None = None
        self._next_probe_token: int = 1
        # Wall-clock epoch until which repeat circuit-open alerts are muted for a
        # subscription usage-limit outage (0.0 = not muted). Committed only once a
        # page is delivered (_send_circuit_alert) and cleared on recovery.
        self._alert_suppressed_until: float = 0.0
        # ``time.monotonic()`` instant of the last usage-limit page *decision* for
        # this endpoint — a delivered page, or the trip that started a silent floor
        # where plan-usage paging is off (None = never) — enforcing
        # ``_MIN_ALERT_GAP_SEC`` between them. Monotonic, not wall-clock: this only ever measures elapsed time and
        # is never rendered or compared against a provider timestamp, so it must
        # not be steppable by NTP — a backward step would otherwise mute plan pages
        # for the step plus four hours, with no escape short of a restart. None
        # rather than 0.0 because monotonic zero is host boot, so a 0.0 sentinel
        # would suppress the first page on any host up for less than four hours.
        # Deliberately NOT cleared by ``on_success``: it caps how often a plan
        # exhaustion may page, and is not state about the current outage, so a
        # recovery — including one served by a different key in the same pool —
        # must not hand back the right to page again immediately.
        self._usage_limit_alerted_at: float | None = None
        # Recovery generation of the usage-limit page currently being delivered
        # (None when none). A re-trip of the *same* generation is a duplicate and
        # is suppressed while the page sends; once recovery bumps the generation
        # this guard is stale, so a new outage's page is not blocked by it.
        self._alert_in_flight_generation: int | None = None
        # Bumped on every recovery. A page that finishes delivering after the
        # endpoint recovered carries a stale generation and must not restore its
        # now-obsolete mute — see _send_circuit_alert.
        self._recovery_generation: int = 0
        # Callers whose requests failed during the current streak, by count.
        # This is blast radius, not blame — see the module comment on
        # ``_MAX_TRACKED_CALLERS`` for why no cause verdict rides with it.
        self._affected_callers: Counter[str] = Counter()
        self._lock = threading.Lock()

    def allow_request(self) -> bool:
        """Report whether this endpoint is admissible, changing nothing.

        Deliberately a pure predicate. Every hot caller is an *enumeration*
        filter -- it asks this of every candidate on a route and then dispatches
        to at most one -- so any state this advanced (the OPEN -> HALF_OPEN move
        it used to make, a probe claim) would be advanced N times per request and
        charged to N-1 endpoints that were never called. Committing to an
        endpoint is :meth:`begin_dispatch`'s job, and only a caller that is about
        to dispatch may call it.
        """
        with self._lock:
            return self._admits_locked(time.perf_counter())

    def _admits_locked(self, now: float) -> bool:
        if self.state == _CircuitState.CLOSED:
            return True
        if self.state == _CircuitState.OPEN:
            # Reads as admissible the moment the cooldown is up even though the
            # state is still OPEN: the transition belongs to the claim, so that
            # merely listing candidates cannot spend the recovery window.
            if self.last_opened is None:
                return False
            return (now - self.last_opened) >= self.cooldown_seconds
        return not self._probe_claim_live_locked(now)

    def _probe_claim_live_locked(self, now: float) -> bool:
        return self._probe_deadline is not None and now < self._probe_deadline

    def _claim_probe_locked(self, now: float) -> int:
        self._probe_deadline = now + self.cooldown_seconds
        self._probe_token = self._next_probe_token
        self._next_probe_token += 1
        return self._probe_token

    def _release_probe_locked(self) -> None:
        self._probe_deadline = None
        self._probe_token = None

    def end_dispatch(self, probe_token: int) -> None:
        """Hand the probe slot back, if this claim is the one still holding it.

        Matched on the token rather than released outright: by the time a slow
        dispatch unwinds, its claim may already have lapsed and been re-issued,
        and clearing the slot then would put two probes on the wire against an
        endpoint that is being asked one question.
        """
        with self._lock:
            if self._probe_token == probe_token:
                self._release_probe_locked()

    def begin_dispatch(self) -> tuple[bool, int | None]:
        """Claim the right to dispatch one request, as ``(admitted, probe_token)``.

        The single mutating step in admission, and the only one that opens the
        half-open window. Call it exactly once, at the point a router has
        committed to this endpoint, and hand the token back through
        :meth:`end_dispatch` when the dispatch unwinds -- from a ``finally``, so
        a client disconnect or a stream that never produced a token releases it
        too. A token of None means the circuit was closed and nothing was taken.
        """
        with self._lock:
            now = time.perf_counter()
            if self.state == _CircuitState.CLOSED:
                return True, None
            if self.state == _CircuitState.OPEN:
                if self.last_opened is None:
                    return False, None
                if (now - self.last_opened) < self.cooldown_seconds:
                    return False, None
                self.state = _CircuitState.HALF_OPEN
                return True, self._claim_probe_locked(now)
            if self._probe_claim_live_locked(now):
                return False, None
            return True, self._claim_probe_locked(now)

    def note_served(self, caller: str | None) -> None:
        """Remember that this endpoint just served ``caller``.

        Serving a caller also ends its run of failures here, so its next failure
        counts again whoever else is being served.
        """
        now = _monotonic()
        with self._lock:
            if caller is not None:
                self._charged_callers.pop(caller, None)
            if self._served and self._served[0][0] == caller:
                self._served[0] = (caller, now)
            else:
                self._served = [(caller, now), *self._served[:1]]

    def counts_caller_failure(self, caller: str | None, *, always: bool = False) -> bool:
        """Return whether a failure from ``caller`` counts against this endpoint.

        False only for a caller whose earlier failure here counted less than a
        window ago and who has not been served here since, while somebody else
        has been, after that counted failure: the endpoint served others while
        failing this caller, so this failure is about the caller. Anything else
        counts, and is remembered as this caller's counted failure. See the
        module comment above ``_MAX_CHARGED_CALLERS``.

        Args:
            caller: The current request's ``_caller_key``; None always counts.
            always: Count the failure whatever the caller's history, and
                remember it. Set for a credential rejection, which is never the
                caller's fault.
        """
        window = self.caller_window_seconds
        if caller is None or not window > 0:
            return True
        now = _monotonic()
        with self._lock:
            charged_at = self._charged_callers.get(caller)
            if (
                not always
                and charged_at is not None
                and now - charged_at < window
                # Since the counted failure, not merely within the window: a
                # success from before it is no evidence the endpoint is up now.
                and self._served_other_since_locked(caller, charged_at)
            ):
                return False
            # Re-inserted rather than updated so the dict stays oldest first,
            # which is the order both bounds below drop entries in.
            self._charged_callers.pop(caller, None)
            self._charged_callers[caller] = now
            while self._charged_callers:
                oldest_caller, oldest_at = next(iter(self._charged_callers.items()))
                if now - oldest_at < window and len(self._charged_callers) <= _MAX_CHARGED_CALLERS:
                    break
                del self._charged_callers[oldest_caller]
            return True

    def _served_other_since_locked(self, caller: str, since: float) -> bool:
        """Return whether a caller other than ``caller`` was served after ``since``.

        Strictly after: a success stamped with the same instant cannot be told
        apart from one just before, and that one would excuse nothing.
        """
        for served, at in self._served:
            if served != caller:
                return at > since
        return False

    def stands_alone(self, source: str | None) -> bool:
        """Record a counted failure from ``source``; return whether it stands alone.

        It stands alone, and cannot open the circuit, when ``source`` is a caller
        and no other source has a counted failure here since the endpoint's last
        success or within the caller window. Recorded either way, so that it
        stands behind a later failure from somebody else. See the module comment
        above ``_ACCOUNT_LIMIT_STATUSES``.

        Args:
            source: The current request's ``_caller_key``, or None for a failure
                that is no caller's: none attached, or one the request could not
                have caused (``_request_may_be_at_fault``).
        """
        now = _monotonic()
        with self._lock:
            alone = (
                source is not None
                # Spelled so a NaN window, like a zero one, tells no caller apart,
                # as ``counts_caller_failure`` reads it.
                and self.caller_window_seconds > 0
                and not self._failed_other_lately_locked(source, now)
            )
            if self._failed and self._failed[0][0] == source:
                self._failed[0] = (source, now)
            else:
                self._failed = [(source, now), *self._failed[:1]]
            return alone

    def _failed_other_lately_locked(self, source: str, now: float) -> bool:
        """Return whether a source other than ``source`` failed here lately.

        Lately: after the endpoint's last success, however long ago, because the
        run of failures it belongs to is still going; or within the caller
        window, so that on an endpoint failing a share of everyone's requests a
        caller's failure still reaches availability. Only the newest such
        failure needs asking: an older one is later than neither bound.
        """
        last_success = self._served[0][1] if self._served else None
        for failed, at in self._failed:
            if failed != source:
                in_run = last_success is None or at > last_success
                return in_run or now - at < self.caller_window_seconds
        return False

    def on_success(self) -> None:
        with self._lock:
            self.consecutive_failures = 0
            self._affected_callers.clear()
            # Recovery re-arms alerting: clear the mute and bump the generation so
            # a page still in flight for the ended outage can't restore a stale
            # deadline, and a later outage is free to page again. ``_usage_limit_
            # alerted_at`` is deliberately left alone — a plan-usage page still
            # owes the rest of its ``_MIN_ALERT_GAP_SEC``, precisely because a
            # single success is what a flapping key pool produces.
            self._alert_suppressed_until = 0.0
            self._recovery_generation += 1
            if self.state in (_CircuitState.OPEN, _CircuitState.HALF_OPEN):
                duration_ms = (
                    (time.perf_counter() - self.last_opened) * 1000.0
                    if self.last_opened is not None
                    else None
                )
                self.state = _CircuitState.CLOSED
                self.last_opened = None
                # A closed circuit admits everyone, so the probe bookkeeping is
                # dead weight from here; drop it rather than carry a deadline
                # into the next outage. Scoped to the closing branch: an ordinary
                # success on an already-closed circuit belongs to a request that
                # never held a claim, and must not clear one.
                self._release_probe_locked()
                logger.info(
                    "circuit_closed",
                    extra={
                        "event": "circuit_closed",
                        "provider": self.provider,
                        "duration_ms": duration_ms,
                    },
                )
                # The breaker already knew the outage was over and only logged
                # it. Reporting it is what lets the incident close instead of
                # sitting open until the principal quota runs out.
                #
                # With no running loop (sync teardown) nothing else will close
                # this incident: a circuit has one healthy edge and state alerts
                # are never swept, because silence is not recovery.
                #
                # Settled, not immediate. Any success closes the circuit -- a
                # request admitted before the trip, a stream's first token -- and
                # once availability sits under its floor one failure reopens it,
                # so a partially failing endpoint cycles many times a minute.
                # Closing the incident on each close made every cycle a page
                # plus a "Recovered" card. The incident now closes only once the
                # circuit has stayed closed for ``settle_sec``; a reopen before
                # then is the same incident (see ``interrupt_settle`` in
                # ``on_failure``).
                #
                # The report runs later, as a task, so it is fenced on the
                # circuit still being closed when it does: a reopen landing
                # before it -- one whose page the policy holds back, which only
                # reaches ``interrupt_settle`` while nothing is settling yet --
                # must not start a settle on an open circuit. The same fence is
                # asked again when the settle is confirmed and when its card is
                # sent.
                policy = self._alert_sink.circuit_policy()
                _fire_and_forget(
                    self._alert_sink.report_transition(
                        key=f"circuit_open:{self.provider}",
                        breached=False,
                        title="Provider circuit opened",
                        context=dict,
                        cooldown_sec=policy.cooldown_sec,
                        settle_sec=policy.settle_sec,
                        fence=self._is_closed,
                    ),
                    task_tracker=self._task_tracker,
                )

    def _is_closed(self) -> bool:
        """Whether the circuit is closed now; the fence on its recovery report."""
        return self.state == _CircuitState.CLOSED

    def _trip_cause(
        self, by_streak: bool, by_availability: bool, availability: float | None
    ) -> str:
        """Describe which threshold opened the circuit, and against what.

        Both conditions can hold at once, and they mean different things to an
        operator: a streak is this minute's outage, while the availability floor
        is a slow burn that has been eating a fraction of every request.
        """
        causes = []
        if by_streak:
            causes.append(
                f"consecutive_failures {self.consecutive_failures} >= {self.failure_threshold}"
            )
        if by_availability and availability is not None:
            causes.append(f"availability {availability:.2f} < {self.min_availability:.2f}")
        return " and ".join(causes) or "unknown"

    def on_failure(
        self,
        *,
        availability: float | None = None,
        reason: str = "error",
        detail: str | None = None,
        caller: str | None = None,
        alone: bool = False,
    ) -> None:
        """Record a counted failure, and open the circuit if it calls for that.

        ``alone`` (from ``stands_alone``) extends the streak and the
        affected-caller list but opens nothing, in any state, so the next
        failure from somebody else does.
        """
        with self._lock:
            self.consecutive_failures += 1
            # Reason-blind on purpose: the list is who this streak hit, and that
            # is worth knowing whatever broke. Whether they also *caused* it is
            # decided once, below, where the usage-limit classification exists.
            if caller and (
                caller in self._affected_callers
                or len(self._affected_callers) < _MAX_TRACKED_CALLERS
            ):
                self._affected_callers[caller] += 1
            if alone:
                # Half-open included. A trip stood behind only by another
                # caller's failure from before the last success outlives that
                # failure's window, and after it the same caller's failed probe
                # stands alone. Reopening on it would let one caller's retries
                # hold the circuit open, the half of the report the rule exists
                # to end, so the circuit stays half-open and the next probe,
                # whoever sends it, decides.
                return
            by_streak = self.consecutive_failures >= self.failure_threshold
            by_availability = availability is not None and availability < self.min_availability
            if not (by_streak or by_availability):
                # Every failure before the one that trips the breaker used to
                # return here in silence, so an endpoint failing steadily just
                # under both thresholds -- the shape that never pages -- left no
                # evidence at all that it was failing. INFO rather than DEBUG
                # because the volume is bounded: a streak emits at most
                # ``failure_threshold - 1`` of these before it trips, and the
                # sibling ``client_error_skip_breaker`` line on the same logger
                # is already INFO at strictly higher volume.
                logger.info(
                    "Endpoint failure below circuit threshold: %s (%s) "
                    "consecutive=%d/%d availability=%s",
                    self.provider,
                    reason or "unknown",
                    self.consecutive_failures,
                    self.failure_threshold,
                    f"{availability:.2f}" if availability is not None else "n/a",
                    extra={
                        "event": "endpoint_failure_below_threshold",
                        # Carries the endpoint id: the breaker is constructed
                        # per endpoint and names that field ``provider``, and
                        # ``circuit_open`` reports it under the same key, so the
                        # two join.
                        "provider": self.provider,
                        "reason": reason or "unknown",
                        "consecutive_failures": self.consecutive_failures,
                        "threshold": self.failure_threshold,
                        "availability": availability,
                        "upstream_error": detail,
                    },
                )
                return

            prev_state = self.state
            self.state = _CircuitState.OPEN
            self.last_opened = time.perf_counter()
            if prev_state not in (_CircuitState.CLOSED, _CircuitState.HALF_OPEN):
                return
            # The circuit reopened, so a close still settling from its last
            # recovery is not a recovery after all. Reported here, before any
            # gate below can hold the page back: a held-back trip never reaches
            # ``report_transition``, and the settle timer would otherwise post
            # "Recovered" while the circuit is open again. A close whose own
            # report has not run yet is not settling, so this cannot cancel it;
            # that report's fence (``_is_closed``) refuses it instead.
            self._alert_sink.interrupt_settle(f"circuit_open:{self.provider}")

            # A subscription usage-limit outage re-trips on every half-open probe
            # until the provider's window resets. Fire one alert per outage and
            # stay quiet until then, instead of re-paging every few minutes for
            # hours. The deadline is committed only once the page is delivered
            # (see _send_circuit_alert) and cleared on recovery, so a dropped page
            # never mutes an outage that was never announced.
            now_dt = datetime.now(UTC)
            usage_limit = detect_usage_limit(detail, now=now_dt)
            # While the endpoint is inside a known usage-limit outage — a page for
            # the current generation is mid-delivery, or its mute deadline has not
            # passed — stay silent no matter how *this* failure presents. A
            # half-open re-trip often surfaces differently from the original 429
            # (for example a timeout once key backoff exceeds the circuit
            # cooldown); those must not resurrect the storm. The
            # in-flight guard is scoped to the generation, so a recovery (which
            # bumps it) does not let a stale in-flight page mute the *next* outage;
            # recovery also clears the deadline, re-arming the endpoint.
            in_flight_current = self._alert_in_flight_generation == self._recovery_generation
            muted = in_flight_current or now_dt.timestamp() < self._alert_suppressed_until
            # A recovery clears that deadline, which is right for an endpoint that
            # came back — but any pooled key with quota left also reads as a
            # recovery, so a plan exhaustion behind a key pool can clear its own
            # mute and re-page on the next streak. Rate-limit the *plan usage* page
            # itself on a clock no recovery touches, so the cap holds however the
            # outage flaps. Scoped to usage-limit trips: an endpoint that breaks
            # for some other reason minutes later is a different incident that
            # still pages immediately.
            plan_limit_recent = (
                self._usage_limit_alerted_at is not None
                and (time.monotonic() - self._usage_limit_alerted_at) < _MIN_ALERT_GAP_SEC
            )
            rate_limited = usage_limit is not None and plan_limit_recent
            # A deployment that has turned the circuit page off outright
            # (``state_changes.circuit_open.enabled: false``) or only its
            # plan-usage half off (``page_on_usage_limit: false``) takes the same
            # path as a held-back page: silent, and with the mute deadline armed
            # below.
            #
            # Reason-agnostic within the floor, because the deadline alone does not
            # hold here: behind a key pool, one sibling key with quota left reads as
            # a recovery and clears it, and the next trip can surface without the
            # usage marker, so ``usage_limit`` can be None and a text-scoped gate
            # would let exactly the page this policy exists to remove through. So a
            # trip within ``_MIN_ALERT_GAP_SEC`` of the last
            # recognized plan limit stays silent whatever it looks like. That does
            # mute an unrelated outage on the same endpoint for up to the floor —
            # the same trade the ``max()`` re-arm below already makes, and bounded
            # the same way, because the stamp only advances once per floor.
            policy = self._alert_sink.circuit_policy()
            paging_off = not policy.page_on_usage_limit and (
                usage_limit is not None or plan_limit_recent
            )
            # ``enabled: false`` silences the page for every trip cause, not just
            # the plan-usage ones, so it is checked outside ``paging_off``.
            alerting_off = not policy.enabled
            if alerting_off or muted or rate_limited or paging_off:
                if paging_off and usage_limit is not None and not plan_limit_recent:
                    # Start this floor's silence. Stamped here rather than after a
                    # delivery (there is none) so the reason-agnostic gate above has
                    # a clock that ``on_success`` cannot clear. Only when the floor
                    # is not already running, so a plan that stays dry mutes in
                    # floor-length stretches instead of sliding its deadline forward
                    # on every failure and never letting anything page again.
                    self._usage_limit_alerted_at = time.monotonic()
                if usage_limit is not None:
                    # We recognized a plan exhaustion and are holding its page
                    # back. Re-arm the reason-agnostic mute anyway, because the
                    # same outage keeps re-tripping in *other* shapes: once every
                    # pooled key sits in its 429 backoff, ``KeyPool.acquire``
                    # raises ``KeyPoolExhausted`` before a request is even sent,
                    # and that text carries no usage marker, so it is neither
                    # ``muted`` (a recovery cleared the deadline) nor
                    # ``rate_limited`` (it does not parse as a usage limit). Held
                    # back and un-muted, those probes would page at the
                    # configured alert cooldown — worse than what this floor exists to fix. ``max``
                    # so a deadline already further out is never shortened.
                    self._alert_suppressed_until = max(
                        self._alert_suppressed_until,
                        usage_limit.suppress_until.timestamp(),
                    )
                logger.info(
                    "circuit_open_alert_suppressed",
                    extra={
                        "event": "circuit_open_alert_suppressed",
                        "provider": self.provider,
                        "reason": reason or "unknown",
                        # The mute deadline, named as such: it is what this
                        # endpoint is waiting on, not a provider quota claim (the
                        # alert card carries the same value under the same name).
                        "alert_muted_until": (
                            _iso_utc(self._alert_suppressed_until)
                            if self._alert_suppressed_until
                            else None
                        ),
                        "window": usage_limit.window if usage_limit is not None else "active",
                        # Which gate held. Paging-off first: where the policy
                        # applies it is the reason, and the other two only
                        # describe how long the same silence had left to run.
                        "gate": (
                            "circuit_open_disabled"
                            if alerting_off
                            else "usage_limit_paging_off"
                            if paging_off
                            else "muted"
                            if muted
                            else "min_alert_gap"
                        ),
                    },
                )
                # The trip is still a fact for alert history, held back here
                # before it could reach the alert path.
                self._alert_sink.record_suppressed(
                    f"circuit_open:{self.provider}",
                    reason="policy_disabled" if alerting_off or paging_off else "rate_limited",
                    title="Provider circuit opened",
                    context={
                        "provider": self.provider,
                        "consecutive_failures": self.consecutive_failures,
                        "gate": (
                            "circuit_open_disabled"
                            if alerting_off
                            else "usage_limit_paging_off"
                            if paging_off
                            else "muted"
                            if muted
                            else "min_alert_gap"
                        ),
                    },
                )
                return

            context: dict[str, Any] = {
                "provider": self.provider,
                "consecutive_failures": self.consecutive_failures,
                "availability": f"{availability:.2f}" if availability is not None else "n/a",
                # Which threshold actually fired, with the numbers it fired
                # against. The two figures above do not say: the availability
                # floor trips independently of the streak, so the usual card
                # reads "Consecutive Failures: 1" and looks like a breaker that
                # opens on a single error, when what happened is that the EWMA
                # had already sagged under the floor and every later failure
                # re-trips it. Naming the cause is the difference between
                # "chase this one request" and "this endpoint has been failing
                # a third of its requests for a while".
                "trip_cause": self._trip_cause(by_streak, by_availability, availability),
                "reason": reason or "unknown",
            }
            if detail:
                context["upstream_error"] = detail
            suppress_epoch: float | None = None
            if usage_limit is not None:
                suppress_epoch = usage_limit.suppress_until.timestamp()
                # Two different facts, so two fields: when the provider says its
                # quota turns over (omitted when it said nothing rather than
                # guessed at), and when this page can repeat.
                if usage_limit.reset_at is not None:
                    context["quota_reset_at"] = usage_limit.reset_at.isoformat()
                context["alert_muted_until"] = usage_limit.suppress_until.isoformat()
            affected = self._format_affected_callers()
            if affected:
                context["affected_callers"] = affected
            logger.warning(
                "circuit_open",
                extra={
                    "event": "circuit_open",
                    "provider": self.provider,
                    "consecutive_failures": self.consecutive_failures,
                    "availability": availability,
                    "trip_cause": context["trip_cause"],
                    "reason": reason or "unknown",
                    "upstream_error": detail,
                    # Structured counterpart of the alert's rendered list,
                    # as a mapping so it can be queried per caller.
                    "affected_callers": dict(self._affected_callers) or None,
                },
            )
            generation = self._recovery_generation
            if suppress_epoch is not None:
                self._alert_in_flight_generation = generation
            # Scheduling goes through the shared helper so that when there is no
            # running loop (sync caller / test) the unscheduled coroutine is closed
            # rather than surfacing later as a never-awaited RuntimeWarning.
            scheduled = _fire_and_forget(
                self._send_circuit_alert(context, suppress_epoch, generation),
                task_tracker=self._task_tracker,
            )
            # Nothing was scheduled, so release the in-flight guard we
            # optimistically set — unless a newer generation already claimed it.
            if not scheduled and self._alert_in_flight_generation == generation:
                self._alert_in_flight_generation = None

    async def _send_circuit_alert(
        self, context: dict[str, Any], suppress_epoch: float | None, generation: int
    ) -> bool:
        """Deliver a circuit-open page; commit usage-limit suppression on success.

        For a usage-limit trip (``suppress_epoch`` set) the suppression deadline is
        recorded only after the page is actually delivered, so a dropped page —
        relay/webhook failure, a global snooze, or the alert cooldown — leaves the
        outage un-muted and it re-pages on the next failing probe. The deadline is
        also withheld when the endpoint recovered while the page was in flight
        (``generation`` no longer current), so a stale mute can't silence a later
        outage. The in-flight guard is released in ``finally`` so a raising send
        never wedges the breaker muted.

        The plan-usage rate limiter is committed on the same delivered-page
        evidence but *without* the generation check: it caps how often this
        endpoint's plan exhaustion may page, and a page that went out went out
        whether or not the endpoint has recovered since.
        """
        delivered = False
        try:
            # Route the breach through the transition tracker so the incident
            # opens (and later closes via on_success's breached=False) on the
            # control plane; its return is whether a page was actually sent.
            delivered = await self._alert_sink.report_transition(
                key=f"circuit_open:{self.provider}",
                breached=True,
                title="Provider circuit opened",
                context=lambda: context,
                cooldown_sec=self._alert_sink.circuit_policy().cooldown_sec,
            )
        finally:
            if suppress_epoch is not None:
                with self._lock:
                    # Only clear the guard if this page still owns it; after a
                    # recovery a newer generation's page may have claimed it.
                    if self._alert_in_flight_generation == generation:
                        self._alert_in_flight_generation = None
                    if delivered:
                        self._usage_limit_alerted_at = time.monotonic()
                        if generation == self._recovery_generation:
                            self._alert_suppressed_until = suppress_epoch
        return delivered

    def _format_affected_callers(self, *, top: int = _CALLERS_IN_ALERT) -> str | None:
        """Render the callers this failure streak hit, hardest-hit first."""
        if not self._affected_callers:
            return None
        named = self._affected_callers.most_common(top)
        # Not escaped here: ``alerts._format_message`` escapes every context
        # value it renders, and escaping twice would double-encode an "&".
        parts = [f"{user} x{count}" for user, count in named]
        remaining = len(self._affected_callers) - len(named)
        if remaining > 0:
            # "+N more" counts only callers the tracker kept. Once it is full
            # every new caller is dropped, so N is a floor and the reader must
            # not size the incident from it -- say so rather than imply a total.
            capped = len(self._affected_callers) >= _MAX_TRACKED_CALLERS
            parts.append(f"+{remaining} more (capped)" if capped else f"+{remaining} more")
        return ", ".join(parts)


class EndpointHealthRegistry:
    """Own passive health and circuit state for endpoint identifiers."""

    def __init__(
        self,
        *,
        alert_sink: EndpointHealthAlertSink | None = None,
        task_tracker: TaskTracker | None = None,
    ) -> None:
        self._alert_sink: EndpointHealthAlertSink = (
            alert_sink if alert_sink is not None else NullHealthAlertSink()
        )
        self._task_tracker: TaskTracker = (
            task_tracker if task_tracker is not None else noop_task_tracker
        )
        self._health: dict[str, _ProviderHealth] = {}
        self._circuits: dict[str, _CircuitBreaker] = {}
        # Monotonic instant each endpoint last had an upstream-auth page
        # scheduled, throttling the scheduling itself (see
        # ``_AUTH_ALERT_SCHEDULE_INTERVAL_SEC``).
        self._auth_alert_at: dict[str, float] = {}
        self._lock = threading.RLock()

    def ensure(self, endpoint_id: str) -> None:
        """Register an endpoint without recording an outcome."""
        with self._lock:
            if endpoint_id not in self._health:
                self._health[endpoint_id] = _ProviderHealth(endpoint_id)
            self._ensure_circuit_locked(endpoint_id)

    def _ensure_circuit_locked(self, endpoint_id: str) -> _CircuitBreaker:
        circuit = self._circuits.get(endpoint_id)
        if circuit is None:
            circuit = self._circuits[endpoint_id] = _CircuitBreaker(
                endpoint_id,
                alert_sink=self._alert_sink,
                task_tracker=self._task_tracker,
            )
        return circuit

    def allow_request(self, endpoint_id: str) -> bool:
        """Return whether an endpoint's circuit admits a request.

        A pure query: routers call it once per candidate while enumerating a
        route, so it must stay free of side effects. Use :meth:`begin_dispatch`
        at the point the router commits to one of them.
        """
        with self._lock:
            circuit = self._ensure_circuit_locked(endpoint_id)
        return circuit.allow_request()

    def circuit_state(self, endpoint_id: str) -> str | None:
        """The endpoint's circuit state (``closed``, ``open``, ``half_open``), or None.

        None for an endpoint this registry has never seen. A pure read, unlike
        :meth:`allow_request`, it registers nothing: the admin API asks it about
        routes no request may ever use. An open circuit whose cooldown is over
        still reads ``open``; the move to half-open belongs to the next
        dispatch.
        """
        with self._lock:
            circuit = self._circuits.get(endpoint_id)
        if circuit is None:
            return None
        with circuit._lock:
            return circuit.state

    def begin_dispatch(self, endpoint_id: str) -> DispatchClaim | None:
        """Claim the right to send one request to ``endpoint_id``.

        Returns None when the circuit is open, or when a half-open probe is
        already in flight -- so a half-open window admits one caller instead of
        every concurrent one. Call it once, where the router commits, and pair it
        with :meth:`end_dispatch` in a ``finally`` covering the dispatch: a claim
        is a resource with the same lifetime as a prefill lease, and a dispatch
        that never hands it back costs the endpoint a cooldown of invisibility.
        """
        with self._lock:
            circuit = self._ensure_circuit_locked(endpoint_id)
        admitted, probe_token = circuit.begin_dispatch()
        if not admitted:
            return None
        return DispatchClaim(endpoint_id, probe_token)

    def end_dispatch(self, claim: DispatchClaim | None) -> None:
        """Hand a dispatch claim back. Idempotent, and safe on None.

        Takes the claim rather than an endpoint id so only the holder can free
        the slot: releasing by name would let a pinned request -- which bypasses
        admission and holds no claim -- hand back a probe that another request is
        still running.
        """
        if claim is None or claim.probe_token is None:
            return
        with self._lock:
            circuit = self._circuits.get(claim.endpoint_id)
        if circuit is not None:
            circuit.end_dispatch(claim.probe_token)

    def record_success(
        self,
        endpoint_id: str,
        *,
        caller_id: str | None = None,
    ) -> None:
        """Record a successful endpoint request."""
        caller = _caller_key(caller_id)
        with self._lock:
            self.ensure(endpoint_id)
            auth_run_ended = self._health[endpoint_id].record(True)
            if auth_run_ended:
                # Re-arm scheduling: a later outage must page on its first
                # rejection instead of serving out a window this one opened.
                self._auth_alert_at.pop(endpoint_id, None)
            circuit = self._circuits[endpoint_id]
            circuit.note_served(caller)
            circuit.on_success()
        if auth_run_ended:
            # Reported after the accounting, like the failure path: the report only
            # logs and schedules, and the delivery it schedules must not run while
            # holding the lock every other endpoint's health accounting needs.
            self._resolve_auth_misconfig(endpoint_id)

    def record_failure(
        self,
        endpoint_id: str,
        *,
        reason: str = "error",
        detail: str | None = None,
        exc: BaseException | None = None,
        caller_id: str | None = None,
        caller_label: str | None = None,
    ) -> None:
        """Record a failed endpoint request, unless it is not the endpoint's failure.

        Not recorded: a failure nothing was sent for, or one the endpoint answered
        as designed (``_uncharged_failure_event``); a client error; and a caller's
        repeat failure while the endpoint is serving other callers
        (``_CircuitBreaker.counts_caller_failure``). Recorded against the streak
        only, and unable to open the circuit: a failure that is one caller's
        alone (``_CircuitBreaker.stands_alone``).
        """
        uncharged = _uncharged_failure_event(exc) if exc is not None else None
        if uncharged is not None:
            fields: dict[str, Any] = {"event": uncharged, "endpoint_id": endpoint_id}
            if isinstance(exc, UpstreamModelQueued):
                fields["retry_after"] = exc.retry_after
            else:
                fields["detail"] = _detail_str(detail or operator_safe_error(exc))
            logger.info(uncharged, extra=fields)
            return
        status = _http_status_of(exc) if exc is not None else None
        # Checked before the client-error exemption: an auth rejection sits in the
        # 4xx range but is a deployment fault, so it must not be exempted.
        auth_misconfig = _is_auth_misconfig(status)
        if not auth_misconfig and exc is not None and _is_client_error(exc):
            logger.info(
                "client_error_skip_breaker",
                extra={
                    "event": "client_error_skip_breaker",
                    "endpoint_id": endpoint_id,
                    "status": status,
                    "detail": _detail_str(detail),
                    # Whose request it was, opaquely: the burst rule counts
                    # distinct callers by it.
                    "caller": _caller_key(caller_id),
                },
            )
            return
        # Some callers (e.g. the RouteWise hedging paths) pass only ``exc``; the
        # router path passes an explicit ``detail``. Derive an operator-safe detail
        # from the exception when absent so usage-limit detection and the alert
        # text work uniformly regardless of call site.
        if detail is None and exc is not None:
            detail = operator_safe_error(exc)
        safe_detail = _detail_str(detail)
        caller = _caller_key(caller_id)
        with self._lock:
            self.ensure(endpoint_id)
            circuit = self._circuits[endpoint_id]
            # Asked before anything is recorded: a failure that is about its
            # caller must not reach availability either, or the same caller
            # would open the circuit through the availability floor instead.
            counted = circuit.counts_caller_failure(caller, always=auth_misconfig)
            alone = False
            if counted:
                # Likewise for a failure that stands alone: kept out of
                # availability, so the floor cannot open the circuit for it.
                alone = circuit.stands_alone(
                    caller if _request_may_be_at_fault(exc, status) else None
                )
                health = self._health[endpoint_id]
                if not alone:
                    health.record(False)
                auth_rejections = health.note_failure(status=status, auth_misconfig=auth_misconfig)
                availability = health.availability
                circuit.on_failure(
                    availability=availability,
                    reason=_reason_str(reason),
                    detail=safe_detail,
                    caller=_caller_str(caller_label),
                    alone=alone,
                )
                consecutive = circuit.consecutive_failures
        if alone:
            logger.info(
                "lone_caller_hold_breaker",
                extra={
                    "event": "lone_caller_hold_breaker",
                    "endpoint_id": endpoint_id,
                    "status": status,
                    "reason": _reason_str(reason),
                    "detail": safe_detail,
                    "caller": caller,
                    # How long the caller's run is. A failure from anyone else
                    # adds one, and opens the circuit if that reaches threshold.
                    "consecutive_failures": consecutive,
                    "threshold": circuit.failure_threshold,
                    "window_sec": circuit.caller_window_seconds,
                },
            )
            return
        if not counted:
            logger.info(
                "caller_repeat_skip_breaker",
                extra={
                    "event": "caller_repeat_skip_breaker",
                    "endpoint_id": endpoint_id,
                    "status": status,
                    "reason": _reason_str(reason),
                    "detail": safe_detail,
                    "caller": caller,
                    "window_sec": circuit.caller_window_seconds,
                },
            )
            return
        # No ``else`` branch: a failure of any other kind leaves both the rejection
        # run and any open incident alone (see ``note_failure``) — whatever is
        # failing now is the breaker's ``circuit_open`` incident to report.
        if auth_misconfig:
            # Reported after the accounting: the report only logs and schedules the
            # page, and the delivery it schedules must not run while holding the
            # lock every other endpoint's health accounting needs.
            self._report_auth_misconfig(
                endpoint_id,
                status=status,
                detail=safe_detail,
                consecutive=auth_rejections,
            )

    def _report_auth_misconfig(
        self,
        endpoint_id: str,
        *,
        status: int | None,
        detail: str | None,
        consecutive: int,
    ) -> None:
        """Log and page for an upstream rejection of this gateway's credential.

        Fired on the *first* rejection rather than waiting for the breaker to
        trip, because there is no partial version of this failure: every request
        to the endpoint is refused until an operator rotates or fixes the key.

        Routed through ``alert_on_transition`` as a *state* alert, exactly like
        the breaker's own ``circuit_open``: this is a condition the process
        already tracks, with one healthy edge (the first accepted request — see
        ``_resolve_auth_misconfig``) and no meaningful staleness, since silence is
        not evidence the credential works. A fire-only ``alert_slack`` would open
        an incident nothing could ever close, holding principal quota until it is
        exhausted and real outages start being suppressed.

        The log line is emitted for every rejection — it is the audit trail, and
        it replaces an equally frequent INFO line — while the page is throttled.
        """
        logger.warning(
            "upstream_auth_misconfig",
            extra={
                "event": "upstream_auth_misconfig",
                "endpoint_id": endpoint_id,
                "status": status,
                "consecutive_auth_rejections": consecutive,
                "upstream_error": detail,
            },
        )
        now = time.monotonic()
        with self._lock:
            last_scheduled = self._auth_alert_at.get(endpoint_id)
            throttled = (
                last_scheduled is not None
                and (now - last_scheduled) < _AUTH_ALERT_SCHEDULE_INTERVAL_SEC
            )
            if not throttled:
                self._auth_alert_at[endpoint_id] = now
        if throttled:
            self._alert_sink.record_suppressed(
                _auth_alert_key(endpoint_id),
                reason="rate_limited",
                title=_AUTH_ALERT_TITLE,
                context={"endpoint_id": endpoint_id, "status": status},
            )
            return
        context: dict[str, Any] = {
            "endpoint_id": endpoint_id,
            "status": status,
            "consecutive_auth_rejections": consecutive,
            "impact": "every request to this endpoint is rejected; no caller can work around it",
            "likely_cause": "gateway-configured api_keys wrong, expired, or revoked",
        }
        if detail:
            context["upstream_error"] = detail
        _fire_and_forget(
            self._alert_sink.report_transition(
                key=_auth_alert_key(endpoint_id),
                breached=True,
                title=_AUTH_ALERT_TITLE,
                context=lambda: context,
                cooldown_sec=_AUTH_ALERT_COOLDOWN_SEC,
            ),
            task_tracker=self._task_tracker,
        )

    def _resolve_auth_misconfig(self, endpoint_id: str) -> None:
        """Close the upstream-auth incident now that the credential works again.

        This is the state incident's only healthy edge, so it is what stops the
        page from staying open forever: the endpoint just did the thing the page
        said no caller could make it do. Called only on the *first* accepted
        request after a rejection run, not on every success, so the resolution is
        emitted once per outage — and never on a failure, since no failure proves
        the credential was accepted (see ``_ProviderHealth.note_failure``).

        Ordering against the page it closes is the sink's job: ``alert_slack``
        publishes an in-flight marker per dedupe key before it awaits anything,
        and a resolution waits on that marker instead of racing past it. Getting
        that wrong would land this recovery *before* the page, leaving an incident
        open whose only healthy edge is already spent.

        With no running loop (sync teardown) nothing else will close this
        incident: state alerts report one healthy edge and are never swept,
        because silence is not recovery. Same limitation, and the same reason for
        it, as ``_CircuitBreaker.on_success``.
        """
        logger.info(
            "upstream_auth_recovered",
            extra={
                "event": "upstream_auth_recovered",
                "endpoint_id": endpoint_id,
            },
        )
        _fire_and_forget(
            self._alert_sink.report_transition(
                key=_auth_alert_key(endpoint_id),
                breached=False,
                title=_AUTH_ALERT_TITLE,
                # Never called: ``alert_on_transition`` builds its own context
                # for a resolution, so this only has to be a valid callable.
                context=lambda: {},
                cooldown_sec=_AUTH_ALERT_COOLDOWN_SEC,
            ),
            task_tracker=self._task_tracker,
        )

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a detached snapshot of endpoint health and circuit state."""
        with self._lock:
            return {
                endpoint_id: {
                    "availability": health.availability,
                    "circuit_state": self._circuits[endpoint_id].state,
                    "last_error_status": health.last_error_status,
                    "consecutive_auth_rejections": health.consecutive_auth_rejections,
                }
                for endpoint_id, health in self._health.items()
            }
