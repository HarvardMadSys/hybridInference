"""Post-dispatch settlement, billing, routing-metadata resolution, and logging for Messages."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from routing.endpoints import endpoint_id_for_adapter
from routing.routers import drop_tracebacks
from routing.telemetry import http_status_of, is_uncharged_failure
from serving import spend_ledger
from serving.accounting import get_accounting_policy
from serving.adapters.anthropic_translator import (
    OPENAI_USAGE_SINK_KEY,
    ROUTING_SINK_KEY,
    UntranslatableRequest,
)
from serving.batch.attempts import observe_billing
from serving.pricing import effective_pricing
from serving.protocols.anthropic.token_count import _estimate_request_input_tokens
from serving.servers.routers.routing_info import RoutingInfo, merge_adapter_routing
from serving.storage.utils import json_safe
from serving.utils.errors import is_caller_error_status
from serving.utils.logging import get_logger
from serving.utils.token_utils import optional_token_count, total_usage, usage_count

if TYPE_CHECKING:
    import aiohttp

    from serving.adapters.openai_compat import UpstreamStreamError
    from serving.servers.routewise_compat import RouteWiseRouter
    from serving.surfaces.messages.dispatch import MessagesDispatchBinding
    from serving.surfaces.messages.models import PreparedMessagesRequest

logger = get_logger("serving.servers.routers.anthropic_messages")

_ERROR_TYPE_BY_STATUS = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    502: "api_error",
    503: "overloaded_error",
    529: "overloaded_error",
}

__all__ = [
    "_ERROR_TYPE_BY_STATUS",
    "MessagesSettlementContext",
    "_error_frame",
    "_finalize_cancelled_message",
    "_log_failure",
    "_log_upstream_status_error",
    "_map_upstream_status",
    "_record_messages_routewise_observation",
    "_resolve_messages_log_routing",
    "_schedule_log_store_task",
    "log_and_observe_unary_failure",
]


def _error_frame(error_type: str, message: str) -> bytes:
    """The SSE ``error`` event a stream that failed after its 200 ends with.

    The message is one already scrubbed for the caller.
    """
    err = {"type": "error", "error": {"type": error_type, "message": message}}
    return f"event: error\ndata: {json.dumps(err)}\n\n".encode()


def _map_upstream_status(status: int) -> tuple[int, str]:
    """Map an upstream provider HTTP status to (client_status, anthropic error type)."""
    if status in (401, 402, 403):
        return 502, "api_error"
    return status, _ERROR_TYPE_BY_STATUS.get(status, "api_error")


def _log_upstream_status_error(
    request_id: str, what: str, exc: aiohttp.ClientResponseError | UpstreamStreamError
) -> None:
    """Log a dispatch's error status: INFO when the request itself was refused, else ERROR."""
    if is_caller_error_status(exc.status) and not isinstance(exc, UntranslatableRequest):
        logger.info(f"[{request_id}] {what} refused: {type(exc).__name__}, status {exc.status}")
    else:
        logger.exception(f"[{request_id}] {what} failed")


def _schedule_log_store_task(
    *,
    request_id: str,
    model_id: str,
    provider: str,
    usage: dict[str, Any],
    latency_ms: int,
    status_code: int,
    pricing: dict[str, str],
    metadata: dict[str, Any],
    params: dict[str, Any],
    prompt: list[dict[str, Any]] | str | None = None,
    response: dict[str, Any] | str | None = None,
    request_payload: dict[str, Any] | None = None,
    ttft_ms: int | None = None,
    upstream_cost_usd: float | None = None,
    error: str | None = None,
    operator_error: str | None = None,
    op_store: Any = None,
    user_id: str | None = None,
    completions_logger: Any,
    charge: bool | None = None,
    served_model_id: str | None = None,
) -> None:
    """Schedule a background log store task (fire-and-forget) and advance daily quota."""
    if operator_error:
        metadata = {**(metadata or {}), "operator_error": operator_error}
    input_tokens = usage_count(usage.get("input_tokens"), field="input_tokens")
    output_tokens = usage_count(usage.get("output_tokens"), field="output_tokens")
    cache_read = optional_token_count(usage.get("cache_read_input_tokens"))
    cache_write = optional_token_count(usage.get("cache_creation_input_tokens"))
    prompt_tokens = input_tokens + (cache_read or 0) + (cache_write or 0)
    total_tokens = prompt_tokens + output_tokens
    prompt_for_log: list[dict[str, Any]] | str = prompt if prompt is not None else []

    usage_for_cost: dict[str, int | None] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": total_tokens,
    }
    if cache_read is not None:
        usage_for_cost["cache_read_tokens"] = cache_read
    if cache_write is not None:
        usage_for_cost["cache_write_tokens"] = cache_write
    openai_usage = usage.get(OPENAI_USAGE_SINK_KEY)
    if isinstance(openai_usage, dict):
        usage_for_cost = {
            key: value
            for key, value in openai_usage.items()
            if value is not None or key == "total_tokens"
        }

    log_payload: dict[str, Any] = {
        "request_id": request_id,
        "model_id": model_id,
        "served_model_id": served_model_id,
        "provider": provider,
        "prompt": prompt_for_log,
        "response": response,
        "usage": usage_for_cost,
        "latency_ms": latency_ms,
        "status_code": status_code,
        "params": params,
        "metadata": metadata,
        "pricing": pricing,
        "ttft_ms": ttft_ms,
        "error": error,
        "request_payload": request_payload,
    }
    if upstream_cost_usd is not None:
        log_payload["upstream_cost_usd"] = upstream_cost_usd
    completions_logger.schedule_log(request_id, log_payload)

    if charge if charge is not None else status_code == 200:
        charged = spend_ledger.charge(
            op_store, user_id, usage_for_cost, pricing, api_key_id=metadata.get("api_key_id")
        )
        observe_billing(
            cost_usd=(get_accounting_policy().usd_value(charged) if charged is not None else None),
            usage=usage_for_cost,
            request_id=request_id,
        )


def _resolve_messages_log_routing(
    *,
    base_metadata: dict[str, Any],
    raw_routing: Any,
    fallback_adapter: Any,
    router_exec: Any,
    canonical: str,
    request_id: str,
    router_dispatched: bool,
) -> tuple[str, dict[str, str], dict[str, Any], float | None, RoutingInfo | None]:
    """Resolve ``(provider, pricing, metadata, upstream_cost_usd, routing_info)`` for logging."""
    if isinstance(raw_routing, dict) and raw_routing:
        routing_info = merge_adapter_routing(
            RoutingInfo(request_id=request_id, model=canonical),
            raw_routing,
        )
        provider = routing_info.provider or (
            fallback_adapter.config.provider
            if not router_dispatched and fallback_adapter is not None
            else "router"
        )
        pricing: dict[str, str] | None = None
        embedded_pricing = raw_routing.get("pricing")
        if isinstance(embedded_pricing, dict):
            pricing = embedded_pricing
        else:
            route_cfg = getattr(router_exec, "routes", {}).get(canonical)
            if route_cfg is not None and routing_info.endpoint_id:
                for cand_adapter, _weight in route_cfg.adapters:
                    if endpoint_id_for_adapter(cand_adapter) == routing_info.endpoint_id:
                        pricing = effective_pricing(cand_adapter.config)
                        break
            if pricing is None and not router_dispatched and fallback_adapter is not None:
                pricing = effective_pricing(fallback_adapter.config)
        raw_cost = raw_routing.get("upstream_cost_usd")
        upstream_cost_usd = (
            float(raw_cost)
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool)
            else None
        )
        merged_metadata = {
            **base_metadata,
            **json_safe({k: v for k, v in raw_routing.items() if k != "upstream_cost_usd"}),
        }
        return provider, pricing or {}, merged_metadata, upstream_cost_usd, routing_info

    if router_dispatched:
        stripped_metadata = {k: v for k, v in base_metadata.items() if k != "endpoint_id"}
        return "router", {}, stripped_metadata, None, None
    return (
        fallback_adapter.config.provider,
        effective_pricing(fallback_adapter.config) or {},
        base_metadata,
        None,
        None,
    )


def _record_messages_routewise_observation(
    *,
    completions_logger: Any,
    routewise_router: RouteWiseRouter,
    canonical: str,
    routing: RoutingInfo | dict[str, Any] | None,
    request_id: str,
    ttft_ms: int | None,
    total_latency_ms: float,
    usage_source: dict[str, Any] | None,
    success: bool,
    exc: BaseException | None = None,
) -> None:
    """Forward a ``/v1/messages`` outcome to ``RouteWiseRouter.record_observation``."""
    if completions_logger is None:
        return
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens: int | None = None
    if isinstance(usage_source, dict):
        openai_usage = usage_source.get(OPENAI_USAGE_SINK_KEY)
        if isinstance(openai_usage, dict):
            prompt_tokens = int(openai_usage.get("prompt_tokens", 0) or 0)
            completion_tokens = int(openai_usage.get("completion_tokens", 0) or 0)
            cached_tokens = optional_token_count(openai_usage.get("cache_read_tokens"))
        else:
            input_toks = int(usage_source.get("input_tokens", 0) or 0)
            cache_read = optional_token_count(usage_source.get("cache_read_input_tokens"))
            cache_write = optional_token_count(usage_source.get("cache_creation_input_tokens"))
            prompt_tokens = input_toks + (cache_read or 0) + (cache_write or 0)
            completion_tokens = int(usage_source.get("output_tokens", 0) or 0)
            cached_tokens = cache_read
    try:
        completions_logger.record_routing_observation(
            routewise_router,
            canonical,
            routing,
            request_id=request_id,
            ttft_ms=float(ttft_ms) if ttft_ms is not None else None,
            total_latency_ms=total_latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            success=success,
            cached_tokens=cached_tokens,
            status_code=http_status_of(exc) if exc is not None else None,
            uncharged=is_uncharged_failure(exc) if exc is not None else False,
        )
    except Exception:
        logger.exception(
            "record_routing_observation failed on /v1/messages; continuing without aborting log"
        )


def _log_failure(
    log_store: Any,
    *,
    request_id: str,
    canonical: str,
    metadata: dict[str, Any],
    params_for_log: dict[str, Any],
    messages_for_log: Any,
    request_payload_for_log: dict[str, Any] | None,
    start: float,
    status_code: int,
    error_message: str,
    operator_error: str,
    completions_logger: Any,
    provider: str,
    pricing: dict[str, str],
    served_model_id: str | None,
) -> None:
    """Schedule an error log row for a failed non-streaming Messages request."""
    latency_ms = int((time.time() - start) * 1000)
    if log_store:
        _schedule_log_store_task(
            request_id=request_id,
            model_id=canonical,
            served_model_id=served_model_id,
            provider=provider,
            usage={},
            latency_ms=latency_ms,
            status_code=status_code,
            pricing=pricing,
            metadata=metadata,
            params=params_for_log,
            prompt=messages_for_log,
            response=None,
            error=error_message,
            request_payload=request_payload_for_log,
            operator_error=operator_error,
            completions_logger=completions_logger,
        )


def _finalize_cancelled_message(
    *,
    completed_usage: dict[str, Any] | None = None,
    retry_prompt: dict[str, Any] | None = None,
    sent: bool,
    timed_out: bool,
    adapter: Any,
    canonical: str,
    request_id: str,
    request_payload: dict[str, Any] | None,
    messages_for_log: Any,
    metadata: dict[str, Any],
    params_for_log: dict[str, Any],
    start: float,
    log_store: Any,
    op_store: Any,
    user_id: str | None,
    completions_logger: Any = None,
    provider_override: str | None = None,
    pricing_override: dict[str, str] | None = None,
    served_model_id: str | None = None,
) -> None:
    """Bill and log a non-streaming request a cancellation cut off before it answered."""
    if timed_out:
        status_code, terminal_state = 504, "request_timeout"
        error_text = "Request cancelled: gateway request timeout exceeded"
    else:
        status_code, terminal_state = 499, "client_disconnect"
        error_text = "Client disconnected before the response was ready"
    usage: dict[str, Any] = {}
    log_metadata: dict[str, Any] = {**metadata, "terminal_state": terminal_state}
    pricing: dict[str, str] = {}
    try:
        pricing = (
            pricing_override
            if pricing_override is not None
            else (effective_pricing(adapter.config) or {})
        )
        # Completed generations are charged even when the next call was
        # cancelled before acquiring an upstream slot.
        estimated = None
        if sent:
            # The retry's chat messages already include the system turn and
            # schema instruction. Keep the original request for the log only.
            input_tokens = (
                _estimate_request_input_tokens(retry_prompt, chat=True)
                if retry_prompt is not None
                else _estimate_request_input_tokens(request_payload)
            )
            estimated = {
                "prompt_tokens": input_tokens,
                "completion_tokens": 0,
                "total_tokens": input_tokens,
            }
            usage = {"input_tokens": input_tokens, "output_tokens": 0}
            log_metadata["usage_estimated"] = True
        billed = total_usage([completed_usage, estimated]) if completed_usage else estimated
        if billed:
            if completed_usage:
                usage[OPENAI_USAGE_SINK_KEY] = billed
            spend_ledger.charge(
                op_store,
                user_id,
                billed,
                pricing,
                api_key_id=metadata.get("api_key_id"),
            )
    except Exception:
        logger.exception(f"[{request_id}] Billing a cancelled request failed")
    if not log_store:
        return
    try:
        _schedule_log_store_task(
            request_id=request_id,
            model_id=canonical,
            served_model_id=served_model_id,
            provider=provider_override
            if provider_override is not None
            else adapter.config.provider,
            usage=usage,
            latency_ms=int((time.time() - start) * 1000),
            status_code=status_code,
            pricing=pricing,
            metadata=log_metadata,
            params=params_for_log,
            prompt=messages_for_log,
            response=None,
            error=error_text,
            request_payload=request_payload,
            completions_logger=completions_logger,
        )
    except Exception:
        logger.exception(f"[{request_id}] Logging a cancelled request failed")


def log_and_observe_unary_failure(
    exc: BaseException,
    *,
    status_code: int,
    error_message: str,
    operator_error: str,
    request_usage: dict[str, Any],
    metadata: dict[str, Any],
    adapter: Any,
    effective_router_exec: Any,
    canonical: str,
    request_id: str,
    router_dispatched: bool,
    observation_router: RouteWiseRouter | None,
    is_synthetic_probe: bool,
    is_shadow: bool,
    completions_logger: Any,
    start: float,
    log_store: Any,
    params_for_log: dict[str, Any],
    messages_for_log: Any,
    request_payload_for_log: dict[str, Any] | None,
    served_model_id: str | None,
    observe: bool = True,
) -> None:
    """Closure-free unary failure logging and RouteWise observation settlement."""
    raw_routing = request_usage.get(ROUTING_SINK_KEY) or getattr(exc, "_routing", None)
    (
        err_provider,
        err_pricing,
        err_metadata,
        _unused_cost,
        err_routing_info,
    ) = _resolve_messages_log_routing(
        base_metadata=metadata,
        raw_routing=raw_routing,
        fallback_adapter=adapter,
        router_exec=effective_router_exec,
        canonical=canonical,
        request_id=request_id,
        router_dispatched=router_dispatched,
    )
    if observe and observation_router is not None and not is_synthetic_probe and not is_shadow:
        _record_messages_routewise_observation(
            completions_logger=completions_logger,
            routewise_router=observation_router,
            canonical=canonical,
            routing=err_routing_info if err_routing_info is not None else raw_routing,
            request_id=request_id,
            ttft_ms=None,
            total_latency_ms=(time.time() - start) * 1000,
            usage_source=None,
            success=False,
            exc=exc,
        )
    _log_failure(
        log_store,
        request_id=request_id,
        canonical=canonical,
        metadata=err_metadata,
        params_for_log=params_for_log,
        messages_for_log=messages_for_log,
        request_payload_for_log=request_payload_for_log,
        start=start,
        status_code=status_code,
        error_message=error_message,
        operator_error=operator_error,
        completions_logger=completions_logger,
        provider=err_provider,
        pricing=err_pricing,
        served_model_id=served_model_id,
    )
    drop_tracebacks([exc])


@dataclass(slots=True, frozen=True)
class MessagesSettlementContext:
    """Immutable per-request context composing ``prepared`` and ``binding`` for settlement."""

    prepared: PreparedMessagesRequest
    binding: MessagesDispatchBinding
    metadata: dict[str, Any]
    is_shadow: bool
    log_store: Any
    op_store: Any
    user_id: str | None
    completions_logger: Any

    def log_unary_failure(
        self,
        exc: BaseException,
        *,
        request_usage: dict[str, Any],
        status_code: int,
        error_message: str,
        operator_error: str,
        observe: bool = True,
    ) -> None:
        """Log and observe a non-streaming dispatch failure."""
        prep = self.prepared
        bind = self.binding
        log_and_observe_unary_failure(
            exc,
            status_code=status_code,
            error_message=error_message,
            operator_error=operator_error,
            request_usage=request_usage,
            metadata=self.metadata,
            adapter=bind.adapter,
            effective_router_exec=bind.execution.effective_router_exec,
            canonical=prep.canonical,
            request_id=prep.request_id,
            router_dispatched=bind.dispatcher is not None,
            observation_router=bind.observation_router,
            is_synthetic_probe=prep.is_synthetic_probe,
            is_shadow=self.is_shadow,
            completions_logger=self.completions_logger,
            start=prep.start,
            log_store=self.log_store,
            params_for_log=prep.params_for_log,
            messages_for_log=prep.messages_for_log,
            request_payload_for_log=prep.request_payload_for_log,
            served_model_id=prep.served_model_id,
            observe=observe,
        )

    def finalize_cancelled_unary(
        self,
        *,
        request_usage: dict[str, Any],
        sent: bool,
        timed_out: bool,
    ) -> None:
        """Bill and log a cancelled non-streaming request."""
        prep = self.prepared
        bind = self.binding
        if "retry_sent" in request_usage:
            self.metadata["structured_output"] = {"cancelled_retry": True}
        (
            cancel_provider,
            cancel_pricing,
            cancel_metadata,
            _unused_cost,
            _unused_routing,
        ) = _resolve_messages_log_routing(
            base_metadata=self.metadata,
            raw_routing=request_usage.get("completed_routing", request_usage.get(ROUTING_SINK_KEY)),
            fallback_adapter=bind.adapter,
            router_exec=bind.execution.effective_router_exec,
            canonical=prep.canonical,
            request_id=prep.request_id,
            router_dispatched=bind.dispatcher is not None,
        )
        _finalize_cancelled_message(
            sent=request_usage.get("retry_sent", sent),
            completed_usage=request_usage.get("billing_usage"),
            retry_prompt=request_usage.get("retry_prompt"),
            timed_out=timed_out,
            adapter=bind.adapter,
            canonical=prep.canonical,
            request_id=prep.request_id,
            request_payload=prep.request_payload_for_log,
            messages_for_log=prep.messages_for_log,
            metadata=cancel_metadata,
            params_for_log=prep.params_for_log,
            start=prep.start,
            log_store=self.log_store,
            op_store=self.op_store,
            user_id=self.user_id,
            completions_logger=self.completions_logger,
            provider_override=cancel_provider,
            pricing_override=cancel_pricing,
            served_model_id=prep.served_model_id,
        )

    def settle_unary_success(
        self,
        *,
        resp: Any,
        request_usage: dict[str, Any],
    ) -> None:
        """Log, bill, and record RouteWise observation for a completed unary response."""
        prep = self.prepared
        bind = self.binding
        usage = (resp.get("usage") or {}) if isinstance(resp, dict) else {}
        usage_for_log: dict[str, Any] = {
            field: usage_count(usage.get(field), field=field)
            for field in (
                "input_tokens",
                "output_tokens",
            )
        }
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            cache_count = optional_token_count(usage.get(key))
            if cache_count is not None:
                usage_for_log[key] = cache_count
        returned_usage = request_usage.get(OPENAI_USAGE_SINK_KEY)
        billing_usage = request_usage.get("billing_usage", returned_usage)
        if isinstance(billing_usage, dict):
            usage_for_log[OPENAI_USAGE_SINK_KEY] = billing_usage
        latency_ms = int((time.time() - prep.start) * 1000)
        if "structured_output" in request_usage:
            summary = request_usage["structured_output"]
            # Replay the same per-attempt sample RouteWise learned live.
            if summary["attempts"] > 1 and returned_usage:
                summary["returned_usage"] = {
                    "prompt_tokens": returned_usage["prompt_tokens"],
                    "completion_tokens": returned_usage["completion_tokens"],
                }
            self.metadata["structured_output"] = summary
        raw_routing = request_usage.get(ROUTING_SINK_KEY)
        (
            provider,
            served_pricing,
            routed_metadata,
            upstream_cost_usd,
            routing_info,
        ) = _resolve_messages_log_routing(
            base_metadata=self.metadata,
            raw_routing=raw_routing,
            fallback_adapter=bind.adapter,
            router_exec=bind.execution.effective_router_exec,
            canonical=prep.canonical,
            request_id=prep.request_id,
            router_dispatched=bind.dispatcher is not None,
        )
        if self.log_store:
            _schedule_log_store_task(
                request_id=prep.request_id,
                model_id=prep.canonical,
                served_model_id=prep.served_model_id,
                provider=provider,
                usage=usage_for_log,
                latency_ms=latency_ms,
                status_code=200,
                pricing=served_pricing,
                metadata=routed_metadata,
                params=prep.params_for_log,
                prompt=prep.messages_for_log,
                response=resp if isinstance(resp, dict) else None,
                request_payload=prep.request_payload_for_log,
                upstream_cost_usd=upstream_cost_usd,
                op_store=self.op_store,
                user_id=self.user_id,
                completions_logger=self.completions_logger,
            )
        elif "structured_output" in request_usage and billing_usage:
            spend_ledger.charge(
                self.op_store,
                self.user_id,
                billing_usage,
                served_pricing,
                api_key_id=self.metadata.get("api_key_id"),
            )
        if (
            bind.observation_router is not None
            and not prep.is_synthetic_probe
            and not self.is_shadow
        ):
            _record_messages_routewise_observation(
                completions_logger=self.completions_logger,
                routewise_router=bind.observation_router,
                canonical=prep.canonical,
                routing=routing_info if routing_info is not None else raw_routing,
                request_id=prep.request_id,
                ttft_ms=None,
                total_latency_ms=(time.time() - prep.start) * 1000,
                usage_source=request_usage if returned_usage else usage,
                success=True,
            )
