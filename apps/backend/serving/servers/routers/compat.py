"""Compatibility wrappers for legacy completion endpoints.

Both are served by the chat execution (``completions.execute_chat``) under
their own concurrency dependency, with the runtime settings the chat route
uses, and answered in the chat route's shape. An experiment copies them as the
``completions`` surface (``serving.experiments.edge``).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from serving.config.runtime_settings import RuntimeSettings, get_runtime_settings
from serving.experiments.edge import capture_for
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import enforce_user_concurrency, estimated_as
from serving.servers.deps import (
    get_completions_logger,
    get_cost_tracker,
    get_log_store,
    get_model_router_registry,
    get_model_visibility_resolver,
    get_pricing_lookup,
    get_router,
)
from serving.servers.request_body import take_json_body

from .completions import (
    ChatServices,
    ChatStream,
    release_unstarted_chat_streams,
    serve_chat_http,
    unreadable_body_detail,
)

router = APIRouter()


@router.post("/completion")
@estimated_as("chat")
async def single_completion(
    request: Request,
    http_response: Response,
    authorization: str | None = Header(None),
    user_ctx: dict = Depends(verify_api_key),
    router_exec=Depends(get_router),
    log_store=Depends(get_log_store),
    model_router_registry=Depends(get_model_router_registry),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    runtime_settings: RuntimeSettings | None = Depends(get_runtime_settings),
    completions_logger=Depends(get_completions_logger),
    pricing_lookup=Depends(get_pricing_lookup),
    cost_tracker=Depends(get_cost_tracker),
    _concurrency_slot=Depends(enforce_user_concurrency),
    _streams: list[ChatStream] = Depends(release_unstarted_chat_streams, scope="request"),
    _experiment: None = Depends(capture_for("completions"), scope="request"),
):
    """Compatibility alias for single-shot completion requests.

    Served as /v1/chat/completions serves the provided payload.
    """
    try:
        body = await take_json_body(request)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, unreadable_body_detail(e)) from e
    serving = serve_chat_http(
        body,
        request,
        http_response,
        authorization=authorization,
        user_ctx=user_ctx,
        concurrency_slot=_concurrency_slot,
        streams=_streams,
        services=_chat_services(
            request,
            router_exec,
            log_store,
            model_router_registry,
            model_visibility_resolver,
            completions_logger,
            pricing_lookup,
            cost_tracker,
        ),
        runtime_settings=runtime_settings,
    )
    # As in chat_completions: the call holds the body, and this frame does not.
    del body
    return await serving


@router.post("/v1/completions")
@estimated_as("chat")
async def legacy_completions(
    request: Request,
    http_response: Response,
    authorization: str | None = Header(None),
    user_ctx: dict = Depends(verify_api_key),
    router_exec=Depends(get_router),
    log_store=Depends(get_log_store),
    model_router_registry=Depends(get_model_router_registry),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    runtime_settings: RuntimeSettings | None = Depends(get_runtime_settings),
    completions_logger=Depends(get_completions_logger),
    pricing_lookup=Depends(get_pricing_lookup),
    cost_tracker=Depends(get_cost_tracker),
    _concurrency_slot=Depends(enforce_user_concurrency),
    _streams: list[ChatStream] = Depends(release_unstarted_chat_streams, scope="request"),
    _experiment: None = Depends(capture_for("completions", legacy_prompt=True), scope="request"),
):
    """OpenAI-style legacy completions endpoint: convert to chat format."""
    # A client's malformed body is a 400 here as on /completion, not a 500.
    try:
        body = await take_json_body(request)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, unreadable_body_detail(e)) from e
    if not isinstance(body, dict):
        raise HTTPException(400, "Request body must be a JSON object")
    serving = serve_chat_http(
        legacy_prompt_to_chat(body),
        request,
        http_response,
        authorization=authorization,
        user_ctx=user_ctx,
        concurrency_slot=_concurrency_slot,
        streams=_streams,
        services=_chat_services(
            request,
            router_exec,
            log_store,
            model_router_registry,
            model_visibility_resolver,
            completions_logger,
            pricing_lookup,
            cost_tracker,
        ),
        runtime_settings=runtime_settings,
    )
    # As in chat_completions: the call holds the body, and this frame does not.
    del body
    return await serving


def legacy_prompt_to_chat(body: dict[str, Any]) -> dict[str, Any]:
    """Rewrite a ``/v1/completions`` body, in place, as the chat request it is served as.

    Its ``prompt`` (an empty one when missing) becomes the one user message.
    An experiment's shadow of such a request rewrites its own copy of the body
    the same way (``serving.experiments.shadow``).

    Returns:
        *body*.
    """
    prompt = body.get("prompt", "")
    body["messages"] = [{"role": "user", "content": prompt}]
    body.pop("prompt", None)
    return body


def _chat_services(
    request: Request,
    router_exec,
    log_store,
    model_router_registry,
    model_visibility_resolver,
    completions_logger,
    pricing_lookup,
    cost_tracker,
) -> ChatServices:
    return ChatServices(
        router=router_exec,
        model_router_registry=model_router_registry,
        visibility=model_visibility_resolver,
        log_store=log_store,
        completions_logger=completions_logger,
        pricing_lookup=pricing_lookup,
        cost_tracker=cost_tracker,
        app_services=getattr(request.app.state, "services", None),
    )
