"""Request-scoped context using contextvars."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

_ctx: ContextVar[dict[str, Any] | None] = ContextVar("request_context", default=None)

# req_ctx key tagging the kind of gateway-generated, client-driven error a request
# failed with. Surfaced onto the request log record by RequestLogMiddleware so alert
# rules can exclude these user-driven failures from service-failure-rate signals.
CLIENT_ERROR_KIND = "client_error_kind"
# Value: the gateway could not find/authorize the requested model (a 404 we raised
# ourselves, not an upstream provider 404).
MODEL_NOT_FOUND = "model_not_found"
# Value: an on-demand upstream answered that the model is queued for capacity
# (``serving.exceptions.UpstreamModelQueued``), a 503 that is no fault.
MODEL_QUEUED = "model_queued"

# req_ctx key holding the authenticated caller's role, published by the API-key
# auth dependency. Read by the multi-key pool to skip upstream provider keys
# reserved for a higher tier. Absent means "no user identity" — an internal
# caller such as a health probe or warmup, which is unrestricted; entitlement is
# withheld from lower *tiers*, not from the gateway's own machinery. Being in
# REQUEST_SCOPED_KEYS is what makes "absent" trustworthy.
USER_ROLE = "user_role"

# req_ctx key holding the project the presented key belongs to. Billing reads
# it to charge every spend counter the request touches. A leftover value would
# bill the next request to the previous caller's project, so it is
# request-scoped.
PROJECT_ID = "project_id"

# req_ctx key holding the request's shared spend reservation
# (``serving.shared_spend.ledger.SharedReservation``), published by its
# admission: the costs the request records are attached to it, so they are
# settled with it. Only in the shared accounting mode. A leftover value would
# attach the next request's costs to a reservation that has ended (they would
# then be written as plain increments), so it is request-scoped.
SPEND_RESERVATION = "spend_reservation"

# UTC datetime captured once at the HTTP request boundary. Scheduled pricing
# consumers use it so routing, logs, and quota charging cannot disagree when a
# long-running request crosses a price-window boundary.
PRICING_TIME = "pricing_time"
PRICING_SNAPSHOT = "pricing_snapshot"

# req_ctx key holding the scheduling priority assigned to this request, read by
# the OpenAI-compatible adapter for endpoints configured with
# ``priority_scheduling``. FixedRouter pushes it around each dispatch, because a
# fallback to a second endpoint re-publishes its own; the Anthropic surface,
# which has no fallback, writes it durably instead so it survives into the
# background reader task that consumes the upstream stream.
UPSTREAM_PRIORITY = "upstream_priority"

# req_ctx key holding, for a batch item's attempt, whether other items of its
# model were still queued when the item was claimed (``True``/``False``), or
# absent outside a batch. The batch dispatch seeds it with the attempt's scope,
# and the OpenAI-compatible adapter sends it to on-demand routes as
# ``X-FI-Batch-Queued``, so the proxy in front of an on-demand GPU job can tell
# when the model's batch work has run out and the job can stop.
BATCH_MORE_QUEUED = "batch_more_queued"

# req_ctx key holding the ``time.monotonic()`` deadline by which this dispatch
# must hold an outbound concurrency slot, or ``None`` for no deadline of its own.
# FixedRouter pushes it around each dispatch -- a deadline on an attempt it could
# offload elsewhere (see ``routing.offload``), ``None`` on every other attempt so
# no dispatch inherits another's. ``upstream_limiter`` reads it: a request still
# queued at the deadline gives up its place instead of waiting out the limiter's
# own acquire timeout. Only ever pushed, never written durably, so it needs no
# entry in REQUEST_SCOPED_KEYS.
UPSTREAM_QUEUE_DEADLINE = "upstream_queue_deadline"

# req_ctx key holding the ``time.monotonic()`` time at which a pooled request has
# used up its wait for an outbound slot, whichever keys it waited on. The
# OpenAI-compatible adapter pushes it around each wait of one request, and
# ``upstream_limiter`` reads it for a dispatch without UPSTREAM_QUEUE_DEADLINE or
# UPSTREAM_NO_WAIT, which bound the wait themselves. Only ever pushed, like
# UPSTREAM_QUEUE_DEADLINE.
UPSTREAM_SLOT_WAIT_UNTIL = "upstream_slot_wait_until"

# req_ctx key set (True) for a dispatch that takes an outbound slot only if one
# is free at once and never waits for one: an experiment's shadow
# (``serving.experiments.context``). No router sets it, so unlike
# UPSTREAM_QUEUE_DEADLINE, which FixedRouter pushes around each attempt, it holds
# under whatever deadline a router pushes. ``upstream_limiter`` reads it for the
# outbound queue and an engine hold alike.
UPSTREAM_NO_WAIT = "upstream_no_wait"

# req_ctx key holding the experiment sample a user's request is part of
# (``serving.experiments.context.ExperimentFork``), written by the copy point
# (``serving.experiments.edge``) once an experiment samples the request. The
# request logger copies it into the metadata of the request's ``api_logs`` row,
# which is how the experiment pairs the row with its shadow. A leftover value
# would pair the next request on the task with a sample it is not part of.
EXPERIMENT_FORK = "experiment_fork"

# req_ctx key holding the id of the experiment whose shadow this is, seeded
# only into a shadow's own context (``serving.experiments.context``). The
# isolation guards of the stores and ledgers a shadow must never write read it
# (``serving.experiments.isolation``), and so does the alerting log handler,
# which raises no alert for a shadow. Only that seed sets it; cleared anyway so
# no later scope on a task could read as a shadow.
SHADOW_RUN = "shadow_run"

# req_ctx key holding the session id the client declared
# (``serving.utils.session_identity``), or None. Each request surface publishes
# it beside ``affinity_key``; an adapter whose provider wants a session id with
# every request derives one from it (``serving.adapters.opencode_go``). A
# leftover value would join the next request to another client's session.
CLIENT_SESSION = "client_session"

# When this gateway received the request, as a ``time.monotonic()`` time. Seeded
# by ``RequestIdMiddleware``, the outermost one, so it counts everything the
# gateway does before a dispatch. An adapter whose route is answered by an
# admission process tells it how long the request has been held from this
# (``serving.adapters.engine_admission``). Absent for a request no HTTP scope
# started, a batch item say, which is then told nothing.
REQUEST_RECEIVED = "request_received"

# What a router tells the admission process beside a self-hosted engine about one
# request (``serving.adapters.engine_admission.AdmissionTerms``): the cloud's
# first-token time, the caller's session, and this gateway's id for the request.
# Pushed around the dispatch by the router that sends to such a route, and read by
# the adapter as it sends, only on a route that declares the process.
UPSTREAM_ADMISSION = "upstream_admission"

# req_ctx key set when a request for an auto model is served by a model chosen
# for it (serving/auto_mode.py). Its value is ``(auto_model, names)``: the auto
# model the caller asked for, and every name of the model serving it. The caller
# is not told which model that is, so every user-facing error message names the
# auto model instead (``serving.exceptions.conceal_served_model``).
CONCEALED_MODEL = "concealed_model"

# req_ctx key holding what a dispatch's progress is reported to, or ``None``.
# FixedRouter pushes its report around each attempt: the attempt's prefill lease
# counts against other callers only once the request has left the gateway, and
# each report is passed on to the attempt's first-token watch
# (``routing.engine_wait.FirstTokenWatch``) when it is a streaming attempt the
# router would offload if the engine did not start answering in time. The
# serving layer reports to it (``serving.adapters.dispatch_watch``):
# ``upstream_limiter`` when the request starts waiting for an outbound slot and
# when it gets one, so the engine's wait starts when the request actually leaves
# the gateway, and a streaming adapter when it reads the upstream's first
# output. Only ever pushed, like the deadline above.
UPSTREAM_DISPATCH_WATCH = "upstream_dispatch_watch"

# req_ctx key holding a handler's record of whether its upstream call has left
# the gateway (``serving.adapters.dispatch_watch.DispatchRecord``). A
# non-streaming handler pushes one around each upstream call, and
# ``upstream_limiter`` marks it when it gives the request its slot, so a call
# cut off by a cancellation is billed only once the upstream was asked. Only
# ever pushed, like the watch above.
UPSTREAM_DISPATCH_RECORD = "upstream_dispatch_record"

# req_ctx key holding the dispatch's place in line for a local engine
# (``serving.adapters.upstream_limiter.EngineHold``), or ``None``. FixedRouter
# pushes one around each streaming attempt of a model whose offload policy sets
# an engine queue limit, and ``None`` around every other attempt.
# ``upstream_limiter`` holds such a dispatch in the gateway while its local
# engine already has that many requests without a first token, and a streaming
# adapter's first-token report (``serving.adapters.dispatch_watch``) gives the
# place up for the next request. Only ever pushed, like the watch above.
UPSTREAM_ENGINE_HOLD = "upstream_engine_hold"

# req_ctx key holding a callback installed by a dispatch boundary
# (LeafBackend, Anthropic Messages, or Embeddings) so pooled/queued adapters
# re-verify RoutingSecurityGate and the selected credential immediately after
# outbound slot waits and on every internal key-rotation attempt.
UPSTREAM_SEND_VALIDATOR = "upstream_send_validator"


def validate_upstream_send(adapter: Any, *, api_key: str | None = None) -> None:
    """Re-verify outbound dispatch security and selected credential right before HTTP send."""
    from serving.adapters import attempt_context

    attempt_validator = attempt_context.get_attempt_state().send_validator
    attempt_context.validate_upstream_send(adapter, api_key=api_key)
    ctx = _ctx.get()
    if not ctx:
        return
    validator = ctx.get(UPSTREAM_SEND_VALIDATOR)
    if callable(validator) and validator is not attempt_validator:
        validator(adapter, api_key)


# req_ctx key holding the ``anthropic-version`` a batch item was created under
# (serving/batch/profiles.py). Published only by the Messages execution for a
# batch item (``MessagesConstraints.for_batch_item``), in the request scope the
# batch worker opens for that item; the native Anthropic adapter sends it
# upstream instead of its fixed default when it is one of the versions it
# knows. Interactive requests never carry it, so their behaviour is unchanged.
ANTHROPIC_VERSION = "anthropic_version"

# req_ctx key naming the upstream that served (or refused) this request.
PROVIDER = "provider"
#: Provider label meaning "no upstream was ever selected" — a pre-routing failure.
#: Never published as attribution: the consumers of ``PROVIDER`` read a present
#: label as "an upstream answered us", so the sentinel would misattribute the
#: failure *and* defeat that distinction.
ROUTER_PROVIDER_SENTINEL = "router"

#: Keys holding state about *one* request, which therefore have to be cleared when
#: the next request is seeded (see :func:`reset_request_scope`).
#:
#: The contextvar is not re-created per request: whenever an ASGI server or test
#: transport drives sequential scopes from a single task, request N+1 starts out
#: seeing every durable write request N made. Consumers that read "key present" as
#: a fact about the current request — RequestLogMiddleware, the failed-request and
#: circuit-breaker alert rules — are wrong by exactly one request when a key is
#: missing from this tuple. Anything written durably via :func:`update` (rather
#: than the self-unwinding :func:`push`) belongs here.
REQUEST_SCOPED_KEYS = (
    "client_user_agent",
    "user_id",
    "user_name",
    # Caller identity for multi-key rotation. Held here for the same reason as
    # USER_ROLE: the key pool reads "absent" as "no caller to keep sticky" and
    # shares one binding for it, so a leftover value would bind an internal
    # request (health probe, warmup) to the previous caller's upstream key.
    "auth_key_hash",
    "affinity_key",
    CLIENT_SESSION,
    USER_ROLE,
    # Seeded for every HTTP request; cleared so a scope that seeds nothing, a batch
    # item on the same task, cannot report the previous request's arrival as its own.
    REQUEST_RECEIVED,
    PROJECT_ID,
    SPEND_RESERVATION,
    PRICING_TIME,
    PRICING_SNAPSHOT,
    CLIENT_ERROR_KIND,
    PROVIDER,
    # The model that served, published with PROVIDER once routing resolves
    # (``routing_info.publish_served_route``); a leftover would put the last
    # request's model on the next request's log line.
    "model",
    # Trusted-probe verdict published by the inference handlers.
    # RequestLogMiddleware demotes probe request lines from it, so a leftover
    # True would demote the *next* request on the task — a request to a path
    # whose handler never writes the key — to DEBUG.
    "synthetic_probe",
    # The Anthropic surface has no fallback to re-publish for, so it writes this
    # durably rather than around a dispatch. That makes clearing it per request
    # mandatory: a leftover value would rank the next request, which is a
    # different prompt on a possibly different endpoint.
    UPSTREAM_PRIORITY,
    # Only an experiment's shadow's own context sets it; a leftover True would make
    # the next request on the task give up its place in every outbound queue.
    UPSTREAM_NO_WAIT,
    EXPERIMENT_FORK,
    SHADOW_RUN,
    # A leftover value would rewrite the next request's error messages, for a
    # model it did not ask for.
    CONCEALED_MODEL,
    # Batch-only; cleared anyway so no later scope on a task could inherit it.
    ANTHROPIC_VERSION,
    # Batch-only as well: a leftover value would mark an interactive request on
    # the same task as batch work to an on-demand proxy.
    BATCH_MORE_QUEUED,
)

_REQUEST_SCOPED_KEYS_SET: frozenset[str] = frozenset(REQUEST_SCOPED_KEYS)


def get() -> dict[str, Any]:
    """Return the current request-scoped context dict (empty if unset)."""
    value = _ctx.get()
    return value if value is not None else {}


def caller() -> str | None:
    """Return who the current request is for, to tell one caller's failures from everyone's.

    The account, whichever of its API keys or inference grants the request came
    with; without an account, the affinity key, which is then the client's
    address bucket. None for a request nobody is behind, a health probe say.
    """
    ctx = get()
    user_id = ctx.get("user_id")
    if user_id and user_id != "anonymous":
        return f"account:{user_id}"
    return ctx.get("affinity_key") or None


def caller_label() -> str | None:
    """Identify the user behind the current request, for affected-caller reporting."""
    ctx = get()
    user_id = ctx.get("user_id")
    raw_name = ctx.get("user_name")
    user_name = " ".join(str(raw_name).split()) if raw_name else None
    if user_id and user_name:
        return f"{user_name} ({user_id})"
    if user_id:
        return str(user_id)
    if user_name:
        return user_name
    return None


def set(values: dict[str, Any]) -> None:
    """Set the request-scoped context to the given dict."""
    _ctx.set(values)


def update(values: dict[str, Any]) -> None:
    """Merge the given dict into the current request-scoped context."""
    current_value = _ctx.get()
    current = dict(current_value) if current_value is not None else {}
    current.update(values)
    _ctx.set(current)


@contextmanager
def push(**values: Any) -> Iterator[None]:
    """Temporarily merge fields into the request context."""
    current_value = _ctx.get()
    current = current_value if current_value is not None else {}
    token = _ctx.set({**current, **values})
    try:
        yield
    finally:
        _ctx.reset(token)


def get_bundle_lease() -> Any | None:
    """Return the active request's bound ``_BundleLease``, if any."""
    from serving.adapters import attempt_context

    return attempt_context.get_bundle_lease()


def push_bundle_lease(lease: Any | None, *, bind_task: bool = True) -> AbstractContextManager[None]:
    """Bind *lease* into its own ContextVar without touching ``req_ctx``."""
    from serving.adapters import attempt_context

    return attempt_context.push_bundle_lease(lease, bind_task=bind_task)


def reset_request_scope(**seed: Any) -> None:
    """Drop every per-request key, then merge ``seed`` into the context.

    Called once per request by ``RequestIdMiddleware`` (the outermost middleware,
    so it runs before anything can populate the context), so that a request which
    does not populate a key cannot inherit the value left behind by a previous
    request handled in the same task.

    Keys in :data:`REQUEST_SCOPED_KEYS` are *removed* rather than set to ``None``,
    which matters because some readers pass a non-``None`` default —
    ``ctx.get(PROVIDER, ROUTER_PROVIDER_SENTINEL)`` in the error-path attribution
    and ``ctx.get("provider", "unknown")`` in the HTTP retry log. A present-but-
    ``None`` value silences those defaults and would relabel a pre-routing
    failure from ``"router"`` to ``None``. Anything ``seed`` supplies is written
    back afterwards, so a key the middleware always sets stays present.
    """
    current_value = _ctx.get()
    if not current_value:
        _ctx.set(dict(seed))
        return
    values = {k: v for k, v in current_value.items() if k not in _REQUEST_SCOPED_KEYS_SET}
    values.update(seed)
    _ctx.set(values)


def publish_upstream_provider(provider: str | None) -> None:
    """Attribute the current request's failure to the upstream that produced it.

    Call this from any path that relays an upstream error to the client. The
    label lands on the request-log record and is what lets
    ``RequestLogMiddleware`` and ``FailedRequestRateRule`` tell a relayed
    upstream failure from one the gateway raised itself. That distinction is
    load-bearing for 401 in particular: a gateway-issued 401 is routine
    token-refresh churn, while an upstream 401 means the gateway's *own*
    configured credential was refused — an all-users outage. Without
    attribution the two are the same bare 401, which is how a local endpoint
    rejecting the gateway's key for an hour stayed below the log threshold and
    never reached the failure-rate rule.

    No-ops for a missing label or the :data:`ROUTER_PROVIDER_SENTINEL`, neither
    of which identifies an upstream that actually answered.
    """
    if provider and provider != ROUTER_PROVIDER_SENTINEL:
        update({PROVIDER: provider})


def mark_model_not_found() -> None:
    """Tag the current request as a gateway model-not-found (client-driven 404).

    A user asked for an unknown or unauthorized model, so the gateway raised the
    404 itself. Surfaced onto the request log record so the failed-request-rate
    alert can exclude these user-driven 404s — the same way the DB-query alerter
    excludes the model-not-found error strings. Genuine *upstream* provider 404s
    are left unmarked so they still count toward the alert.
    """
    update({CLIENT_ERROR_KIND: MODEL_NOT_FOUND})


def mark_model_queued() -> None:
    """Tag the current request as answered "model queued" by its upstream.

    The model's on-demand deployment is waiting for capacity, so the request got
    a 503 with nothing wrong anywhere. Surfaced onto the request log record so
    the failed-request-rate alert leaves it out, as the DB-query alerter does.
    """
    update({CLIENT_ERROR_KIND: MODEL_QUEUED})


__all__ = [
    "CLIENT_ERROR_KIND",
    "MODEL_NOT_FOUND",
    "MODEL_QUEUED",
    "PRICING_SNAPSHOT",
    "PRICING_TIME",
    "PROVIDER",
    "REQUEST_SCOPED_KEYS",
    "ROUTER_PROVIDER_SENTINEL",
    "USER_ROLE",
    "caller",
    "caller_label",
    "get",
    "get_bundle_lease",
    "mark_model_not_found",
    "mark_model_queued",
    "publish_upstream_provider",
    "push",
    "push_bundle_lease",
    "reset_request_scope",
    "set",
    "update",
]
