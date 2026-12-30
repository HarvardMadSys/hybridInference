"""Model resolution, small-call rerouting, and request preparation for Anthropic Messages."""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from routing.prefill_load import estimate_prefill_tokens
from routing.route_scope import CanonicalEndpointIds
from routing.routers import UnsupportedInputModalityError, adapter_supports_modalities
from serving.adapters.anthropic_aliases import resolve_anthropic_alias
from serving.adapters.anthropic_translator import UntranslatableRequest, has_unreadable_document
from serving.auto_mode import hide_served_model, served_model_names
from serving.config.app_config import config_value, on_change
from serving.config.batch_routes import (
    BatchRoutesPaused,
    batch_endpoint_scope,
    batch_lab_routes,
    batch_route_paused_message,
    batch_route_refusal,
    batch_scope_paused,
)
from serving.exceptions import safe_detail_text
from serving.model_access import model_access_denial, route_canonical_model_id
from serving.pricing import require_source_pricing
from serving.protocols.anthropic.token_count import _unreadable_document_message
from serving.protocols.reasoning import (
    InvalidReasoning,
    ReasoningIntent,
    parse_reasoning,
)
from serving.protocols.text_completions import (
    NOT_A_CHAT_MODEL,
    NotAChatModel,
    chat_refusal,
    completion_model,
)
from serving.reserved_models import is_model_reserved_for
from serving.routing_runtime.reasoning import ReasoningRefusal, policy_for, unavailable
from serving.schemas import message_modalities
from serving.servers.model_availability import model_not_found_detail
from serving.servers.routers.routing_refusal import unsupported_modality_message
from serving.surfaces.messages.models import PreparedMessagesRequest
from serving.surfaces.messages.routewise_gate import (
    NESTED_TOO_DEEPLY,
    copy_messages_body,
    requested_effort,
)
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.session_identity import consume_session_fields, session_identity
from serving.utils.synthetic_probe import is_trusted_probe_headers

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from serving.adapters.reasoning_effort import ResolvedReasoning
    from serving.auto_mode import AutoSelection
    from serving.batch.targets import AdapterRequirement
    from serving.routing_runtime.checkout import BoundRequestExecution
    from serving.surfaces.context import ExecutionContext

logger = get_logger("serving.servers.routers.anthropic_messages")


def prefill_inputs(body: dict[str, Any]) -> tuple[list[dict[str, Any]], Any]:
    """Return (messages, tools) for prefill accounting on an Anthropic body.

    Anthropic carries the system prompt beside ``messages`` rather than inside
    it, and for a coding agent that block is the largest fixed part of the
    prompt -- omitting it would size every request short and, worse, leave the
    conversation identity blind to the one field that distinguishes two agents.
    It is prepended as a system message so the estimator, fingerprint and anchor
    see the prompt in the order the upstream will.
    """
    system = body.get("system")
    messages = [m for m in (body.get("messages") or []) if isinstance(m, dict)]
    if system:
        messages = [{"role": "system", "content": system}, *messages]
    return messages, body.get("tools")


def _prompt_tokens(body: dict[str, Any], adapter: Any) -> int:
    """Return the estimated prompt tokens ``adapter`` would be sent for an Anthropic body.

    The inputs prefill accounting sizes (``prefill_inputs``), plus the
    structured-output schema in ``output_config.format`` for a native Anthropic
    adapter, which is forwarded the body as it is. An OpenAI-backed one never
    sees the schema: ``_sanitize_for_openai_backend`` drops ``output_config``.
    """
    messages, tools = prefill_inputs(body)
    output_format = None
    output_config = body.get("output_config")
    if adapter.native_format != "openai" and isinstance(output_config, dict):
        output_format = output_config.get("format")
    return estimate_prefill_tokens(messages, tools=tools, response_format=output_format)


# --- Small-budget reasoning-call reroute -----------------------------------
_SMALL_MAXTOK_REROUTE_TARGET: str | None = "qwen3.6-35b"
_SMALL_MAXTOK_THRESHOLD = 64
_SMALL_MAXTOK_FLOOR = 512


def _load_small_call_reroute() -> None:
    """Read the ``SMALL_MAXTOK_REASONING_*`` settings."""
    global _SMALL_MAXTOK_REROUTE_TARGET, _SMALL_MAXTOK_THRESHOLD, _SMALL_MAXTOK_FLOOR
    target = config_value("SMALL_MAXTOK_REASONING_TARGET", "qwen3.6-35b")
    try:
        threshold = int(config_value("SMALL_MAXTOK_REASONING_THRESHOLD", "64") or "")
    except (TypeError, ValueError):
        threshold = 64
    try:
        floor = int(config_value("SMALL_MAXTOK_REASONING_FLOOR", "512") or "")
    except (TypeError, ValueError):
        floor = 512
    _SMALL_MAXTOK_REROUTE_TARGET = target
    _SMALL_MAXTOK_THRESHOLD = threshold
    _SMALL_MAXTOK_FLOOR = floor


_load_small_call_reroute()
on_change(_load_small_call_reroute)

_REASONING_PARAMS = ("thinking", "reasoning_effort")
_REROUTE_SETTING_KEY = "reasoning_small_call_reroute_enabled"
_TOOL_SAFETY_SIGNATURES = (
    "the specific action under review",
    "must not lower your block threshold",
)


async def _reroute_enabled() -> bool:
    """Return whether the small-budget reroute is enabled (admin runtime toggle).

    Read defensively: if the runtime-settings singleton is not initialized (e.g.
    in unit tests) or the lookup fails, fall back to the registry default.
    """
    from serving.config.runtime_settings import (
        RUNTIME_SETTINGS_REGISTRY,
        get_runtime_settings_instance,
    )

    default = bool(RUNTIME_SETTINGS_REGISTRY[_REROUTE_SETTING_KEY]["default"])
    try:
        return await get_runtime_settings_instance().get_bool(_REROUTE_SETTING_KEY)
    except Exception:
        return default


def _enabled_adapters_for(
    router_exec: Any, canonical: str, route: Any, *, batch: bool = False
) -> list[Any]:
    """Return enabled adapters (runtime weight > 0), ignoring circuit state."""
    get_eff = getattr(router_exec, "_get_effective_adapters", None)
    if callable(get_eff):
        return [adapter for adapter, weight in get_eff(canonical, route, batch=batch) if weight > 0]
    return [adapter for adapter, weight in route.adapters if weight > 0]


def _pick_adapter_for_role(adapters: Any, user_role: str) -> Any:
    """Return the first of ``adapters`` that holds a key *user_role* may spend."""
    for entry in adapters:
        candidate = entry[0]
        has_capacity = getattr(candidate, "has_capacity_for_role", None)
        if not callable(has_capacity) or has_capacity(user_role):
            return entry
    return adapters[0]


def _pick_dispatch_adapter(
    model_id: str,
    canonical: str,
    router_exec: Any,
    user_role: str,
    size_prompt: Callable[[Any], int] | None = None,
    *,
    reroute_body: dict[str, Any] | None = None,
    reroute_headers: dict[str, str] | None = None,
    requirement: AdapterRequirement | None = None,
    batch_routes_only: bool = False,
    lab_routes: bool = False,
    endpoint_scope: frozenset[str] | None = None,
    modalities: frozenset[str] = frozenset(),
    fixed: bool = True,
    native_document: bool = False,
) -> Any:
    """Return the route adapter this request may actually be dispatched to."""
    lab_routes = lab_routes and batch_routes_only
    scope = (
        batch_endpoint_scope(router_exec, canonical, lab_routes=lab_routes)
        if batch_routes_only
        else None
    )
    if scope is not None and not scope:
        if batch_scope_paused(router_exec, canonical, lab_routes=lab_routes):
            raise HTTPException(503, batch_route_paused_message(model_id)) from BatchRoutesPaused(
                model_id
            )
        raise HTTPException(400, batch_route_refusal(model_id))
    if endpoint_scope is not None:
        scope = endpoint_scope if scope is None else CanonicalEndpointIds(scope & endpoint_scope)
    eligible = router_exec.eligible_adapters(
        canonical, size_prompt=size_prompt, endpoint_scope=scope, batch=lab_routes
    )
    if endpoint_scope is not None and not eligible:
        raise unavailable()
    if reroute_body is not None and eligible:
        from serving.protocols.capabilities import ProtocolCapabilityGate

        # An optional target must serve this request before we surrender
        # the original lease. Only live candidates can veto or win the move.
        candidates = [entry[0] for entry in eligible]
        decision = ProtocolCapabilityGate().evaluate(
            reroute_body,
            model_id=model_id,
            enabled_adapters=candidates,
            eligible_adapters=candidates,
            extra_headers=reroute_headers,
        )
        if decision.refusal is not None:
            raise HTTPException(decision.refusal.status, decision.refusal.message)
        if decision.endpoint_scope is not None:
            eligible = [
                entry
                for entry in eligible
                if endpoint_id_for_adapter(entry[0]) in decision.endpoint_scope
            ]
    if requirement is not None and eligible:
        eligible = [entry for entry in eligible if requirement.problem(entry[0]) is None]
        if not eligible:
            route = router_exec.routes.get(canonical)
            capable = route is not None and any(
                requirement.problem(entry[0]) is None
                for entry in route.adapters
                if scope is None or endpoint_id_for_adapter(entry[0]) in scope
            )
            if not capable:
                raise HTTPException(
                    400, f"Model '{model_id}' cannot serve this batch request as written"
                )
            raise HTTPException(503, f"No provider is currently available for model '{model_id}'")
    if modalities:
        declared, native_fallback = [], []
        for entry in eligible:
            adapter = entry[0]
            # Reject an incompatible target before a small-call rebind commits.
            # A route that translates images still cannot translate a PDF.
            if native_document and adapter.native_format == "openai":
                continue
            if adapter_supports_modalities(adapter, modalities):
                declared.append(entry)
            elif adapter.native_format != "openai":
                native_fallback.append(entry)
        # Keep native fallbacks through the tier check on fixed models: none
        # of the declaring routes may have a key the caller can use.
        eligible = declared + native_fallback if fixed else declared or native_fallback
        if not eligible and native_document:
            enabled = _enabled_adapters_for(router_exec, canonical, router_exec.routes[canonical])
            if not any(a.native_format != "openai" for a in enabled):
                message = _unreadable_document_message(model_id)
                raise HTTPException(400, message) from UntranslatableRequest(message)
            # The native route is enabled but unavailable: the usual 503 below.
        elif not eligible:
            problem = _modality_problem(
                model_id, canonical, router_exec, modalities, batch=batch_routes_only, fixed=fixed
            )
            if problem is not None:
                raise HTTPException(400, problem) from UnsupportedInputModalityError(
                    problem, model_id=canonical, modalities=modalities
                )
    if not eligible:
        # Every provider for this model is admin-disabled, has an open circuit,
        # or is already being probed. Same disposition the chat path gives
        # AllCircuitsOpenError: 503, which this surface renders as
        # overloaded_error so the client backs off instead of treating it as a
        # permanent failure.
        raise HTTPException(503, f"No provider is currently available for model '{model_id}'")
    adapter, _weight = _pick_adapter_for_role(eligible, user_role)
    return adapter


def _modality_problem(
    model_id: str,
    canonical: str,
    router_exec: Any,
    modalities: frozenset[str],
    *,
    batch: bool,
    fixed: bool = True,
) -> str | None:
    """Why no route of the model can take the media, or None when one may again by itself."""
    route = router_exec.routes[canonical]
    supported: set[str] = set()
    for adapter, _weight in route.adapters:
        if not batch and is_lab_route(adapter):
            continue
        if adapter.native_format != "openai":
            # A native route accepts undeclared media, but only one with a
            # positive effective weight can recover without an admin change.
            if batch or not fixed:
                return None
            if any(
                a.native_format != "openai" or adapter_supports_modalities(a, modalities)
                for a in _enabled_adapters_for(router_exec, canonical, route)
            ):
                return None
            return unsupported_modality_message(model_id, modalities)
        supported.update(adapter.config.input_modalities or ["text"])
    unsupported = sorted(modalities - supported)
    if unsupported:
        return f"Model '{model_id}' does not support {unsupported[0]} input"
    if not batch and not router_exec.accepts_input_modalities(canonical, modalities):
        return unsupported_modality_message(model_id, modalities)
    return None


async def _resolve(
    model_id: str,
    router_exec: Any,
    user_ctx: Mapping[str, Any] | None,
    model_visibility_resolver: Any = None,
    *,
    for_dispatch: bool = True,
    size_prompt: Callable[[Any], int] | None = None,
    reroute_body: dict[str, Any] | None = None,
    reroute_headers: dict[str, str] | None = None,
    requirement: AdapterRequirement | None = None,
    batch_routes_only: bool = False,
    lab_routes: bool = False,
    dispatch: Any | None = None,
    effective_required_role: str | None = None,
    execution: BoundRequestExecution | None = None,
    reasoning_scope_for: Callable[[Any], frozenset[str] | None] | None = None,
    modalities: frozenset[str] = frozenset(),
    media_body: dict[str, Any] | None = None,
    model_router_registry: Any | None = None,
) -> tuple[str, Any, Any]:
    """Return ``(canonical_model_id, route, adapter)`` after access and route checks."""
    canonical = resolve_anthropic_alias(model_id)
    route = execution.route if execution is not None else router_exec.routes.get(canonical)
    if route is None:
        req_ctx.mark_model_not_found()
        raise HTTPException(404, model_not_found_detail(model_id, canonical, user_ctx=user_ctx))
    denial = (
        await execution.check_access(user_ctx, visibility_resolver=model_visibility_resolver)
        if execution is not None
        else await model_access_denial(
            route,
            canonical,
            user_ctx,
            visibility_resolver=model_visibility_resolver,
            effective_required_role=effective_required_role,
        )
    )
    if denial is not None:
        req_ctx.mark_model_not_found()
        raise HTTPException(404, model_not_found_detail(model_id, canonical, user_ctx=user_ctx))
    if not route.adapters:
        raise HTTPException(404, f"Model '{model_id}' has no adapters")
    if completion_model(route):
        raise HTTPException(400, chat_refusal("v1/messages")) from NotAChatModel(canonical)
    if not for_dispatch:
        adapter, _ = route.adapters[0]
        return canonical, route, adapter
    endpoint_scope = reasoning_scope_for(route) if reasoning_scope_for else None
    if dispatch is not None:
        adapter = dispatch.adapter
        if endpoint_scope is not None and endpoint_id_for_adapter(adapter) not in endpoint_scope:
            raise unavailable()
    else:
        user_role = (user_ctx or {}).get("role", "free")
        # Every strategy has a FixedRouter route table. Consult the leased
        # model's own strategy, or the registry on an unbundled router.
        fixed = bool(modalities) and not batch_routes_only
        if fixed and execution is not None and execution.bundle is not None:
            fixed = execution.bundle.strategy == "fixed"
        elif fixed and model_router_registry is not None:
            fixed = model_router_registry.get_router_name(canonical) == "fixed"
        native_document = fixed and media_body is not None and has_unreadable_document(media_body)
        adapter = _pick_dispatch_adapter(
            model_id,
            canonical,
            router_exec,
            user_role,
            size_prompt,
            reroute_body=reroute_body,
            reroute_headers=reroute_headers,
            requirement=requirement,
            batch_routes_only=batch_routes_only,
            lab_routes=lab_routes,
            endpoint_scope=endpoint_scope,
            modalities=modalities,
            fixed=fixed,
            native_document=native_document,
        )
    require_source_pricing(adapter.config)
    return canonical, route, adapter


def _is_reasoning_model(adapter: Any) -> bool:
    """True when the adapter's model advertises a thinking/reasoning parameter."""
    cfg = getattr(adapter, "config", None)
    params = getattr(cfg, "supported_params", None) or ()
    return any(p in params for p in _REASONING_PARAMS)


def _block_text(block: dict[str, Any]) -> str:
    """Return a block's ``text`` when it is a string, else ``""``."""
    text = block.get("text")
    return text if isinstance(text, str) else ""


def _is_tool_safety_check(body: Mapping[str, Any]) -> bool:
    """True when the request is Claude Code's tool-permission/safety classifier."""
    parts: list[str] = []
    sysval = body.get("system")
    if isinstance(sysval, str):
        parts.append(sysval[:4000])
    elif isinstance(sysval, list):
        parts.append(" ".join(_block_text(b) for b in sysval if isinstance(b, dict))[:4000])
    for msg in body.get("messages", []) or []:
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                parts.append(content[:4000])
            elif isinstance(content, list):
                parts.append(
                    " ".join(
                        _block_text(b)
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    )[:4000]
                )
            break
    blob = " ".join(parts).lower()
    return any(sig in blob for sig in _TOOL_SAFETY_SIGNATURES)


def _small_reasoning_call(
    canonical: str,
    adapters: Iterable[Any],
    body: Mapping[str, Any],
) -> bool:
    """Whether the reroute's in-memory gates take a call aimed at one of *adapters*."""
    max_tokens = body.get("max_tokens")
    return (
        _SMALL_MAXTOK_THRESHOLD > 0
        and isinstance(max_tokens, int)
        and 0 < max_tokens <= _SMALL_MAXTOK_THRESHOLD
        and canonical != _SMALL_MAXTOK_REROUTE_TARGET
        and any(_is_reasoning_model(adapter) for adapter in adapters)
        and not _is_tool_safety_check(body)
    )


async def may_reroute_small_call(
    canonical: str,
    route: Any,
    body: Mapping[str, Any],
) -> bool:
    """Whether the small-budget reroute could serve this request on another model."""
    adapters = [entry[0] for entry in getattr(route, "adapters", None) or ()]
    if not _small_reasoning_call(canonical, adapters, body):
        return False
    try:
        if parse_reasoning(body, "messages").is_explicit:
            return False
    except InvalidReasoning:
        return False
    return await _reroute_enabled()


@dataclass(slots=True)
class _MessageReasoning:
    """A public choice and its endpoint scope for one candidate binding."""

    resolved: ResolvedReasoning | None = None
    scope: CanonicalEndpointIds | None = None

    def select(
        self,
        route: Any,
        body: dict[str, Any],
        intent: ReasoningIntent,
        *,
        batch: bool = False,
        existing: frozenset[str] | None = None,
    ) -> CanonicalEndpointIds | None:
        """Resolve only after the candidate's visibility has been checked."""
        policy = policy_for(route)
        if policy is None:
            return None
        self.resolved = policy.resolve(intent, candidate=requested_effort(body))
        if self.resolved is not None:
            self.scope = (
                CanonicalEndpointIds()
                if existing is not None and not existing
                else policy.scope(
                    self.resolved,
                    route,
                    modalities=message_modalities(body),
                    existing=existing,
                    batch=batch,
                )
            )
        return self.scope


@dataclass(slots=True)
class _ReasoningScopeSelector:
    """Closure-free ``reasoning_scope_for`` callback evaluated lazily after access checks."""

    reasoning: _MessageReasoning
    body: dict[str, Any]
    intent: ReasoningIntent
    batch: bool
    router_exec: Any
    canonical_alias: str
    lab_routes: bool
    dispatch: Any | None

    def __call__(self, route: Any) -> CanonicalEndpointIds | None:
        existing = (
            batch_endpoint_scope(self.router_exec, self.canonical_alias, lab_routes=self.lab_routes)
            if self.batch
            else None
        )
        self.reasoning.select(
            route,
            self.body,
            self.intent,
            batch=self.batch,
            existing=existing,
        )
        if self.dispatch is not None and self.reasoning.resolved is not None:
            self.reasoning.resolved, self.reasoning.scope = self.dispatch.bind_reasoning(
                self.reasoning.resolved, message_modalities(self.body)
            )
        return self.reasoning.scope


@dataclass(slots=True)
class _RerouteRebindOp:
    """Closure-free validator and commit callbacks for atomic small-call rebind."""

    reroute_target: str
    max_tokens: int
    body: dict[str, Any]
    user_ctx: Mapping[str, Any] | None
    model_visibility_resolver: Any
    intent: ReasoningIntent
    reasoning: _MessageReasoning | None
    headers: dict[str, str] | None
    target_reasoning: _MessageReasoning
    model_router_registry: Any | None

    def size_prompt(self, adapter: Any) -> int:
        return _prompt_tokens(self.body, adapter)

    def reasoning_scope_for(self, route: Any) -> CanonicalEndpointIds | None:
        return self.target_reasoning.select(route, self.body, self.intent)

    async def validate_target(self, cand_exec: BoundRequestExecution) -> tuple[str, Any, Any]:
        return await _resolve(
            self.reroute_target,
            cand_exec.effective_router_exec,
            self.user_ctx,
            self.model_visibility_resolver,
            size_prompt=self.size_prompt,
            reroute_body=self.body,
            reroute_headers=self.headers,
            execution=cand_exec,
            reasoning_scope_for=self.reasoning_scope_for,
            modalities=message_modalities(self.body),
            media_body=self.body,
            model_router_registry=self.model_router_registry,
        )

    def commit_target(
        self, _rebound: BoundRequestExecution, resolved: tuple[str, Any, Any]
    ) -> None:
        new_canon, _new_rt, _new_adp = resolved
        if self.reasoning is not None:
            self.reasoning.resolved = self.target_reasoning.resolved
            self.reasoning.scope = self.target_reasoning.scope
        self.body["model"] = new_canon
        self.body["max_tokens"] = max(self.max_tokens, _SMALL_MAXTOK_FLOOR)


async def _maybe_reroute_small_reasoning_call(
    canonical: str,
    route: Any,
    adapter: Any,
    body: dict[str, Any],
    router_exec: Any,
    user_ctx: Mapping[str, Any] | None,
    model_visibility_resolver: Any,
    request_id: str,
    *,
    pin_model: bool = False,
    execution: BoundRequestExecution | None = None,
    model_router_registry: Any | None = None,
    reasoning: _MessageReasoning | None = None,
    intent: ReasoningIntent = ReasoningIntent(),
    headers: dict[str, str] | None = None,
) -> tuple[str, Any, Any]:
    """Reroute a tiny-``max_tokens`` call aimed at a reasoning model to a fast model."""
    max_tokens = body.get("max_tokens")
    if pin_model:
        return canonical, route, adapter
    if not _small_reasoning_call(canonical, (adapter,), body):
        return canonical, route, adapter
    if not await _reroute_enabled():
        return canonical, route, adapter

    reroute_target = _SMALL_MAXTOK_REROUTE_TARGET
    if reroute_target is None:
        return canonical, route, adapter
    assert isinstance(max_tokens, int)

    if execution is not None:
        op = _RerouteRebindOp(
            reroute_target=reroute_target,
            max_tokens=max_tokens,
            body=body,
            user_ctx=user_ctx,
            model_visibility_resolver=model_visibility_resolver,
            intent=intent,
            reasoning=reasoning,
            headers=headers,
            target_reasoning=_MessageReasoning(),
            model_router_registry=model_router_registry,
        )
        rebound, resolved = await execution.try_rebind(
            reroute_target,
            validator=op.validate_target,
            on_commit=op.commit_target,
            alias_normalizer=resolve_anthropic_alias,
            recoverable_exceptions=(HTTPException, ReasoningRefusal),
        )
        if not rebound or resolved is None:
            return canonical, route, adapter
        new_canonical, new_route, new_adapter = resolved
        logger.info(
            f"[{request_id}] Rerouted small-budget reasoning call: {canonical} "
            f"(max_tokens={max_tokens}) -> {new_canonical} (max_tokens={body['max_tokens']})"
        )
        return new_canonical, new_route, new_adapter

    try:
        new_canonical, new_route, new_adapter = await _resolve(
            reroute_target,
            router_exec,
            user_ctx,
            model_visibility_resolver,
            size_prompt=functools.partial(_prompt_tokens, body),
            reroute_body=body,
            reroute_headers=headers,
            modalities=message_modalities(body),
            media_body=body,
            model_router_registry=model_router_registry,
        )
    except HTTPException:
        return canonical, route, adapter
    body["model"] = new_canonical
    body["max_tokens"] = max(max_tokens, _SMALL_MAXTOK_FLOOR)
    logger.info(
        f"[{request_id}] Rerouted small-budget reasoning call: {canonical} "
        f"(max_tokens={max_tokens}) -> {new_canonical} (max_tokens={body['max_tokens']})"
    )
    return new_canonical, new_route, new_adapter


_FORWARDED_HEADERS = ("anthropic-beta",)


def _extract_forwarded_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Extract allowlisted Anthropic headers from the inbound request to forward upstream."""
    out: dict[str, str] = {}
    for k in _FORWARDED_HEADERS:
        v = headers.get(k)
        if v:
            out[k] = v
    return out


async def prepare_messages_request(
    execution: BoundRequestExecution,
    *,
    body: dict[str, Any],
    model_id: str,
    intent: ReasoningIntent,
    auto_selection: AutoSelection | None,
    client_request: dict[str, Any] | None,
    ctx: ExecutionContext,
    services: Any,
    constraints: Any,
    carry: Any | None,
    request_id: str,
    start: float,
    error_factory: Callable[[int, str], Any],
    log_rejection_fn: Callable[..., None],
    copy_body: Callable[[dict[str, Any]], dict[str, Any] | None] = copy_messages_body,
) -> tuple[PreparedMessagesRequest, Any, Any] | Any:
    """Resolve model access, extract session identity, reroute tiny calls, and freeze snapshot.

    Returns ``(prepared_request, route, adapter)`` on success, or an error value
    built by *error_factory* when pre-dispatch validation or resolution refuses
    the request. Raises ``HTTPException`` only when ``BatchRoutesPaused`` must
    bubble back to the batch worker.
    """
    user_ctx = ctx.user_ctx
    router_exec = services.router
    model_visibility_resolver = services.visibility
    bound_bundle = execution.bundle
    effective_router_exec = execution.effective_router_exec
    model_router_registry = getattr(services.app_services, "model_router_registry", None)

    reasoning = _MessageReasoning()
    resolved_alias = resolve_anthropic_alias(model_id)
    use_lab = constraints.batch_routes_only and (
        bound_bundle.strategy == "fixed"
        and type(bound_bundle.router) is type(effective_router_exec)
        if bound_bundle is not None
        else batch_lab_routes(
            effective_router_exec,
            model_router_registry,
            resolved_alias,
        )
    )
    scope_selector = _ReasoningScopeSelector(
        reasoning=reasoning,
        body=body,
        intent=intent,
        batch=constraints.batch_routes_only,
        router_exec=effective_router_exec,
        canonical_alias=resolved_alias,
        lab_routes=use_lab,
        dispatch=services.dispatch,
    )

    try:
        canonical, route, adapter = await _resolve(
            model_id,
            effective_router_exec,
            user_ctx,
            model_visibility_resolver,
            size_prompt=functools.partial(_prompt_tokens, body),
            requirement=constraints.adapter_requirement,
            batch_routes_only=constraints.batch_routes_only,
            lab_routes=use_lab,
            reasoning_scope_for=scope_selector,
            dispatch=services.dispatch,
            effective_required_role=execution.effective_required_role,
            execution=execution,
            modalities=message_modalities(body),
            media_body=body,
            model_router_registry=model_router_registry,
        )
    except ReasoningRefusal as exc:
        return error_factory(exc.status, exc.messages_detail)
    except HTTPException as exc:
        if isinstance(exc.__cause__, BatchRoutesPaused):
            raise
        if carry is not None:
            return error_factory(exc.status_code, safe_detail_text(exc.detail, exc.status_code))
        log_rejection_fn(
            ctx,
            services,
            status_code=exc.status_code,
            error_code=(
                NOT_A_CHAT_MODEL
                if isinstance(exc.__cause__, NotAChatModel)
                else "unsupported_modality"
                if isinstance(exc.__cause__, UnsupportedInputModalityError)
                else "invalid_request"
                if isinstance(exc.__cause__, UntranslatableRequest)
                else {404: "model_not_found"}.get(exc.status_code, "no_provider_available")
            ),
            reason=str(exc.detail),
            user=user_ctx,
            model_id=model_id,
            prompt=body.get("messages") or "",
        )
        return error_factory(exc.status_code, safe_detail_text(exc.detail, exc.status_code))

    request_payload_for_log = client_request if client_request is not None else copy_body(body)
    if request_payload_for_log is None:
        return error_factory(400, NESTED_TOO_DEEPLY)

    declared_session = session_identity(ctx.origin.headers, request_payload_for_log)
    req_ctx.update(
        {
            req_ctx.CLIENT_SESSION: (
                declared_session.session_id if declared_session is not None else None
            )
        }
    )
    consume_session_fields(body)
    body["model"] = canonical

    forwarded_headers = _extract_forwarded_headers(ctx.origin.headers)
    if carry is not None:
        resolved_reasoning, reasoning_scope = reasoning.resolved, reasoning.scope
        reroute_info = carry.reroute_info
    else:
        orig_model, orig_max_tokens = canonical, body.get("max_tokens")
        canonical, route, adapter = await _maybe_reroute_small_reasoning_call(
            canonical,
            route,
            adapter,
            body,
            router_exec,
            user_ctx,
            model_visibility_resolver,
            request_id,
            pin_model=constraints.pin_model or services.dispatch is not None,
            execution=execution,
            model_router_registry=model_router_registry,
            reasoning=reasoning,
            intent=intent,
            headers=forwarded_headers,
        )
        resolved_reasoning, reasoning_scope = reasoning.resolved, reasoning.scope
        reroute_info = (
            {
                "from": orig_model,
                "to": canonical,
                "reason": "small_max_tokens_reasoning",
                "orig_max_tokens": orig_max_tokens,
                "new_max_tokens": body.get("max_tokens"),
            }
            if canonical != orig_model
            else None
        )
    if auto_selection is not None and reroute_info is not None:
        hide_served_model(auto_selection, *(entry[0].config for entry in route.adapters))

    had_reasoning_effort = "reasoning_effort" in body
    orig_reasoning_effort = body.get("reasoning_effort")
    if resolved_reasoning is not None:
        body["reasoning_effort"] = resolved_reasoning.level

    route_model = route_canonical_model_id(route, canonical)
    ctx.admission.retarget(route_model)
    served_model_id = route_model if ctx.shadow is None else None

    asked_model = auto_selection.requested if auto_selection is not None else model_id
    asked_model_for_gate = asked_model
    foreign_thinking_stripped = bool(auto_selection is not None and auto_selection.switches > 0)
    is_synthetic_probe = is_trusted_probe_headers(ctx.origin.headers, user_ctx)
    caller_role_for_gate = (user_ctx or {}).get("role") or "free"
    model_role_exempt = bool(is_model_reserved_for(route_model, user_ctx))

    all_served_names: frozenset[str] = frozenset()
    if auto_selection is not None:
        served_cfgs = [entry[0].config for entry in route.adapters]
        if adapter is not None and getattr(adapter, "config", None) is not None:
            served_cfgs.append(adapter.config)
        all_served_names = frozenset(auto_selection.served_names) | served_model_names(
            served_cfgs, canonical
        )

    messages_for_log = request_payload_for_log.get("messages")
    params_for_log: dict[str, Any] = {"surface": "anthropic_messages"}
    for key in ("temperature", "top_p", "max_tokens", "stop_sequences", "stream"):
        if key in body:
            params_for_log[key] = body[key]
    if body.get("tools"):
        params_for_log["tools"] = request_payload_for_log["tools"]
        params_for_log["tool_count"] = len(body["tools"])

    prepared = PreparedMessagesRequest(
        request_id=request_id,
        start=start,
        asked_model=asked_model,
        asked_model_for_gate=asked_model_for_gate,
        canonical=canonical,
        route_model=route_model,
        served_model_id=served_model_id,
        all_served_names=all_served_names,
        request_payload_for_log=request_payload_for_log,
        messages_for_log=messages_for_log,
        params_for_log=params_for_log,
        declared_session=declared_session,
        forwarded_headers=forwarded_headers,
        intent=intent,
        resolved_reasoning=resolved_reasoning,
        reasoning_scope=reasoning_scope,
        foreign_thinking_stripped=foreign_thinking_stripped,
        is_synthetic_probe=is_synthetic_probe,
        caller_role_for_gate=caller_role_for_gate,
        model_role_exempt=model_role_exempt,
        reroute_info=reroute_info,
        orig_reasoning_effort=orig_reasoning_effort,
        had_reasoning_effort=had_reasoning_effort,
    )
    return prepared, route, adapter
