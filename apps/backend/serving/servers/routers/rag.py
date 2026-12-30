"""RAG docs-assistant endpoints.

Answers questions about this deployment using its own user docs as a knowledge
base. The handler is a thin orchestrator over the gateway's *own* public API:

* the query is embedded via ``POST {RAG_API_BASE_URL}/embeddings`` and
* the answer is generated via ``POST {RAG_API_BASE_URL}/chat/completions``,

both authenticated with ``RAG_API_KEY`` (a user API key). Calling the gateway as
a user means these requests flow through the standard ``/v1/embeddings`` and
``/v1/chat/completions`` handlers, so they are logged to ``api_logs`` and count
toward cost / quota / concurrency — unlike direct in-process router calls, which
bypass all of that.

Retrieval (cosine over the JSON index) stays in-process. The index is built
offline by ``python -m serving.rag.ingest`` and loaded lazily (cached, with
mtime-based invalidation).

Frontend access is gated by ``get_current_user`` (JWT — the same dependency the
dashboard uses). The upstream model calls are made on the signed-in user's behalf
(``X-On-Behalf-Of``, with the assertion :mod:`serving.auth.on_behalf` signs for each
call's user, route and model) and billed to them.

A deployment that sets ``features.rag_public`` also answers visitors who are not
signed in. Their calls name nobody and are billed to the ``RAG_API_KEY`` account,
whose quota bounds what they can spend together, and each address may ask one
question every few seconds (:mod:`serving.utils.docs_question_rate_limit`).

``/v1/rag/mcp`` serves the same index to MCP clients, authenticated by the
caller's API key: the retrieval step alone, since the client is a model already.

Both routes read their body under the caller's intake slot
(:func:`serving.servers.concurrency._take_intake_slot`), as the inference
routes do, within the request body limit of ``/v1/rag/``
(:data:`serving.servers.middleware.body_limit.RAG_MAX_BODY_BYTES`). A chat
request carries at most :data:`MAX_CHAT_MESSAGES` turns of at most
:data:`MAX_MESSAGE_CHARS` characters each. Every turn is decoded and validated,
and the prompt keeps only the last
:data:`~serving.rag.pipeline.MAX_HISTORY_MESSAGES` before the question.
"""

from __future__ import annotations

import asyncio
import json
import math
from contextlib import asynccontextmanager, suppress
from functools import cache, cached_property
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field, ValidationError
from starlette.background import BackgroundTask

from serving.auth import on_behalf
from serving.config.distribution import (
    DistributionConfigError,
    DistributionFeatures,
    get_active_distribution_config,
)
from serving.rag import docs_mcp
from serving.rag.config import RagSettings, load_rag_settings
from serving.rag.embedder import HashEmbedder
from serving.rag.pipeline import MAX_HISTORY_MESSAGES, build_messages, sources_payload
from serving.rag.store import Record, VectorStore
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import _take_intake_slot
from serving.servers.deps import get_current_user, get_current_user_if_signed_in
from serving.servers.streaming_response import ClosingStreamingResponse
from serving.utils.docs_question_rate_limit import (
    QUESTION_INTERVAL_SECONDS,
    question_bucket,
    seconds_until_next_question,
)
from serving.utils.logging import get_logger
from serving.utils.request_ip import get_client_ip_info

if TYPE_CHECKING:
    import ssl
    from collections.abc import AsyncIterator

    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.types import Message, Receive, Scope, Send

    from serving.servers.concurrency import UserConcurrencyLimiter

logger = get_logger(__name__)
router = APIRouter(prefix="/v1/rag", tags=["RAG"])

# Where an application keeps its running docs MCP transport (docs_mcp_transport).
MCP_STATE = "docs_mcp"

# Streaming/embedding timeout: each streamed chunk resets the read clock, so the
# read timeout only bounds stalls, not total duration; embeddings are fast.
_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)
# Non-streamed generation has no intermediate chunks to reset the read clock, so
# a slow-but-successful answer needs a long total read budget — otherwise it 503s
# spuriously, and what was sent upstream is still billed to RAG_API_KEY.
_HTTP_TIMEOUT_JSON = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)


@cache
def _ssl_context() -> ssl.SSLContext:
    """The TLS settings every self-call shares.

    A client builds its own otherwise, reading the CA bundle on the event loop
    for each call. The clients are not shared: one is bound to an event loop.
    """
    return httpx.create_ssl_context()


# Lazily-loaded index, cached across requests and invalidated when the file's
# mtime changes so a re-ingest is picked up without a restart. The stat + parse
# run in a worker thread so the (~1 MB) load never blocks the event loop. No
# lock is used: a concurrent cold-cache load is harmless (both produce the same
# store), and a module-level asyncio.Lock would bind to one event loop.
_store: VectorStore | None = None
_store_path: str | None = None
_store_mtime: float | None = None


async def _load_store() -> VectorStore | None:
    """Return the cached index, (re)loading from disk off the event loop."""
    global _store, _store_path, _store_mtime
    path = load_rag_settings().index_path
    try:
        mtime = (await asyncio.to_thread(path.stat)).st_mtime
    except OSError:
        _store = None
        _store_path = None
        _store_mtime = None
        return None
    if _store is not None and _store_path == str(path) and _store_mtime == mtime:
        return _store
    try:
        loaded = await asyncio.to_thread(VectorStore.load, path)
    except Exception as exc:
        # A concurrent/partial re-ingest can momentarily yield an unparseable
        # file; keep serving the previously loaded index rather than 500.
        logger.warning(f"failed to load rag index at {path}: {exc}")
        return _store
    _store = loaded
    _store_path = str(path)
    _store_mtime = mtime
    logger.info(
        f"rag index loaded: {path} ({len(_store.records)} chunks, model={_store.embed_model})"
    )
    return _store


#: The most turns a chat request may carry. Each is decoded and validated, but
#: the prompt keeps only the last
#: :data:`~serving.rag.pipeline.MAX_HISTORY_MESSAGES` before the question, and
#: the console sends no more than those; a client that sends a whole
#: conversation has room for 25 questions and their answers.
MAX_CHAT_MESSAGES = 50

#: The longest role a turn may name. The prompt keeps ``user`` and
#: ``assistant`` turns and passes over any other; no role is longer than this.
MAX_ROLE_CHARS = 32

#: The longest a turn may be, in characters: about 8,000 tokens, far past a
#: typed question and an answer at ``RAG_MAX_TOKENS`` (1,024 tokens unless
#: set). The question is embedded and sent to the model on the caller's account.
MAX_MESSAGE_CHARS = 32_000


class RagMessage(BaseModel):
    """One chat turn."""

    role: str = Field(max_length=MAX_ROLE_CHARS)
    content: str = Field(max_length=MAX_MESSAGE_CHARS)


class RagChatRequest(BaseModel):
    """Request body for the RAG chat endpoint."""

    messages: list[RagMessage] = Field(..., min_length=1, max_length=MAX_CHAT_MESSAGES)
    top_k: int | None = Field(default=None, ge=1, le=20)
    stream: bool = True


# --------------------------------------------------------------------------- #
# Gateway-as-a-user HTTP helpers (module-level so tests can monkeypatch them). #
# --------------------------------------------------------------------------- #

# Sent on the self-calls so RAG-originated traffic is identifiable in api_logs
# (the /v1/* handlers record metadata.user_agent) and distinguishable from other
# users of the RAG_API_KEY account.
_USER_AGENT = "doc_assistant"

# The routes the self-calls are asserted for (serving.auth.on_behalf.ROUTES).
_EMBEDDINGS_ROUTE = on_behalf.ROUTES["/v1/embeddings"]
_CHAT_ROUTE = on_behalf.ROUTES["/v1/chat/completions"]


def _auth_headers(
    settings: RagSettings, on_behalf_of: str | None, *, route: str, model: str
) -> dict[str, str]:
    """Headers of a self-call to *route* (a name in :data:`serving.auth.on_behalf.ROUTES`) for *model*."""
    headers = {
        "Authorization": f"Bearer {settings.api_key}",
        "Content-Type": "application/json",
        "User-Agent": _USER_AGENT,
    }
    # Attribute the self-call to the real end user (verified by JWT at
    # /v1/rag/chat, by API key at /v1/rag/mcp) rather than to the shared
    # RAG_API_KEY account. The gateway honors this header only from the RAG
    # service key, with the assertion signed here for this user, route and
    # model: the key alone names nobody.
    if on_behalf_of:
        headers["X-On-Behalf-Of"] = on_behalf_of
        # Without API_KEY_SECRET no key is hashed either: the header is ignored.
        with suppress(ValueError):
            headers[on_behalf.ASSERTION_HEADER] = on_behalf.mint_assertion(
                on_behalf_of, route, model
            )
    return headers


def _require_api_key(settings: RagSettings) -> None:
    if not settings.api_key:
        raise HTTPException(
            status_code=503,
            detail=(
                "RAG is not configured: set RAG_API_KEY to the API key of an account "
                "kept for the assistant."
            ),
        )


def _map_upstream_error(status: int, where: str) -> HTTPException:
    """Translate an upstream status into a client-facing error.

    429 (rate/quota) passes through so the caller sees it; an auth failure means
    our ``RAG_API_KEY`` is bad, or ``RAG_API_BASE_URL`` reaches a gateway that
    cannot check the assertion each call carries (another ``API_KEY_SECRET``,
    or a clock more than 30 s apart): a server misconfig, not the client's
    fault, so it maps to 502; anything else maps to 502.
    """
    if status == 429:
        return HTTPException(status_code=429, detail=f"RAG {where}: rate/quota exceeded.")
    if status in (401, 403):
        return HTTPException(
            status_code=502,
            detail=(
                f"RAG {where}: auth failed (check RAG_API_KEY, and that RAG_API_BASE_URL "
                "reaches this gateway)."
            ),
        )
    return HTTPException(status_code=502, detail=f"RAG {where}: upstream error ({status}).")


async def _gateway_embed(
    settings: RagSettings, model: str, text: str, on_behalf_of: str | None = None
) -> list[float]:
    """Embed ``text`` by calling the gateway's /v1/embeddings as a user."""
    _require_api_key(settings)
    url = f"{settings.api_base_url}/embeddings"
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, verify=_ssl_context()) as client:
            resp = await client.post(
                url,
                headers=_auth_headers(settings, on_behalf_of, route=_EMBEDDINGS_ROUTE, model=model),
                json={"model": model, "input": text},
            )
    except httpx.HTTPError as exc:
        logger.warning(f"rag embed call failed: {exc}")
        raise HTTPException(
            status_code=503, detail="Embedding service temporarily unavailable."
        ) from exc
    if resp.status_code >= 400:
        raise _map_upstream_error(resp.status_code, "embedding")
    try:
        vector = [float(x) for x in resp.json()["data"][0]["embedding"]]
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=502, detail="Malformed embedding response") from exc
    if not vector:
        raise HTTPException(status_code=502, detail="Malformed embedding response")
    return vector


async def _gateway_chat_json(
    settings: RagSettings,
    model: str,
    messages: list[dict[str, Any]],
    on_behalf_of: str | None = None,
) -> str:
    """Generate a non-streamed answer via /v1/chat/completions as a user."""
    _require_api_key(settings)
    url = f"{settings.api_base_url}/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "temperature": settings.temperature,
        "max_tokens": settings.max_tokens,
    }
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_JSON, verify=_ssl_context()) as client:
            resp = await client.post(
                url,
                headers=_auth_headers(settings, on_behalf_of, route=_CHAT_ROUTE, model=model),
                json=payload,
            )
    except httpx.HTTPError as exc:
        logger.warning(f"rag chat call failed: {exc}")
        raise HTTPException(
            status_code=503, detail="Generation service temporarily unavailable."
        ) from exc
    if resp.status_code >= 400:
        raise _map_upstream_error(resp.status_code, "generation")
    try:
        return resp.json()["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=502, detail="Malformed generation response") from exc


async def _open_chat_stream(
    settings: RagSettings,
    model: str,
    messages: list[dict[str, Any]],
    on_behalf_of: str | None = None,
):
    """Open a streamed /v1/chat/completions call as a user.

    Sends the request and checks the status *before* returning so a pre-first-
    byte upstream error (auth/quota/5xx) surfaces as a proper HTTP status. A
    failure that occurs mid-stream arrives in-band as a ``data: {"error":...}``
    event and is proxied through. Returns ``(byte_iterator, aclose)``; ``aclose``
    is idempotent and must be awaited once the stream is drained.
    """
    _require_api_key(settings)
    url = f"{settings.api_base_url}/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "stream": True,
        "temperature": settings.temperature,
        "max_tokens": settings.max_tokens,
    }
    client = httpx.AsyncClient(timeout=_HTTP_TIMEOUT, verify=_ssl_context())
    request = client.build_request(
        "POST",
        url,
        headers=_auth_headers(settings, on_behalf_of, route=_CHAT_ROUTE, model=model),
        json=payload,
    )
    try:
        resp = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        logger.warning(f"rag chat stream failed: {exc}")
        raise HTTPException(
            status_code=503, detail="Generation service temporarily unavailable."
        ) from exc
    if resp.status_code >= 400:
        await resp.aread()
        await resp.aclose()
        await client.aclose()
        raise _map_upstream_error(resp.status_code, "generation")

    closed = False

    async def _aclose() -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        await resp.aclose()
        await client.aclose()

    # aiter_bytes content-decodes (unlike aiter_raw), so proxying stays correct
    # even if the upstream response is ever content-encoded.
    return resp.aiter_bytes(), _aclose


async def _embed_query(
    store: VectorStore, query: str, settings: RagSettings, on_behalf_of: str | None = None
) -> list[float]:
    """Embed the query, matching the embedder that built the index.

    A ``gateway`` index is embedded through the gateway (logged); a ``hash``
    index (offline dev/CI only) is embedded in-process.
    """
    if store.embedder_mode == "hash":
        return HashEmbedder(dim=store.dim, model=store.embed_model).embed_query(query)
    return await _gateway_embed(settings, store.embed_model, query, on_behalf_of)


def _rag_features() -> DistributionFeatures:
    """The deployment's feature policy, or the 403/503 that closes RAG."""
    try:
        distribution = get_active_distribution_config()
    except DistributionConfigError:
        raise HTTPException(status_code=503, detail="RAG configuration is unavailable.") from None
    features = DistributionFeatures() if distribution is None else distribution.features
    if features.rag is False:
        raise HTTPException(status_code=403, detail="RAG is disabled for this deployment.")
    return features


def _require_rag_enabled(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Authenticate the caller, then enforce the deployment's RAG restriction."""
    _rag_features()
    return user


#: The caller :func:`_chat_caller` returns for a visitor: no ``user_id``.
_VISITOR: dict[str, Any] = {}

#: How long a visitor may take to send a question. An account's slow bodies are
#: bounded by its intake slots; a visitor has none, and with one question every
#: few seconds this keeps at most three of an address's arriving at once.
VISITOR_BODY_TIMEOUT_SECONDS = 10.0


def _open_to_visitors() -> bool:
    """Whether the deployment answers callers who are not signed in."""
    try:
        return _rag_features().rag_public is True
    except HTTPException:
        # Off or unreadable: the visitor gets the sign-in 401, not the policy.
        return False


async def _chat_caller(
    request: Request,
    user: dict[str, Any] | None = Depends(get_current_user_if_signed_in),
) -> dict[str, Any]:
    """The caller of the chat route: an account, or a visitor where those are let in.

    FastAPI runs a dependency once per request, so a visitor's question is
    counted once although the route and its body reader both depend on this.
    It is counted before the body is read.
    """
    if user is not None:
        _rag_features()
        return user
    if not _open_to_visitors():
        raise HTTPException(
            status_code=401,
            detail="Missing authentication token. Use 'Authorization: Bearer {token}' header.",
        )
    wait = seconds_until_next_question(question_bucket(get_client_ip_info(request)))
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail=(
                f"You can ask one question every {QUESTION_INTERVAL_SECONDS:g} seconds. "
                "Please wait a moment and try again."
            ),
            headers={"Retry-After": str(math.ceil(wait))},
        )
    return _VISITOR


@router.get("/status")
async def rag_status(
    _user: dict[str, Any] = Depends(_require_rag_enabled),
) -> dict[str, Any]:
    """Report whether the index is built and which models it uses."""
    settings = load_rag_settings()
    store = await _load_store()
    return {
        "index_loaded": store is not None,
        "num_chunks": len(store.records) if store else 0,
        "embed_model": store.embed_model if store else settings.embed_model,
        "embedder_mode": store.embedder_mode if store else settings.embedder_mode,
        "chat_model": settings.chat_model,
    }


def _is_json_content_type(content_type: str) -> bool:
    mime = content_type.split(";", 1)[0].strip().lower()
    return mime == "application/json" or (
        mime.startswith("application/") and mime.endswith("+json")
    )


def _concurrency_limiter(request: Request) -> UserConcurrencyLimiter | None:
    """The application's per-user limiter, or None in an application without one."""
    services = getattr(request.app.state, "services", None)
    return getattr(services, "user_concurrency_limiter", None)


@asynccontextmanager
async def _intake_slot(
    request: Request, user: dict[str, Any], limiter: UserConcurrencyLimiter | None
) -> AsyncIterator[None]:
    """Hold one of the caller's intake slots while its body is read.

    The budget the inference routes read their bodies under
    (:data:`~serving.servers.concurrency.INTAKE_USER_CONCURRENCY_LIMIT`), taken
    before anything of the body is read, so a caller has only a few bodies
    arriving and being decoded at once; past that the request is refused with
    the concurrency 429, its body unread. It is given back before the request
    embeds or generates anything: those calls take the caller's slots of
    their own, and must not wait on this one.
    """
    key = None if limiter is None else await _take_intake_slot(request, user, limiter)
    try:
        yield
    finally:
        if limiter is not None and key is not None:
            limiter.release(key)


async def _read_body(request: Request) -> bytes:
    try:
        return await request.body()
    except Exception:
        raise HTTPException(status_code=400, detail="There was an error parsing the body") from None


async def _authenticated_chat_body(
    request: Request,
    user: dict[str, Any] = Depends(_chat_caller),
    limiter: UserConcurrencyLimiter | None = Depends(_concurrency_limiter),
) -> RagChatRequest:
    """Read and validate the chat body once the caller is known.

    A body model declared on the route would be read and parsed by FastAPI
    before any dependency runs, authentication included, so a request that is
    refused could make the server parse whatever it sent first. This dependency
    depends on :func:`_chat_caller`, so the body is not read until the caller is
    known and, for a visitor, within their address's rate; it answers an invalid body the way FastAPI would, with
    a 422 that names the fields. The body is read, decoded and validated under
    the caller's intake slot (:func:`_intake_slot`), or a visitor's within
    :data:`VISITOR_BODY_TIMEOUT_SECONDS`.
    """
    if user is _VISITOR:
        try:
            async with asyncio.timeout(VISITOR_BODY_TIMEOUT_SECONDS):
                raw = await _read_body(request)
        except TimeoutError:
            raise HTTPException(
                status_code=408, detail="The question took too long to arrive."
            ) from None
        return _validated_chat_body(request, raw)
    async with _intake_slot(request, user, limiter):
        return _validated_chat_body(request, await _read_body(request))


def _validated_chat_body(request: Request, raw: bytes) -> RagChatRequest:
    payload: Any = None
    if raw:
        if _is_json_content_type(request.headers.get("content-type", "")):
            try:
                payload = json.loads(raw)
            # A body nested deeper than the decoder goes, ten thousand brackets,
            # raises RecursionError: not valid JSON to this route either.
            except (ValueError, RecursionError) as exc:
                position = exc.pos if isinstance(exc, json.JSONDecodeError) else 0
                raise RequestValidationError(
                    [
                        {
                            "type": "json_invalid",
                            "loc": ("body", position),
                            "msg": "JSON decode error",
                            "input": {},
                        }
                    ]
                ) from None
        else:
            payload = raw
    # Counted before any turn is validated, as the inference routes count
    # theirs (serving.protocols.request_limits).
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if isinstance(messages, list) and len(messages) > MAX_CHAT_MESSAGES:
        message = f"List should have at most {MAX_CHAT_MESSAGES} items, not {len(messages)}"
        raise RequestValidationError(
            [{"type": "too_long", "loc": ("body", "messages"), "msg": message}]
        )
    try:
        return RagChatRequest.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(
            [
                {
                    "type": error["type"],
                    "loc": ("body", *error["loc"]),
                    "msg": error["msg"],
                    "input": error.get("input"),
                }
                for error in exc.errors(include_url=False)
            ]
        ) from None


@router.post(
    "/chat",
    # The body is read by a dependency (see _authenticated_chat_body); describe
    # it here so the API schema still shows it.
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": RagChatRequest.model_json_schema()}},
        }
    },
)
async def rag_chat(
    body: RagChatRequest = Depends(_authenticated_chat_body),
    user: dict[str, Any] = Depends(_chat_caller),
) -> Any:
    """Answer the latest user question, grounded in retrieved docs."""
    settings = load_rag_settings()
    # The gateway self-calls (embed + generate) act on behalf of this JWT-verified
    # end user, so their api_logs / cost / quota / concurrency attribute to the
    # real user rather than to the shared RAG_API_KEY service account. A visitor
    # has no account, so theirs name nobody and stay on the service account.
    on_behalf_of = user.get("user_id")
    store = await _load_store()
    if store is None:
        raise HTTPException(
            status_code=503,
            detail="RAG index not built. Run `python -m serving.rag.ingest` first.",
        )

    # The query is the most recent user turn; history is the turns strictly
    # before it, so the query is never duplicated into history when the request
    # ends with a non-user (assistant/system) turn. The prompt keeps only the
    # last MAX_HISTORY_MESSAGES of them, so no earlier turn is read.
    query_idx = next(
        (i for i in range(len(body.messages) - 1, -1, -1) if body.messages[i].role == "user"),
        None,
    )
    if query_idx is None:
        raise HTTPException(status_code=400, detail="No user message to answer.")
    query = body.messages[query_idx].content.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Empty user message.")
    recent = body.messages[max(0, query_idx - MAX_HISTORY_MESSAGES) : query_idx]
    history = [m.model_dump() for m in recent]

    query_vec = await _embed_query(store, query, settings, on_behalf_of)
    if store.dim and len(query_vec) != store.dim:
        # Fail loud instead of letting cosine_similarity silently return 0.0 for
        # every record (which would yield plausible-looking but garbage sources).
        raise HTTPException(
            status_code=502,
            detail=(
                f"Query embedding dimension {len(query_vec)} does not match index "
                f"dimension {store.dim}; rebuild the index."
            ),
        )
    top_k = body.top_k or settings.top_k
    results = store.search(query_vec, top_k)
    messages = build_messages(query, results, history)
    sources = sources_payload(results)
    # The generation model is fixed server-side (not client-selectable) so this
    # endpoint can't be used to reach role-gated models by passing a model id.
    model = settings.chat_model

    if not body.stream:
        answer = await _gateway_chat_json(settings, model, messages, on_behalf_of)
        return {"answer": answer, "sources": sources, "model": model}

    # Open the upstream stream up front so a *pre-first-byte* auth/quota/5xx error
    # surfaces as a real HTTP status instead of a broken 200 stream.
    byte_iter, aclose = await _open_chat_stream(settings, model, messages, on_behalf_of)

    async def _generate():
        # Emit retrieved sources first so the UI can render citations before the
        # answer streams in, then proxy the upstream OpenAI-format SSE bytes.
        try:
            yield f"data: {json.dumps({'type': 'sources', 'sources': sources})}\n\n"
            async for chunk in byte_iter:
                yield chunk
        finally:
            await aclose()

    return ClosingStreamingResponse(
        _generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
        # Release the upstream httpx connection deterministically even if the
        # client disconnects mid-stream (when the generator's finally may only run
        # at async-gen finalization). aclose is idempotent, so a double call is safe.
        background=BackgroundTask(aclose),
    )


# --------------------------------------------------------------------------- #
# MCP server over the same index.                                              #
# --------------------------------------------------------------------------- #


class _IndexedDocs:
    """The loaded index as the MCP tools read it, searching on the caller's behalf."""

    def __init__(self, store: VectorStore, settings: RagSettings, on_behalf_of: str | None):
        self._store = store
        self._settings = settings
        self._on_behalf_of = on_behalf_of
        self.default_limit = settings.top_k

    @cached_property
    def _pages(self) -> dict[str, str]:
        # Built on first use: initialize and tools/list never read it.
        pages: dict[str, str] = {}
        for record in self._store.records:
            pages.setdefault(record.source, record.title.split(" > ")[0])
        return pages

    def pages(self) -> dict[str, str]:
        return self._pages

    async def search(self, query: str, limit: int) -> list[tuple[Record, float]]:
        try:
            query_vec = await _embed_query(self._store, query, self._settings, self._on_behalf_of)
        except HTTPException as exc:
            raise ToolError(str(exc.detail)) from None
        if self._store.dim and len(query_vec) != self._store.dim:
            raise ToolError("The query embedding does not match the index; rebuild the index.")
        return self._store.search(query_vec, limit)

    async def read(self, name: str) -> str:
        # Only a page the index names is read, so the name never walks the disk.
        source = name if name in self._pages else f"{name}.md"
        if source not in self._pages:
            raise ToolError("No such page. Call list_docs for the page names.")
        path = self._settings.corpus_dir / source
        try:
            return await asyncio.to_thread(path.read_text, encoding="utf-8")
        except OSError:
            raise ToolError("This page's Markdown is not available on this server.") from None


class _TransportResponse(Response):
    """Hand the request to the MCP transport, which writes the response itself.

    The route has read the body already, under the caller's intake slot; the
    transport is handed it as the request's one message.
    """

    def __init__(self, manager: StreamableHTTPSessionManager, message: bytes) -> None:
        super().__init__()
        self._manager = manager
        self._message = message

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": self._message, "more_body": False}

        await self._manager.handle_request(scope, replay, send)


@router.post("/mcp", include_in_schema=False)
async def rag_mcp(
    request: Request,
    user: dict[str, Any] = Depends(verify_api_key),
    limiter: UserConcurrencyLimiter | None = Depends(_concurrency_limiter),
) -> Response:
    """Serve the docs index over MCP's streamable HTTP transport."""
    _require_rag_enabled(user)
    manager: StreamableHTTPSessionManager | None = getattr(request.app.state, MCP_STATE, None)
    if manager is None:
        raise HTTPException(status_code=503, detail="The docs MCP server is not running.")
    settings = load_rag_settings()
    store = await _load_store()
    if store is None:
        raise HTTPException(status_code=503, detail="RAG index not built.")
    # Searches embed through the gateway on the caller's account, as chat does
    # for the signed-in user; with user auth off there is no account to name.
    on_behalf_of = user.get("user_id") if user.get("authenticated") else None
    request.state.docs_index = _IndexedDocs(store, settings, on_behalf_of)
    async with _intake_slot(request, user, limiter):
        message = await _read_body(request)
    return _TransportResponse(manager, message)


@asynccontextmanager
async def docs_mcp_transport(app: Any) -> AsyncIterator[None]:
    """Run the docs MCP transport for the life of ``app``."""
    async with docs_mcp.transport() as manager:
        setattr(app.state, MCP_STATE, manager)
        try:
            yield
        finally:
            setattr(app.state, MCP_STATE, None)
