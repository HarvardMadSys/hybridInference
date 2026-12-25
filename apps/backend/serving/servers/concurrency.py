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
from collections.abc import Awaitable, Callable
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

from contextlib import contextmanager
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

from fastapi import Depends, HTTPException, Request
from starlette.requests import ClientDisconnect

from serving import quota
from serving.auto_mode import auto_mode_for
from serving.batch.interactive_load import INTERACTIVE_LOAD, InteractiveLoadTracker
from serving.pricing import effective_pricing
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
    from collections.abc import AsyncGenerator, Iterable, Iterator, Mapping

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
    candidates = await _auto_candidates(request, user, model, router)
    stored_bytes = await _stored_conversation_size(request, user)
    try:
        reservation, refusal = await check.reserve(
            _reserved_cost(
                request,
                model,
                router=router,
                embedding_adapters=embedding_adapters,
                candidates=candidates,
                stored_bytes=stored_bytes,
            ),
            operation=operation,
        )
    except AccountErased:
        raise HTTPException(
            status_code=401, detail="This account is no longer available."
        ) from None
    if reservation is not None and getattr(reservation, "charge", None) is not None:
        req_ctx.update({req_ctx.SPEND_RESERVATION: reservation})
    if refusal is not None:
        raise _quota_exceeded(
            request,
            user_id=check.user_id,
            role=user.get("role") or "free",
            refusal=refusal,
            context=user,
        )
    return reservation


async def _auto_candidates(
    request: Request, user: dict[str, Any], model: str | None, router: Any
) -> list[str] | None:
    """The models an auto model's tier may serve this caller; None for any other model.

    The route chooses among them only after admission, so the request is
    reserved at whichever of them may cost the most. They are the tier's
    models the caller may use (:meth:`~serving.auto_mode.AutoMode.reachable`),
    whether or not an endpoint of theirs is admitted now, and every model the
    tier lists when that cannot be read. None while auto mode is off, when
    the route answers the name as an unknown model. Never raises.
    """
    try:
        services = getattr(request.app.state, "services", None)
        auto_mode = await auto_mode_for(model, services)
        if auto_mode is None or router is None:
            return None
        try:
            reachable = await auto_mode.reachable(
                model,
                router,
                user,
                getattr(services, "model_visibility_resolver", None),
                app_services=services,
            )
        except Exception:
            logger.debug("user_concurrency: auto candidates unread", exc_info=True)
            profile = auto_mode.config.resolve(model)
            return [candidate.model_id for candidate in profile.candidates] if profile else []
        return list(reachable)
    except Exception:
        logger.debug("user_concurrency: auto candidates skipped", exc_info=True)
        return None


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
        store = getattr(getattr(request.app.state, "services", None), "responses_store", None)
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
        if not isinstance(body, bytes) or router is None:
            return quota.estimated_request_cost()
        configs = [
            config
            for model in models
            for config in _route_configs(
                model, router=router, embedding_adapters=embedding_adapters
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
    model: str | None, *, router: Any, embedding_adapters: dict[str, Any] | None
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


@contextmanager
def _track_interactive_request(canonical: str | None) -> Iterator[InteractiveLoadTracker]:
    """Count this request as interactive load for its full lifetime.

    The tracker is retargetable: the route's execution moves the count to the
    concrete model once an auto model is resolved, through the
    :class:`~serving.surfaces.context.InteractiveAdmission` the dependency
    yields. A batch item holds no tracker; it is not interactive traffic.
    """
    with INTERACTIVE_LOAD.track(canonical) as tracker:
        yield tracker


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
    request: Request, user: dict[str, Any], limiter: UserConcurrencyLimiter
) -> str:
    """Count a request whose body is read before admission against its caller's intake budget.

    Taken before anything of the body is read, and given back once the request
    has its slot or its 429 (:data:`INTAKE_USER_CONCURRENCY_LIMIT`). Returns the
    key to release. When the budget is spent the request is refused with the
    concurrency 429 there and then, its body unread.
    """
    user_id = user["user_id"]
    key = intake_slot_key(user_id)
    granted, limit, role_label = await limiter.try_acquire(
        key,
        user.get("role", "free") or "free",
        bool(user.get("is_admin", False)),
        INTAKE_USER_CONCURRENCY_LIMIT,
    )
    if granted:
        return key
    detached_tasks.rejection_log(  # its row is written after the 4xx is sent
        log_rejection(
            request=request,
            status_code=429,
            error_code="concurrency_limit_exceeded",
            reason=f"intake limit={limit} role={role_label}",
            user=user,
            prompt="",
        )
    )
    raise HTTPException(
        status_code=429,
        detail={
            "error": {
                "code": "concurrency_limit_exceeded",
                "message": (
                    f"Too many concurrent requests still sending their bodies (limit: {limit})"
                ),
                "limit": limit,
                "role": role_label,
            }
        },
        headers={"Retry-After": "1"},
    )


def canonical_model_id(
    model: str | None,
    *,
    router: Any,
    embedding_adapters: dict[str, Any] | None,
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
    if not model or router is None:
        return None
    resolved = resolve_anthropic_alias(model)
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
    if router is None or request.method != "POST":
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
        canonical = canonical_model_id(model, router=router, embedding_adapters=embedding_adapters)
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
    parse_before_acquire = limiter is None or concurrency_resolver is not None
    model: str | None = None
    canonical: str | None = None
    intake_key: str | None = None
    if parse_before_acquire:
        if limiter is not None and router is not None and request.method == "POST":
            intake_key = await _take_intake_slot(request, user, limiter)
        try:
            model, canonical = await _request_model(
                request, router=router, embedding_adapters=embedding_adapters
            )
        except BaseException:
            if limiter is not None and intake_key is not None:
                limiter.release(intake_key)
            raise

    if limiter is None:
        # If the limiter isn't configured (e.g., misconfigured deployment),
        # fail open for per-user admission. Interactive load is independent and
        # remains visible to the batch worker, including a later auto retarget;
        # so is the cost reservation.
        logger.warning("user_concurrency: limiter is None; passing request through unguarded")
        reservation = await _admit_spend(
            request, user, model=model, router=router, embedding_adapters=embedding_adapters
        )
        try:
            with _track_interactive_request(canonical) as tracker:
                yield InteractiveAdmission(tracker)
        finally:
            if reservation is not None:
                reservation.release()
        return

    user_id = user["user_id"]
    role = user.get("role", "free") or "free"
    is_admin = bool(user.get("is_admin", False))
    try:
        slot_key, max_concurrent = await _slot_for_canonical(
            user, model, canonical, concurrency_resolver
        )
        granted, limit, role_label = await limiter.try_acquire(
            slot_key, role, is_admin, max_concurrent, tag_cap=tag_concurrency_cap(user)
        )
    finally:
        if intake_key is not None:
            limiter.release(intake_key)
    if not granted:
        detached_tasks.rejection_log(  # its row is written after the 4xx is sent
            log_rejection(
                request=request,
                status_code=429,
                error_code="concurrency_limit_exceeded",
                reason=f"limit={limit} role={role_label}",
                user=user,
                prompt=_rejection_prompt(request),
            )
        )
        raise HTTPException(
            status_code=429,
            detail={
                "error": {
                    "code": "concurrency_limit_exceeded",
                    "message": f"Too many concurrent requests (limit: {limit})",
                    "limit": limit,
                    "role": role_label,
                }
            },
            headers={"Retry-After": "1"},
        )

    reservation: Reservation | None = None
    acquired_slots = [slot_key]
    try:
        for scope, scoped_key, capacity in scope_concurrency_limits(user):
            granted, limit, _ = await limiter.try_acquire(scoped_key, role, is_admin, capacity)
            if not granted:
                detached_tasks.rejection_log(  # its row is written after the 4xx is sent
                    log_rejection(
                        request=request,
                        status_code=429,
                        error_code="concurrency_limit_exceeded",
                        reason=f"scope={scope} limit={limit}",
                        user=user,
                        prompt=_rejection_prompt(request),
                    )
                )
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error": {
                            "code": "concurrency_limit_exceeded",
                            "message": f"Too many concurrent requests (limit: {limit})",
                            "scope": scope,
                            "limit": limit,
                        }
                    },
                    headers={"Retry-After": "1"},
                )
            acquired_slots.append(scoped_key)
        if not parse_before_acquire:
            model, canonical = await _request_model(
                request, router=router, embedding_adapters=embedding_adapters
            )
        # After the body is read: what is reserved is estimated from it.
        reservation = await _admit_spend(
            request, user, model=model, router=router, embedding_adapters=embedding_adapters
        )
        with _track_interactive_request(canonical) as tracker:
            yield InteractiveAdmission(tracker)
    finally:
        if reservation is not None:
            reservation.release()
        try:
            for acquired_key in reversed(acquired_slots):
                limiter.release(acquired_key)
        except Exception:
            # Never let cleanup break the request lifecycle.
            logger.exception(
                "user_concurrency: release failed",
                extra={"user_id": user_id},
            )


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
