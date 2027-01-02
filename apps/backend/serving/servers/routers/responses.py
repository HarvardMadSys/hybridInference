"""OpenAI Responses API northbound router (``/v1/responses``).

The Responses API is a re-shaping of Chat Completions. Rather than duplicate
routing, fallback, cost accounting, DB logging and metrics, this router
translates a Responses request into a Chat Completions request and **delegates
to the chat execution** (:func:`~serving.servers.routers.completions.execute_chat`,
called once, under the same execution context and admission), then translates
the result back into a Responses object. Field translation lives in
``serving.protocols.responses_translator``; this router owns:

  - auth, concurrency (shared dependencies)
  - request/response envelope translation + dispatch
  - streaming SSE re-framing (chat chunks → Responses events)
  - statefulness: ``store`` / ``previous_response_id`` / ``GET`` / ``DELETE``

Errors use the same ``{"error": {...}}`` envelope as Chat Completions, so the
global HTTP exception handler formats them correctly with no special-casing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from serving.experiments.edge import capture_for
from serving.experiments.filters import requested_stream
from serving.observability import detached_tasks
from serving.protocols.reasoning import InvalidReasoning, parse_reasoning
from serving.protocols.request_limits import responses_limit_problem
from serving.protocols.responses_translator import (
    ResponsesStreamTranslator,
    assistant_message_from_chat,
    chat_response_to_responses,
    echo_problem,
    file_input_problem,
    file_reference_problem,
    new_response_id,
    now_ts,
    request_echo,
    responses_input_to_messages,
    responses_request_to_chat_params,
    turn_messages,
    written_messages,
)
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import enforce_user_concurrency, estimated_as
from serving.servers.deps import (
    get_completions_logger,
    get_cost_tracker,
    get_log_store,
    get_model_router_registry,
    get_model_visibility_resolver,
    get_pricing_lookup,
    get_response_store,
    get_router,
)
from serving.servers.middleware.body_limit import configured_max_body_bytes
from serving.servers.request_body import take_json_body
from serving.servers.routers.completions import (
    ChatOptions,
    ChatResponse,
    ChatServices,
    ChatStream,
    execute_chat,
    release_unstarted_chat_streams,
)
from serving.servers.routers.routing_refusal import RoutingRefusal
from serving.servers.streaming_response import ClosingStreamingResponse, close_body
from serving.servers.surface_http import (
    ClientDisconnectedError,
    await_while_connected,
    client_origin,
    timeout_probe,
)
from serving.storage.responses_store import decode_conversation
from serving.surfaces.context import ExecutionContext, admission_from, read_only
from serving.utils.errors import echoed_value
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

logger = get_logger(__name__)

#: How many dropped hosted-tool types one warning names; it counts the rest.
_LOGGED_DROPPED_TOOL_TYPES = 8

router = APIRouter()

# `no-transform` stops intermediary CDNs (e.g. Cloudflare) from buffering the
# stream to compress it, which collapses TTFT; `X-Accel-Buffering: no` asks a
# proxy not to buffer at all. The latter is an nginx-originated header name,
# kept because several proxies honour it — nothing in this deployment reads it
# now that no nginx sits in front, but it costs nothing and travels with the
# response wherever it is redeployed.
_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

# Background persistence tasks for streaming responses (fire-and-forget); held
# so they aren't garbage-collected mid-flight.
_background_tasks: set[asyncio.Task[Any]] = set()


def _schedule(coro: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    # Counted until saved, so a process is not finished while it saves.
    detached_tasks.track(task, name="responses_save")
    return task


#: Dropped from what the chat execution sees. The Responses surface never
#: exposes reasoning text, but ``reasoning_content`` must survive into the
#: persisted assistant turn for ``previous_response_id`` chaining (some
#: providers require the reasoning history echoed back). A strict-mode header on
#: the inbound request would otherwise make chat strip reasoning before the
#: translator can capture it. Every entry, in any case, is removed.
_REASONING_PASSTHROUGH_HEADER = "x-reasoning-passthrough"


@dataclass(frozen=True, slots=True, kw_only=True)
class ResponsesServices:
    """What :func:`execute_responses` serves a request with."""

    chat: ChatServices
    #: Where responses are kept for GET and ``previous_response_id``; None
    #: stores nothing (and a batch item never has one).
    response_store: Any


@dataclass(frozen=True, slots=True)
class ResponsesResult:
    """A served non-streaming request: the Responses object."""

    body: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ResponsesStream:
    """A streaming request: Responses SSE events, re-framed from the chat stream.

    ``chat_stream`` is not yet primed when :func:`execute_responses` returns;
    :func:`render_responses_http` primes it before starting the HTTP response
    so uncommitted upstream failures surface with their real HTTP status and a
    client disconnect during priming cancels the upstream stream immediately.
    Terminal events are emitted only once the response is stored; an
    interrupted stream is stored as ``incomplete``.
    """

    events: AsyncIterator[bytes]
    #: The unprimed chat stream the events re-frame (None if chat answered unary).
    chat_stream: ChatStream | None = None


async def _load_prior_messages(
    response_store: Any,
    previous_response_id: str,
    user_id: str | None,
    *,
    store: bool,
) -> list[dict[str, Any]]:
    """Return the stored cumulative conversation for ``previous_response_id``.

    The store matches the owner and reports the stored JSON text's size with
    the row, so a conversation too large to store another turn of (when
    *store*) is refused before it is decoded.

    Raises 404 (Responses/OpenAI error envelope) when statefulness is
    unavailable, the prior response is unknown, or it belongs to another user;
    400 for an oversized conversation (:func:`_refuse_an_oversized_stored_conversation`).
    """
    # Quoted as a literal: the id may hold what a JSON answer cannot encode.
    missing = f"Previous response {echoed_value(previous_response_id)} not found"
    if response_store is None or user_id is None:
        raise HTTPException(404, missing)
    found = await response_store.get_conversation(previous_response_id, user_id=user_id)
    if found is None:
        raise HTTPException(404, missing)
    stored, size = found
    if store:
        _refuse_an_oversized_stored_conversation(previous_response_id, size)
    return decode_conversation(stored)


def _refuse_an_oversized_stored_conversation(previous_response_id: str, size: int) -> None:
    """Refuse to store another turn of a conversation already larger than a request body may be.

    Every stored turn holds the whole conversation so far, so a chain kept
    growing would cost the store its size again on each turn. The limit is the
    request body limit (``REQUEST_MAX_BODY_MB``): what a client could send as
    the history itself. Checked before the model is called, so nothing is
    served or billed. Continuing with ``store`` set to false is not refused:
    nothing is kept.

    Raises:
        HTTPException: 400, saying what to do instead.
    """
    limit = configured_max_body_bytes()
    if size <= limit:
        return
    raise HTTPException(
        400,
        f"The conversation stored for previous response '{previous_response_id}' is "
        f"{size} bytes, more than the {limit} bytes a stored conversation may hold. "
        "Start a new conversation, or continue this one with 'store' set to false.",
    )


@router.post("/v1/responses", response_model=None)
@estimated_as("responses")
async def create_response(
    request: Request,
    http_response: Response,
    authorization: str | None = Header(None),
    user_ctx: dict = Depends(verify_api_key),
    router_exec=Depends(get_router),
    log_store=Depends(get_log_store),
    model_router_registry=Depends(get_model_router_registry),
    model_visibility_resolver=Depends(get_model_visibility_resolver),
    completions_logger=Depends(get_completions_logger),
    pricing_lookup=Depends(get_pricing_lookup),
    cost_tracker=Depends(get_cost_tracker),
    response_store=Depends(get_response_store),
    _concurrency_slot=Depends(enforce_user_concurrency),
    _streams: list[ChatStream] = Depends(release_unstarted_chat_streams, scope="request"),
    _experiment: None = Depends(capture_for("responses"), scope="request"),
):
    """Handle an OpenAI Responses API create request (stream or non-stream).

    An experiment takes its copy of the request before this runs, once it is
    admitted (``serving.experiments.edge``).
    """
    try:
        body = await take_json_body(request)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, "Invalid JSON in request body") from exc
    executing = execute_responses(
        body,
        ExecutionContext(
            user_ctx=read_only(user_ctx),
            origin=client_origin(request, authorization=authorization),
            # This route's own slot and tracker: the chat execution it delegates
            # to retargets the same tracker and takes no slot of its own.
            admission=admission_from(_concurrency_slot),
            batch=None,
            timeout_probe=timeout_probe(request),
        ),
        ResponsesServices(
            chat=ChatServices(
                router=router_exec,
                model_router_registry=model_router_registry,
                visibility=model_visibility_resolver,
                log_store=log_store,
                completions_logger=completions_logger,
                pricing_lookup=pricing_lookup,
                cost_tracker=cost_tracker,
                app_services=getattr(request.app.state, "services", None),
            ),
            response_store=response_store,
        ),
    )
    # The body is the call's now, and the call lets it go once it has built
    # what it serves the request from: this frame keeps none of it while the
    # answer is awaited, which an upstream can take minutes to start.
    del body
    try:
        result = await await_while_connected(request, executing)
    except ClientDisconnectedError:
        return Response(status_code=499)
    return await render_responses_http(result, request, streams=_streams)


async def render_responses_http(
    result: ResponsesResult | ResponsesStream,
    request: Request,
    *,
    streams: list[ChatStream],
    headers: Mapping[str, str] = _SSE_HEADERS,
) -> Response:
    """Return the HTTP response for *result*, priming any stream while watching disconnect."""
    if isinstance(result, ResponsesStream):
        if result.chat_stream is not None:
            # Registered before priming so an uncommitted HTTPException still
            # releases any started stream at the end of the request.
            try:
                streams.append(result.chat_stream)
            except BaseException:
                await close_body(result.events, quiet=True)
                await result.chat_stream.aclose()
                raise
            try:
                await await_while_connected(request, result.chat_stream.prime())
            except ClientDisconnectedError:
                await close_body(result.events, quiet=True)
                await result.chat_stream.aclose()
                return Response(status_code=499)
        return ClosingStreamingResponse(
            result.events, media_type="text/event-stream", headers=dict(headers)
        )
    return JSONResponse(content=result.body)


async def execute_responses(
    body: Any, ctx: ExecutionContext, services: ResponsesServices
) -> ResponsesResult | ResponsesStream:
    """Serve one Responses request, online or as a batch item.

    Validates and translates it, then delegates once to the chat execution with
    ``ChatOptions.delegated(intent)`` -- answered as requested, never force-streamed
    -- under this request's own context: its admission (so the chat retarget
    moves this request's count, and no second slot is taken), and its origin
    without ``X-Reasoning-Passthrough``. Routing, billing, logging and the
    routing observation all happen there, once. Raises ``HTTPException`` with
    the status the route answers with.
    """
    if not isinstance(body, dict):
        raise HTTPException(400, "Request body must be a JSON object")
    response_store = services.response_store

    model = body.get("model")
    if not model:
        raise HTTPException(400, "Missing required parameter: 'model'")
    if "input" not in body and "previous_response_id" not in body:
        raise HTTPException(400, "Missing required parameter: 'input'")
    # Element counts before translation walks the input (serving/protocols/request_limits.py).
    limit_problem = responses_limit_problem(body)
    if limit_problem is not None:
        raise HTTPException(400, limit_problem)
    # What the answer echoes of the request is held while it is served, so the
    # fields only it reads are held to what the API defines for them.
    echo_refusal = echo_problem(body)
    if echo_refusal is not None:
        raise HTTPException(400, echo_refusal)
    # Refuse files before translation drops them, including in already queued items.
    file_problem = file_reference_problem(body.get("input"))
    if file_problem is not None:
        raise RoutingRefusal(
            400, file_problem, "invalid_request_error", "unsupported_file_reference"
        ).http_exception()
    file_problem = file_input_problem(body.get("input"))
    if file_problem is not None:
        raise RoutingRefusal(
            400, file_problem, "invalid_request_error", "unsupported_file_input"
        ).http_exception()

    try:
        intent = parse_reasoning(body, "responses")
    except InvalidReasoning as exc:
        raise RoutingRefusal(
            400, str(exc), "invalid_request_error", "invalid_reasoning"
        ).http_exception() from exc

    # Normalise the owner key so anonymous/auth-disabled callers share a stable,
    # non-None identity — never let a None user_id bypass ownership scoping.
    user_id = ctx.user_ctx.get("user_id") or "anonymous"
    previous_response_id = body.get("previous_response_id")
    if not isinstance(previous_response_id, str | None):
        raise HTTPException(400, "Invalid 'previous_response_id': expected a string")
    # store defaults to true; only an explicit ``false`` disables persistence
    # (missing or null → true). Persistence also requires a write-enabled store
    # (privacy mode disables writes), so the echoed value reflects whether the
    # response is actually stored.
    store = (
        body.get("store") is not False
        and response_store is not None
        and getattr(response_store, "persist_enabled", True)
    )
    prior_messages: list[dict[str, Any]] = []
    if previous_response_id:
        prior_messages = await _load_prior_messages(
            response_store, previous_response_id, user_id, store=store
        )

    instructions = body.get("instructions")
    # Conversation messages (no system/instructions message — that is per-turn
    # and prepended below, matching the Responses API instructions semantics).
    input_messages = responses_input_to_messages(body.get("input"))
    params, dropped_tools = responses_request_to_chat_params(body)
    if dropped_tools:
        # Each is a short name (_dropped_tool_name), and the line names a few: a
        # request may send any number of hosted tools. Not a warning: some clients
        # send the same hosted tools with every request.
        names = sorted(set(dropped_tools))
        unnamed = len(names) - _LOGGED_DROPPED_TOOL_TYPES
        logger.info(
            "Dropped unsupported hosted tool types for Responses request: %s%s",
            names[:_LOGGED_DROPPED_TOOL_TYPES],
            f" and {unnamed} more" if unnamed > 0 else "",
        )

    # The instructions lead, then the conversation, with every system-role
    # message (top-level `instructions`, a "developer" item folded to system
    # within `input`, or a stray one resent mid-transcript by clients that
    # don't use previous_response_id) collapsed into one leading system
    # message: some backends (e.g. sglang) reject a request with more than
    # one, or one not in position 0. Where that joins their text into a new
    # string, what the answer echoes and what a stored turn keeps hold their
    # places in it, not copies of their own (turn_messages).
    turn = turn_messages(instructions, prior_messages + input_messages)
    # What the answer echoes of the request is held while it is served.
    echo = request_echo(body, shared_instructions=turn.instructions)
    # The conversation is held only to store the turn, once it is answered.
    conversation = turn.conversation if store else []

    chat_body: dict[str, Any] = {"model": model, "messages": turn.chat, **params}
    # Neither is a chat parameter, but the chat execution reads both to resolve
    # the session the client declared (serving/utils/session_identity.py) --
    # Codex uses ``client_metadata``, other clients ``metadata``. Translation
    # replaces the body chat sees, so without carrying them over a Responses
    # client's declaration would be dropped here and its requests would log
    # unlabelled. The chat request schema ignores extra fields, so nothing
    # else reads them and nothing reaches a provider.
    for field in ("metadata", "client_metadata"):
        if isinstance(body.get(field), dict):
            chat_body[field] = body[field]

    # Chat validates and logs the translated request (it is the body it is
    # given), and keeps reasoning_content available for persisted chaining
    # regardless of any strict-reasoning header on the inbound request.
    chat_ctx = replace(ctx, origin=ctx.origin.without(_REASONING_PASSTHROUGH_HEADER))

    is_stream = requested_stream(body.get("stream"))
    response_id = new_response_id()
    created_at = now_ts()

    # Never force-streamed: a non-streaming request gets a plain answer. Served
    # from here with nothing of the body but what the answer echoes, the
    # conversation a stored turn keeps and the chat request it became, which
    # chat lets go of once it has built what it serves the request from
    # (execute_chat).
    chatting = execute_chat(chat_body, chat_ctx, services.chat, ChatOptions.delegated(intent))
    del body, chat_body, turn, instructions, prior_messages, input_messages, params, dropped_tools
    outcome = await chatting

    if is_stream:
        # Pre-stream failures before ``execute_chat`` returns (model not found,
        # role gate, unsupported modality) propagate as ``HTTPException`` here;
        # ``render_responses_http`` primes ``chat_stream`` before any byte is
        # sent so an upstream refusal before the first byte does the same.
        try:
            frames = None
            chat_stream = None
            if isinstance(outcome, ChatStream):
                frames = outcome.chunks()
                chat_stream = outcome
            return ResponsesStream(
                _response_events(
                    frames,
                    response_store=response_store,
                    body=echo,
                    model=model,
                    response_id=response_id,
                    created_at=created_at,
                    previous_response_id=previous_response_id,
                    store=store,
                    convo_messages=conversation,
                    user_id=user_id,
                ),
                chat_stream=chat_stream,
            )
        except BaseException:
            if isinstance(outcome, ChatStream):
                await outcome.aclose()
            raise

    # Non-streaming: translate the chat completion to a Response.
    chat_result = outcome.body if isinstance(outcome, ChatResponse) else outcome
    if isinstance(outcome, ChatStream):
        await outcome.aclose()
    if not isinstance(chat_result, dict):
        raise HTTPException(502, "Unexpected upstream response shape")

    responses_obj = chat_response_to_responses(
        chat_result,
        response_id=response_id,
        created_at=created_at,
        model=model,
        request_body=echo,
        previous_response_id=previous_response_id,
        store=store,
    )

    if store and response_store is not None:
        assistant_msg = assistant_message_from_chat(chat_result)
        # The answer is already billed: a client that leaves now, or the
        # timeout, ends the request and not the save.
        await asyncio.shield(
            _schedule(
                _persist(
                    response_store,
                    response_id=response_id,
                    user_id=user_id or "anonymous",
                    response=responses_obj,
                    messages=[*conversation, assistant_msg],
                    previous_response_id=previous_response_id,
                    model=model,
                )
            )
        )

    return ResponsesResult(responses_obj)


async def _response_events(
    frames: AsyncIterator[Any] | None,
    *,
    response_store: Any,
    body: dict[str, Any],
    model: str,
    response_id: str,
    created_at: int,
    previous_response_id: str | None,
    store: bool,
    convo_messages: list[dict[str, Any]],
    user_id: str | None,
) -> AsyncIterator[bytes]:
    """Re-frame the chat stream's *frames* as Responses events, storing the turn.

    *convo_messages* is the conversation a stored turn keeps: empty unless
    *store*.
    """
    translator = ResponsesStreamTranslator(
        response_id=response_id,
        created_at=created_at,
        model=model,
        request_body=body,
        previous_response_id=previous_response_id,
        store=store,
    )

    def _persist_messages() -> list[dict[str, Any]]:
        assistant_msg = translator.assistant_message
        return [*convo_messages, assistant_msg] if assistant_msg else list(convo_messages)

    finished = persisted = False
    try:
        if frames is not None:
            async for chunk in frames:
                for raw in translator.iter_feed_bytes(chunk):
                    yield raw
        # Build the terminal events, then persist *before* emitting them so a
        # client that issues GET / previous_response_id immediately after
        # ``response.completed`` cannot race the store write and 404.
        closing = list(translator.iter_finalize_bytes())
        finished = True
        if (
            store
            and response_store is not None
            and translator.final_response is not None
            and not translator.failed
        ):
            await _persist(
                response_store,
                response_id=response_id,
                user_id=user_id or "anonymous",
                response=translator.final_response,
                messages=_persist_messages(),
                previous_response_id=previous_response_id,
                model=model,
            )
        persisted = True
        for raw in closing:
            yield raw
    finally:
        # These events own *frames*. Leaving the loop above -- the client gone,
        # the request cancelled, an error -- does not close it, and its close
        # is where the chat stream bills what it did and queues its log row.
        # Closed here, inside the request (shielded, bounded), not whenever the
        # garbage collector reaches it: a process may be sealed as soon as the
        # request ends.
        if frames is not None:
            await close_body(frames)
        # Early client disconnect / cancellation interrupts the loop before
        # the synchronous persist above runs. Force-finalize and persist
        # best-effort (fire-and-forget — the client is gone) so the partial
        # turn is still stored for ``previous_response_id`` chaining, but
        # mark it ``incomplete`` so an aborted stream is never recorded as a
        # normal completion. A stream that finished and was cut off while it
        # was being stored is saved again as it ended.
        if not persisted and store and response_store is not None and not translator.failed:
            if translator.final_response is None:
                for _ in translator.finalize(interrupted=True):
                    pass
            if translator.final_response is not None:
                final = translator.final_response
                if not finished:
                    final["status"] = "incomplete"
                    # finalize() already set incomplete_details (to None for a
                    # non-truncated finish), so setdefault would be a no-op —
                    # assign explicitly when it is unset.
                    if not final.get("incomplete_details"):
                        final["incomplete_details"] = {"reason": "interrupted"}
                _schedule(
                    _persist(
                        response_store,
                        response_id=response_id,
                        user_id=user_id or "anonymous",
                        response=final,
                        messages=_persist_messages(),
                        previous_response_id=previous_response_id,
                        model=model,
                    )
                )


async def _persist(
    response_store: Any,
    *,
    response_id: str,
    user_id: str,
    response: dict[str, Any],
    messages: list[dict[str, Any]],
    previous_response_id: str | None,
    model: str,
) -> None:
    """Persist a response; never let a storage error break the request.

    *messages* may hold texts as their places in the text the chat request
    joined them into (``turn_messages``); they are read out here.
    """
    try:
        await response_store.save(
            response_id=response_id,
            user_id=user_id,
            response=response,
            messages=written_messages(messages),
            previous_response_id=previous_response_id,
            model=model,
        )
    except Exception:
        # Visible at default log level: the request still succeeded, but the
        # response was not stored (GET / previous_response_id will 404).
        logger.warning("Failed to persist response %s", response_id, exc_info=True)


@router.get("/v1/responses/{response_id}", response_model=None)
async def get_response(
    response_id: str,
    user_ctx: dict = Depends(verify_api_key),
    response_store=Depends(get_response_store),
):
    """Retrieve a previously stored response by id.

    Served as stored: the store matches the owner and reads the Responses
    object alone, never the conversation stored beside it.
    """
    if response_store is None:
        raise HTTPException(404, f"Response '{response_id}' not found")
    owner = user_ctx.get("user_id") or "anonymous"
    body = await response_store.get_response(response_id, user_id=owner)
    if body is None:
        raise HTTPException(404, f"Response '{response_id}' not found")
    return Response(content=body, media_type="application/json")


@router.delete("/v1/responses/{response_id}", response_model=None)
async def delete_response(
    response_id: str,
    user_ctx: dict = Depends(verify_api_key),
    response_store=Depends(get_response_store),
):
    """Delete a stored response by id."""
    if response_store is None:
        raise HTTPException(404, f"Response '{response_id}' not found")
    owner = user_ctx.get("user_id") or "anonymous"
    deleted = await response_store.delete(response_id, user_id=owner)
    if not deleted:
        raise HTTPException(404, f"Response '{response_id}' not found")
    return JSONResponse(content={"id": response_id, "object": "response.deleted", "deleted": True})
