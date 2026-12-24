"""OpenAI-compatible embeddings endpoint."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import ValidationError

from routing.endpoints import endpoint_id_for_config
from routing.routers import AllCircuitsOpenError, TargetUnavailableError
from serving.accounting import Money, get_accounting_policy
from serving.adapters.dispatch_watch import DispatchRecord
from serving.adapters.key_pool import KeyPoolEmpty, KeyPoolExhausted
from serving.batch.attempts import note_request_id, observe_billing
from serving.config.batch_routes import batch_embedding_adapter, batch_route_refusal
from serving.config.runtime_settings import get_runtime_settings
from serving.exceptions import UpstreamModelQueued, scrub_error_for_user, user_safe_upstream_error
from serving.grant_auth import ledger_attribution
from serving.model_access import ModelAccessDenial, model_access_denial, route_canonical_model_id
from serving.pricing import effective_pricing, require_embedding_pricing
from serving.reserved_models import is_model_reserved_for
from serving.schemas import EmbeddingRequest, EmbeddingResponse, ErrorResponse
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import enforce_user_concurrency, estimated_as
from serving.servers.deps import (
    get_completions_logger,
    get_embedding_adapters,
    get_log_store,
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
)
from serving.servers.embedding_fallback import FallbackEmbeddingAdapter, rejects_the_input
from serving.servers.model_availability import model_not_found_detail
from serving.servers.request_body import json_body_after, json_body_schema, take_json_body
from serving.servers.surface_http import client_origin, timeout_probe
from serving.servers.usage_billing import spent_now, with_billing, without_billing
from serving.spend_ledger import ledger_for, spend_check_of
from serving.storage.utils import calculate_cost
from serving.surfaces.context import ExecutionContext, admission_from, read_only
from serving.utils import context as req_ctx
from serving.utils.errors import format_exception_for_db
from serving.utils.logging import get_logger
from serving.utils.request_ip import derive_affinity_key
from serving.utils.session_identity import session_identity
from serving.utils.synthetic_probe import is_trusted_probe_headers
from serving.utils.token_utils import normalize_usage
from serving.utils.tokens import INLINE_ESTIMATE_MAX_CHARS, estimate_texts_tokens_bounded

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = get_logger(__name__)
router = APIRouter()

# Retains the cost-counter writes carrying this surface's increments, for
# callers that wait on them (tests); the spend ledger owns the writes.
_increment_tasks: set[asyncio.Task[Any]] = set()


def _schedule_cost_increment(
    op_store: Any,
    user_id: str | None,
    usage: dict[str, Any] | None,
    pricing: dict[str, str] | None,
    *,
    api_key_id: int | None = None,
) -> Money | None:
    """Record the daily quota cost of a billed embedding in the spend ledger.

    Mirrors the chat path's ``CostTracker.charge`` effect: the
    ``api_logs.cost_usd`` column alone is not read by ``verify_api_key`` for
    quota enforcement, so paid embeddings must also bump the operational
    counter. Uses the same ``calculate_cost`` helper as the log row, so the
    increment and the logged cost stay in lockstep. No-ops for unauthenticated
    callers, missing stores, or zero-cost (free) models.

    Returns the charge in the configured accounting currency (the exact amount
    this function bills, or would log when no counter is available), or ``None``
    when pricing is unknown. The callers use it to report the USD-compatible
    observer charge without recomputing a second, possibly divergent amount.
    """
    normalized_usage = normalize_usage(usage)
    if not pricing:
        # No resolvable price (missing or empty): the charge is unknown, never a
        # fabricated zero.
        return None
    cost = calculate_cost(normalized_usage if normalized_usage is not None else usage, pricing)
    if op_store is None or not user_id:
        return cost
    if not cost or cost <= 0:
        return cost

    # In the ledger currency, as priced (``effective_pricing``).
    task = ledger_for(op_store).record(user_id, cost, api_key_id=api_key_id)
    if task is not None:
        _increment_tasks.add(task)
        task.add_done_callback(_increment_tasks.discard)
    return cost


def _response_summary(response: Any, model: str) -> dict[str, Any]:
    """Build a compact log-friendly summary of an embeddings response.

    Full embedding vectors are large (hundreds/thousands of floats per input)
    and not useful in the request log, so we persist only counts and the
    reported usage rather than the raw ``data`` array.

    Fully defensive against unexpected response shapes: this runs on the
    success path, so a crash here must never turn a successful embedding into
    a 500 for the client.
    """
    if not isinstance(response, dict):
        return {
            "object": "list",
            "model": model,
            "data_count": 0,
            "dimensions": None,
            "usage": None,
        }

    data = response.get("data")
    data_list = data if isinstance(data, list) else []
    dimensions: int | None = None
    if data_list:
        first = data_list[0].get("embedding") if isinstance(data_list[0], dict) else None
        if isinstance(first, list):
            dimensions = len(first)
    return {
        "object": response.get("object", "list"),
        "model": response.get("model", model),
        "data_count": len(data_list),
        "dimensions": dimensions,
        "usage": response.get("usage"),
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class EmbeddingServices:
    """What :func:`execute_embeddings` serves a request with."""

    #: The embedding adapters by the names a request may use (canonical and aliases).
    embedding_adapters: Mapping[str, Any]
    #: The router, read only for the access gates it records (``embedding_routes``).
    router: Any
    visibility: Any
    log_store: Any
    completions_logger: Any
    op_store: Any
    #: Read only for the ``log_synthetic_probes`` toggle; None reads as off.
    runtime_settings: Any
    #: Full application services container when available (for ``live_routing_table``).
    app_services: Any | None = None


#: Reads the body once ``verify_api_key`` has run; see ``create_embeddings``.
_embeddings_body = json_body_after(verify_api_key, EmbeddingRequest)


@router.post(
    "/v1/embeddings",
    response_model=EmbeddingResponse,
    responses={
        400: {"model": ErrorResponse, "description": "Bad Request"},
        404: {"model": ErrorResponse, "description": "Model Not Found"},
        500: {"model": ErrorResponse, "description": "Server Error"},
    },
    # The body is read by a dependency, once the caller is authenticated (see
    # the ``request`` parameter); described here so the API schema shows it.
    openapi_extra=json_body_schema(EmbeddingRequest),
)
@estimated_as("embeddings")
async def create_embeddings(
    http_request: Request,
    authorization: str | None = Header(None),
    user_ctx: dict = Depends(verify_api_key),
    embedding_adapters: dict[str, Any] = Depends(get_embedding_adapters),
    router_exec=Depends(get_router),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    log_store=Depends(get_log_store),
    completions_logger=Depends(get_completions_logger),
    op_store=Depends(get_operational_store),
    runtime_settings=Depends(get_runtime_settings),
    _concurrency_slot=Depends(enforce_user_concurrency),
    # Not a declared body: FastAPI would read and decode that before any
    # dependency runs, so an anonymous caller could make the server decode up
    # to the body limit before its 401. Read after authentication instead, and
    # after admission, where a declared body was validated too.
    request: EmbeddingRequest = Depends(_embeddings_body),
) -> dict[str, Any]:
    """Create embeddings for the given input text(s).

    Routes to the appropriate embedding adapter based on the requested model.
    The request is logged to the shared ``api_logs`` store (tagged
    ``request_type=embedding``) so it surfaces in the dashboards alongside
    chat/completions traffic. Served by :func:`execute_embeddings`, which the
    batch worker calls too.
    """
    # The validated model drops anything the embeddings schema does not
    # declare, so the body is read back raw for the session declaration --
    # validating it decoded and cached it, so this costs nothing and cannot
    # fail on a request that got this far. Taken, so the request keeps no copy.
    try:
        raw_body: Any = await take_json_body(http_request)
    except Exception:  # pragma: no cover - validation would have rejected it
        raw_body = None
    return await execute_embeddings(
        request,
        raw_body,
        ExecutionContext(
            user_ctx=read_only(user_ctx),
            origin=client_origin(http_request, authorization=authorization),
            admission=admission_from(_concurrency_slot),
            batch=None,
            timeout_probe=timeout_probe(http_request),
        ),
        EmbeddingServices(
            embedding_adapters=embedding_adapters,
            router=router_exec,
            visibility=model_visibility_resolver,
            log_store=log_store,
            completions_logger=completions_logger,
            op_store=op_store,
            runtime_settings=runtime_settings,
            app_services=getattr(getattr(http_request.app, "state", None), "services", None),
        ),
    )


async def execute_embeddings(
    request: EmbeddingRequest,
    raw_body: Any,
    ctx: ExecutionContext,
    services: EmbeddingServices,
) -> dict[str, Any]:
    """Serve one embeddings request, online or as a batch item.

    Holds the request to the model's access gate, dispatches it to the model's
    own embedding adapter (a fallback chain falls back inside the adapter),
    logs it and charges it. Raises ``HTTPException`` with the status and
    message the route answers with. ``raw_body`` is the request as sent, read
    only for a session declared in it. Interactive admission is the route's:
    this surface has no auto model, so it never retargets the load count.
    """
    user_ctx = ctx.user_ctx
    embedding_adapters = services.embedding_adapters
    router_exec = services.router
    model_visibility_resolver = services.visibility
    log_store = services.log_store
    completions_logger = services.completions_logger
    op_store = services.op_store
    runtime_settings = services.runtime_settings
    model = request.model
    request_id = f"emb_{uuid.uuid4().hex}"
    # The log row's id, for a batch attempt running this request.
    note_request_id(request_id)
    start_time = time.time()
    is_authenticated = bool(user_ctx.get("authenticated"))
    # Resolved the same way as on the chat surfaces, so a client that labels its
    # session one way does not have to label it another way here.
    declared_session = session_identity(ctx.origin.headers, raw_body)

    # Synthetic health-probe traffic is suppressed from api_logs unless the
    # ``log_synthetic_probes`` toggle opts it in — mirrors the chat-completions
    # path so probes don't pollute the dashboards. Only a trusted caller's
    # marker counts (authenticated internal/admin, never a grant; see
    # serving/utils/synthetic_probe.py) — and billing is unconditional either
    # way. A setting read failure defaults to suppression.
    is_synthetic_probe = is_trusted_probe_headers(ctx.origin.headers, user_ctx)
    log_synthetic_probes = False
    if (
        is_synthetic_probe
        and runtime_settings is not None
        and hasattr(runtime_settings, "get_bool")
    ):
        try:
            log_synthetic_probes = await runtime_settings.get_bool("log_synthetic_probes")
        except Exception:
            log_synthetic_probes = False
    suppress_synthetic_logging = is_synthetic_probe and not log_synthetic_probes

    # Per-caller identity for multi-key rotation, published before any dispatch.
    # Pinned to the specific hyi-xxx key in use (not user_id — a user may hold
    # several), or the caller's IP bucket when unauthenticated. Without it every
    # caller on this surface shared one process-wide ``_anon`` binding, so nobody
    # kept a stable upstream key.
    ip_info = ctx.origin.ip
    auth_key_hash = user_ctx.get("auth_key_hash")
    req_ctx.update(
        {
            "auth_key_hash": auth_key_hash or "_anon",
            "affinity_key": derive_affinity_key(auth_key_hash, ip_info),
            # Who the request is, as the chat and Messages surfaces publish it:
            # the outbound limiter's fair queue counts by account.
            "user_id": user_ctx.get("user_id") or "anonymous",
            "user_name": user_ctx.get("user_name"),
            # Trusted-probe verdict for downstream readers that never see
            # user_ctx: RequestLogMiddleware demotes probe request lines to
            # DEBUG from this, mirroring the chat-completions publish.
            "synthetic_probe": is_synthetic_probe,
        }
    )

    metadata: dict[str, Any] = {
        "request_type": "embedding",
        "user_agent": ctx.origin.user_agent,
        "referer": ctx.origin.referer,
        "ip": ip_info.client_ip,
        "peer_ip": ip_info.peer_ip,
        "ip_source": ip_info.source,
        "authorization": ctx.origin.authorization_header or is_authenticated,
        "authenticated": is_authenticated,
        "user_id": user_ctx.get("user_id"),
        # Agent-sandbox attribution (issue #1041); None for ordinary traffic.
        "agent_job_id": user_ctx.get("agent_job_id"),
    }
    # The key the usage is attributed to, for its owner's per-key views.
    if user_ctx.get("api_key_id") is not None:
        metadata["api_key_id"] = user_ctx["api_key_id"]
    if user_ctx.get("project_id"):
        metadata["project_id"] = user_ctx["project_id"]
    metadata.update(ledger_attribution(user_ctx, started_at=start_time))
    # Batch attribution (serving/batch/dispatch.py); nothing for other traffic.
    metadata.update(ctx.batch_log_metadata())
    if is_synthetic_probe:
        metadata["synthetic_probe"] = True
    if declared_session is not None:
        metadata["session_id"] = declared_session.session_id
        metadata["session_id_source"] = declared_session.source

    def _schedule_log(
        *,
        provider: str,
        status_code: int,
        response: dict[str, Any] | None,
        usage: dict[str, Any] | None,
        pricing: dict[str, str] | None,
        error: str | None,
        endpoint_id: str | None = None,
        served_model_id: str | None = None,
    ) -> None:
        if log_store is None or completions_logger is None or suppress_synthetic_logging:
            return
        # ``LogStore.log_request`` recovers ``api_logs.served_endpoint_id`` from
        # ``metadata["endpoint_id"]``. This surface dispatches to an adapter
        # looked up by model id rather than through FixedRouter, so no
        # ``_routing`` blob ever supplies it and the column would otherwise fall
        # through to the bare provider label ("sglang") — indistinguishable
        # across the endpoints serving the same embedding model. Left unset on
        # the pre-dispatch 404, where no endpoint was ever selected.
        log_metadata = {**metadata, "endpoint_id": endpoint_id} if endpoint_id else metadata
        completions_logger.schedule_log(
            request_id,
            {
                "request_id": request_id,
                "model_id": model,
                "served_model_id": served_model_id,
                "provider": provider,
                "prompt": request.input,
                "response": response,
                "usage": usage,
                "latency_ms": int((time.time() - start_time) * 1000),
                "status_code": status_code,
                "error": error,
                "params": {
                    "encoding_format": request.encoding_format,
                    "dimensions": request.dimensions,
                },
                "metadata": log_metadata,
                "pricing": pricing,
                "request_payload": request.model_dump(exclude_none=True),
            },
        )

    def _finalize_cancelled(*, sent: bool, config: Any) -> None:
        """Bill and log the request a cancellation cut off before it answered.

        The gateway's own deadline (504) or the client leaving (499). The
        backend goes on with what it was sent, so once the request left the
        gateway (*sent*) its input is billed by estimate, at the price of the
        backend in flight (*config*), as on the chat surface. Must not suspend,
        and never raises: the request task is being cancelled.
        """
        timed_out = False
        if ctx.timeout_probe is not None:
            with contextlib.suppress(Exception):
                timed_out = bool(ctx.timeout_probe())
        if timed_out:
            status_code, terminal_state = 504, "request_timeout"
            error = "Request cancelled: gateway request timeout exceeded"
        else:
            status_code, terminal_state = 499, "client_disconnect"
            error = "Client disconnected before the response was ready"
        metadata["terminal_state"] = terminal_state
        usage: dict[str, Any] | None = None
        price: dict[str, str] | None = None
        try:
            price = effective_pricing(config)
            if sent:
                texts = [request.input] if isinstance(request.input, str) else request.input
                tokens = estimate_texts_tokens_bounded(texts, max_chars=INLINE_ESTIMATE_MAX_CHARS)
                usage = {"prompt_tokens": tokens, "total_tokens": tokens}
                metadata["usage_estimated"] = True
                _schedule_cost_increment(
                    op_store,
                    user_ctx.get("user_id"),
                    usage,
                    price,
                    api_key_id=user_ctx.get("api_key_id"),
                )
        except Exception:
            logger.exception(f"[{request_id}] Billing a cancelled embedding request failed")
        try:
            _schedule_log(
                provider=provider,
                endpoint_id=endpoint_id,
                served_model_id=served_model_id,
                status_code=status_code,
                response=None,
                usage=usage,
                pricing=price,
                error=error,
            )
        except Exception:
            logger.exception(f"[{request_id}] Logging a cancelled embedding request failed")

    live_table = (
        getattr(services.app_services, "live_routing_table", None)
        if services.app_services is not None
        and router_exec is getattr(services.app_services, "router", None)
        else None
    )
    bound_bundle: Any | None = None
    bundle_lease: Any | None = None
    if live_table is not None:
        cand_bundle, cand_lease = live_table.acquire(model)
        if cand_bundle is not None:
            if (
                cand_bundle.model_type == "embedding"
                and cand_bundle.embedding_adapter is not None
                and embedding_adapters.get(model) is cand_bundle.embedding_adapter
                and getattr(router_exec, "embedding_routes", {}).get(model) is cand_bundle.route
            ):
                bound_bundle = cand_bundle
                bundle_lease = cand_lease
            else:
                cand_lease.release()

    def _release_lease() -> None:
        nonlocal bundle_lease
        if bundle_lease is not None:
            bundle_lease.release()
            bundle_lease = None

    effective_router_exec = bound_bundle.route_table if bound_bundle is not None else router_exec
    security_gate = (
        live_table.security_gate
        if live_table is not None
        else getattr(effective_router_exec, "dispatch_gate", None)
    )

    if bound_bundle is None and model not in embedding_adapters:
        _release_lease()
        _schedule_log(
            provider="router",
            status_code=404,
            response=None,
            usage=None,
            pricing=None,
            error=f"Embedding model '{model}' not found",
        )
        req_ctx.mark_model_not_found()
        raise HTTPException(
            404, model_not_found_detail(model, user_ctx=user_ctx, noun="Embedding model")
        )

    # The same gate every inference surface applies (serving/model_access.py):
    # the model's published state and tier declaration from the catalog.
    # Embedding models never enter the weighted route table where the chat
    # surface reads it, so the registry records their gate on the router
    # (``embedding_routes``) for this surface to enforce; without it the
    # declaration was dead config and any authenticated caller could use the
    # model. Denials answer exactly like an unknown model.
    #
    # Fail-closed: the gate is mandatory, not optional. An adapter that is
    # registered while its access-gate record is missing is a registry
    # inconsistency (dynamic registration, a partial rebuild, a future
    # refactor) — the one state this surface must never serve through, since
    # dispatching it would skip tier/visibility/grant enforcement entirely.
    # It is refused exactly like an unknown model, with an internal
    # ``embedding_access_policy_missing`` error naming the gap. The error
    # carries only the model id: the caller sees the standard 404 either way.
    embedding_routes = getattr(effective_router_exec, "embedding_routes", None)
    route = (
        bound_bundle.route
        if bound_bundle is not None
        else (embedding_routes.get(model) if embedding_routes else None)
    )
    if route is None:
        _release_lease()
        logger.error(
            "embedding_access_policy_missing: embedding adapter registered without "
            "an access-gate record; refusing the request",
            extra={"model": model},
        )
        _schedule_log(
            provider="router",
            status_code=404,
            response=None,
            usage=None,
            pricing=None,
            error=f"Embedding model '{model}' not found",
        )
        req_ctx.mark_model_not_found()
        raise HTTPException(
            404, model_not_found_detail(model, user_ctx=user_ctx, noun="Embedding model")
        )
    try:
        effective_required_role = (
            live_table.effective_required_role_for_bundle(bound_bundle)
            if live_table is not None
            else None
        )
        denial = await model_access_denial(
            route,
            model,
            user_ctx,
            visibility_resolver=model_visibility_resolver,
            effective_required_role=effective_required_role,
        )
    except BaseException:
        _release_lease()
        raise
    if denial is not None:
        _release_lease()
        if denial is ModelAccessDenial.ROLE:
            logger.info(
                "Insufficient role for embedding model",
                extra={
                    "model": model,
                    "user_id": user_ctx.get("user_id"),
                    "role": user_ctx.get("role", "free"),
                },
            )
        if denial is not ModelAccessDenial.UNPUBLISHED:
            _schedule_log(
                provider="router",
                status_code=404,
                response=None,
                usage=None,
                pricing=None,
                error=f"Embedding model '{model}' not found",
            )
        req_ctx.mark_model_not_found()
        raise HTTPException(
            404,
            model_not_found_detail(model, user_ctx=user_ctx, noun="Embedding model"),
        )

    adapter = (
        bound_bundle.embedding_adapter if bound_bundle is not None else embedding_adapters[model]
    )
    if ctx.batch is not None:
        adapter = batch_embedding_adapter(adapter, model, effective_router_exec)
        if adapter is None:
            _release_lease()
            raise HTTPException(400, batch_route_refusal(model))
    try:
        require_embedding_pricing(adapter)
    except BaseException:
        _release_lease()
        raise
    adapter_config = getattr(adapter, "config", None)
    provider = getattr(adapter_config, "provider", None) or "unknown"
    endpoint_id = endpoint_id_for_config(adapter_config)
    pricing = effective_pricing(adapter_config)
    # The model behind an alias, for the log rows from here on.
    served_model_id = route_canonical_model_id(route, model)

    params: dict[str, Any] = {}
    if request.encoding_format is not None:
        params["encoding_format"] = request.encoding_format
    if request.dimensions is not None:
        params["dimensions"] = request.dimensions

    dispatch = DispatchRecord()
    try:
        try:
            caller_role_for_gate = (user_ctx or {}).get("role") or "free"
            model_role_exempt = bool(is_model_reserved_for(served_model_id, user_ctx))
            gate_ctx: Any = contextlib.nullcontext()
            if security_gate is not None:
                security_gate.check_model_entry(served_model_id)
                if not isinstance(adapter, FallbackEmbeddingAdapter):
                    security_gate.check_attempt(
                        model_id=served_model_id,
                        endpoint_id=endpoint_id or "",
                        adapter=adapter,
                        caller_role=caller_role_for_gate,
                        model_role_exempt=model_role_exempt,
                    )
                    gate_ctx = req_ctx.push(
                        **{
                            req_ctx.UPSTREAM_SEND_VALIDATOR: lambda a, k=None: (
                                security_gate.check_attempt(
                                    model_id=served_model_id,
                                    endpoint_id=endpoint_id or "",
                                    adapter=a,
                                    caller_role=caller_role_for_gate,
                                    model_role_exempt=model_role_exempt,
                                    selected_api_key=k,
                                )
                            )
                        }
                    )
                else:
                    gate_ctx = req_ctx.push(
                        **{
                            req_ctx.UPSTREAM_SEND_VALIDATOR: lambda a, k=None: (
                                security_gate.check_attempt(
                                    model_id=served_model_id,
                                    endpoint_id=endpoint_id_for_config(getattr(a, "config", None))
                                    or "",
                                    adapter=a,
                                    caller_role=caller_role_for_gate,
                                    model_role_exempt=model_role_exempt,
                                    selected_api_key=k,
                                )
                            )
                        }
                    )
            with req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_RECORD: dispatch}), gate_ctx:
                if isinstance(adapter, FallbackEmbeddingAdapter):
                    response = await adapter.embeddings(
                        request.input,
                        caller_role=caller_role_for_gate,
                        model_role_exempt=model_role_exempt,
                        **params,
                    )
                else:
                    response = await adapter.embeddings(request.input, **params)
        finally:
            # Attribute the log row and cost increment to the backend whose
            # answer the request got. For a fallback chain
            # (FallbackEmbeddingAdapter) that is the backend that served it --
            # the staging canary rather than the primary when the primary is
            # down -- or, on failure, the backend whose error ended the walk or
            # that a cancellation cut off, which need not be the primary. Plain single-route adapters expose
            # no ``serving_config``, so this is a no-op for them.
            serving_cfg = getattr(adapter, "serving_config", None)
            if serving_cfg is not None:
                provider = getattr(serving_cfg, "provider", None) or provider
                endpoint_id = endpoint_id_for_config(serving_cfg) or endpoint_id
        if serving_cfg is not None:
            pricing = effective_pricing(serving_cfg)
        # An upstream's own accounting is not the caller's (an upstream
        # gateway's quota, OpenRouter's cost), and need not fit the schema
        # validated below: dropped before it. The gateway's own is added once
        # the request is charged.
        if isinstance(response, dict) and isinstance(response.get("usage"), dict):
            response = {**response, "usage": without_billing(response["usage"])}
        # Validate against the response schema *before* recording any success
        # side effects. ``response_model=EmbeddingResponse`` is only enforced
        # after the handler returns, so a malformed (but non-raising) upstream
        # response would otherwise be logged as a billable 200 and increment
        # the quota even though the client receives a 500.
        try:
            validated = EmbeddingResponse.model_validate(response)
        except ValidationError as exc:
            logger.error(f"Malformed embedding response for model={model}: {exc}")
            _schedule_log(
                provider=provider,
                endpoint_id=endpoint_id,
                served_model_id=served_model_id,
                status_code=500,
                response=None,
                usage=None,
                pricing=None,
                # The class name in front keeps the text out of the user's
                # log view (``user_safe_error_for_log``).
                error=format_exception_for_db(exc),
            )
            raise HTTPException(500, "Embedding service error") from exc

        # Use the *validated* usage (type-coerced ints) rather than the raw
        # upstream dict: an OpenAI-compatible server may report coercible
        # values like ``"prompt_tokens": "5"`` that Pydantic accepts but that
        # would fail the integer-column bind in the background log insert while
        # the quota increment still succeeds — leaving a billed request missing
        # from the dashboards.
        usage = validated.usage.model_dump()
        _schedule_log(
            provider=provider,
            endpoint_id=endpoint_id,
            served_model_id=served_model_id,
            status_code=200,
            response=_response_summary(response, model),
            usage=usage,
            pricing=pricing,
            error=None,
        )
        # Bump the daily quota cost counter for paid embedding models. This is
        # intentionally NOT gated on ``is_synthetic_probe``: the ``x-probe``
        # header is caller-controlled, so exempting it from billing would let
        # any authenticated client bypass quota by setting it. The probe flag
        # affects log suppression only — never cost/quota.
        # What the caller had spent before this charge, for the usage the
        # client is told: taken first, since the charge goes into the spend
        # ledger this reads.
        billing_check = spent_now(spend_check_of(user_ctx))
        charged = _schedule_cost_increment(
            op_store, user_ctx.get("user_id"), usage, pricing, api_key_id=user_ctx.get("api_key_id")
        )
        # What this request is charged, for a batch attempt watching it. The
        # increment above is native; the observer contract is USD, so report the
        # USD equivalent of that same charge through the accounting policy.
        # Unknown pricing stays unknown (None), and a zero charge stays zero.
        observe_billing(
            cost_usd=(get_accounting_policy().usd_value(charged) if charged is not None else None),
            usage=usage,
            request_id=request_id,
        )
        # The client's usage states what the request was charged and the
        # caller's quota after it (serving.servers.usage_billing).
        return {
            **response,
            "usage": with_billing(response["usage"], cost=charged, check=billing_check),
        }
    except asyncio.CancelledError:
        # A batch attempt cut off at its deadline is settled by the batch worker.
        if ctx.batch is None:
            _finalize_cancelled(
                sent=dispatch.sent,
                config=serving_cfg if serving_cfg is not None else adapter_config,
            )
        raise
    except HTTPException:
        raise
    except UpstreamModelQueued as exc:
        # The model's on-demand deployment is waiting for capacity. The caller
        # gets the 503 and the deployment's own message; the log row keeps the
        # type name, which the failed-request alerts leave out, as does the tag.
        logger.info(f"Embedding model {model} is queued for capacity upstream")
        req_ctx.publish_upstream_provider(provider)
        req_ctx.mark_model_queued()
        _schedule_log(
            provider=provider,
            endpoint_id=endpoint_id,
            served_model_id=served_model_id,
            status_code=exc.status,
            response=None,
            usage=None,
            pricing=None,
            error=format_exception_for_db(exc),
        )
        message = user_safe_upstream_error(getattr(exc, "error_body", None))
        raise HTTPException(exc.status, message or "Embedding service error") from exc
    except aiohttp.ClientResponseError as exc:
        if rejects_the_input(exc):
            # The caller's own input, answered with the upstream's reason below.
            logger.info(f"Embedding request refused for model={model}: {exc.status} {exc.message}")
        else:
            logger.error(f"Embedding request failed for model={model}: {exc.status} {exc.message}")
        # Publish the upstream attribution, not just log it as a value: the DB row
        # is handed ``provider`` below, but RequestLogMiddleware and the
        # in-process alert rules can only read it from req_ctx. This endpoint
        # relays the upstream status verbatim, so without attribution an upstream
        # 401 — the gateway's own key refused by the embedding backend — arrives
        # at both consumers as a bare 401 and is filed as routine client auth
        # churn: logged at DEBUG and excluded from the failed-request rate. The
        # local embedding proxy shares its API key with the chat proxies, so this
        # is the same credential outage the chat path now alerts on.
        req_ctx.publish_upstream_provider(provider)
        _schedule_log(
            provider=provider,
            endpoint_id=endpoint_id,
            served_model_id=served_model_id,
            status_code=exc.status,
            response=None,
            usage=None,
            pricing=None,
            # The upstream's answer with its body, cut to the stored bound: the
            # reason it gave, not only its status line.
            error=format_exception_for_db(exc),
        )
        # A rejection of the request's input (``rejects_the_input``: a 400 or
        # 422, for an input too long or empty, say) is answered with the
        # upstream's status and its own reason, scrubbed as a chat error is, so
        # the caller can see what to fix. Any other status keeps the generic
        # message, as before: it can be about the route rather than the request
        # (a 401 refuses the gateway's own key), and a 5xx body is often a
        # proxy's error page.
        detail = (
            scrub_error_for_user(exc, None, exc.status)
            if rejects_the_input(exc)
            else "Embedding service error"
        )
        raise HTTPException(exc.status, detail) from exc
    except (AllCircuitsOpenError, TargetUnavailableError) as exc:
        logger.warning(f"Embedding request unavailable for model={model}: {exc}")
        _schedule_log(
            provider=provider,
            endpoint_id=endpoint_id,
            served_model_id=served_model_id,
            status_code=503,
            response=None,
            usage=None,
            pricing=None,
            error=format_exception_for_db(exc),
        )
        raise HTTPException(503, "Embedding service unavailable") from exc
    except KeyPoolExhausted as exc:
        # Every key the adapter could use is muted or reserved above this
        # caller's tier — raised before anything was sent, a local
        # precondition rather than a broken embedding backend. Answer 429 so
        # clients back off for the mute window and the burst stays out of the
        # failed-request rule, instead of filing it as a 500 outage
        # (issue #1440; the anthropic surface maps the same condition to 429).
        # A pool holding no key at all is another matter: no wait fixes it, so
        # the model is unavailable (503) until its route holds a key again.
        no_key = isinstance(exc, KeyPoolEmpty)
        key_pool_status = 503 if no_key else 429
        if no_key:
            logger.warning(f"Embedding request refused for model={model}: no API key configured")
        else:
            logger.warning(f"Embedding request rate-limited for model={model}: key pool exhausted")
        req_ctx.publish_upstream_provider(provider)
        _schedule_log(
            provider=provider,
            endpoint_id=endpoint_id,
            served_model_id=served_model_id,
            status_code=key_pool_status,
            response=None,
            usage=None,
            pricing=None,
            error=format_exception_for_db(exc),
        )
        raise HTTPException(key_pool_status, "Embedding service error") from exc
    except Exception as exc:
        logger.error(f"Embedding request failed for model={model}: {exc}")
        # Reached only after dispatch, so an upstream is always attributable here
        # too. The resulting 500 already counts as a failure, but the label is
        # what names the offending backend in the alert's provider breakdown.
        req_ctx.publish_upstream_provider(provider)
        _schedule_log(
            provider=provider,
            endpoint_id=endpoint_id,
            served_model_id=served_model_id,
            status_code=500,
            response=None,
            usage=None,
            pricing=None,
            error=format_exception_for_db(exc),
        )
        raise HTTPException(500, "Embedding service error") from exc
    finally:
        _release_lease()
