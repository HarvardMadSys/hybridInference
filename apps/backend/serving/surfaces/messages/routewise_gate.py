"""Pre-reservation validation and mixed-pool ordering for RouteWise Messages pools.

Runs strictly before ``RouteWiseRouter`` or ``RouteWiseCloudBackend`` selects an
endpoint or claims irreversible quota and concurrency reservations:

1. Narrows candidates by mapped ``effort_contract`` admissibility (with
   pool-wide ``xhigh`` lowering compatibility).
2. Validates OpenAI body preparation and ``_anthropic_to_openai`` translation on
   OpenAI-backed candidates before any upstream reservation is taken.
3. Enforces billing legality (``unbilled_work_refusal``, per-route
   ``require_source_pricing``, and router-level ``require_reference_pricing``).
4. Computes mixed-pool candidate ordering (``preserve_order`` default vs
   ``routewise`` opt-in) and soft native preference scopes without mutating
   caller state through nested closures.
"""

from __future__ import annotations

import gc
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import HTTPException

from routing.endpoints import endpoint_id_for_adapter
from routing.route_scope import CanonicalEndpointIds, adapter_in_endpoint_scope
from serving.adapters.anthropic import unbilled_work_refusal
from serving.adapters.anthropic_translator import UntranslatableRequest
from serving.adapters.reasoning_effort import (
    ReasoningEffortRefused,
    ResolvedReasoning,
    effort_contract,
    translate_effort,
)
from serving.batch.admission import MAX_JSON_DEPTH
from serving.config.app_config import config_value
from serving.exceptions import safe_detail_text, scrub_error_for_user
from serving.model_effort_capabilities import model_effort_domain
from serving.pricing import require_source_pricing
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from serving.protocols.reasoning import ReasoningIntent
    from serving.servers.routewise_compat import RouteWiseRouter

logger = get_logger("serving.servers.routers.anthropic_messages")

#: Client-facing detail when a request body exceeds :data:`MAX_JSON_DEPTH`.
NESTED_TOO_DEEPLY = "Request body is nested too deeply"

MIXED_POOL_SELECTION_SETTING = "MESSAGES_MIXED_POOL_SELECTION"
MIXED_POOL_PRESERVE_ORDER = "preserve_order"
MIXED_POOL_ROUTEWISE = "routewise"


@dataclass(slots=True, frozen=True)
class RouteWiseGateRefusal:
    """Refusal returned before any RouteWise quota or concurrency slot is claimed."""

    status: int
    detail: str
    #: Error code recorded into the rejection log when the caller logs
    #: pre-dispatch rejections; ``None`` for direct validation/pricing errors
    #: that answer without writing a rejection-log row.
    rejection_error_code: str | None = None


@dataclass(slots=True, frozen=True)
class RouteWisePoolPlan:
    """Validated candidate pool and ordering instructions for a RouteWise Messages hop."""

    admissible_enabled: list[Any]
    admissible_eligible: list[Any]
    final_scope: frozenset[str] | None
    ordered_endpoint_ids: tuple[str, ...] | None
    preferred_scope: frozenset[str] | None
    refusal: RouteWiseGateRefusal | None = None


def copy_messages_body(body: dict[str, Any]) -> dict[str, Any] | None:
    """Return a copy of *body*'s objects and arrays, or ``None`` when nested too deeply.

    Dispatch may rewrite a body's objects and arrays in place; its text and
    numbers cannot change, so the copy shares them with *body*, as
    ``copy.deepcopy`` did, and a body of long text costs it only its
    containers. Each container is copied in C (``dict``, ``list``) by a walk
    that keeps its own stacks, as
    :func:`~serving.batch.admission.nests_too_deeply` does: unlike
    ``copy.deepcopy``, it does not recurse, call itself for every string and
    number, or keep a memo of everything it copied. A body nested more than
    :data:`~serving.batch.admission.MAX_JSON_DEPTH` levels is not copied, as
    the batch path refuses one at admission, and the caller answers ``None``
    with a 400.

    The garbage collector is paused while the walk runs. The copy makes no
    reference cycle, so a collection could free nothing it made, and the
    collections its containers set off would cost several times the copy: at
    the value bound, 0.4 s of CPU for a body of lists nested fifty deep
    instead of 0.15 s, the young collections it leaves for later included.
    """
    collecting = gc.isenabled()
    gc.disable()
    try:
        return copied_containers(body)
    finally:
        if collecting:
            gc.enable()


def copied_containers(body: dict[str, Any]) -> dict[str, Any] | None:
    """Iterative container walk used by :func:`copy_messages_body` while GC is paused."""
    root = dict(body)
    containers: list[Any] = [root]
    depths = [1]
    while containers:
        container = containers.pop()
        depth = depths.pop()
        children = container.items() if isinstance(container, dict) else enumerate(container)
        for place, child in children:
            if isinstance(child, dict):
                child = dict(child)
            elif isinstance(child, list):
                child = list(child)
            else:
                continue
            if depth >= MAX_JSON_DEPTH:
                return None
            # A value replaced in place: the container keeps its size.
            container[place] = child
            containers.append(child)
            depths.append(depth + 1)
    return root


def mixed_pool_selection_mode() -> str:
    """Return mixed-pool Messages selection mode: ``preserve_order`` (default) or ``routewise``."""
    raw = (
        (config_value(MIXED_POOL_SELECTION_SETTING, MIXED_POOL_PRESERVE_ORDER) or "")
        .strip()
        .lower()
    )
    return MIXED_POOL_ROUTEWISE if raw == MIXED_POOL_ROUTEWISE else MIXED_POOL_PRESERVE_ORDER


def ordered_candidates_for_role(candidates: Iterable[Any], user_role: str) -> list[Any]:
    """Order *candidates* by route declaration order plus key-tier capacity preference."""
    preferred: list[Any] = []
    deferred: list[Any] = []
    for candidate in candidates:
        has_capacity = getattr(candidate, "has_capacity_for_role", None)
        if not callable(has_capacity) or has_capacity(user_role):
            preferred.append(candidate)
        else:
            deferred.append(candidate)
    return [*preferred, *deferred]


def requested_effort(body: dict[str, Any]) -> Any:
    """Return the effort level *body* asks for (``output_config.effort`` else ``reasoning_effort``)."""
    requested = body.get("output_config")
    effort = requested.get("effort") if isinstance(requested, dict) else None
    if effort is None:
        return body.get("reasoning_effort")
    thinking = body.get("thinking")
    off = isinstance(thinking, dict) and thinking.get("type") == "disabled"
    return None if off and effort != "none" else effort


def undeclared_mapped_effort_level(effort: Any, adapter: Any) -> ReasoningEffortRefused | None:
    """Return the refusal for *effort* on *adapter*'s mapped route, else ``None``."""
    contract = effort_contract(getattr(adapter, "config", None))
    if not contract.mapped or effort is None:
        return None
    try:
        translate_effort(contract, effort)
    except ReasoningEffortRefused as refused:
        return refused
    return None


def undeclared_mapped_effort(body: dict[str, Any], adapter: Any) -> ReasoningEffortRefused | None:
    """Return the refusal for a level *adapter*'s mapped route does not declare, else ``None``."""
    return undeclared_mapped_effort_level(requested_effort(body), adapter)


def apply_reasoning_effort(
    body: dict[str, Any], adapter: Any, request_id: str, *, routes: list[Any]
) -> dict[str, str] | None:
    """Translate a requested reasoning effort into the OpenAI ``reasoning_effort`` field."""
    effort = requested_effort(body)
    body.pop("reasoning_effort", None)
    if effort is None:
        return None

    cfg = getattr(adapter, "config", None)
    contract = effort_contract(cfg)
    model_id = getattr(cfg, "id", "?")
    if contract.mapped:
        if (
            len(routes) > 1
            and undeclared_mapped_effort_level(effort, adapter) is not None
            and any(undeclared_mapped_effort_level(effort, cand) is None for cand in routes)
        ):
            logger.info(
                f"[{request_id}] Dropped reasoning effort {effort!r}: mapped route "
                f"{endpoint_id_for_adapter(adapter)!r} in heterogeneous pool does not declare it"
            )
            return None
        body["reasoning_effort"] = effort
        return None
    if not contract.forwards:
        logger.info(
            f"[{request_id}] Dropped reasoning effort {effort!r}: "
            f"model {model_id!r} does not support reasoning_effort"
        )
        return None
    declared = contract.levels or ()
    if effort in declared:
        body["reasoning_effort"] = effort
        return None
    if effort == "xhigh" and "high" in (model_effort_domain(routes) or ()):
        logger.info(
            f"[{request_id}] Lowered reasoning effort 'xhigh' to 'high': "
            f"model {model_id!r} declares {sorted(declared)}"
        )
        body["reasoning_effort"] = "high"
        return {"requested": "xhigh", "sent": "high"}
    logger.info(
        f"[{request_id}] Dropped reasoning effort {effort!r}: "
        f"model {model_id!r} declares {sorted(declared)}"
    )
    return None


def openai_response_format_from_output_config(
    body: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return translated OpenAI ``response_format`` for a valid ``output_config.format``."""
    output_cfg = body.get("output_config")
    if not isinstance(output_cfg, dict):
        return None
    fmt = output_cfg.get("format")
    if (
        isinstance(fmt, dict)
        and fmt.get("type") == "json_schema"
        and isinstance(fmt.get("schema"), dict)
    ):
        name = fmt.get("name")
        json_schema: dict[str, Any] = {
            "name": name if isinstance(name, str) and name else "response",
            "strict": bool(fmt.get("strict", True)),
            "schema": fmt["schema"],
        }
        return {
            "type": "json_schema",
            "json_schema": json_schema,
        }
    return None


def effective_structured_formats(
    body: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return ``(openai_output_fmt, native_output_fmt)`` for structured-output sizing/admission."""
    output_cfg = body.get("output_config")
    if isinstance(output_cfg, dict) and isinstance(output_cfg.get("format"), dict):
        return openai_response_format_from_output_config(body), output_cfg["format"]
    top_rf = body.get("response_format")
    if isinstance(top_rf, dict):
        return top_rf, None
    return None, None


def translate_output_config_format(attempt_body: dict[str, Any], adapter: Any) -> None:
    """Translate ``output_config.format`` JSON schema into ``response_format`` when supported."""
    if not getattr(getattr(adapter, "config", None), "supports_structured_output", False):
        return
    translated = openai_response_format_from_output_config(attempt_body)
    if translated is not None:
        attempt_body["response_format"] = translated


def sanitize_for_openai_backend(body: dict[str, Any]) -> list[str]:
    """Strip Anthropic-only fields that the OpenAI translator cannot represent."""
    dropped: set[str] = set()
    for msg in body.get("messages", []):
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and "cache_control" in block:
                    block.pop("cache_control")
                    dropped.add("cache_control")
    for key in ("thinking", "top_k", "container", "output_config"):
        if key in body:
            body.pop(key)
            dropped.add(key)
    metadata = body.get("metadata") or {}
    extra_meta = set(metadata.keys()) - {"user_id"}
    if extra_meta:
        dropped.add(f"metadata.{','.join(sorted(extra_meta))}")
    return sorted(dropped)


def count_non_object_tool_inputs(body: dict[str, Any]) -> int:
    """Count ``tool_use`` inputs that the OpenAI translator will normalize."""
    count = 0
    for msg in body.get("messages", []):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and not isinstance(block.get("input", {}), dict)
            ):
                count += 1
    return count


def prepare_openai_body_for_adapter(
    attempt_body: dict[str, Any],
    adapter: Any,
    *,
    request_id: str,
    resolved: ResolvedReasoning | None,
    intent: ReasoningIntent,
    routes: list[Any],
) -> dict[str, str] | None:
    """Mutate *attempt_body* (already a fresh copy) for an OpenAI-backed adapter."""
    normalized_tool_inputs = count_non_object_tool_inputs(attempt_body)
    if normalized_tool_inputs:
        logger.warning(
            f"[{request_id}] Normalizing {normalized_tool_inputs} non-object "
            "Anthropic tool_use.input value(s) before OpenAI-backed dispatch"
        )
    lowered_effort: dict[str, str] | None = None
    if resolved is None:
        lowered_effort = apply_reasoning_effort(attempt_body, adapter, request_id, routes=routes)
    else:
        attempt_body["reasoning_effort"] = resolved.level
        attempt_body["_resolved_reasoning"] = resolved
    translate_output_config_format(attempt_body, adapter)
    dropped = sanitize_for_openai_backend(attempt_body)
    if intent.mode == "off" and "reasoning_effort" not in attempt_body:
        attempt_body["thinking"] = {"type": "disabled"}
    if dropped:
        logger.debug(f"[{request_id}] Dropped Anthropic-only fields for OpenAI backend: {dropped}")
    return lowered_effort


def _refused_plan(
    status: int,
    detail: str,
    rejection_error_code: str | None = None,
) -> RouteWisePoolPlan:
    return RouteWisePoolPlan(
        admissible_enabled=[],
        admissible_eligible=[],
        final_scope=frozenset(),
        ordered_endpoint_ids=None,
        preferred_scope=None,
        refusal=RouteWiseGateRefusal(
            status=status,
            detail=detail,
            rejection_error_code=rejection_error_code,
        ),
    )


def validate_and_narrow_for_routewise(
    *,
    pool_enabled: list[Any],
    pool_eligible: list[Any],
    base_scope: frozenset[str] | None,
    rw_router: RouteWiseRouter | None,
    pool_has_native: bool,
    user_role: str,
    canonical: str,
    asked_model_for_gate: str,
    locked_body: dict[str, Any],
    request_id: str,
    forwarded_headers: Mapping[str, str],
    intent: ReasoningIntent,
    resolved: ResolvedReasoning | None,
    prefer_native: bool = False,
    copy_body: Callable[[dict[str, Any]], dict[str, Any] | None] = copy_messages_body,
) -> RouteWisePoolPlan:
    """Enforce pre-reservation admissibility and mixed-pool ordering on a RouteWise pool."""
    admissible_enabled = [
        cand
        for cand in pool_enabled
        if base_scope is None or adapter_in_endpoint_scope(cand, base_scope)
    ]
    admissible_eligible = [
        cand
        for cand in pool_eligible
        if base_scope is None or adapter_in_endpoint_scope(cand, base_scope)
    ]
    narrowed_scope = base_scope
    narrowed = False

    # (1) Per-candidate mapped effort_contract admissibility.
    if resolved is None and admissible_enabled:
        req_effort = requested_effort(locked_body)
        if req_effort is not None:
            # Special xhigh-lowering compatibility: when xhigh is asked on a
            # pool containing an unmapped OpenAI route that does not declare
            # xhigh itself, apply_reasoning_effort drops xhigh to None for
            # the OpenAI pool so mapped siblings never receive an undeclared
            # xhigh and do not raise 400.
            xhigh_dropped_poolwide = req_effort == "xhigh" and any(
                getattr(cand, "native_format", "openai") == "openai"
                and not effort_contract(getattr(cand, "config", None)).mapped
                and "xhigh" not in (effort_contract(getattr(cand, "config", None)).levels or ())
                for cand in admissible_enabled
            )
            if not xhigh_dropped_poolwide:
                kept: list[Any] = []
                first_refusal: ReasoningEffortRefused | None = None
                for cand in admissible_enabled:
                    refusal = undeclared_mapped_effort_level(req_effort, cand)
                    if refusal is None:
                        kept.append(cand)
                    elif first_refusal is None:
                        first_refusal = refusal
                if not kept:
                    msg = (
                        first_refusal.message
                        if first_refusal is not None
                        else f"Unsupported reasoning effort: {req_effort!r}"
                    )
                    return _refused_plan(400, msg, "invalid_request")
                if len(kept) != len(admissible_enabled):
                    kept_ids = CanonicalEndpointIds(endpoint_id_for_adapter(cand) for cand in kept)
                    admissible_enabled = kept
                    admissible_eligible = [
                        cand
                        for cand in admissible_eligible
                        if endpoint_id_for_adapter(cand) in kept_ids
                    ]
                    narrowed_scope = kept_ids
                    narrowed = True
                    if not admissible_eligible:
                        return _refused_plan(
                            503,
                            f"No provider is currently available for model '{asked_model_for_gate}'",
                            "no_provider_available",
                        )

    # (2) Pre-reservation OpenAI translation & parameter validity check.
    openai_enabled = [
        cand for cand in admissible_enabled if getattr(cand, "native_format", "openai") == "openai"
    ]
    if openai_enabled:
        validation_cache: dict[tuple[Any, ...], str | None] = {}
        kept_after_oai: list[Any] = []
        first_oai_error: str | None = None
        for cand in admissible_enabled:
            if getattr(cand, "native_format", "openai") != "openai":
                kept_after_oai.append(cand)
                continue
            if locked_body.get("max_tokens") == 0:
                first_oai_error = "max_tokens must be positive for an OpenAI-compatible route"
                continue
            contract = effort_contract(getattr(cand, "config", None))
            cache_key = (
                type(cand)._anthropic_to_openai,
                bool(getattr(cand, "_reads_images", lambda: False)()),
                contract.forwards,
                contract.levels,
                (
                    json.dumps(contract.upstream, sort_keys=True, default=str)
                    if contract.upstream is not None
                    else None
                ),
            )
            if cache_key not in validation_cache:
                probe = copy_body(locked_body)
                if probe is None:
                    return _refused_plan(400, NESTED_TOO_DEEPLY)
                try:
                    prepare_openai_body_for_adapter(
                        probe,
                        cand,
                        request_id=request_id,
                        resolved=resolved,
                        intent=intent,
                        routes=openai_enabled,
                    )
                    cand._anthropic_to_openai(probe)
                    validation_cache[cache_key] = None
                except (UntranslatableRequest, ReasoningEffortRefused, ValueError) as exc:
                    # A cached exception would keep the probe and this frame alive.
                    validation_cache[cache_key] = (
                        exc.message if isinstance(exc, aiohttp.ClientResponseError) else str(exc)
                    )
            err = validation_cache[cache_key]
            if err is None:
                kept_after_oai.append(cand)
            elif first_oai_error is None:
                first_oai_error = err
        if not kept_after_oai:
            return _refused_plan(400, first_oai_error or "Invalid request", "invalid_request")
        if len(kept_after_oai) != len(admissible_enabled):
            kept_ids = CanonicalEndpointIds(
                endpoint_id_for_adapter(cand) for cand in kept_after_oai
            )
            admissible_enabled = kept_after_oai
            admissible_eligible = [
                cand for cand in admissible_eligible if endpoint_id_for_adapter(cand) in kept_ids
            ]
            narrowed_scope = kept_ids
            narrowed = True
            if not admissible_eligible:
                return _refused_plan(
                    503,
                    f"No provider is currently available for model '{asked_model_for_gate}'",
                    "no_provider_available",
                )

    # (3) Billing legality before RouteWise reservation.
    if any(getattr(cand, "native_format", None) == "anthropic" for cand in admissible_enabled) and (
        unbillable := unbilled_work_refusal(locked_body, forwarded_headers)
    ):
        logger.warning(f"[{request_id}] Refused before dispatch: {unbillable}")
        return _refused_plan(400, unbillable, "invalid_request")

    admissible_ep_ids = CanonicalEndpointIds(
        endpoint_id_for_adapter(cand) for cand in admissible_enabled
    )
    scope_for_pricing = narrowed_scope if narrowed_scope is not None else admissible_ep_ids
    try:
        for cand in admissible_eligible or admissible_enabled:
            require_source_pricing(cand.config)
        if rw_router is not None and scope_for_pricing:
            rw_router.require_reference_pricing(canonical, scope_for_pricing)
    except HTTPException as exc:
        return _refused_plan(exc.status_code, safe_detail_text(exc.detail, exc.status_code))
    except ValueError as exc:
        logger.warning(f"[{request_id}] RouteWise pricing validation failed: {exc}")
        return _refused_plan(400, scrub_error_for_user(exc, request_id, 400))

    # Tier ordering alone can still reserve a quota route with no usable
    # key (including a deferred fallback). Filter before creating scopes.
    blocked = [
        cand
        for cand in admissible_enabled
        if getattr(cand.config, "provider_type", None) == "quota"
        and callable(check := getattr(cand, "has_capacity_for_role", None))
        and not check(user_role)
    ]
    if blocked:
        excluded = {endpoint_id_for_adapter(cand) for cand in blocked}
        narrowed_scope = CanonicalEndpointIds(admissible_ep_ids - excluded)
        narrowed = True
        admissible_enabled = [
            a for a in admissible_enabled if endpoint_id_for_adapter(a) not in excluded
        ]
        admissible_eligible = [
            a for a in admissible_eligible if endpoint_id_for_adapter(a) not in excluded
        ]
        if not admissible_eligible:
            status = 503 if all(getattr(a, "key_pool_empty", False) for a in blocked) else 429
            return _refused_plan(
                status, scrub_error_for_user(None, request_id, status), "no_provider_available"
            )

    final_scope = narrowed_scope if narrowed else base_scope

    # (4) Mixed-pool ordering: preserve route-declaration + key-tier order by
    #     default unless MESSAGES_MIXED_POOL_SELECTION == "routewise".
    ordered_ep_ids: tuple[str, ...] | None = None
    preferred_scope: frozenset[str] | None = None
    if pool_has_native:
        if mixed_pool_selection_mode() != MIXED_POOL_ROUTEWISE:
            ordered_cands = ordered_candidates_for_role(admissible_enabled, user_role)
            if prefer_native:
                native_ordered = [
                    cand
                    for cand in ordered_cands
                    if getattr(cand, "native_format", "openai") != "openai"
                ]
                openai_ordered = [
                    cand
                    for cand in ordered_cands
                    if getattr(cand, "native_format", "openai") == "openai"
                ]
                ordered_cands = [*native_ordered, *openai_ordered]
            ordered_ep_ids = tuple(endpoint_id_for_adapter(cand) for cand in ordered_cands)
        elif prefer_native:
            native_ids = CanonicalEndpointIds(
                endpoint_id_for_adapter(cand)
                for cand in admissible_enabled
                if getattr(cand, "native_format", "openai") != "openai"
            )
            has_openai = any(
                getattr(cand, "native_format", "openai") == "openai" for cand in admissible_enabled
            )
            if native_ids and has_openai:
                candidate_preferred = (
                    native_ids
                    if final_scope is None
                    else CanonicalEndpointIds(
                        endpoint_id_for_adapter(cand)
                        for cand in admissible_enabled
                        if getattr(cand, "native_format", "openai") != "openai"
                        and adapter_in_endpoint_scope(cand, final_scope)
                    )
                )
                if candidate_preferred:
                    preferred_scope = candidate_preferred

    return RouteWisePoolPlan(
        admissible_enabled=admissible_enabled,
        admissible_eligible=admissible_eligible,
        final_scope=final_scope,
        ordered_endpoint_ids=ordered_ep_ids,
        preferred_scope=preferred_scope,
        refusal=None,
    )
