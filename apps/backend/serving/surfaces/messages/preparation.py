"""Model resolution, small-call rerouting, and request preparation for Anthropic Messages."""

from __future__ import annotations

import functools
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from routing.endpoints import endpoint_id_for_adapter, is_lab_route
from routing.prefill_load import estimate_prefill_tokens
from routing.route_scope import CanonicalEndpointIds
from routing.routers import UnsupportedInputModalityError, adapter_supports_modalities
from serving.adapters.anthropic_aliases import resolve_anthropic_alias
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
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from serving.adapters.reasoning_effort import ResolvedReasoning
    from serving.auto_mode import AutoSelection
    from serving.batch.targets import AdapterRequirement
    from serving.routing_runtime.checkout import BoundRequestExecution
    from serving.surfaces.context import ExecutionContext

logger = get_logger("serving.servers.routers.anthropic_messages")

_LEGACY_ROUTER_MODULE = "serving.servers.routers.anthropic_messages"
_MISSING: Any = object()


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


_DEFAULT_PREFILL_INPUTS = prefill_inputs
_DEFAULT_RESOLVE_ALIAS = resolve_anthropic_alias
_DEFAULT_BATCH_ENDPOINT_SCOPE = batch_endpoint_scope

# --- Small-budget reasoning-call reroute -----------------------------------
_SMALL_MAXTOK_REROUTE_TARGET: str | None = "qwen3.6-35b"
_SMALL_MAXTOK_THRESHOLD = 64
_SMALL_MAXTOK_FLOOR = 512
_CONFIGURED_REROUTE_TARGET: str | None = _SMALL_MAXTOK_REROUTE_TARGET
_CONFIGURED_REROUTE_THRESHOLD: int = _SMALL_MAXTOK_THRESHOLD
_CONFIGURED_REROUTE_FLOOR: int = _SMALL_MAXTOK_FLOOR


def _load_small_call_reroute() -> None:
    """Read the ``SMALL_MAXTOK_REASONING_*`` settings and keep legacy router globals synced."""
    global _SMALL_MAXTOK_REROUTE_TARGET, _SMALL_MAXTOK_THRESHOLD, _SMALL_MAXTOK_FLOOR
    global _CONFIGURED_REROUTE_TARGET, _CONFIGURED_REROUTE_THRESHOLD, _CONFIGURED_REROUTE_FLOOR
    target = config_value("SMALL_MAXTOK_REASONING_TARGET", "qwen3.6-35b")
    try:
        threshold = int(config_value("SMALL_MAXTOK_REASONING_THRESHOLD", "64") or "")
    except (TypeError, ValueError):
        threshold = 64
    try:
        floor = int(config_value("SMALL_MAXTOK_REASONING_FLOOR", "512") or "")
    except (TypeError, ValueError):
        floor = 512
    _SMALL_MAXTOK_REROUTE_TARGET = _CONFIGURED_REROUTE_TARGET = target
    _SMALL_MAXTOK_THRESHOLD = _CONFIGURED_REROUTE_THRESHOLD = threshold
    _SMALL_MAXTOK_FLOOR = _CONFIGURED_REROUTE_FLOOR = floor
    legacy = sys.modules.get(_LEGACY_ROUTER_MODULE)
    if legacy is not None:
        legacy._SMALL_MAXTOK_REROUTE_TARGET = target  # type: ignore[attr-defined]
        legacy._SMALL_MAXTOK_THRESHOLD = threshold  # type: ignore[attr-defined]
        legacy._SMALL_MAXTOK_FLOOR = floor  # type: ignore[attr-defined]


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


_DEFAULT_REROUTE_ENABLED = _reroute_enabled


def _resolve_hook(
    name: str,
    local_value: Any,
    baseline_value: Any,
    host_module: Any | None = None,
) -> Any:
    """Resolve a monkeypatchable symbol across *host_module*, this module, and legacy router."""
    if host_module is not None:
        val = getattr(host_module, name, _MISSING)
        if val is not _MISSING:
            return val
    if local_value != baseline_value:
        return local_value
    legacy = sys.modules.get(_LEGACY_ROUTER_MODULE)
    if legacy is not None:
        val = getattr(legacy, name, _MISSING)
        if val is not _MISSING and val != baseline_value:
            return val
    return local_value


def _effective_prefill_inputs(
    host_module: Any | None = None,
) -> Callable[[dict[str, Any]], tuple[list[dict[str, Any]], Any]]:
    return _resolve_hook("prefill_inputs", prefill_inputs, _DEFAULT_PREFILL_INPUTS, host_module)


def _effective_alias_resolver(host_module: Any | None = None) -> Callable[[str], str]:
    return _resolve_hook(
        "resolve_anthropic_alias",
        resolve_anthropic_alias,
        _DEFAULT_RESOLVE_ALIAS,
        host_module,
    )


def _effective_batch_endpoint_scope(host_module: Any | None = None) -> Callable[..., Any]:
    return _resolve_hook(
        "batch_endpoint_scope",
        batch_endpoint_scope,
        _DEFAULT_BATCH_ENDPOINT_SCOPE,
        host_module,
    )


def _effective_reroute_enabled(
    host_module: Any | None = None,
) -> Callable[[], Awaitable[bool]]:
    return _resolve_hook(
        "_reroute_enabled",
        _reroute_enabled,
        _DEFAULT_REROUTE_ENABLED,
        host_module,
    )


def _effective_reroute_settings(
    host_module: Any | None = None,
) -> tuple[str | None, int, int]:
    target = _resolve_hook(
        "_SMALL_MAXTOK_REROUTE_TARGET",
        _SMALL_MAXTOK_REROUTE_TARGET,
        _CONFIGURED_REROUTE_TARGET,
        host_module,
    )
    threshold = int(
        _resolve_hook(
            "_SMALL_MAXTOK_THRESHOLD",
            _SMALL_MAXTOK_THRESHOLD,
            _CONFIGURED_REROUTE_THRESHOLD,
            host_module,
        )
    )
    floor = int(
        _resolve_hook(
            "_SMALL_MAXTOK_FLOOR",
            _SMALL_MAXTOK_FLOOR,
            _CONFIGURED_REROUTE_FLOOR,
            host_module,
        )
    )
    return target, threshold, floor


def _prompt_tokens(
    body: dict[str, Any],
    adapter: Any,
    *,
    host_module: Any | None = None,
    prefill_inputs_fn: Callable[[dict[str, Any]], tuple[list[dict[str, Any]], Any]] | None = None,
) -> int:
    """Return the estimated prompt tokens ``adapter`` would be sent for an Anthropic body.

    The inputs prefill accounting sizes (``prefill_inputs``), plus the
    structured-output schema in ``output_config.format`` for a native Anthropic
    adapter, which is forwarded the body as it is. An OpenAI-backed one never
    sees the schema: ``_sanitize_for_openai_backend`` drops ``output_config``.
    """
    extract_fn = (
        prefill_inputs_fn
        if prefill_inputs_fn is not None
        else _effective_prefill_inputs(host_module)
    )
    messages, tools = extract_fn(body)
    output_format = None
    output_config = body.get("output_config")
    if adapter.native_format != "openai" and isinstance(output_config, dict):
        output_format = output_config.get("format")
    return estimate_prefill_tokens(messages, tools=tools, response_format=output_format)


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
    requirement: AdapterRequirement | None = None,
    batch_routes_only: bool = False,
    lab_routes: bool = False,
    endpoint_scope: frozenset[str] | None = None,
    modalities: frozenset[str] = frozenset(),
    host_module: Any | None = None,
) -> Any:
    """Return the route adapter this request may actually be dispatched to."""
    lab_routes = lab_routes and batch_routes_only
    scope_fn = _effective_batch_endpoint_scope(host_module)
    scope = scope_fn(router_exec, canonical, lab_routes=lab_routes) if batch_routes_only else None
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
        capable_media = [e for e in eligible if adapter_supports_modalities(e[0], modalities)]
        # A native route forwards the body with its media, so one that does not
        # declare them still serves the request when no other route can.
        eligible = capable_media or [e for e in eligible if e[0].native_format != "openai"]
        if not eligible:
            problem = _modality_problem(
                model_id, canonical, router_exec, modalities, batch=batch_routes_only
            )
            if problem is not None:
                raise HTTPException(400, problem) from UnsupportedInputModalityError(
                    problem, model_id=canonical, modalities=modalities
                )
    if not eligible:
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
) -> str | None:
    """Why no route of the model can take the media, or None when one may again by itself."""
    supported: set[str] = set()
    for adapter, _weight in router_exec.routes[canonical].adapters:
        if not batch and is_lab_route(adapter):
            continue
        if adapter.native_format != "openai":
            return None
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
    requirement: AdapterRequirement | None = None,
    batch_routes_only: bool = False,
    lab_routes: bool = False,
    dispatch: Any | None = None,
    effective_required_role: str | None = None,
    execution: BoundRequestExecution | None = None,
    reasoning_scope_for: Callable[[Any], frozenset[str] | None] | None = None,
    modalities: frozenset[str] = frozenset(),
    host_module: Any | None = None,
    alias_resolver: Callable[[str], str] | None = None,
) -> tuple[str, Any, Any]:
    """Return ``(canonical_model_id, route, adapter)`` after access and route checks."""
    resolve_alias = (
        alias_resolver if alias_resolver is not None else _effective_alias_resolver(host_module)
    )
    canonical = resolve_alias(model_id)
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
        adapter = _pick_dispatch_adapter(
            model_id,
            canonical,
            router_exec,
            user_role,
            size_prompt,
            requirement=requirement,
            batch_routes_only=batch_routes_only,
            lab_routes=lab_routes,
            endpoint_scope=endpoint_scope,
            modalities=modalities,
            host_module=host_module,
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
    *,
    host_module: Any | None = None,
) -> bool:
    """Whether the reroute's in-memory gates take a call aimed at one of *adapters*."""
    reroute_target, threshold, _floor = _effective_reroute_settings(host_module)
    max_tokens = body.get("max_tokens")
    return (
        threshold > 0
        and isinstance(max_tokens, int)
        and max_tokens <= threshold
        and canonical != reroute_target
        and any(_is_reasoning_model(adapter) for adapter in adapters)
        and not _is_tool_safety_check(body)
    )


async def may_reroute_small_call(
    canonical: str,
    route: Any,
    body: Mapping[str, Any],
    *,
    host_module: Any | None = None,
) -> bool:
    """Whether the small-budget reroute could serve this request on another model."""
    adapters = [entry[0] for entry in getattr(route, "adapters", None) or ()]
    if not _small_reasoning_call(canonical, adapters, body, host_module=host_module):
        return False
    try:
        if parse_reasoning(body, "messages").is_explicit:
            return False
    except InvalidReasoning:
        return False
    enabled_fn = _effective_reroute_enabled(host_module)
    return await enabled_fn()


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
    """Closure-free ``reasoning_scope_for`` callback used during initial model resolution."""

    reasoning: _MessageReasoning
    body: dict[str, Any]
    intent: ReasoningIntent
    batch: bool
    existing: frozenset[str] | None
    dispatch: Any | None

    def __call__(self, route: Any) -> CanonicalEndpointIds | None:
        self.reasoning.select(
            route,
            self.body,
            self.intent,
            batch=self.batch,
            existing=self.existing,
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
    floor: int
    max_tokens: int
    body: dict[str, Any]
    user_ctx: Mapping[str, Any] | None
    model_visibility_resolver: Any
    intent: ReasoningIntent
    reasoning: _MessageReasoning | None
    target_reasoning: _MessageReasoning
    host_module: Any | None

    def size_prompt(self, adapter: Any) -> int:
        return _prompt_tokens(self.body, adapter, host_module=self.host_module)

    def reasoning_scope_for(self, route: Any) -> CanonicalEndpointIds | None:
        return self.target_reasoning.select(route, self.body, self.intent)

    async def validate_target(self, cand_exec: BoundRequestExecution) -> tuple[str, Any, Any]:
        return await _resolve(
            self.reroute_target,
            cand_exec.effective_router_exec,
            self.user_ctx,
            self.model_visibility_resolver,
            size_prompt=self.size_prompt,
            execution=cand_exec,
            reasoning_scope_for=self.reasoning_scope_for,
            modalities=message_modalities(self.body),
            host_module=self.host_module,
        )

    def commit_target(
        self, _rebound: BoundRequestExecution, resolved: tuple[str, Any, Any]
    ) -> None:
        new_canon, _new_rt, _new_adp = resolved
        if self.reasoning is not None:
            self.reasoning.resolved = self.target_reasoning.resolved
            self.reasoning.scope = self.target_reasoning.scope
        self.body["model"] = new_canon
        self.body["max_tokens"] = max(self.max_tokens, self.floor)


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
    reasoning: _MessageReasoning | None = None,
    intent: ReasoningIntent = ReasoningIntent(),
    host_module: Any | None = None,
) -> tuple[str, Any, Any]:
    """Reroute a tiny-``max_tokens`` call aimed at a reasoning model to a fast model."""
    max_tokens = body.get("max_tokens")
    if pin_model:
        return canonical, route, adapter
    if not _small_reasoning_call(canonical, (adapter,), body, host_module=host_module):
        return canonical, route, adapter
    enabled_fn = _effective_reroute_enabled(host_module)
    if not await enabled_fn():
        return canonical, route, adapter

    reroute_target, _threshold, floor = _effective_reroute_settings(host_module)
    if reroute_target is None:
        return canonical, route, adapter
    assert isinstance(max_tokens, int)

    if execution is not None:
        op = _RerouteRebindOp(
            reroute_target=reroute_target,
            floor=floor,
            max_tokens=max_tokens,
            body=body,
            user_ctx=user_ctx,
            model_visibility_resolver=model_visibility_resolver,
            intent=intent,
            reasoning=reasoning,
            target_reasoning=_MessageReasoning(),
            host_module=host_module,
        )
        rebound, resolved = await execution.try_rebind(
            reroute_target,
            validator=op.validate_target,
            on_commit=op.commit_target,
            alias_normalizer=_effective_alias_resolver(host_module),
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
            size_prompt=functools.partial(_prompt_tokens, body, host_module=host_module),
            modalities=message_modalities(body),
            host_module=host_module,
        )
    except HTTPException:
        return canonical, route, adapter
    body["model"] = new_canonical
    body["max_tokens"] = max(max_tokens, floor)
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
    host_module: Any | None = None,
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
    alias_resolver = _effective_alias_resolver(host_module)

    reasoning = _MessageReasoning()
    resolved_alias = alias_resolver(model_id)
    use_lab = constraints.batch_routes_only and (
        bound_bundle.strategy == "fixed"
        and type(bound_bundle.router) is type(effective_router_exec)
        if bound_bundle is not None
        else batch_lab_routes(
            effective_router_exec,
            getattr(services.app_services, "model_router_registry", None),
            resolved_alias,
        )
    )
    scope_fn = _effective_batch_endpoint_scope(host_module)
    scope_selector = _ReasoningScopeSelector(
        reasoning=reasoning,
        body=body,
        intent=intent,
        batch=constraints.batch_routes_only,
        existing=(
            scope_fn(effective_router_exec, resolved_alias, lab_routes=use_lab)
            if constraints.batch_routes_only
            else None
        ),
        dispatch=services.dispatch,
    )

    try:
        canonical, route, adapter = await _resolve(
            model_id,
            effective_router_exec,
            user_ctx,
            model_visibility_resolver,
            size_prompt=functools.partial(_prompt_tokens, body, host_module=host_module),
            requirement=constraints.adapter_requirement,
            batch_routes_only=constraints.batch_routes_only,
            lab_routes=use_lab,
            reasoning_scope_for=scope_selector,
            dispatch=services.dispatch,
            effective_required_role=execution.effective_required_role,
            execution=execution,
            modalities=message_modalities(body),
            host_module=host_module,
            alias_resolver=alias_resolver,
        )
    except (HTTPException, ReasoningRefusal) as exc:
        if isinstance(exc, ReasoningRefusal):
            return error_factory(exc.status, f"{exc.code}: {exc}")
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
            reasoning=reasoning,
            intent=intent,
            host_module=host_module,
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

    forwarded_headers = _extract_forwarded_headers(ctx.origin.headers)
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
