"""Dual-path equivalence tests for ``_FastChatRoute`` vs native FastAPI ``APIRoute``.

Runs identical requests through two full FastAPI applications wired with the
production middleware stack, exception handlers, and ``app.dependency_overrides == {}``:

1. ``fast_app`` mounts ``completions.router`` (``_FastChatRoute``) and uses the
   production fast request parser + ``msgspec`` response encoder. Spies on
   ``_FastChatRoute.handle`` and ``APIRoute.handle`` verify that the bypass
   genuinely executes on POST fast-path requests (``fast_calls == 1`` and
   ``super_calls == 0``) and cleanly delegates on non-POST / override fallbacks.
2. ``native_app`` mounts a plain ``APIRouter(route_class=APIRoute)`` wrapping
   the exact same ``chat_completions`` handler while forcing standard Pydantic
   parsing and FastAPI ``response_model`` serialization.

Also runs a live ``uvicorn.Server`` on a real loopback TCP socket to verify
HTTP/1.1 ``Content-Length`` and chunked SSE wire framing end-to-end.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import re
import socket
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.config.settings import get_settings
from serving.servers import auth as auth_mod
from serving.servers.app import CORS_OPTIONS
from serving.servers.concurrency import UserConcurrencyLimiter, static_limits_provider
from serving.servers.deps import AppServices
from serving.servers.handoff import HandoffMiddleware
from serving.servers.middleware.body_limit import RequestBodyLimitMiddleware
from serving.servers.middleware.body_unicode import RequestBodyUnicodeMiddleware
from serving.servers.middleware.cors import SettingsCORSMiddleware
from serving.servers.middleware.error import FallbackErrorMiddleware, install_error_handlers
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.middleware.proxy_trust import KubernetesProxyTrustMiddleware
from serving.servers.middleware.request_id import RequestIdMiddleware
from serving.servers.middleware.request_log import RequestLogMiddleware
from serving.servers.middleware.security_headers import NoSniffMiddleware
from serving.servers.middleware.timeout import TimeoutMiddleware
from serving.servers.middleware.trailing_slash import TrailingSlashRedirectMiddleware
from serving.servers.routers import anthropic_messages, completions as comp_mod
from serving.servers.routers.completions import (
    ChatStream,
    _FastChatRoute,
    chat_completions,
)
from serving.storage.pools import DatabaseBusyError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

_TEST_HMAC_SECRET = "equiv-test-hmac-secret-0123456789"
_VALID_KEY = "hyi-equiv-valid-key"
_REVOKED_KEY = "hyi-equiv-revoked-key"
_OVER_QUOTA_KEY = "hyi-equiv-over-quota-key"
_BUSY_KEY = "hyi-equiv-db-busy-key"
_ADMIN_KEY = "hyi-equiv-admin-key"
_UNVERIFIED_KEY = "hyi-equiv-unverified-key"


def _hash_key(plaintext: str) -> str:
    return hmac.new(_TEST_HMAC_SECRET.encode(), plaintext.encode(), hashlib.sha256).hexdigest()


class _FakeAdapter(BaseAdapter):
    """Minimal adapter returning deterministic chat completions or SSE chunks."""

    forwards_reasoning_effort: bool = True

    def __init__(
        self,
        *,
        provider: str = "demo-prov",
        response_factory: Any = None,
        stream_chunks: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(
            ModelConfig(
                id="demo-model",
                name="Demo Model",
                provider=provider,
                base_url="http://127.0.0.1:19999/v1",
                endpoint_id=f"demo-model:{provider}",
                supports_tools=True,
                supported_params=["reasoning_effort", "response_format", "tools", "tool_choice"],
            )
        )
        self._response_factory = response_factory
        self._stream_chunks = stream_chunks

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        call_kwargs = {"messages": messages, **params}
        if self._response_factory is not None:
            result = self._response_factory(call_kwargs)
            if asyncio.iscoroutine(result):
                return await result
            return result
        return {
            "id": "chatcmpl-equiv-200",
            "object": "chat.completion",
            "created": 1700000000,
            "model": params.get("model") or "demo-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "Hello equivalence"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 5,
                "completion_tokens": 3,
                "total_tokens": 8,
            },
        }

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> AsyncIterator[dict[str, Any]]:
        _ = messages
        chunks = self._stream_chunks or [
            {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": params.get("model") or "demo-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "Hel"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": params.get("model") or "demo-model",
                "choices": [{"index": 0, "delta": {"content": "lo!"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            },
        ]
        for chunk in chunks:
            yield chunk
        yield "data: [DONE]\n\n"


class _FakeOpStore:
    """In-memory operational store exercising the real ``verify_api_key`` path."""

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, Any]] = {
            _hash_key(_VALID_KEY): {
                "id": 101,
                "user_id": "user-free",
                "user_name": "Free User",
                "quota_daily_cost_usd": 100.0,
                "role": "free",
                "email": "free@example.com",
                "email_verified": True,
            },
            _hash_key(_OVER_QUOTA_KEY): {
                "id": 102,
                "user_id": "user-broke",
                "user_name": "Broke User",
                "quota_daily_cost_usd": 1.0,
                "role": "free",
                "email": "broke@example.com",
                "email_verified": True,
            },
            _hash_key(_ADMIN_KEY): {
                "id": 103,
                "user_id": "user-admin",
                "user_name": "Admin User",
                "quota_daily_cost_usd": 1000.0,
                "role": "admin",
                "email": "admin@example.com",
                "email_verified": True,
            },
            _hash_key(_UNVERIFIED_KEY): {
                "id": 104,
                "user_id": "user-unverified",
                "user_name": "Unverified User",
                "quota_daily_cost_usd": 100.0,
                "role": "free",
                "email": "unverified@example.com",
                "email_verified": False,
            },
        }
        self.spent_today: dict[str, float] = {
            "user-free": 0.5,
            "user-broke": 1.5,
            "user-admin": 0.0,
        }
        self.busy_hash = _hash_key(_BUSY_KEY)
        self.last_used_ids: list[int] = []

    async def get_auth_context_by_key_hash(self, key_hash: str) -> dict[str, Any] | None:
        if key_hash == self.busy_hash:
            raise DatabaseBusyError("no request-path database connection within 2s")
        row = self.keys.get(key_hash)
        return dict(row) if row is not None else None

    async def get_user_cost_today(self, user_id: str) -> float:
        return self.spent_today.get(user_id, 0.0)

    async def update_key_last_used(self, key_id: int) -> None:
        self.last_used_ids.append(key_id)

    async def get_key_owner_for_audit(self, _key_hash: str) -> dict[str, Any] | None:
        return None


class _FakeExperimentRunner:
    """Tracks experiment capture and primary_ended timing & outcomes."""

    def __init__(self, *, log: list[tuple[str, Any]]) -> None:
        self._log = log
        self._seq = 0

    def watching(self) -> bool:
        return True

    def next_fork(self, surface: str) -> str:
        self._seq += 1
        fork_id = f"fork-{self._seq}"
        self._log.append(("take", (surface, fork_id)))
        return fork_id

    def primary_ended(self, fork: Any, *, arm: Any = None) -> None:
        self._log.append(
            (
                "ended",
                (
                    fork,
                    None
                    if arm is None
                    else (
                        getattr(arm, "status", None),
                        getattr(arm, "error_type", None),
                    ),
                ),
            )
        )


def _wire_production_middlewares_and_handlers(app: FastAPI) -> None:
    """Attach the exact middleware stack and exception handlers used by ``create_app``."""
    app.add_middleware(RequestBodyUnicodeMiddleware)
    app.add_middleware(RequestBodyLimitMiddleware)
    app.add_middleware(TrailingSlashRedirectMiddleware)
    app.add_middleware(SettingsCORSMiddleware, **CORS_OPTIONS)
    app.add_middleware(TimeoutMiddleware)
    app.add_middleware(RequestLogMiddleware)
    app.add_middleware(KubernetesProxyTrustMiddleware)
    app.add_middleware(FallbackErrorMiddleware)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(HandoffMiddleware)
    app.add_middleware(NoSniffMiddleware)

    install_error_handlers(app)
    install_exception_handlers(app)
    app.add_exception_handler(
        StarletteHTTPException,
        anthropic_messages.anthropic_aware_http_exception_handler,
    )
    app.add_exception_handler(
        HTTPException,
        anthropic_messages.anthropic_aware_http_exception_handler,
    )
    app.add_exception_handler(
        RequestValidationError,
        anthropic_messages.anthropic_aware_validation_exception_handler,
    )


def _build_services(
    *,
    adapter: _FakeAdapter | None = None,
    op_store: _FakeOpStore | None = None,
    concurrency_limits: dict[str, int] | None = None,
    experiment_runner: _FakeExperimentRunner | None = None,
    required_role: str | None = None,
    embedding_adapters: dict[str, Any] | None = None,
    activate_live_table: bool = False,
) -> AppServices:
    """Build a fresh self-contained ``AppServices`` with real ``FixedRouter``."""
    chosen_adapter = adapter or _FakeAdapter()
    router = FixedRouter()
    router.register_route(
        "demo-model",
        [(chosen_adapter, 1.0)],
        required_role=required_role or "free",
    )
    limiter = UserConcurrencyLimiter(
        static_limits_provider(
            concurrency_limits or {"free": 4, "pro": 8, "internal": 16, "admin": 32}
        )
    )
    services = AppServices(
        router=router,
        operational_store=op_store if op_store is not None else _FakeOpStore(),
        log_store=None,
        user_concurrency_limiter=limiter,
        experiment_runner=experiment_runner,
        embedding_adapters=embedding_adapters,
    )
    if activate_live_table:
        services.routing_reconciler._initial_seed_completed = True
    return services


def _build_app_pair(
    *,
    adapter_factory: Any = None,
    op_store_factory: Any = None,
    concurrency_limits: dict[str, int] | None = None,
    required_role: str | None = None,
    experiment_logs: tuple[list[tuple[str, Any]], list[tuple[str, Any]]] | None = None,
    embedding_adapters: dict[str, Any] | None = None,
    activate_live_table: bool = False,
) -> tuple[FastAPI, FastAPI]:
    """Create paired ``(fast_app, native_app)`` with identical middleware and empty overrides."""
    fast_runner = _FakeExperimentRunner(log=experiment_logs[0]) if experiment_logs else None
    native_runner = _FakeExperimentRunner(log=experiment_logs[1]) if experiment_logs else None

    fast_app = FastAPI()
    _wire_production_middlewares_and_handlers(fast_app)
    fast_app.include_router(comp_mod.router)
    fast_app.state.services = _build_services(
        adapter=adapter_factory() if adapter_factory else None,
        op_store=op_store_factory() if op_store_factory else None,
        concurrency_limits=concurrency_limits,
        experiment_runner=fast_runner,
        required_role=required_role,
        embedding_adapters=dict(embedding_adapters) if embedding_adapters else None,
        activate_live_table=activate_live_table,
    )

    native_router = APIRouter(route_class=APIRoute)
    native_router.post(
        "/v1/chat/completions",
        response_model=comp_mod.ChatCompletionResponse,
        response_model_exclude_none=True,
        responses={
            400: {"model": comp_mod.ErrorResponse, "description": "Bad Request"},
            404: {"model": comp_mod.ErrorResponse, "description": "Model Not Found"},
            429: {"model": comp_mod.ErrorResponse, "description": "Too Many Requests"},
            500: {"model": comp_mod.ErrorResponse, "description": "Server Error"},
            503: {"model": comp_mod.ErrorResponse, "description": "Service Unavailable"},
        },
    )(chat_completions)

    native_app = FastAPI()
    _wire_production_middlewares_and_handlers(native_app)
    native_app.include_router(native_router)
    native_app.state.services = _build_services(
        adapter=adapter_factory() if adapter_factory else None,
        op_store=op_store_factory() if op_store_factory else None,
        concurrency_limits=concurrency_limits,
        experiment_runner=native_runner,
        required_role=required_role,
        embedding_adapters=dict(embedding_adapters) if embedding_adapters else None,
        activate_live_table=activate_live_table,
    )

    assert fast_app.dependency_overrides == {}
    assert native_app.dependency_overrides == {}
    return fast_app, native_app


_DYNAMIC_HEADERS = frozenset({"x-request-id", "date"})


def _normalized_headers(resp: httpx.Response) -> list[tuple[str, str]]:
    """Return all response headers except dynamic ``x-request-id`` and ``date``."""
    return sorted(
        (k.lower(), v) for k, v in resp.headers.multi_items() if k.lower() not in _DYNAMIC_HEADERS
    )


def _normalized_body(body: bytes) -> bytes:
    """Return *body* without what differs from one request to the next: its id and its second.

    Only a ``created`` the gateway stamped now: one the upstream sent is compared.
    """

    def stamp(match: re.Match[bytes]) -> bytes:
        return b'"created":<now>' if abs(int(match[1]) - time.time()) < 60 else match[0]

    body = re.sub(rb"chatcmpl-[0-9a-f]{24}", b"chatcmpl-<id>", body)
    return re.sub(rb'"created":(\d+)', stamp, body)


async def _run_dual(
    monkeypatch: pytest.MonkeyPatch,
    fast_app: FastAPI,
    native_app: FastAPI,
    *,
    method: str = "POST",
    path: str = "/v1/chat/completions",
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    content: bytes | None = None,
    expect_mode: str = "fast",
) -> tuple[httpx.Response, httpx.Response]:
    """Run one request through ``fast_app`` and ``native_app``, verifying execution path.

    ``expect_mode``:
        - ``"fast"``: ``_FastChatRoute.handle`` runs AND ``super().handle`` does NOT run.
        - ``"delegate"``: ``_FastChatRoute.handle`` delegates to ``super().handle`` (or router 405).
        - ``"middleware"``: rejected by middleware before reaching the route at all.
    """
    assert fast_app.dependency_overrides == {}
    assert native_app.dependency_overrides == {}

    fast_handle_calls = 0
    super_handle_calls = 0
    orig_fast_handle = _FastChatRoute.handle
    orig_api_route_handle = APIRoute.handle

    async def _spy_fast_handle(self: _FastChatRoute, scope: Any, receive: Any, send: Any) -> None:
        nonlocal fast_handle_calls
        fast_handle_calls += 1
        await orig_fast_handle(self, scope, receive, send)

    async def _spy_super_handle(self: APIRoute, scope: Any, receive: Any, send: Any) -> None:
        nonlocal super_handle_calls
        if isinstance(self, _FastChatRoute):
            super_handle_calls += 1
        await orig_api_route_handle(self, scope, receive, send)

    req_kwargs: dict[str, Any] = {"headers": dict(headers or {})}
    if content is not None:
        req_kwargs["content"] = content
    elif json_body is not None:
        req_kwargs["json"] = json_body

    with monkeypatch.context() as fast_patch:
        fast_patch.setattr(_FastChatRoute, "handle", _spy_fast_handle)
        fast_patch.setattr(APIRoute, "handle", _spy_super_handle)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fast_app),
            base_url="http://testserver",
        ) as fast_client:
            fast_resp = await fast_client.request(method, path, **req_kwargs)

    if expect_mode == "fast":
        assert fast_handle_calls == 1, (
            f"Expected _FastChatRoute.handle to run once, got {fast_handle_calls}"
        )
        assert super_handle_calls == 0, "Expected _FastChatRoute fast path, but super().handle ran"
    elif expect_mode == "middleware":
        assert fast_handle_calls == 0, "Expected middleware short-circuit before route"
        assert super_handle_calls == 0
    elif expect_mode == "delegate":
        assert super_handle_calls == fast_handle_calls
    else:
        raise ValueError(f"Unknown expect_mode: {expect_mode}")

    # Run native_app with standard Pydantic parse + FastAPI response_model serialization
    with monkeypatch.context() as native_patch:
        native_patch.setattr(comp_mod, "_fast_encode_chat_completion", lambda _body: None)
        native_patch.setattr(comp_mod, "_fast_parse_chat_request", lambda _body: None)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=native_app),
            base_url="http://testserver",
        ) as native_client:
            native_resp = await native_client.request(method, path, **req_kwargs)

    return fast_resp, native_resp


def _assert_equivalent(fast_resp: httpx.Response, native_resp: httpx.Response) -> None:
    """Assert identical status, comparable headers, X-Request-ID presence, and body."""
    assert fast_resp.status_code == native_resp.status_code, (
        f"Status mismatch: fast={fast_resp.status_code} ({fast_resp.text}) "
        f"vs native={native_resp.status_code} ({native_resp.text})"
    )
    assert "x-request-id" in fast_resp.headers
    assert "x-request-id" in native_resp.headers
    assert _normalized_headers(fast_resp) == _normalized_headers(native_resp)
    if fast_resp.headers.get("content-type", "").startswith("application/json"):
        assert fast_resp.json() == native_resp.json()
        assert fast_resp.content == native_resp.content
        if "content-length" in fast_resp.headers:
            assert int(fast_resp.headers["content-length"]) == len(fast_resp.content)
    elif fast_resp.headers.get("content-type", "").startswith("text/event-stream"):
        norm_fast = _normalized_body(fast_resp.content)
        norm_native = _normalized_body(native_resp.content)
        assert norm_fast == norm_native
    else:
        assert fast_resp.content == native_resp.content


@pytest.fixture(autouse=True)
def _enable_auth_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Enable API-key auth with a deterministic HMAC secret for every equivalence test."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("API_KEY_SECRET", _TEST_HMAC_SECRET)
    get_settings.cache_clear()
    monkeypatch.setattr(auth_mod, "_is_auth_blocked", lambda _ip: (False, 0), raising=False)
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_equivalence_200_plain_fast_encoded_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plain 200 chat completion matches native APIRoute byte-for-byte with exact Content-Length."""
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body={
            "model": "demo-model",
            "messages": [{"role": "user", "content": "Say hello"}],
            "temperature": 0.2,
            "max_tokens": 32,
        },
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 200
    assert "x-provider" not in fast_resp.headers
    assert fast_resp.json()["choices"][0]["message"]["content"] == "Hello equivalence"

    # Admin caller receives X-Provider header identically on both paths.
    fast_admin, native_admin = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_ADMIN_KEY}", "X-Probe": "synthetic"},
        json_body={
            "model": "demo-model",
            "messages": [{"role": "user", "content": "Say hello admin"}],
        },
    )
    _assert_equivalent(fast_admin, native_admin)
    assert fast_admin.status_code == 200
    assert fast_admin.headers["x-provider"] == "demo-prov"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "request_payload", "response_payload"),
    [
        (
            "tools_and_tool_calls",
            {
                "model": "demo-model",
                "messages": [{"role": "user", "content": "What is the weather in NYC?"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "get_weather",
                            "description": "Fetch weather",
                            "parameters": {
                                "type": "object",
                                "properties": {"city": {"type": "string"}},
                            },
                        },
                    }
                ],
                "tool_choice": "auto",
            },
            {
                "id": "chatcmpl-tools",
                "object": "chat.completion",
                "created": 1700000001,
                "model": "demo-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "get_weather",
                                        "arguments": '{"city":"NYC"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
            },
        ),
        (
            "reasoning_response_format_developer_role",
            {
                "model": "demo-model",
                "messages": [
                    {"role": "developer", "content": "Reply with valid JSON."},
                    {"role": "user", "content": "Return ok=true"},
                ],
                "response_format": {"type": "json_object"},
                "reasoning_effort": "low",
            },
            {
                "id": "chatcmpl-reasoning",
                "object": "chat.completion",
                "created": 1700000002,
                "model": "demo-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": '{"ok": true}',
                            "reasoning_content": "Need JSON with ok=true.",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 14,
                    "completion_tokens": 9,
                    "total_tokens": 23,
                    "completion_tokens_details": {"reasoning_tokens": 5},
                },
            },
        ),
        (
            "coercible_response_triggers_pydantic_fallback",
            {
                "model": "demo-model",
                "messages": [{"role": "user", "content": "coerce me"}],
            },
            {
                "id": "chatcmpl-coerce",
                "object": "chat.completion",
                "created": "1700000003",  # str -> int forces _fast_encode -> None fallback
                "model": "demo-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "coerced ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        ),
    ],
)
async def test_equivalence_200_pydantic_fallback_variants(
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    request_payload: dict[str, Any],
    response_payload: dict[str, Any],
) -> None:
    """Complex request/response shapes (tools, reasoning, response_format, coercion) match native APIRoute."""
    fast_app, native_app = _build_app_pair(
        adapter_factory=lambda: _FakeAdapter(
            response_factory=lambda _kw: json.loads(json.dumps(response_payload))
        )
    )
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_ADMIN_KEY}", "X-Probe": "synthetic"},
        json_body=request_payload,
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 200, case_name
    assert fast_resp.headers["x-provider"] == "demo-prov"


@pytest.mark.asyncio
async def test_equivalence_200_sse_stream_and_post_stream_slot_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSE stream framing, headers, chunks, and post-stream concurrency release match native APIRoute."""
    # Each stream stamps its chunks with the second it started in: one second for both.
    clock = SimpleNamespace(**{**vars(time), "time": lambda: 1_700_000_000.0})
    for module in ("servers.routers.completions", "servers.routers.completions_stream", "stream"):
        monkeypatch.setattr(f"serving.{module}.time", clock)
    fast_app, native_app = _build_app_pair(concurrency_limits={"admin": 1})
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_ADMIN_KEY}", "X-Probe": "synthetic"},
        json_body={
            "model": "demo-model",
            "messages": [{"role": "user", "content": "stream please"}],
            "stream": True,
        },
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 200
    assert fast_resp.headers["content-type"].startswith("text/event-stream")
    assert fast_resp.headers["cache-control"] == "no-cache, no-transform"
    assert fast_resp.headers["x-accel-buffering"] == "no"
    assert fast_resp.headers["x-provider"] == "demo-prov"
    assert b"data: [DONE]\n\n" in fast_resp.content
    for app in (fast_app, native_app):
        limiter = app.state.services.user_concurrency_limiter
        assert limiter is not None
        granted, _, _ = await limiter.try_acquire("user-admin", "admin", True)
        assert granted
        limiter.release("user-admin")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "raw_body", "expect_mode"),
    [
        ("malformed_json", b"{bad json", "fast"),
        ("missing_messages", json.dumps({"model": "demo-model"}).encode(), "fast"),
        ("non_object_json", b"[1, 2, 3]", "fast"),
        (
            "lone_surrogate_in_body",
            b'{"model":"demo-model","messages":[{"role":"user","content":"\\ud800"}]}',
            "fast",
        ),
    ],
)
async def test_equivalence_400_validation_and_malformed_json(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    raw_body: bytes,
    expect_mode: str,
) -> None:
    """400 malformed JSON, missing fields, non-object bodies, and lone surrogates match native APIRoute."""
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={
            "Authorization": f"Bearer {_VALID_KEY}",
            "Content-Type": "application/json",
        },
        content=raw_body,
        expect_mode=expect_mode,
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 400, label


@pytest.mark.asyncio
@pytest.mark.parametrize("file_id", [None, "file-private"])
async def test_equivalence_file_in_tool_result(monkeypatch: pytest.MonkeyPatch, file_id) -> None:
    file = {"type": "file", "file": {"file_data": "data:,hello", "file_id": file_id}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": [file]}
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        *_build_app_pair(),
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body={"model": "demo-model", "messages": [{"role": "user", "content": [result]}]},
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == (200 if file_id is None else 400)


@pytest.mark.asyncio
async def test_equivalence_401_403_auth_revoked_x_api_key_and_model_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing auth, revoked key, X-API-Key header auth, and 403 model role denial match native APIRoute."""
    payload = {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]}

    # 1. Missing credentials -> 401
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(monkeypatch, fast_app, native_app, json_body=payload)
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 401

    # 2. Revoked / unknown key -> 401
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_REVOKED_KEY}"},
        json_body=payload,
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 401

    # 3. X-API-Key header auth (no Authorization header) -> 200
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"X-API-Key": _VALID_KEY},
        json_body=payload,
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 200

    # 4. Unverified email account with email verification required -> 403
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "1")
    get_settings.cache_clear()
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_UNVERIFIED_KEY}"},
        json_body=payload,
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 403

    # 5. Model requires admin role, caller is free -> 404 (model existence hidden)
    fast_app, native_app = _build_app_pair(required_role="admin")
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body=payload,
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 404


@pytest.mark.asyncio
async def test_equivalence_405_wrong_method_delegates_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-POST methods match native 405 status, Allow header, and error body."""
    fast_app, native_app = _build_app_pair()
    for method in ("GET", "DELETE"):
        fast_resp, native_resp = await _run_dual(
            monkeypatch,
            fast_app,
            native_app,
            method=method,
            headers={"Authorization": f"Bearer {_VALID_KEY}"},
            expect_mode="delegate",
        )
        _assert_equivalent(fast_resp, native_resp)
        assert fast_resp.status_code == 405


@pytest.mark.asyncio
async def test_equivalence_413_body_too_large(monkeypatch: pytest.MonkeyPatch) -> None:
    """Oversized request bodies return identical 413 responses through middleware."""
    monkeypatch.setenv("REQUEST_MAX_BODY_MB", "1")
    get_settings.cache_clear()
    fast_app, native_app = _build_app_pair()
    oversized = (
        b'{"model":"demo-model","messages":[{"role":"user","content":"'
        + (b"a" * (1024 * 1024 + 64))
        + b'"}]}'
    )
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={
            "Authorization": f"Bearer {_VALID_KEY}",
            "Content-Type": "application/json",
        },
        content=oversized,
        expect_mode="middleware",
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 413


@pytest.mark.asyncio
async def test_equivalence_429_concurrency_and_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-user concurrency exhaustion and daily spend quota exhaustion return identical 429s."""
    payload = {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]}

    # 1. Per-user concurrency limit exhausted -> 429
    fast_app, native_app = _build_app_pair(concurrency_limits={"free": 1})
    for app in (fast_app, native_app):
        limiter = app.state.services.user_concurrency_limiter
        assert limiter is not None
        granted, _, _ = await limiter.try_acquire("user-free", "free", True)
        assert granted
    try:
        fast_resp, native_resp = await _run_dual(
            monkeypatch,
            fast_app,
            native_app,
            headers={"Authorization": f"Bearer {_VALID_KEY}"},
            json_body=payload,
        )
        _assert_equivalent(fast_resp, native_resp)
        assert fast_resp.status_code == 429
    finally:
        for app in (fast_app, native_app):
            app.state.services.user_concurrency_limiter.release("user-free")

    # 2. Daily spend quota exceeded -> 429, with one time to midnight for both.
    monkeypatch.setattr("serving.quota.seconds_until_utc_midnight", lambda *_: 3600)
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_OVER_QUOTA_KEY}"},
        json_body=payload,
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 429
    assert fast_resp.headers["retry-after"] == "3600"


@pytest.mark.asyncio
async def test_equivalence_503_database_busy_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """``DatabaseBusyError`` during auth lookup returns identical 503 + Retry-After."""
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_BUSY_KEY}"},
        json_body={"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 503
    assert "retry-after" in fast_resp.headers


@pytest.mark.asyncio
async def test_equivalence_experiment_capture_lifecycle_success_error_and_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Experiment capture (``scope="request"``) records identical take/primary_ended across 200, error, and stream."""
    from serving.experiments import edge as exp_edge

    async def _fake_take(
        runner: _FakeExperimentRunner, _request: Any, _user_ctx: Any, surface: str
    ) -> str:
        return runner.next_fork(surface)

    monkeypatch.setattr(comp_mod, "_experiment_take", _fake_take)
    monkeypatch.setattr(exp_edge, "_take", _fake_take)

    # 1. 200 plain chat
    fast_log: list[tuple[str, Any]] = []
    native_log: list[tuple[str, Any]] = []
    fast_app, native_app = _build_app_pair(experiment_logs=(fast_log, native_log))
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body={"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_log == native_log == [("take", ("chat", "fork-1")), ("ended", ("fork-1", None))]

    # 2. HTTPException 400 error -> arm failure recorded identically
    fast_log.clear()
    native_log.clear()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body={"model": "demo-model"},  # missing messages -> 400
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 400
    assert fast_log == native_log
    assert fast_log[0] == ("take", ("chat", "fork-2"))
    assert fast_log[1][0] == "ended"
    assert fast_log[1][1][1] is not None

    # 3. Streaming response -> primary_ended fires after stream completes
    fast_log.clear()
    native_log.clear()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body={
            "model": "demo-model",
            "messages": [{"role": "user", "content": "stream"}],
            "stream": True,
        },
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_log == native_log == [("take", ("chat", "fork-3")), ("ended", ("fork-3", None))]


@pytest.mark.asyncio
async def test_equivalence_unstarted_stream_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unstarted ``ChatStream`` registered in ``_streams`` is closed identically on failure."""
    fast_closed: list[bool] = []
    native_closed: list[bool] = []

    class _FakeUnstartedStream:
        def __init__(self, bucket: list[bool]) -> None:
            self._bucket = bucket

        async def close_if_unstarted(self) -> None:
            self._bucket.append(True)

    fast_app, native_app = _build_app_pair()

    async def _run_with_stream(app: FastAPI, bucket: list[bool]) -> httpx.Response:
        async def _raising_serve(_body: Any, _req: Any, _resp: Any, **kwargs: Any) -> Any:
            kwargs["streams"].append(_FakeUnstartedStream(bucket))
            raise HTTPException(status_code=502, detail="upstream failed before stream start")

        with monkeypatch.context() as mp:
            mp.setattr(comp_mod, "serve_chat_http", _raising_serve)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                return await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {_VALID_KEY}"},
                    json={"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
                )

    fast_resp = await _run_with_stream(fast_app, fast_closed)
    native_resp = await _run_with_stream(native_app, native_closed)
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 502
    assert fast_closed == [True]
    assert native_closed == [True]


@pytest.mark.asyncio
async def test_equivalence_client_disconnect_499_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Client disconnect during stream priming returns 499 and releases concurrency & stream identically."""
    ClientDisconnectedError = comp_mod.ClientDisconnectedError

    fast_app, native_app = _build_app_pair(concurrency_limits={"free": 1})
    fast_closed: list[bool] = []
    native_closed: list[bool] = []

    async def _run_disconnect(app: FastAPI, closed_bucket: list[bool]) -> httpx.Response:
        async def _disconnecting_await(_request: Any, coro: Any) -> Any:
            if coro.__name__ == "execute_chat":
                return await coro  # the client leaves later, during priming
            coro.close()
            raise ClientDisconnectedError()

        orig_aclose = ChatStream.aclose

        async def _spy_aclose(self: ChatStream) -> None:
            closed_bucket.append(True)
            await orig_aclose(self)

        with monkeypatch.context() as mp:
            mp.setattr(comp_mod, "await_while_connected", _disconnecting_await)
            mp.setattr(ChatStream, "aclose", _spy_aclose)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                return await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {_VALID_KEY}"},
                    json={
                        "model": "demo-model",
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": True,
                    },
                )

    fast_resp = await _run_disconnect(fast_app, fast_closed)
    native_resp = await _run_disconnect(native_app, native_closed)
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 499
    assert fast_closed == native_closed
    assert len(fast_closed) >= 1
    for app in (fast_app, native_app):
        limiter = app.state.services.user_concurrency_limiter
        assert limiter is not None
        granted, _, _ = await limiter.try_acquire("user-free", "free", True)
        assert granted
        limiter.release("user-free")


@pytest.mark.asyncio
async def test_equivalence_active_live_table_embedding_adapters_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_FastChatRoute`` passes ``{}`` for ``embedding_adapters`` when ``live_routing_table`` is active."""
    seen_fast: list[dict[str, Any]] = []
    seen_native: list[dict[str, Any]] = []

    orig_admit = comp_mod.admit_interactive_request

    @contextlib.asynccontextmanager
    async def _spy_admit_fast(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        seen_fast.append(dict(kwargs.get("embedding_adapters") or {}))
        async with orig_admit(*args, **kwargs) as admission:
            yield admission

    @contextlib.asynccontextmanager
    async def _spy_admit_native(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        seen_native.append(dict(kwargs.get("embedding_adapters") or {}))
        async with orig_admit(*args, **kwargs) as admission:
            yield admission

    fast_app, native_app = _build_app_pair(
        embedding_adapters={"stale-embed": object()},
        activate_live_table=True,
    )

    from serving.servers import concurrency as concurrency_mod

    with monkeypatch.context() as mp:
        mp.setattr(comp_mod, "admit_interactive_request", _spy_admit_fast)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fast_app),
            base_url="http://testserver",
        ) as client:
            r_fast = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {_VALID_KEY}"},
                json={"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
            )

    with monkeypatch.context() as mp:
        mp.setattr(concurrency_mod, "admit_interactive_request", _spy_admit_native)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=native_app),
            base_url="http://testserver",
        ) as client:
            r_native = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {_VALID_KEY}"},
                json={"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
            )

    assert r_fast.status_code == r_native.status_code
    assert seen_fast == [{}]
    assert seen_native == [{}]


@pytest.mark.asyncio
async def test_live_uvicorn_tcp_socket_content_length_and_sse_framing() -> None:
    """Real ``uvicorn.Server`` TCP socket verifies HTTP/1.1 Content-Length and SSE framing with zero errors."""
    mode: dict[str, str] = {"variant": "fast"}

    def _response_factory(kwargs: dict[str, Any]) -> dict[str, Any]:
        if mode["variant"] == "fallback":
            return {
                "id": "chatcmpl-uvicorn-fallback",
                "object": "chat.completion",
                "created": "1700000010",  # str -> int forces Pydantic JSONResponse fallback
                "model": kwargs.get("model") or "demo-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "uvicorn fallback body"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            }
        return {
            "id": "chatcmpl-uvicorn-fast",
            "object": "chat.completion",
            "created": 1700000010,
            "model": kwargs.get("model") or "demo-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "uvicorn fast msgspec body"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9},
        }

    app = FastAPI()
    _wire_production_middlewares_and_handlers(app)
    app.include_router(comp_mod.router)
    app.state.services = _build_services(
        adapter=_FakeAdapter(provider="live-prov", response_factory=_response_factory),
    )
    assert app.dependency_overrides == {}

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(16)

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while not server.started:
            if time.monotonic() > deadline:
                raise TimeoutError("uvicorn server did not start within 10s")
            await asyncio.sleep(0.02)

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as client:
            # 1. Fast-encoded msgspec 200 JSON over real HTTP/1.1 TCP socket
            mode["variant"] = "fast"
            r_fast = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {_ADMIN_KEY}", "X-Probe": "synthetic"},
                json={"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r_fast.status_code == 200
            assert r_fast.headers["x-provider"] == "live-prov"
            assert int(r_fast.headers["content-length"]) == len(r_fast.content) > 0
            assert r_fast.json()["id"] == "chatcmpl-uvicorn-fast"

            # 2. Pydantic JSONResponse fallback 200 over real HTTP/1.1 TCP socket
            mode["variant"] = "fallback"
            r_fallback = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {_ADMIN_KEY}", "X-Probe": "synthetic"},
                json={"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r_fallback.status_code == 200
            assert r_fallback.headers["x-provider"] == "live-prov"
            assert int(r_fallback.headers["content-length"]) == len(r_fallback.content) > 0
            assert r_fallback.json()["id"] == "chatcmpl-uvicorn-fallback"

            # 3. SSE streaming response over real HTTP/1.1 TCP socket (chunked, no Content-Length: 0 bug)
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {_ADMIN_KEY}", "X-Probe": "synthetic"},
                json={
                    "model": "demo-model",
                    "messages": [{"role": "user", "content": "stream"}],
                    "stream": True,
                },
            ) as r_sse:
                assert r_sse.status_code == 200
                assert r_sse.headers["x-provider"] == "live-prov"
                assert "content-length" not in r_sse.headers
                assert r_sse.headers.get("transfer-encoding", "").lower() == "chunked"
                body_bytes = await r_sse.aread()
                assert b"data: [DONE]\n\n" in body_bytes
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


@pytest.mark.asyncio
async def test_equivalence_non_empty_dependency_overrides_delegates_to_super(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``app.dependency_overrides`` is non-empty, ``_FastChatRoute`` delegates to ``APIRoute.handle``."""
    from serving.servers.auth import verify_api_key

    fast_app, native_app = _build_app_pair()

    async def _override_auth() -> dict[str, Any]:
        return {
            "user_id": "override-user",
            "role": "admin",
            "authenticated": True,
            "quota_daily_cost_usd": 100.0,
        }

    fast_app.dependency_overrides[verify_api_key] = _override_auth
    native_app.dependency_overrides[verify_api_key] = _override_auth

    super_calls = 0
    orig_api_route_handle = APIRoute.handle

    async def _spy_super(self: APIRoute, scope: Any, receive: Any, send: Any) -> None:
        nonlocal super_calls
        if isinstance(self, _FastChatRoute):
            super_calls += 1
        await orig_api_route_handle(self, scope, receive, send)

    monkeypatch.setattr(APIRoute, "handle", _spy_super)
    payload = {"model": "demo-model", "messages": [{"role": "user", "content": "override ok"}]}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fast_app),
        base_url="http://testserver",
    ) as fast_client:
        fast_resp = await fast_client.post("/v1/chat/completions", json=payload)

    with monkeypatch.context() as native_patch:
        native_patch.setattr(comp_mod, "_fast_encode_chat_completion", lambda _body: None)
        native_patch.setattr(comp_mod, "_fast_parse_chat_request", lambda _body: None)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=native_app),
            base_url="http://testserver",
        ) as native_client:
            native_resp = await native_client.post("/v1/chat/completions", json=payload)

    assert super_calls == 1
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 200


@pytest.mark.asyncio
async def test_equivalence_cors_with_and_without_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """``SettingsCORSMiddleware`` emits identical CORS headers with Origin and skips them without."""
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://app.example.com")
    get_settings.cache_clear()
    fast_app, native_app = _build_app_pair()
    payload = {"model": "demo-model", "messages": [{"role": "user", "content": "cors check"}]}

    # 1. Allowed Origin on POST /v1/chat/completions (runs _FastChatRoute fast path)
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={
            "Authorization": f"Bearer {_VALID_KEY}",
            "Origin": "https://app.example.com",
        },
        json_body=payload,
        expect_mode="fast",
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 200
    assert fast_resp.headers["access-control-allow-origin"] == "https://app.example.com"
    assert fast_resp.headers["access-control-allow-credentials"] == "true"
    assert "origin" in fast_resp.headers.get("vary", "").lower()

    # 2. Disallowed Origin on POST /v1/chat/completions -> identical omission of allow-origin
    fast_bad, native_bad = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={
            "Authorization": f"Bearer {_VALID_KEY}",
            "Origin": "https://evil.example.net",
        },
        json_body=payload,
        expect_mode="fast",
    )
    _assert_equivalent(fast_bad, native_bad)
    assert fast_bad.status_code == 200
    assert "access-control-allow-origin" not in fast_bad.headers

    # 3. No Origin header -> SettingsCORSMiddleware fast path matches native identically
    fast_no_origin, native_no_origin = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body=payload,
        expect_mode="fast",
    )
    _assert_equivalent(fast_no_origin, native_no_origin)
    assert fast_no_origin.status_code == 200
    assert "access-control-allow-origin" not in fast_no_origin.headers

    # 4. CORS preflight OPTIONS with allowed Origin -> handled identically by middleware
    fast_opt, native_opt = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        method="OPTIONS",
        headers={
            "Origin": "https://app.example.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
        expect_mode="middleware",
    )
    _assert_equivalent(fast_opt, native_opt)
    assert fast_opt.status_code == 200
    assert fast_opt.headers["access-control-allow-origin"] == "https://app.example.com"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_role", ["bad", [], {}, None])
async def test_equivalence_400_unhashable_or_invalid_message_role(
    monkeypatch: pytest.MonkeyPatch,
    bad_role: Any,
) -> None:
    """Invalid or unhashable message ``role`` (e.g. ``[]``, ``{}``, ``123``) returns 400, never 500."""
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body={
            "model": "demo-model",
            "messages": [{"role": bad_role, "content": "hi"}],
        },
        expect_mode="fast",
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 400


@pytest.mark.asyncio
async def test_native_fastapi_deps_yield_lifecycle_and_single_call_factory_caching() -> None:
    """Native ``deps.py`` preserves FastAPI ``yield`` enter/exit lifecycle and per-request caching."""

    from fastapi import Depends

    from serving.servers.deps import get_log_store, get_router, get_services

    app = FastAPI()
    events: list[str] = []

    async def _yield_services() -> AsyncIterator[Any]:
        events.append("enter")
        try:
            yield SimpleNamespace(router="router", log_store="store")
        finally:
            events.append("exit")

    @app.get("/probe-deps")
    async def _probe_deps(
        router: Any = Depends(get_router),
        store: Any = Depends(get_log_store),
    ) -> list[Any]:
        return [router, store]

    app.dependency_overrides[get_services] = _yield_services
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        r_yield = await client.get("/probe-deps")
        assert r_yield.status_code == 200
        assert r_yield.json() == ["router", "store"]
        assert events == ["enter", "exit"]

        def _factory_services() -> Any:
            events.append("create")
            return SimpleNamespace(router="router", log_store="store")

        events.clear()
        app.dependency_overrides[get_services] = _factory_services
        r_factory = await client.get("/probe-deps")
        assert r_factory.status_code == 200
        assert r_factory.json() == ["router", "store"]
        assert events == ["create"]

    # Also verify get_services yield override works end-to-end on POST /v1/chat/completions
    chat_app, _ = _build_app_pair()
    chat_services_obj = chat_app.state.services
    chat_events: list[str] = []

    async def _yield_chat_services() -> AsyncIterator[Any]:
        chat_events.append("enter")
        try:
            yield chat_services_obj
        finally:
            chat_events.append("exit")

    chat_app.dependency_overrides[get_services] = _yield_chat_services
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=chat_app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        r_chat = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_VALID_KEY}"},
            json={"model": "demo-model", "messages": [{"role": "user", "content": "yield ok"}]},
        )
        assert r_chat.status_code == 200
        assert chat_events == ["enter", "exit"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field_name",
    ["temperature", "top_p", "min_p", "frequency_penalty", "presence_penalty"],
)
async def test_equivalence_400_huge_integer_float_overflow(
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
) -> None:
    """Huge integers (``10**400``) that overflow ``float()`` fall back to Pydantic 400, never 500."""
    fast_app, native_app = _build_app_pair()
    fast_resp, native_resp = await _run_dual(
        monkeypatch,
        fast_app,
        native_app,
        headers={"Authorization": f"Bearer {_VALID_KEY}"},
        json_body={
            "model": "demo-model",
            "messages": [{"role": "user", "content": "hi"}],
            field_name: 10**400,
        },
        expect_mode="fast",
    )
    _assert_equivalent(fast_resp, native_resp)
    assert fast_resp.status_code == 400
