"""The completions endpoints beside chat: OpenAI's ``/v1/completions`` and the ``/completion`` alias.

Both are served by the chat execution (``completions.execute_chat``) under
their own concurrency dependency, with the runtime settings the chat route
uses.

* ``/v1/completions`` is OpenAI's text completions: its prompt goes to the
  engine untemplated and the answer comes back in the completions shape
  (``serving.protocols.text_completions``).
* ``/completion`` takes a chat body and answers in the chat route's shape. An
  experiment copies it as the ``completions`` surface
  (``serving.experiments.edge``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from serving.config.runtime_settings import RuntimeSettings, get_runtime_settings
from serving.experiments.edge import capture_for
from serving.protocols.text_completions import TextCompletionRequestError, chat_request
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
    ChatOptions,
    ChatServices,
    ChatStream,
    release_unstarted_chat_streams,
    serve_chat_http,
    unreadable_body_detail,
)

router = APIRouter()


@dataclass(frozen=True, slots=True)
class _CompatContext:
    authorization: str | None
    user_ctx: dict[str, Any]
    services: ChatServices
    runtime_settings: RuntimeSettings | None
    concurrency_slot: Any
    streams: list[ChatStream]


async def _compat_context(
    request: Request,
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
    concurrency_slot=Depends(enforce_user_concurrency),
    streams: list[ChatStream] = Depends(release_unstarted_chat_streams, scope="request"),
) -> _CompatContext:
    return _CompatContext(
        authorization=authorization,
        user_ctx=user_ctx,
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
        concurrency_slot=concurrency_slot,
        streams=streams,
    )


async def _serve_compat_request(
    request: Request,
    http_response: Response,
    ctx: _CompatContext,
    *,
    text: bool = False,
) -> Any:
    """Decode the JSON body and serve it through the chat execution.

    With *text*, the body is a text completion's, served as the chat body it
    maps to (``serving.protocols.text_completions.chat_request``).
    """
    try:
        body = await take_json_body(request)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, unreadable_body_detail(e)) from e
    options = None
    if text:
        try:
            body, completion = chat_request(body)
        except TextCompletionRequestError as e:
            raise HTTPException(400, e.message) from None
        options = ChatOptions.text(ctx.runtime_settings, completion)
    serving = serve_chat_http(
        body,
        request,
        http_response,
        authorization=ctx.authorization,
        user_ctx=ctx.user_ctx,
        concurrency_slot=ctx.concurrency_slot,
        streams=ctx.streams,
        services=ctx.services,
        runtime_settings=ctx.runtime_settings,
        options=options,
    )
    # As in chat_completions: the call holds the body, and this frame does not.
    del body
    return await serving


@router.post("/completion")
@estimated_as("chat")
async def single_completion(
    request: Request,
    http_response: Response,
    ctx: _CompatContext = Depends(_compat_context),
    _experiment: None = Depends(capture_for("completions"), scope="request"),
):
    """Compatibility alias for single-shot completion requests.

    Served as /v1/chat/completions serves the provided payload.
    """
    return await _serve_compat_request(request, http_response, ctx)


@router.post("/v1/completions")
@estimated_as("completions")
async def text_completions(
    request: Request,
    http_response: Response,
    ctx: _CompatContext = Depends(_compat_context),
):
    """Serve OpenAI's text completions: the prompt reaches the engine unchanged, untemplated.

    Served by the routes that serve it, vLLM and SGLang engines, and refused
    for a model with none (``serving.protocols.text_completions``). Not copied
    by experiments, whose shadows run chat.
    """
    return await _serve_compat_request(request, http_response, ctx, text=True)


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
