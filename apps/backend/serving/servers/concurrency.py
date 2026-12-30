"""Per-user concurrency limiter.

Caps the number of simultaneous in-flight inference requests per user,
keyed by ``user_id``. Backed by an in-process counter under the asyncio
single-thread invariant — no Redis, no DB.

Limits are resolved per-call via a ``LimitsProvider`` async callable so
operators can adjust caps at runtime through the admin settings API.
Each existing ``_UserSlot`` lazily resizes on its owner's next acquire.
The slot's *role label* remains sticky to its creation-time value so
rejection logs stay coherent across role changes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from serving.adapters.anthropic_aliases import resolve_anthropic_alias
from serving.observability import detached_tasks
from serving.observability.rejection_log import extract_prompt_from_body, log_rejection
from serving.user_tags import tag_concurrency_cap, within_tag_cap
from serving.utils.logging import get_logger

logger = get_logger(__name__)

LimitsProvider = Callable[[], Awaitable[dict[str, int]]]

# Sentinel cap meaning "no per-user concurrency limit". A role whose limit
# resolves to this value (e.g. ``user_concurrency_admin = 0``) never has its
# requests rejected by the limiter; in-flight counts are still tracked so
# re-imposing a finite cap at runtime takes effect on the next acquire.
UNLIMITED_CONCURRENCY = 0

# Per-user concurrency cap applied to concurrency-exempt models ("not limited
# by concurrency"). Exempt-model requests do not count against the user's
# normal role-based budget, but are still bounded to this many concurrent
# in-flight requests per user so a single user cannot open unbounded
# concurrent requests against an exempt model.
EXEMPT_MODEL_USER_CONCURRENCY_LIMIT = 64

# Per-user cap on concurrent ``/v1/messages/count_tokens`` requests. Counting is
# done in-process (it tokenizes the request) and is not billed, so it gets a
# budget of its own: it must not take the slots the user's inference requests
# run in -- Claude Code counts while its turns stream -- yet one user must not
# be able to keep the tokenizer busy for everyone.
COUNT_TOKENS_USER_CONCURRENCY_LIMIT = 4

# Per-user cap on requests whose body is being read and decoded before
# admission (see ``enforce_user_concurrency``: the budget a request is admitted
# under depends on its model). Held from before the body is read until the
# request has its slot or its 429, so a user already at their cap cannot keep
# any number of bodies -- each up to ``REQUEST_MAX_BODY_MB``, and several times
# that once decoded -- in memory waiting for that 429. An ordinary body is read
# at once, so this binds only on bodies still arriving.
INTAKE_USER_CONCURRENCY_LIMIT = 4

# Per-user cap on ``POST /v1/batches`` requests in progress. Each holds its whole
# body, up to ``BATCH_MAX_BODY_MB``, until the batch is stored, and the caps on
# batches count only the stored ones. A budget of its own: checking tens of
# thousands of requests takes a while, and must not hold up the user's inference.
BATCH_CREATE_USER_CONCURRENCY_LIMIT = 4


def _build_fallback_limits() -> dict[str, int]:
    """Derive fallback caps from the runtime-settings registry.

    The registry import is deferred to the function body so importing this
    module never forces an early import of ``runtime_settings``.
    """
    from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY

    return {
        role: int(RUNTIME_SETTINGS_REGISTRY[f"user_concurrency_{role}"]["default"])
        for role in ("free", "pro", "internal", "admin")
    }


# Conservative fallback when the provider raises (e.g., DB hiccup). Computed
# once at import time from the registry defaults so the two sources cannot
# drift over time.
_FALLBACK_LIMITS: dict[str, int] = _build_fallback_limits()


def static_limits_provider(limits: dict[str, int]) -> LimitsProvider:
    """Wrap a plain dict in a ``LimitsProvider``."""
    snapshot = dict(limits)

    async def _provider() -> dict[str, int]:
        return snapshot

    return _provider


async def get_user_concurrency_for_role(
    role: str,
    runtime_settings: Any | None,
    *,
    is_admin: bool = False,
) -> int:
    """Return the per-user concurrency cap for ``role``.

    Reads the ``user_concurrency_<role>`` runtime setting if registered.
    Falls back to ``_FALLBACK_LIMITS`` when runtime settings are unavailable or
    the role has no registered setting. An unknown role degrades to the
    ``free`` fallback.

    Mirrors ``UserConcurrencyLimiter._limit_for``: when ``is_admin`` is true,
    the admin cap is used regardless of ``role`` so callers report what the
    limiter actually enforces.
    """
    from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY

    role_key = "admin" if is_admin else (role or "free").lower()
    setting_key = f"user_concurrency_{role_key}"

    if runtime_settings is not None and setting_key in RUNTIME_SETTINGS_REGISTRY:
        return await runtime_settings.get_int(setting_key)

    if role_key not in _FALLBACK_LIMITS:
        logger.warning(
            "No concurrency runtime setting for role %r — falling back to free-tier cap",
            role,
        )
    return _FALLBACK_LIMITS.get(role_key, _FALLBACK_LIMITS["free"])


async def effective_user_concurrency(
    user: dict[str, Any],
    runtime_settings: Any | None,
) -> int:
    """Return the cap ``UserConcurrencyLimiter`` enforces for this account.

    An explicit per-account override wins over the role cap, and a cap one of
    the account's user tags sets holds either (:func:`serving.user_tags.within_tag_cap`).
    ``0`` means unlimited.
    """
    override = user.get("max_concurrent_requests")
    if override is not None:
        capacity = int(override)
    else:
        capacity = await get_user_concurrency_for_role(
            user.get("role") or "free",
            runtime_settings,
            is_admin=bool(user.get("is_admin", False)),
        )
    return within_tag_cap(capacity, tag_concurrency_cap(user))


@dataclass
class _UserSlot:
    """Tiny counter for one user's in-flight requests.

    asyncio is single-threaded; ``try_acquire`` and ``release`` contain no
    ``await`` and therefore execute atomically with respect to other tasks
    on the same event loop. No internal lock is needed.
    """

    capacity: int
    role: str  # role label captured at slot creation; used for logging
    in_use: int = 0

    def try_acquire(self) -> bool:
        if self.capacity != UNLIMITED_CONCURRENCY and self.in_use >= self.capacity:
            return False
        self.in_use += 1
        return True

    def release(self) -> None:
        if self.in_use > 0:
            self.in_use -= 1


class UserConcurrencyLimiter:
    """Per-user in-flight request limiter with runtime-adjustable caps."""

    def __init__(self, limits_provider: LimitsProvider):
        self._provider = limits_provider
        self._slots: dict[str, _UserSlot] = {}

    async def _read_limits(self) -> dict[str, int]:
        """Resolve current limits, falling back to defaults on error."""
        try:
            return await self._provider()
        except Exception:
            logger.exception("user_concurrency: limits provider failed; falling back to defaults")
            return dict(_FALLBACK_LIMITS)

    @staticmethod
    def _limit_for(role: str, is_admin: bool, limits: dict[str, int]) -> int:
        if is_admin:
            return limits.get("admin", _FALLBACK_LIMITS["admin"])
        role_key = (role or "free").lower()
        if role_key in limits:
            return limits[role_key]
        return limits.get("free", _FALLBACK_LIMITS["free"])

    @staticmethod
    def _role_label(role: str, is_admin: bool, limits: dict[str, int]) -> str:
        if is_admin:
            return "admin"
        role_key = (role or "free").lower()
        if role_key in limits:
            return role_key
        return "free"

    async def try_acquire(
        self,
        user_id: str,
        role: str,
        is_admin: bool,
        max_concurrent_requests: int | None = None,
        tag_cap: int | None = None,
    ) -> tuple[bool, int, str]:
        """Non-blocking acquire.

        Returns ``(granted, capacity, role_label)`` where *capacity*
        reflects the slot's **current** capacity after any lazy resize and
        *role_label* is the slot's sticky label.

        *max_concurrent_requests* overrides the role-based default when set.
        *tag_cap*, a cap one of the user's tags sets, holds whichever applies:
        it lowers a larger capacity and makes an unlimited one finite.
        """
        limits = await self._read_limits()
        target_capacity = within_tag_cap(
            (
                max_concurrent_requests
                if max_concurrent_requests is not None
                else self._limit_for(role, is_admin, limits)
            ),
            tag_cap,
        )
        target_label = self._role_label(role, is_admin, limits)

        slot = self._slots.get(user_id)
        if slot is None:
            slot = _UserSlot(capacity=target_capacity, role=target_label)
            self._slots[user_id] = slot

        # Lazy resize: only `capacity` is dynamic; role label stays sticky.
        if slot.capacity != target_capacity:
            slot.capacity = target_capacity

        granted = slot.try_acquire()
        label = slot.role
        if not granted:
            logger.warning(
                "concurrency_rejected",
                extra={
                    "event": "concurrency_rejected",
                    "user_id": user_id,
                    "role": label,
                    "limit": slot.capacity,
                },
            )
        return granted, slot.capacity, label

    def release(self, user_id: str) -> None:
        """Release a slot. Idempotent for unknown user_id."""
        slot = self._slots.get(user_id)
        if slot is None:
            return
        slot.release()


# Dependency lives at the bottom of the module so it can reference the
# limiter class defined above.

from contextlib import asynccontextmanager
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar

from fastapi import Depends, HTTPException, Request
from starlette.requests import ClientDisconnect

from serving import quota
from serving.auto_mode import auto_mode_for
from serving.batch.interactive_load import INTERACTIVE_LOAD, InteractiveLoadTracker
from serving.pricing import effective_pricing
from serving.routing_runtime.view import (
    resolve_active_live_routing_table,
    resolve_readonly_model_view,
)
from serving.shared_spend.ledger import AccountErased
from serving.spend_ledger import Reservation, spend_check_of
from serving.surfaces.context import InteractiveAdmission
from serving.utils import context as req_ctx
from serving.utils.tokens import output_allowance, token_limit

from .auth import _quota_exceeded, verify_api_key
from .deps import (
    get_embedding_adapters,
    get_model_concurrency_resolver,
    get_router,
    get_user_concurrency_limiter,
)
from .request_body import decode_json_body

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Iterable

    from serving.routing_runtime.view import PublishedModelView, ReadOnlyRoutingSnapshot
    from serving.spend_ledger import SpendCheck

_ModelViewLookup = Callable[[str], "PublishedModelView | None"]


def _request_services(request: Any) -> Any | None:
    """Return ``request.app.state.services`` when present without failing on bare scopes."""
    scope = getattr(request, "scope", None)
    app = scope.get("app") if isinstance(scope, Mapping) else None
    state = getattr(app, "state", None)
    return getattr(state, "services", None)


def _make_model_view_lookup(
    app_services: Any | None,
    router: Any,
) -> _ModelViewLookup | None:
    """Return a per-request version-checked single-model lookup when ``LiveRoutingTable`` is active."""
    active_table = resolve_active_live_routing_table(app_services, router)
    if active_table is None:
        return None
    cache: dict[str, tuple[tuple[Any, ...], PublishedModelView | None]] = {}

    def _current_stamp(model_or_alias: str) -> tuple[Any, ...]:
        if active_table.is_model_retired(model_or_alias):
            return ("retired", model_or_alias)
        with active_table._lock:
            bundle = active_table._bundles.get(model_or_alias)
            if bundle is None:
                canonical = active_table._alias_to_canonical.get(model_or_alias)
                bundle = active_table._bundles.get(canonical) if canonical is not None else None
            if bundle is None:
                return ("missing", model_or_alias)
            canonical_id = bundle.model_id
            generation = active_table._model_generations.get(canonical_id, 0)
            published = bool(getattr(bundle.route, "published", True))
        if active_table.is_model_retired(canonical_id) or not published:
            return ("retired", canonical_id, generation)
        return (
            canonical_id,
            generation,
            active_table.security_gate.disabled_providers,
            active_table.effective_required_role_for_bundle(bundle),
            active_table.security_gate.transition_block_for(canonical_id) is not None,
        )

    def _lookup(model_or_alias: str) -> PublishedModelView | None:
        stamp = _current_stamp(model_or_alias)
        cached = cache.get(model_or_alias)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        view = resolve_readonly_model_view(
            app_services,
            model_or_alias,
            router,
            live_table=active_table,
        )
        cache[model_or_alias] = (stamp, view)
        return view

    _lookup.current_stamp = _current_stamp  # type: ignore[attr-defined]
    return _lookup


_MAX_ADMISSION_CONVERGENCE_PASSES = 4


def _current_model_token(
    model: str | None,
    *,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
    model_view_lookup: _ModelViewLookup | None,
) -> tuple[str | None, Any]:
    """Return ``(canonical_model_id, version_token)`` in O(1) without extra projections."""
    if not model:
        return None, None
    canonical = canonical_model_id(
        model,
        router=router,
        embedding_adapters=embedding_adapters,
        model_view_lookup=model_view_lookup,
    )
    resolved = resolve_anthropic_alias(model)
    names = (model,) if resolved == model else (model, resolved)
    stamp_fn = getattr(model_view_lookup, "current_stamp", None)
    if callable(stamp_fn):
        return canonical, tuple(stamp_fn(name) for name in names)
    routes = getattr(router, "routes", None)
    embeddings = embedding_adapters or {}
    return (
        canonical,
        tuple(
            (
                canonical if name == resolved else None,
                id(routes.get(name))
                if isinstance(routes, dict) and routes.get(name) is not None
                else None,
                id(embeddings.get(name)) if embeddings.get(name) is not None else None,
            )
            for name in names
        ),
    )


def _reject_concurrency_429(
    request: Request,
    user: dict[str, Any],
    *,
    limit: int,
    role_label: str,
    scope: str | None = None,
) -> None:
    """Log and raise the standard 429 concurrency refusal."""
    reason = (
        f"scope={scope} limit={limit}" if scope is not None else f"limit={limit} role={role_label}"
    )
    detached_tasks.rejection_log(  # its row is written after the 4xx is sent
        log_rejection(
            request=request,
            status_code=429,
            error_code="concurrency_limit_exceeded",
            reason=reason,
            user=user,
            prompt=_rejection_prompt(request),
        )
    )
    error_detail: dict[str, Any] = {
        "code": "concurrency_limit_exceeded",
        "message": f"Too many concurrent requests (limit: {limit})",
        "limit": limit,
    }
    if scope is not None:
        error_detail["scope"] = scope
    else:
        error_detail["role"] = role_label
    raise HTTPException(
        status_code=429,
        detail={"error": error_detail},
        headers={"Retry-After": "1"},
    )


_Endpoint = TypeVar("_Endpoint", bound=Callable[..., Any])

#: The body fields each API reads as a request's output limit, by the names its
#: batch target shares; none for embeddings, which write no output. A request
#: runs with the smallest of them it sets, forwarded upstream as one limit. An
#: API ignores every other output-limit field a body carries, so the estimate
#: of what a request may cost does too: trusted, a field set to 1 would shrink
#: the request's reservation to the flat minimum while it ran with the limit it
#: forwards, or with its route's.
OUTPUT_LIMIT_FIELDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        # The chat request (``ChatCompletionRequest``) reads ``max_tokens`` and
        # its alias ``max_completion_tokens``, the smaller when both are set,
        # and drops ``max_output_tokens``; ``/completion`` and the playground's
        # chat are served as it.
        "chat": ("max_tokens", "max_completion_tokens"),
        # OpenAI's text completions (``TextCompletionRequest``) read
        # ``max_tokens`` alone.
        "completions": ("max_tokens",),
        # Required; forwarded as it is, or translated to the chat ``max_tokens``.
        "messages": ("max_tokens",),
        # Translated to the chat ``max_tokens``
        # (``responses_request_to_chat_params``); a ``max_tokens`` of its own
        # is dropped.
        "responses": ("max_output_tokens",),
        "embeddings": (),
    }
)
#: The attribute a route's endpoint names the API it serves with (:func:`estimated_as`).
ESTIMATE_SURFACE_ATTRIBUTE = "estimate_surface"
#: How long a request waits for the size of the stored conversation it continues
#: (:func:`_stored_conversation_size`). PostgreSQL measures 17 MB of JSON in
#: about 0.15 seconds; a store that is slower must not hold the request up.
STORED_SIZE_TIMEOUT_SEC = 1.0


async def _admit_spend(
    request: Request,
    user: dict[str, Any],
    *,
    model: str | None = None,
    router: Any = None,
    embedding_adapters: dict[str, Any] | None = None,
    operation: str = "request",
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
    model_view_lookup: _ModelViewLookup | None = None,
    existing_reservation: Any | None = None,
    stored_bytes: int | None = None,
    candidates: list[str] | None = None,
    candidates_resolved: bool = False,
) -> Reservation | None:
    """Reserve the request's estimated cost against the check its gate made.

    ``verify_api_key`` refused a caller already over a limit, counting the
    requests then in flight; others may have been admitted since. Checking
    again and reserving in one step (:meth:`~serving.spend_ledger.SpendCheck.admit`)
    is what keeps concurrent requests from all fitting into the same remaining
    budget. Raises the same 429 the gate does when the request no longer fits.
    What is reserved is the request's own estimate (:func:`_reserved_cost`),
    up to what the caller's limits have left: its prompt with the stored
    conversation it continues (:func:`_stored_conversation_size`), the output
    it allows read from the fields its route's API reads
    (:func:`estimated_as`), and for an auto model at the dearest model its tier
    may serve the caller (:func:`_auto_candidates`), since which of them serves
    is decided only after admission. ``None`` for a caller with no check (auth
    disabled, or a gate that a test replaced): nothing to reserve against.

    In the shared accounting mode the reservation is made in the database
    (:meth:`~serving.spend_ledger.SpendCheck.reserve`) and published in the
    request context (``req_ctx.SPEND_RESERVATION``), where the costs the
    request records find it; a database that cannot answer in time raises the
    request path's 503 (:class:`~serving.storage.pools.DatabaseBusyError`).
    In either mode whoever takes the reservation releases it when the request
    ends, however it ends: what the request is charged is what its billing
    point recorded by then.
    """
    check = spend_check_of(user)
    if check is None:
        return None
    view_lookup = (
        model_view_lookup
        if (routing_snapshot is not None or model_view_lookup is not None)
        else _make_model_view_lookup(_request_services(request), router)
    )
    resolved_candidates = (
        candidates
        if candidates_resolved
        else await _auto_candidates(
            request,
            user,
            model,
            router,
            routing_snapshot=routing_snapshot,
            model_view_lookup=view_lookup,
        )
    )
    resolved_stored_bytes = (
        stored_bytes if stored_bytes is not None else await _stored_conversation_size(request, user)
    )
    estimate = _reserved_cost(
        request,
        model,
        router=router,
        embedding_adapters=embedding_adapters,
        candidates=resolved_candidates,
        stored_bytes=resolved_stored_bytes,
        routing_snapshot=routing_snapshot,
        model_view_lookup=view_lookup,
    )
    try:
        if existing_reservation is not None:
            reservation, refusal = await check.reserve(
                estimate,
                operation=operation,
                replacing=existing_reservation,
            )
        else:
            reservation, refusal = await check.reserve(
                estimate,
                operation=operation,
            )
    except AccountErased:
        raise HTTPException(
            status_code=401, detail="This account is no longer available."
        ) from None
    # SpendCheck.reserve owns replacement. Only update the request's billing context here.
    if reservation is not None and getattr(reservation, "charge", None) is not None:
        req_ctx.update({req_ctx.SPEND_RESERVATION: reservation})
    elif (
        existing_reservation is not None
        and reservation is not None
        and reservation is not existing_reservation
    ):
        current_ctx = req_ctx.get()
        if current_ctx.get(req_ctx.SPEND_RESERVATION) is existing_reservation:
            updated_ctx = dict(current_ctx)
            updated_ctx.pop(req_ctx.SPEND_RESERVATION, None)
            req_ctx.set(updated_ctx)
    if refusal is not None:
        raise _quota_exceeded(
            request,
            user_id=check.user_id,
            role=user.get("role") or "free",
            refusal=refusal,
            context=user,
        )
    return reservation


def _declared_candidates_token(
    declared_models: tuple[str, ...],
    *,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
    model_view_lookup: _ModelViewLookup | None,
) -> tuple[Any, ...]:
    """Return a version token tuple over declared auto-tier candidates."""
    return tuple(
        _current_model_token(
            candidate_model,
            router=router,
            embedding_adapters=embedding_adapters,
            model_view_lookup=model_view_lookup,
        )
        for candidate_model in declared_models
    )


async def _auto_candidates_with_scope(
    request: Request,
    user: dict[str, Any],
    model: str | None,
    router: Any,
    *,
    embedding_adapters: dict[str, Any] | None = None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
    model_view_lookup: _ModelViewLookup | None = None,
) -> tuple[
    list[str] | None, tuple[str, ...] | None, tuple[str, ...] | None, tuple[Any, ...] | None
]:
    """Return ``(reachable_candidates, tracked_models, declared_models, pre_declared_token)``.

    Capturing ``pre_declared_token`` before ``auto_mode.reachable()`` begins ensures any
    candidate publication, retirement, or price update during an async visibility lookup
    is detected before the spend reservation is finalized.
    """
    try:
        services = _request_services(request)
        auto_mode = await auto_mode_for(model, services)
        if auto_mode is None or (
            router is None and routing_snapshot is None and model_view_lookup is None
        ):
            return None, None, None, None
        profile = auto_mode.config.resolve(model)
        declared = [candidate.model_id for candidate in profile.candidates] if profile else []
        declared_tuple = tuple(dict.fromkeys(declared))
        pre_declared_token = _declared_candidates_token(
            declared_tuple,
            router=router,
            embedding_adapters=embedding_adapters,
            model_view_lookup=model_view_lookup,
        )
        try:
            reachable = await auto_mode.reachable(
                model,
                router,
                user,
                getattr(services, "model_visibility_resolver", None),
                app_services=services,
                routing_snapshot=routing_snapshot,
                model_view_lookup=model_view_lookup,
            )
        except Exception:
            logger.debug("user_concurrency: auto candidates unread", exc_info=True)
            return declared, declared_tuple, declared_tuple, pre_declared_token
        reachable_list = list(reachable)
        tracked = tuple(dict.fromkeys((*declared_tuple, *reachable_list)))
        return reachable_list, tracked, declared_tuple, pre_declared_token
    except Exception:
        logger.debug("user_concurrency: auto candidates skipped", exc_info=True)
        return None, None, None, None


def _auto_scope_token(
    candidates: list[str] | None,
    tracked_models: tuple[str, ...] | None,
    *,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
    model_view_lookup: _ModelViewLookup | None,
) -> Any:
    """Return a version token over an auto tier's candidates; None for fixed models."""
    if candidates is None or tracked_models is None:
        return None
    return (
        tuple(candidates),
        tuple(
            _current_model_token(
                candidate_model,
                router=router,
                embedding_adapters=embedding_adapters,
                model_view_lookup=model_view_lookup,
            )
            for candidate_model in tracked_models
        ),
    )


async def _auto_candidates(
    request: Request,
    user: dict[str, Any],
    model: str | None,
    router: Any,
    *,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
    model_view_lookup: _ModelViewLookup | None = None,
) -> list[str] | None:
    """The models an auto model's tier may serve this caller; None for any other model.

    The route chooses among them only after admission, so the request is
    reserved at whichever of them may cost the most. They are the tier's
    models the caller may use (:meth:`~serving.auto_mode.AutoMode.reachable`),
    whether or not an endpoint of theirs is admitted now, and every model the
    tier lists when that cannot be read. None while auto mode is off, when
    the route answers the name as an unknown model. Never raises.
    """
    candidates, _tracked, _declared, _pre_token = await _auto_candidates_with_scope(
        request,
        user,
        model,
        router,
        routing_snapshot=routing_snapshot,
        model_view_lookup=model_view_lookup,
    )
    return candidates


async def _stored_conversation_size(request: Request, user: dict[str, Any]) -> int:
    """The size of the stored conversation a Responses request continues; 0 when it names none.

    ``previous_response_id`` makes a conversation the gateway stored part of
    the prompt, beside what the body holds. The route loads it after admission,
    by the same owner; this reads its size only. A store that fails, or that
    takes longer than :data:`STORED_SIZE_TIMEOUT_SEC`, counts as 0: an estimate
    must not cost a request its admission.
    """
    body = getattr(request, "_json", None)
    if not isinstance(body, dict) or _estimate_surface(request) != "responses":
        return 0
    response_id = body.get("previous_response_id")
    if not isinstance(response_id, str) or not response_id:
        return 0
    try:
        store = getattr(_request_services(request), "responses_store", None)
        if store is None:
            return 0
        async with asyncio.timeout(STORED_SIZE_TIMEOUT_SEC):
            size = await store.conversation_size(
                response_id, user_id=user.get("user_id") or "anonymous"
            )
        return size or 0
    except Exception:
        logger.debug("user_concurrency: stored conversation not measured", exc_info=True)
        return 0


def estimated_as(surface: str) -> Callable[[_Endpoint], _Endpoint]:
    """Declare the API a route serves, so that its admission reads the body as that API does.

    Admission (:func:`enforce_user_concurrency`, and the playground's) runs
    before the route and estimates from the body what the request may cost.
    Which output limit the request runs with depends on the API that reads
    it, not on the body: the estimate reads the fields *surface* reads
    (:data:`OUTPUT_LIMIT_FIELDS`) and no other, and the model's output limit
    when they are absent. A route that declares nothing is estimated
    trusting no field, at the output limit. Every route admitted this way
    declares its API.

    Raises:
        ValueError: *surface* is not an API of :data:`OUTPUT_LIMIT_FIELDS`.
    """
    if surface not in OUTPUT_LIMIT_FIELDS:
        raise ValueError(f"unknown API {surface!r}; one of {sorted(OUTPUT_LIMIT_FIELDS)}")

    def declare(endpoint: _Endpoint) -> _Endpoint:
        setattr(endpoint, ESTIMATE_SURFACE_ATTRIBUTE, surface)
        return endpoint

    return declare


def _estimate_surface(request: Any) -> str | None:
    """The API the request's route serves (:func:`estimated_as`); None for one that names none."""
    scope = getattr(request, "scope", None)
    route = scope.get("route") if isinstance(scope, dict) else None
    surface = getattr(getattr(route, "endpoint", None), ESTIMATE_SURFACE_ATTRIBUTE, None)
    return surface if isinstance(surface, str) and surface in OUTPUT_LIMIT_FIELDS else None


def _reserved_cost(
    request: Request,
    model: str | None,
    *,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
    candidates: Iterable[str] | None = None,
    stored_bytes: int = 0,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
    model_view_lookup: _ModelViewLookup | None = None,
) -> float:
    """What a request may cost, reserved against its caller's limits while it runs.

    :func:`request_cost_estimate` of the body the request sent, the JSON read
    from it, read as the API its route serves reads it (:func:`estimated_as`),
    and the *stored_bytes* of the conversation it continues, for the model it
    names -- or, for an auto model, for *candidates*: the models its tier may
    serve the caller (:func:`_auto_candidates`). The flat minimum when the body
    was not read.
    """
    return request_cost_estimate(
        getattr(request, "_body", None),
        getattr(request, "_json", None),
        [model] if candidates is None else candidates,
        surface=_estimate_surface(request),
        router=router,
        embedding_adapters=embedding_adapters,
        stored_bytes=stored_bytes,
        routing_snapshot=routing_snapshot,
        model_view_lookup=model_view_lookup,
    )


def request_cost_estimate(
    body: Any,
    payload: Any,
    models: Iterable[str | None],
    *,
    surface: str | None,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
    stored_bytes: int = 0,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
    model_view_lookup: _ModelViewLookup | None = None,
) -> float:
    """What a request may cost: what its admission reserves while it runs.

    An interactive request (:func:`_reserved_cost`) and a batch item (the
    body its attempt sends, :class:`~serving.batch.scheduler.BatchScheduler`)
    are estimated alike. In the ledger currency, as the spend ledger counts:
    the prices are :func:`~serving.pricing.effective_pricing`'s, and the flat
    minimum is :func:`serving.quota.estimated_request_cost`.

    :func:`serving.quota.estimate_request_cost` of the prompt -- *body*, the
    bytes the request sends, and *stored_bytes* of a stored conversation it
    continues, a token for every four, at most the context window -- and of the
    output *payload*, the JSON the body holds, allows. That
    is the smallest of the fields the request's API, *surface*, reads as its
    output limit (:data:`OUTPUT_LIMIT_FIELDS`: ``max_tokens`` or its alias
    ``max_completion_tokens`` for Chat Completions, ``max_tokens`` for
    Messages, ``max_output_tokens`` for Responses), at most the output limit,
    and that limit when they are absent: the request then runs with no limit
    of its own, or with its route's. Any other output-limit field the body
    carries is ignored, as its API ignores it, and with *surface* None (an API
    not known) every one is. An embedding has no output: its input is all it
    costs. Each at the dearest of the routes of *models*
    (:func:`_route_configs`), since any of them may serve it: the model the
    request names, or every model an auto model's tier may serve the
    caller. The flat minimum when there is no
    body or no model of *models* is known and priced. Never raises: an
    estimate must not cost a request its admission.
    """
    try:
        if not isinstance(body, bytes) or (
            router is None and routing_snapshot is None and model_view_lookup is None
        ):
            return quota.estimated_request_cost()
        configs = [
            config
            for model in models
            for config in _route_configs(
                model,
                router=router,
                embedding_adapters=embedding_adapters,
                routing_snapshot=routing_snapshot,
                model_view_lookup=model_view_lookup,
            )
        ]
        prices = [price for price in map(_prices, configs) if price is not None]
        if not prices:
            return quota.estimated_request_cost()
        context_limit = max(token_limit(getattr(config, "context_length", 0)) for config in configs)
        output_limit = max(
            token_limit(getattr(config, "max_output_length", 0)) for config in configs
        )
        prompt_tokens = (len(body) + stored_bytes) // 4
        if context_limit:
            prompt_tokens = min(prompt_tokens, context_limit)
        if surface == "embeddings" or all(
            getattr(config, "model_type", "chat") == "embedding" for config in configs
        ):
            output_tokens = 0
        else:
            fields = OUTPUT_LIMIT_FIELDS.get(surface, ()) if surface is not None else ()
            output_tokens = output_allowance(payload, output_limit, fields)
        return quota.estimate_request_cost(
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            prompt_price=max(prompt for prompt, _ in prices),
            completion_price=max(completion for _, completion in prices),
        )
    except Exception:
        logger.debug("user_concurrency: reservation estimate skipped", exc_info=True)
        return quota.estimated_request_cost()


def _route_configs(
    model: str | None,
    *,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
    model_view_lookup: _ModelViewLookup | None = None,
) -> list[Any]:
    """The configs of the routes that may serve *model*: its chat routes', else its embedding's.

    Chat Completions and Responses look a model up by the name the request
    gives, an auto tier's candidates included; Messages by the registry id
    the Anthropic alias map rewrites it to
    (:func:`~serving.adapters.anthropic_aliases.resolve_anthropic_alias`). A
    model registered under an id the map also rewrites (``claude-opus-4-6``)
    is served by its own route on the first and by its alias's on the second,
    so the routes of both names count: looked up only as its alias, it found
    no route and was reserved at the flat minimum, or at another model's
    prices.
    """
    if not isinstance(model, str):
        return []
    names = dict.fromkeys((model, resolve_anthropic_alias(model)))
    if routing_snapshot is not None or model_view_lookup is not None:
        resolved_views = [
            (
                routing_snapshot.resolve_model(name)
                if routing_snapshot is not None
                else model_view_lookup(name)  # type: ignore[misc]
            )
            for name in names
        ]
        configs = [
            ep.config
            for view in resolved_views
            if view is not None and view.model_type != "embedding"
            for ep in view.active_endpoints
        ]
        if configs:
            return configs
        emb_cfg = next(
            (
                view.primary_embedding_config
                for view in resolved_views
                if view is not None
                and view.model_type == "embedding"
                and view.has_embedding_adapter
                and view.primary_embedding_config is not None
            ),
            None,
        )
        return [emb_cfg] if emb_cfg is not None else []
    configs = [
        adapter.config
        for route in (router.routes.get(name) for name in names)
        if route is not None
        for adapter, _weight in route.adapters
    ]
    if configs:
        return configs
    embeddings = embedding_adapters or {}
    embedding = next((embeddings[name] for name in names if name in embeddings), None)
    return [embedding.config] if embedding is not None else []


def _prices(config: Any) -> tuple[float, float] | None:
    """A route's ``(prompt, completion)`` prices, USD per million tokens; None if unpriced."""
    try:
        pricing = effective_pricing(config)
        if not isinstance(pricing, dict):
            return None
        return float(pricing.get("prompt") or 0), float(pricing.get("completion") or 0)
    except Exception:
        return None


def _track_interactive_request(canonical: str | None) -> InteractiveLoadTracker:
    """Count this request as interactive load for its full lifetime.

    The tracker is retargetable: the route's execution moves the count to the
    concrete model once an auto model is resolved, through the
    :class:`~serving.surfaces.context.InteractiveAdmission` the dependency
    yields. A batch item holds no tracker; it is not interactive traffic.
    """
    return INTERACTIVE_LOAD.track(canonical)


def _exempt_slot_key(user_id: str) -> str:
    """Return the separate per-user budget key for concurrency-exempt models.

    Exempt-model requests must not consume the user's normal in-flight slots,
    so they acquire against a distinct key. User identifiers are ULIDs (or the
    literal ``"anonymous"``) and never contain ``:``, so the exempt-budget key
    can never collide with a real user's normal key.
    """
    return f"{user_id}:exempt"


def _count_tokens_slot_key(user_id: str) -> str:
    """Return the per-user budget key for token counting (see :func:`_exempt_slot_key`)."""
    return f"{user_id}:count_tokens"


def intake_slot_key(user_id: str) -> str:
    """Return the per-user budget key for bodies read before admission (see :func:`_exempt_slot_key`)."""
    return f"{user_id}:intake"


async def _take_intake_slot(
    request: Request,
    user: dict[str, Any],
    limiter: UserConcurrencyLimiter,
    *,
    batch_create: bool = False,
) -> str:
    """Count a request whose body is read before admission against its caller's intake budget.

    Taken before anything of the body is read, and given back once the request
    has its slot or its 429 (:data:`INTAKE_USER_CONCURRENCY_LIMIT`). Returns the
    key to release. When the budget is spent the request is refused with the
    concurrency 429 there and then, its body unread. A *batch_create* counts
    against a budget of its own (:data:`BATCH_CREATE_USER_CONCURRENCY_LIMIT`).
    """
    user_id = user["user_id"]
    if batch_create:
        key, budget = f"{user_id}:batch_create", BATCH_CREATE_USER_CONCURRENCY_LIMIT
        what, doing = "batch create", "batch creates in progress"
    else:
        key, budget = intake_slot_key(user_id), INTAKE_USER_CONCURRENCY_LIMIT
        what, doing = "intake", "concurrent requests still sending their bodies"
    granted, limit, role_label = await limiter.try_acquire(
        key,
        user.get("role", "free") or "free",
        bool(user.get("is_admin", False)),
        budget,
    )
    if granted:
        return key
    detached_tasks.rejection_log(  # its row is written after the 4xx is sent
        log_rejection(
            request=request,
            status_code=429,
            error_code="concurrency_limit_exceeded",
            reason=f"{what} limit={limit} role={role_label}",
            user=user,
            prompt="",
        )
    )
    raise HTTPException(
        status_code=429,
        detail={
            "error": {
                "code": "concurrency_limit_exceeded",
                "message": f"Too many {doing} (limit: {limit})",
                "limit": limit,
                "role": role_label,
            }
        },
        headers={"Retry-After": "1"},
    )


@asynccontextmanager
async def intake_slot(
    request: Request,
    user: dict[str, Any],
    limiter: UserConcurrencyLimiter | None,
    *,
    batch_create: bool = False,
) -> AsyncIterator[None]:
    """Hold one of the caller's intake slots while its body is read.

    For a route outside inference admission that buffers a body: the budget the
    inference routes read theirs under (:data:`INTAKE_USER_CONCURRENCY_LIMIT`),
    taken before anything of the body is read, so a caller has only a few bodies
    arriving and being decoded at once; past that the request is refused with
    the concurrency 429, its body unread. Release it before the request takes
    the caller's slots for work of its own, which must not wait on this one.
    With *batch_create*, one of the caller's slots for creating batches instead,
    which are few because a create holds its body until the batch is stored.
    """
    key = (
        None
        if limiter is None
        else await _take_intake_slot(request, user, limiter, batch_create=batch_create)
    )
    try:
        yield
    finally:
        if limiter is not None and key is not None:
            limiter.release(key)


def canonical_model_id(
    model: str | None,
    *,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
    model_view_lookup: _ModelViewLookup | None = None,
) -> str | None:
    """Return the registry id of the model a request names, or None if unknown.

    Resolves Anthropic display aliases (e.g. claude-3-opus-latest) to registry
    IDs before the route lookup, matching how the Anthropic Messages handler
    canonicalizes models. A chat model's id is its route's (an alias shares
    its model's route); a model with no chat route is looked up among the
    embedding adapters. Only models the gateway recognizes resolve: anything a
    caller makes up comes back None, so arbitrary input never reaches a cache
    keyed by model.
    """
    if not model or (router is None and routing_snapshot is None and model_view_lookup is None):
        return None
    resolved = resolve_anthropic_alias(model)
    if routing_snapshot is not None or model_view_lookup is not None:
        view = (
            routing_snapshot.resolve_model(resolved)
            if routing_snapshot is not None
            else model_view_lookup(resolved)  # type: ignore[misc]
        )
        if view is None:
            return None
        if view.model_type != "embedding":
            return view.active_endpoints[0].config.id if view.active_endpoints else None
        if view.has_embedding_adapter and view.primary_embedding_config is not None:
            return view.primary_embedding_config.id
        return None
    route = router.routes.get(resolved)
    canonical = route.adapters[0][0].config.id if route is not None and route.adapters else None
    if canonical is None and embedding_adapters:
        emb = embedding_adapters.get(resolved)
        canonical = getattr(getattr(emb, "config", None), "id", None)
    return canonical


async def _request_model(
    request: Request,
    *,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
    routing_snapshot: ReadOnlyRoutingSnapshot | None = None,
    model_view_lookup: _ModelViewLookup | None = None,
) -> tuple[str | None, str | None]:
    """Read and canonicalize a POST body's model without breaking admission.

    A body that never arrives ends the request here with the 400 the route
    would answer, instead of admitting it: the client went away, or the request
    body limit refused the body (it answers 413 itself and reports a
    disconnect), and either way there is nothing to hold a slot for. A body
    with more JSON values than a request needs is refused with 413 before it is
    decoded (:func:`~serving.servers.request_body.decode_json_body`), and one
    that is not valid JSON is admitted for the route to answer: its decode is
    not repeated there.
    """
    if (
        router is None and routing_snapshot is None and model_view_lookup is None
    ) or request.method != "POST":
        return None, None
    try:
        body = await decode_json_body(request)
    except HTTPException:
        raise
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="There was an error parsing the body") from None
    except Exception:
        logger.debug("user_concurrency: exemption check skipped", exc_info=True)
        return None, None
    try:
        model = body.get("model") if isinstance(body, dict) else None
        canonical = canonical_model_id(
            model,
            router=router,
            embedding_adapters=embedding_adapters,
            routing_snapshot=routing_snapshot,
            model_view_lookup=model_view_lookup,
        )
        return model, canonical
    except Exception:
        logger.debug("user_concurrency: exemption check skipped", exc_info=True)
        return None, None


async def _slot_for_canonical(
    user: dict[str, Any],
    model: str | None,
    canonical: str | None,
    concurrency_resolver: Any,
) -> tuple[str, int | None]:
    """Return ``(slot_key, max_concurrent)`` for a request on *canonical*.

    Models flagged as concurrency-exempt ("not limited by concurrency") do not
    draw on the user's normal role-based budget, but are still capped per user
    so a single user cannot open unbounded concurrent requests against an
    exempt model. An explicit per-user override is honored, but never above
    the cap ("64 at most"); without an override the cap itself applies. A
    user tag's cap holds both budgets alike; the limiter applies it
    (:meth:`UserConcurrencyLimiter.try_acquire`). A failing exemption check
    falls back to the normal budget: it must never break the gate.
    """
    user_id = user["user_id"]
    max_concurrent = user.get("max_concurrent_requests")
    is_exempt_model = False
    if canonical is not None and concurrency_resolver is not None:
        try:
            is_exempt_model = bool(await concurrency_resolver.is_exempt(canonical))
        except Exception:
            logger.debug("user_concurrency: exemption check skipped", exc_info=True)
    if not is_exempt_model:
        return user_id, max_concurrent
    logger.debug(
        "user_concurrency: model exempt; using separate per-user budget",
        extra={"model": model, "canonical": canonical},
    )
    if max_concurrent is None:
        max_concurrent = EXEMPT_MODEL_USER_CONCURRENCY_LIMIT
    else:
        max_concurrent = min(max_concurrent, EXEMPT_MODEL_USER_CONCURRENCY_LIMIT)
    return _exempt_slot_key(user_id), max_concurrent


def scope_concurrency_limits(user: dict[str, Any]) -> list[tuple[str, str, int]]:
    """Return the shared project slot, when the project has an explicit cap."""
    project_id = user.get("project_id")
    capacity = user.get("project_max_concurrent_requests")
    if project_id is None or capacity is None:
        return []
    return [("project", f"scope:project:{project_id}", int(capacity))]


def _rejection_prompt(request: Request) -> list[dict[str, Any]] | str:
    """The cached request body's prompt for the rejection log, or empty.

    Never reads the body: forcing the server to await the full body of a
    request it is rejecting would be a slowloris/DoS foothold.
    """
    cached_json = getattr(request, "_json", None)
    if cached_json is None:
        return ""
    try:
        return extract_prompt_from_body(cached_json)
    except Exception:
        return ""


@asynccontextmanager
async def admit_interactive_request(
    request: Request,
    user: dict[str, Any],
    *,
    limiter: UserConcurrencyLimiter | None,
    router: Any,
    concurrency_resolver: Any,
    embedding_adapters: dict[str, Any] | None,
    operation: str = "request",
    include_scoped_limits: bool = True,
    warn_if_unconfigured_limiter: bool = True,
    prepare_spend_check: Callable[[], Awaitable[SpendCheck | None]] | None = None,
    reject_concurrency: Callable[[int, str, str | None], NoReturn] | None = None,
) -> AsyncIterator[InteractiveAdmission]:
    """Acquire interactive concurrency slots, interactive load, and converged spend reservation.

    Shared by public API admission (:func:`enforce_user_concurrency`) and
    console playground admission so both surfaces obey the same intake slot,
    per-model exemption, bounded routing-version convergence loop, in-place
    reservation replacement, and failure/cancellation cleanup semantics.
    """
    model_view_lookup = _make_model_view_lookup(_request_services(request), router)
    parse_before_acquire = limiter is None or concurrency_resolver is not None
    model: str | None = None
    canonical: str | None = None
    intake_key: str | None = None
    held_user_slot: str | None = None
    held_user_max: int | None = None
    scoped_slots: list[str] = []
    reservation: Reservation | None = None

    def _reject_429(limit: int, role_label: str, scope: str | None = None) -> NoReturn:
        if reject_concurrency is not None:
            reject_concurrency(limit, role_label, scope)
        _reject_concurrency_429(request, user, limit=limit, role_label=role_label, scope=scope)
        raise AssertionError("unreachable")  # pragma: no cover

    def _release_intake() -> None:
        nonlocal intake_key
        if limiter is not None and intake_key is not None:
            key = intake_key
            intake_key = None
            limiter.release(key)

    def _release_user_slot() -> None:
        nonlocal held_user_slot, held_user_max
        if limiter is not None and held_user_slot is not None:
            key = held_user_slot
            held_user_slot = None
            held_user_max = None
            limiter.release(key)

    def _release_reservation() -> None:
        nonlocal reservation
        if reservation is not None:
            res = reservation
            reservation = None
            current_ctx = req_ctx.get()
            if current_ctx.get(req_ctx.SPEND_RESERVATION) is res:
                updated_ctx = dict(current_ctx)
                updated_ctx.pop(req_ctx.SPEND_RESERVATION, None)
                req_ctx.set(updated_ctx)
            res.release()

    try:
        role = str(user.get("role", "free") or "free")
        is_admin = bool(user.get("is_admin", False))
        tag_cap = tag_concurrency_cap(user)
        scoped_acquired = not include_scoped_limits
        stored_bytes: int | None = None

        if limiter is None:
            # If the limiter isn't configured (e.g., misconfigured deployment),
            # fail open for per-user admission. Interactive load is independent and
            # remains visible to the batch worker, including a later auto retarget;
            # so is the cost reservation.
            if warn_if_unconfigured_limiter:
                logger.warning(
                    "user_concurrency: limiter is None; passing request through unguarded"
                )
            model, canonical = await _request_model(
                request,
                router=router,
                embedding_adapters=embedding_adapters,
                model_view_lookup=model_view_lookup,
            )
        elif parse_before_acquire:
            if (router is not None or model_view_lookup is not None) and request.method == "POST":
                intake_key = await _take_intake_slot(request, user, limiter)
            model, canonical = await _request_model(
                request,
                router=router,
                embedding_adapters=embedding_adapters,
                model_view_lookup=model_view_lookup,
            )
        else:
            # Without an exempt resolver, acquire the normal user and project slots
            # before reading the POST body so a slow body is still bounded by the cap.
            normal_slot_key = str(user["user_id"])
            normal_max = user.get("max_concurrent_requests")
            granted, limit, role_label = await limiter.try_acquire(
                normal_slot_key, role, is_admin, normal_max, tag_cap=tag_cap
            )
            if not granted:
                _reject_429(limit, role_label)
            held_user_slot = normal_slot_key
            held_user_max = normal_max
            if include_scoped_limits:
                for scope, scoped_key, capacity in scope_concurrency_limits(user):
                    s_granted, s_limit, _ = await limiter.try_acquire(
                        scoped_key, role, is_admin, capacity
                    )
                    if not s_granted:
                        _reject_429(s_limit, role, scope)
                    scoped_slots.append(scoped_key)
                scoped_acquired = True
            model, canonical = await _request_model(
                request,
                router=router,
                embedding_adapters=embedding_adapters,
                model_view_lookup=model_view_lookup,
            )

        spend_check_prepared = prepare_spend_check is None
        check: SpendCheck | None = spend_check_of(user) if spend_check_prepared else None

        converged = False
        for _pass in range(_MAX_ADMISSION_CONVERGENCE_PASSES):
            canonical, pass_token = _current_model_token(
                model,
                router=router,
                embedding_adapters=embedding_adapters,
                model_view_lookup=model_view_lookup,
            )

            if limiter is not None and parse_before_acquire:
                target_slot_key, target_max = await _slot_for_canonical(
                    user, model, canonical, concurrency_resolver
                )
                if held_user_slot != target_slot_key or held_user_max != target_max:
                    _release_user_slot()
                    granted, limit, role_label = await limiter.try_acquire(
                        target_slot_key, role, is_admin, target_max, tag_cap=tag_cap
                    )
                    _release_intake()
                    if not granted:
                        if model is not None:
                            _, now_token = _current_model_token(
                                model,
                                router=router,
                                embedding_adapters=embedding_adapters,
                                model_view_lookup=model_view_lookup,
                            )
                            if now_token != pass_token:
                                continue
                        _reject_429(limit, role_label)
                    held_user_slot = target_slot_key
                    held_user_max = target_max
                else:
                    _release_intake()

                if not scoped_acquired:
                    for scope, scoped_key, capacity in scope_concurrency_limits(user):
                        s_granted, s_limit, _ = await limiter.try_acquire(
                            scoped_key, role, is_admin, capacity
                        )
                        if not s_granted:
                            _reject_429(s_limit, role, scope)
                        scoped_slots.append(scoped_key)
                    scoped_acquired = True

                if model is not None:
                    _, mid_token = _current_model_token(
                        model,
                        router=router,
                        embedding_adapters=embedding_adapters,
                        model_view_lookup=model_view_lookup,
                    )
                    if mid_token != pass_token:
                        continue

            if not spend_check_prepared:
                assert prepare_spend_check is not None
                check = await prepare_spend_check()
                spend_check_prepared = True
                if model is not None:
                    _, post_prepare_token = _current_model_token(
                        model,
                        router=router,
                        embedding_adapters=embedding_adapters,
                        model_view_lookup=model_view_lookup,
                    )
                    if post_prepare_token != pass_token:
                        continue

            auto_candidates: list[str] | None = None
            auto_tracked: tuple[str, ...] | None = None
            pre_auto_token: Any = None
            if check is not None:
                if stored_bytes is None:
                    stored_bytes = await _stored_conversation_size(request, user)
                (
                    auto_candidates,
                    auto_tracked,
                    auto_declared,
                    pre_declared_token,
                ) = await _auto_candidates_with_scope(
                    request,
                    user,
                    model,
                    router,
                    embedding_adapters=embedding_adapters,
                    model_view_lookup=model_view_lookup,
                )
                if auto_declared is not None:
                    mid_declared_token = _declared_candidates_token(
                        auto_declared,
                        router=router,
                        embedding_adapters=embedding_adapters,
                        model_view_lookup=model_view_lookup,
                    )
                    if mid_declared_token != pre_declared_token:
                        continue
                pre_auto_token = _auto_scope_token(
                    auto_candidates,
                    auto_tracked,
                    router=router,
                    embedding_adapters=embedding_adapters,
                    model_view_lookup=model_view_lookup,
                )
                if model is not None:
                    _, pre_reserve_token = _current_model_token(
                        model,
                        router=router,
                        embedding_adapters=embedding_adapters,
                        model_view_lookup=model_view_lookup,
                    )
                    if pre_reserve_token != pass_token:
                        continue
                reservation = await _admit_spend(
                    request,
                    user,
                    model=model,
                    router=router,
                    embedding_adapters=embedding_adapters,
                    operation=operation,
                    model_view_lookup=model_view_lookup,
                    existing_reservation=reservation,
                    stored_bytes=stored_bytes,
                    candidates=auto_candidates,
                    candidates_resolved=True,
                )

            if model is None:
                converged = True
                break
            post_canonical, post_token = _current_model_token(
                model,
                router=router,
                embedding_adapters=embedding_adapters,
                model_view_lookup=model_view_lookup,
            )
            post_auto_token = _auto_scope_token(
                auto_candidates,
                auto_tracked,
                router=router,
                embedding_adapters=embedding_adapters,
                model_view_lookup=model_view_lookup,
            )
            if (
                post_token == pass_token
                and post_canonical == canonical
                and post_auto_token == pre_auto_token
            ):
                converged = True
                break

        if not converged:
            raise HTTPException(
                status_code=503,
                detail="Service temporarily unavailable while model routing updates. Please try again.",
                headers={"Retry-After": "1"},
            )

        with _track_interactive_request(canonical) as tracker:
            yield InteractiveAdmission(tracker)
    finally:
        _release_reservation()
        try:
            if limiter is not None:
                for acquired_key in reversed(scoped_slots):
                    limiter.release(acquired_key)
                _release_user_slot()
                _release_intake()
        except Exception:
            # Never let cleanup break the request lifecycle.
            logger.exception(
                "user_concurrency: release failed",
                extra={"user_id": user.get("user_id")},
            )


async def enforce_user_concurrency(
    request: Request,
    user: dict[str, Any] = Depends(verify_api_key),
    limiter: UserConcurrencyLimiter | None = Depends(get_user_concurrency_limiter),
    router: Any = Depends(get_router),
    concurrency_resolver: Any = Depends(get_model_concurrency_resolver),
    embedding_adapters: dict[str, Any] = Depends(get_embedding_adapters),
) -> AsyncGenerator[InteractiveAdmission, None]:
    """Acquire a per-user concurrency slot or raise 429.

    Models flagged as concurrency-exempt ("not limited by concurrency") do not
    consume the user's normal role-based in-flight budget. Instead they draw on
    a separate per-user budget capped at ``EXEMPT_MODEL_USER_CONCURRENCY_LIMIT``,
    so a single user still cannot open unbounded concurrent requests against an
    exempt model.

    Uses ``yield`` so FastAPI runs the cleanup ``finally`` block after the
    response (including streaming body) is fully sent, on exception, or
    on client disconnect. For as long as the slot is held, the request is also
    counted as interactive load on its model (:data:`INTERACTIVE_LOAD`), which
    batch work on the model yields to, and its estimated cost is reserved
    against the caller's quotas and key budgets (:func:`_admit_spend`). The
    request's real cost is recorded before the response ends, so releasing
    the reservation here leaves no moment in which it counts nowhere.

    Yields the request's :class:`~serving.surfaces.context.InteractiveAdmission`,
    through which the route's execution moves that count to the concrete model
    once an auto model has been resolved. Acquiring and releasing stay here.
    """
    # An exemption resolver needs the model before admission to choose its slot.
    # Without one, acquire the normal slot first so a slow POST body is counted.
    # FastAPI caches the parsed body for the handler later.
    #
    # Reading first is bounded: RequestBodyLimitMiddleware refuses a body over
    # REQUEST_MAX_BODY_MB as its bytes arrive, before anything here parses it,
    # and verify_api_key has already authenticated the caller. So a request
    # costs at most one capped parse before admission -- no more than an
    # admitted one may cost, with the exempt budget admitting 64 at once.
    # Acquiring first would mean choosing the budget before the model is known:
    # taking the normal slot would refuse an exempt-model request whenever the
    # normal budget is full, which the exemption exists to allow, and taking
    # an exempt slot would hold one for every request that turns out to be
    # normal. Either changes who is admitted, so the order stays. What a caller
    # may have read this way at once is its intake budget (_take_intake_slot),
    # held until the request has its slot or its 429.
    async with admit_interactive_request(
        request,
        user,
        limiter=limiter,
        router=router,
        concurrency_resolver=concurrency_resolver,
        embedding_adapters=embedding_adapters,
    ) as admission:
        yield admission


async def enforce_count_tokens_concurrency(
    request: Request,
    user: dict[str, Any] = Depends(verify_api_key),
    limiter: UserConcurrencyLimiter | None = Depends(get_user_concurrency_limiter),
) -> AsyncGenerator[None, None]:
    """Hold one of the caller's token-counting slots for the request, or raise 429.

    A budget of its own (:data:`COUNT_TOKENS_USER_CONCURRENCY_LIMIT` per user),
    separate from the inference slots, taken before the body is read: the
    budget does not depend on the model, so nothing needs parsing first. A
    per-user override below the cap is honoured, as for exempt models, and so
    is a user tag's cap.
    """
    if limiter is None:
        yield
        return
    user_id = user["user_id"]
    override = user.get("max_concurrent_requests")
    cap = within_tag_cap(
        (
            COUNT_TOKENS_USER_CONCURRENCY_LIMIT
            if override is None
            else min(override, COUNT_TOKENS_USER_CONCURRENCY_LIMIT)
        ),
        tag_concurrency_cap(user),
    )
    slot_key = _count_tokens_slot_key(user_id)
    granted, limit, role_label = await limiter.try_acquire(
        slot_key, user.get("role", "free") or "free", bool(user.get("is_admin", False)), cap
    )
    if not granted:
        raise HTTPException(
            status_code=429,
            detail={
                "error": {
                    "code": "concurrency_limit_exceeded",
                    "message": f"Too many concurrent token-count requests (limit: {limit})",
                    "limit": limit,
                    "role": role_label,
                }
            },
            headers={"Retry-After": "1"},
        )
    try:
        yield
    finally:
        limiter.release(slot_key)
