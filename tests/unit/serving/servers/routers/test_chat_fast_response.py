"""Parity and guardrail tests for fast chat response serialization and short-path helpers."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import Response

from serving.schemas import ChatCompletionResponse
from serving.servers.routers.completions import (
    ChatResponse,
    _fast_encode_chat_completion,
    render_chat_http,
)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(
            {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "glm-4.6",
                "system_fingerprint": "fp-strip-me",
                "service_tier": "default",
                "provider": "openai",
                "_routing": {"endpoint_id": "ep-1"},
                "_matched_stop": "\n",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "hello",
                            "refusal": None,
                            "extra_msg_field": "strip-me",
                        },
                        "finish_reason": "stop",
                        "extra_choice_field": 123,
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                    "prompt_tokens_details": {"cached_tokens": 2},
                    "cost_usd": 0.00012345,
                    "quota": {
                        "scope": "account",
                        "window": "day",
                        "quota_usd": 10.0,
                        "spent_usd": 1.25,
                        "remaining_usd": 8.75,
                        "reset_at": "2026-12-28T00:00:00+00:00",
                    },
                },
            },
            id="usd-with-extra-fields-stripped",
        ),
        pytest.param(
            {
                "id": "chatcmpl-2",
                "created": 1700000001,
                "model": "qwen-max",
                "choices": [
                    {
                        "index": 0,
                        "message": {},
                    }
                ],
            },
            id="defaults-object-role-content",
        ),
        pytest.param(
            {
                "id": "chatcmpl-3",
                "object": "chat.completion",
                "created": 1700000002,
                "model": "deepseek-r1",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "step by step",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": "{}"},
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                        "logprobs": {"content": [{"token": "a", "logprob": -0.1}]},
                    }
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "total_tokens": 150,
                    "reasoning_tokens": 30,
                    "cache_read_tokens": 20,
                    "cache_write_tokens": 5,
                    "cost_usd": 0.01,
                    "cost": 0.0725,
                    "currency": "CNY",
                    "quota": {
                        "scope": "project",
                        "window": "month",
                        "quota_usd": 100.0,
                        "spent_usd": 10.0,
                        "remaining_usd": 90.0,
                        "reset_at": "2027-01-01T00:00:00+00:00",
                        "quota": 725.0,
                        "spent": 72.5,
                        "remaining": 652.5,
                        "currency": "CNY",
                    },
                },
            },
            id="cny-native-tool-calls-reasoning-logprobs-none-content",
        ),
    ],
)
def test_fast_encode_chat_completion_matches_pydantic_exactly(payload):
    encoded = _fast_encode_chat_completion(payload)
    assert encoded is not None
    expected_model = ChatCompletionResponse.model_validate(payload)
    expected_dict = expected_model.model_dump(exclude_none=True)
    actual_dict = json.loads(encoded)
    assert actual_dict == expected_dict
    assert list(actual_dict.keys()) == list(expected_dict.keys())
    if "usage" in expected_dict:
        assert list(actual_dict["usage"].keys()) == list(expected_dict["usage"].keys())
        if "quota" in expected_dict["usage"]:
            assert list(actual_dict["usage"]["quota"].keys()) == list(
                expected_dict["usage"]["quota"].keys()
            )


def test_fast_encode_falls_back_to_none_for_non_chat_or_coercible_payloads():
    # Text completion response (used by /v1/completions) must not use chat fast encoder.
    assert (
        _fast_encode_chat_completion(
            {"id": "cmpl-1", "object": "text_completion", "created": 1, "model": "m", "choices": []}
        )
        is None
    )
    # Stringified integer requires Pydantic coercion fallback.
    assert (
        _fast_encode_chat_completion({"id": "c", "created": "123", "model": "m", "choices": []})
        is None
    )
    # Non-dict falls back cleanly.
    assert _fast_encode_chat_completion("not-a-dict") is None


@pytest.mark.asyncio
async def test_render_chat_http_fast_path_preserves_response_headers():
    http_response = Response()
    http_response.headers["X-Custom"] = "preserved"
    outcome = ChatResponse(
        body={
            "id": "chatcmpl-hdr",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        },
        provider_header="openai",
    )
    rendered = await render_chat_http(
        outcome, SimpleNamespace(), http_response, fast_chat_response=True
    )
    assert isinstance(rendered, Response)
    assert rendered.status_code == 200
    assert rendered.headers["x-provider"] == "openai"
    assert rendered.headers["x-custom"] == "preserved"
    assert rendered.headers["content-length"] == str(len(rendered.body))
    assert rendered.headers["content-length"] != "0"
    assert json.loads(rendered.body)["id"] == "chatcmpl-hdr"


def test_fast_encode_chat_completion_falls_back_on_lone_surrogates():
    """``_fast_encode_chat_completion`` returns ``None`` cleanly on lone UTF-16 surrogates."""
    payload = {
        "id": "chatcmpl-surrogate",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "demo",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "bad\ud800surrogate"},
                "finish_reason": "stop",
            }
        ],
    }
    assert _fast_encode_chat_completion(payload) is None


def test_fast_parse_chat_request_matches_pydantic_and_falls_back_safely():
    """_fast_parse_chat_request matches ChatCompletionRequest validation and falls back on complex/invalid inputs."""
    from serving.schemas import ChatCompletionRequest
    from serving.servers.routers.completions import _fast_parse_chat_request

    valid_bodies = [
        {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "hi"}],
        },
        {
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": "be brief", "extra_ignored": 123},
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
                {"role": "assistant", "content": "world", "reasoning_content": "thought"},
                {"role": "tool", "content": "42", "tool_call_id": "tc1", "name": "calc"},
            ],
            "stream": False,
            "temperature": 0,
            "top_p": 1,
            "top_k": 40,
            "min_p": 0.05,
            "max_tokens": 128,
            "max_completion_tokens": 64,
            "stop": ["END", "STOP"],
            "seed": 7,
            "frequency_penalty": 0.2,
            "presence_penalty": -0.1,
            "logprobs": True,
            "top_logprobs": 5,
            "reasoning_effort": "low",
            "parallel_tool_calls": True,
            "unknown_top_level": "ignored",
        },
    ]
    for body in valid_bodies:
        parsed = _fast_parse_chat_request(body)
        assert parsed is not None
        fast_req, fast_msgs = parsed
        pyd_req = ChatCompletionRequest.model_validate(body)
        pyd_msgs = pyd_req.model_dump(include={"messages"})["messages"]
        assert fast_msgs == pyd_msgs
        for attr in (
            "model",
            "stream",
            "temperature",
            "top_p",
            "top_k",
            "min_p",
            "max_tokens",
            "max_completion_tokens",
            "stop",
            "seed",
            "frequency_penalty",
            "presence_penalty",
            "logprobs",
            "top_logprobs",
            "reasoning_effort",
            "parallel_tool_calls",
        ):
            assert getattr(fast_req, attr) == getattr(pyd_req, attr), attr

    # Must return None (delegate to Pydantic) on complex, developer-role, or invalid bodies.
    fallback_bodies = [
        "not-a-dict",
        {"model": 123, "messages": []},
        {"model": "m", "messages": [{"role": "developer", "content": "sys"}]},
        {"model": "m", "messages": [{"role": "invalid", "content": "x"}]},
        {"model": "m", "messages": [{"role": "assistant", "tool_calls": [{"id": "1"}]}]},
        {
            "model": "m",
            "messages": [
                {"role": "user", "content": [{"type": "file", "file": {"file_id": "file-abc"}}]}
            ],
        },
        {"model": "m", "messages": [], "tools": [{"type": "function", "function": {"name": "f"}}]},
        {"model": "m", "messages": [], "response_format": {"type": "json_object"}},
        {"model": "m", "messages": [], "thinking": {"type": "enabled"}},
        {"model": "m", "messages": [], "logprob_token_ids": [1, 2]},
        {"model": "m", "messages": [], "temperature": 2.5},
        {"model": "m", "messages": [], "temperature": float("nan")},
        {"model": "m", "messages": [], "temperature": True},
        {"model": "m", "messages": [], "max_tokens": 0},
        {"model": "m", "messages": [], "max_tokens": True},
        {"model": "m", "messages": [], "top_logprobs": 21},
    ]
    for body in fallback_bodies:
        assert _fast_parse_chat_request(body) is None, body


@pytest.mark.asyncio
async def test_fast_chat_route_zero_overrides_lifecycle_and_fallbacks(monkeypatch):
    """_FastChatRoute handles 200, 405, 429, fallback dict, stream cleanup, and experiments without overrides."""
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from serving.servers import auth as auth_mod
    from serving.servers.concurrency import UserConcurrencyLimiter, static_limits_provider
    from serving.servers.routers import completions as comp_mod

    # 1. Auth disabled -> zero dependency_overrides exercises _FastChatRoute fast path directly.
    monkeypatch.setattr(auth_mod, "is_user_auth_enabled", lambda: False)

    limiter = UserConcurrencyLimiter(
        static_limits_provider({"free": 1, "pro": 1, "internal": 1, "admin": 1})
    )

    class _FakeRouter:
        def __init__(self) -> None:
            self.routes: dict = {}

        async def chat_completion(self, **_kwargs):
            return {
                "id": "chatcmpl-fastroute",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "demo",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hello"},
                        "finish_reason": "stop",
                    }
                ],
                "_routing": {"provider": "demo-prov", "endpoint_id": "demo:local"},
            }

    events: list[str] = []

    class _FakeExperimentRunner:
        def watching(self) -> bool:
            return True

        def primary_ended(self, fork, *, arm=None) -> None:
            events.append(f"ended:{fork}:{arm is not None}")

    async def _fake_take(runner, request, user_ctx, surface):
        events.append(f"take:{surface}")
        return "fork-1"

    app = FastAPI()
    app.include_router(comp_mod.router)
    app.state.services = SimpleNamespace(
        operational_store=None,
        log_store=None,
        user_concurrency_limiter=limiter,
        router=_FakeRouter(),
        model_concurrency_resolver=None,
        embedding_adapters={},
        model_visibility_resolver=None,
        model_router_registry=None,
        cost_tracker=None,
        completions_logger=None,
        pricing_lookup=None,
        runtime_settings=None,
        experiment_runner=None,
    )

    # 405 Method Not Allowed delegates cleanly to FastAPI.
    client = TestClient(app)
    r405 = client.get("/v1/chat/completions")
    assert r405.status_code == 405

    # Pre-fill concurrency slot -> _FastChatRoute enforces 429 before handler runs.
    granted, _, _ = await limiter.try_acquire("anonymous", "admin", True)
    assert granted
    try:
        r429 = client.post(
            "/v1/chat/completions",
            json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r429.status_code == 429
    finally:
        limiter.release("anonymous")

    # Active experiment runner + fallback dict (when _fast_encode returns None) + X-Provider preserved.
    app.state.services.experiment_runner = _FakeExperimentRunner()
    monkeypatch.setattr(comp_mod, "_experiment_take", _fake_take)

    async def _fake_serve_chat_http(_body, _request, http_response, **kwargs):
        http_response.headers["X-Provider"] = "demo-prov"
        return {
            "id": "chatcmpl-fallback",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "demo",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "from-fallback"},
                    "finish_reason": "stop",
                }
            ],
        }

    monkeypatch.setattr(comp_mod, "serve_chat_http", _fake_serve_chat_http)
    fast_fallback_calls = 0
    orig_get_route_handler = comp_mod._FastChatRoute.get_route_handler

    def _spy_get_route_handler(self):
        nonlocal fast_fallback_calls
        fast_fallback_calls += 1
        return orig_get_route_handler(self)

    monkeypatch.setattr(comp_mod._FastChatRoute, "get_route_handler", _spy_get_route_handler)
    r200 = client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r200.status_code == 200
    assert r200.headers["x-provider"] == "demo-prov"
    assert r200.headers["content-length"] == str(len(r200.content))
    assert r200.json()["id"] == "chatcmpl-fallback"
    assert events == ["take:chat", "ended:fork-1:False"]
    assert fast_fallback_calls == 0

    # Also test fast-encoded Response path directly through _FastChatRoute: Content-Length must match body bytes, not 0.
    async def _fast_response_serve(_body, _request, http_response, **kwargs):
        return await comp_mod.render_chat_http(
            comp_mod.ChatResponse(
                body={
                    "id": "chatcmpl-fastlen",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "demo",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "exact length"},
                            "finish_reason": "stop",
                        }
                    ],
                },
                provider_header="fast-prov",
            ),
            _request,
            http_response,
            fast_chat_response=True,
        )

    monkeypatch.setattr(comp_mod, "serve_chat_http", _fast_response_serve)
    r_fast = client.post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_fast.status_code == 200
    assert r_fast.headers["x-provider"] == "fast-prov"
    assert r_fast.headers["content-length"] == str(len(r_fast.content))
    assert int(r_fast.headers["content-length"]) > 0
    assert r_fast.json()["id"] == "chatcmpl-fastlen"

    # Extra router-level dependency forces delegation to super().handle so router deps run.
    extra_dep_ran = []

    def _extra_dep():
        extra_dep_ran.append(True)

    app_with_dep = FastAPI()
    app_with_dep.include_router(comp_mod.router, dependencies=[Depends(_extra_dep)])
    app_with_dep.state.services = app.state.services
    r_dep = TestClient(app_with_dep).post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_dep.status_code == 200
    assert extra_dep_ran == [True]
    assert fast_fallback_calls >= 1


@pytest.mark.asyncio
async def test_fast_chat_route_closes_unstarted_stream_and_notifies_experiment_on_error(
    monkeypatch,
):
    """_FastChatRoute closes unstarted streams and reports failed arm to experiment runner on exception."""
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from serving.servers import auth as auth_mod
    from serving.servers.routers import completions as comp_mod

    monkeypatch.setattr(auth_mod, "is_user_auth_enabled", lambda: False)

    closed = []
    ended = []

    class _FakeStream:
        async def close_if_unstarted(self) -> None:
            closed.append(True)

    class _FakeRunner:
        def watching(self) -> bool:
            return True

        def primary_ended(self, fork, *, arm=None) -> None:
            ended.append((fork, arm))

    async def _fake_take(runner, request, user_ctx, surface):
        return "fork-err"

    async def _boom(_body, _request, _http_response, *, streams, **kwargs):
        streams.append(_FakeStream())
        raise HTTPException(status_code=503, detail="upstream down")

    monkeypatch.setattr(comp_mod, "_experiment_take", _fake_take)
    monkeypatch.setattr(comp_mod, "serve_chat_http", _boom)

    app = FastAPI()
    app.include_router(comp_mod.router)
    app.state.services = SimpleNamespace(
        operational_store=None,
        log_store=None,
        user_concurrency_limiter=None,
        router=None,
        model_concurrency_resolver=None,
        embedding_adapters={},
        model_visibility_resolver=None,
        model_router_registry=None,
        cost_tracker=None,
        completions_logger=None,
        pricing_lookup=None,
        runtime_settings=None,
        experiment_runner=_FakeRunner(),
    )

    resp = TestClient(app).post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 503
    assert closed == [True]
    assert len(ended) == 1 and ended[0][0] == "fork-err" and ended[0][1] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [201, 204, 205, 304, 102])
async def test_render_chat_http_preserves_multiple_set_cookie_and_bodyless_statuses(status_code):
    """Fast response path preserves repeated Set-Cookie headers and omits bodies on 1xx/204/205/304."""
    http_response = Response()
    http_response.raw_headers.clear()
    http_response.set_cookie("k1", "x")
    http_response.set_cookie("k2", "y")
    http_response.status_code = status_code

    outcome = ChatResponse(
        body={
            "id": "chatcmpl-multi",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        },
        provider_header="openai",
    )
    rendered = await render_chat_http(
        outcome, SimpleNamespace(), http_response, fast_chat_response=True
    )
    assert isinstance(rendered, Response)
    assert rendered.status_code == status_code
    assert rendered.headers.getlist("set-cookie") == [
        "k1=x; Path=/; SameSite=lax",
        "k2=y; Path=/; SameSite=lax",
    ]
    assert rendered.headers["x-provider"] == "openai"
    if status_code == 201:
        assert json.loads(rendered.body)["id"] == "chatcmpl-multi"
        assert rendered.headers["content-length"] == str(len(rendered.body))
    else:
        assert rendered.body == b""
        assert "content-type" not in rendered.headers
        assert "content-length" not in rendered.headers


@pytest.mark.asyncio
async def test_fast_chat_route_and_override_match_native_multi_cookie_and_bodyless_status(
    monkeypatch,
):
    """Dependency-overridden and fallback _FastChatRoute paths match native FastAPI headers/body."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from serving.servers import auth as auth_mod
    from serving.servers.deps import get_services
    from serving.servers.routers import completions as comp_mod

    monkeypatch.setattr(auth_mod, "is_user_auth_enabled", lambda: False)

    # OpenAPI parameters for /v1/chat/completions must not include any internal fast-route flag.
    schema_app = FastAPI()
    schema_app.include_router(comp_mod.router)
    params = schema_app.openapi()["paths"]["/v1/chat/completions"]["post"].get("parameters", [])
    assert not any("fast_chat" in str(p.get("name", "")) for p in params)

    sample_body = {
        "id": "chatcmpl-2593",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "demo",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
    }

    async def _fake_serve(_body, request, http_response, *, fast_chat_response=False, **_kw):
        # Fallback path via _FastChatRoute (when _fast_encode returns None) still keeps cookies/204.
        return await comp_mod.render_chat_http(
            comp_mod.ChatResponse(body=sample_body, provider_header="prov"),
            request,
            http_response,
            fast_chat_response=fast_chat_response,
        )

    monkeypatch.setattr(comp_mod, "serve_chat_http", _fake_serve)

    base_services = SimpleNamespace(
        operational_store=None,
        log_store=None,
        user_concurrency_limiter=None,
        router=None,
        model_concurrency_resolver=None,
        embedding_adapters={},
        model_visibility_resolver=None,
        model_router_registry=None,
        cost_tracker=None,
        completions_logger=None,
        pricing_lookup=None,
        runtime_settings=None,
        experiment_runner=None,
    )

    for status in (201, 204, 304):
        app = FastAPI()
        app.include_router(comp_mod.router)
        app.state.services = base_services

        async def _override(response: Response, _status: int = status):
            response.set_cookie("k1", "x")
            response.set_cookie("k2", "y")
            response.status_code = _status
            return base_services

        app.dependency_overrides[get_services] = _override
        resp = TestClient(app).post(
            "/v1/chat/completions",
            json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == status
        assert len(resp.headers.get_list("set-cookie")) == 2
        if status == 201:
            assert resp.json()["id"] == "chatcmpl-2593"
        else:
            assert resp.content == b""

    # Direct _FastChatRoute fallback (when _fast_encode_chat_completion returns None) also
    # preserves multiple Set-Cookie headers and bodyless 204 responses.
    async def _fallback_serve(_body, _request, http_response, **_kw):
        http_response.set_cookie("k1", "x")
        http_response.set_cookie("k2", "y")
        http_response.status_code = 204
        return sample_body

    monkeypatch.setattr(comp_mod, "serve_chat_http", _fallback_serve)
    monkeypatch.setattr(comp_mod, "_fast_encode_chat_completion", lambda _b: None)

    fast_app = FastAPI()
    fast_app.include_router(comp_mod.router)
    fast_app.state.services = base_services
    resp_fast = TestClient(fast_app).post(
        "/v1/chat/completions",
        json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp_fast.status_code == 204
    assert resp_fast.content == b""
    assert len(resp_fast.headers.get_list("set-cookie")) == 2


@pytest.mark.asyncio
async def test_custom_content_type_preserved_on_201_and_omitted_on_205_fast_and_fallback(
    monkeypatch,
):
    """Custom Content-Type survives on 201 and 205 emits 0 bytes on both fast and fallback paths."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from serving.servers import auth as auth_mod
    from serving.servers.routers import completions as comp_mod

    monkeypatch.setattr(auth_mod, "is_user_auth_enabled", lambda: False)

    sample_body = {
        "id": "chatcmpl-ct",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "demo",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    }

    # 1. Direct render_chat_http fast path: 201 preserves custom Content-Type, 204/205 omit body/CT.
    outcome = ChatResponse(body=sample_body, provider_header="openai")
    for status in (201, 204, 205):
        r = Response(status_code=status)
        r.headers["Content-Type"] = "application/vnd.company+json"
        r.set_cookie("a", "1")
        r.set_cookie("b", "2")
        rendered = await render_chat_http(outcome, SimpleNamespace(), r, fast_chat_response=True)
        assert rendered.status_code == status
        assert len(rendered.headers.getlist("set-cookie")) == 2
        if status == 201:
            assert rendered.headers.getlist("content-type") == ["application/vnd.company+json"]
            assert len(rendered.body) > 0
            assert rendered.headers["content-length"] == str(len(rendered.body))
        else:
            assert rendered.body == b""
            assert rendered.headers.getlist("content-type") == []
            assert "content-length" not in rendered.headers

    # 2. _FastChatRoute fallback JSONResponse path also preserves custom Content-Type on 201 and 0B on 205.
    base_services = SimpleNamespace(
        operational_store=None,
        log_store=None,
        user_concurrency_limiter=None,
        router=None,
        model_concurrency_resolver=None,
        embedding_adapters={},
        model_visibility_resolver=None,
        model_router_registry=None,
        cost_tracker=None,
        completions_logger=None,
        pricing_lookup=None,
        runtime_settings=None,
        experiment_runner=None,
    )
    monkeypatch.setattr(comp_mod, "_fast_encode_chat_completion", lambda _b: None)

    for status in (201, 205):

        async def _fallback_serve(_body, _request, http_response, _st=status, **_kw):
            http_response.headers["Content-Type"] = "application/vnd.company+json"
            http_response.set_cookie("a", "1")
            http_response.set_cookie("b", "2")
            http_response.status_code = _st
            return sample_body

        monkeypatch.setattr(comp_mod, "serve_chat_http", _fallback_serve)
        app = FastAPI()
        app.include_router(comp_mod.router)
        app.state.services = base_services
        resp = TestClient(app).post(
            "/v1/chat/completions",
            json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == status
        assert len(resp.headers.get_list("set-cookie")) == 2
        if status == 201:
            assert resp.headers.get_list("content-type") == ["application/vnd.company+json"]
            assert resp.json()["id"] == "chatcmpl-ct"
        else:
            assert resp.content == b""
            assert "content-type" not in resp.headers
            assert "content-length" not in resp.headers


@pytest.mark.parametrize(
    ("mode", "status"),
    [("dependency", 201), ("override", 201), ("dependency", 204), ("override", 205)],
)
def test_fast_chat_route_native_dependency_and_override_paths_normalize_ct_and_bodyless(
    monkeypatch,
    mode: str,
    status: int,
):
    """Router Depends and dependency_overrides emit single custom CT on 201 and valid 0B 204/205."""
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from serving.servers import auth as auth_mod
    from serving.servers.deps import get_services
    from serving.servers.routers import completions as comp_mod

    monkeypatch.setattr(auth_mod, "is_user_auth_enabled", lambda: False)

    sample_body = {
        "id": "chatcmpl-native",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "demo",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    }
    services = SimpleNamespace(
        operational_store=None,
        log_store=None,
        user_concurrency_limiter=None,
        router=None,
        model_concurrency_resolver=None,
        embedding_adapters={},
        model_visibility_resolver=None,
        model_router_registry=None,
        cost_tracker=None,
        completions_logger=None,
        pricing_lookup=None,
        runtime_settings=None,
        experiment_runner=None,
    )

    async def _fake_serve(
        _body, request, http_response, *, fast_chat_response: bool = False, **_kw
    ):
        assert fast_chat_response is False
        return await render_chat_http(
            ChatResponse(body=sample_body, provider_header="prov"),
            request,
            http_response,
            fast_chat_response=fast_chat_response,
        )

    monkeypatch.setattr(comp_mod, "serve_chat_http", _fake_serve)

    async def _hook(response: Response):
        response.headers["content-type"] = "application/vnd.company+json"
        response.set_cookie("k1", "1")
        response.set_cookie("k2", "2")
        response.status_code = status
        return services

    app = FastAPI()
    app.state.services = services
    app.include_router(
        comp_mod.router,
        dependencies=[Depends(_hook)] if mode == "dependency" else [],
    )
    if mode == "override":
        app.dependency_overrides[get_services] = _hook

    with TestClient(app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json={"model": "demo", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert resp.status_code == status
    assert len(resp.headers.get_list("set-cookie")) == 2
    assert resp.headers.get("x-provider") == "prov"
    if status == 201:
        assert resp.headers.get_list("content-type") == ["application/vnd.company+json"]
        assert len(resp.content) > 0
        assert resp.headers.get_list("content-length") == [str(len(resp.content))]
        assert resp.json()["id"] == "chatcmpl-native"
    else:
        assert resp.content == b""
        assert resp.headers.get_list("content-type") == []
        assert resp.headers.get_list("content-length") == []


@pytest.mark.parametrize(
    ("mode", "status"), [("dependency", 201), ("override", 204), ("dependency", 205)]
)
def test_fast_chat_route_dependency_and_override_real_http_framing(
    monkeypatch,
    mode: str,
    status: int,
):
    """Real loopback uvicorn/h11 + http.client reads 201/204/205 cleanly without IncompleteRead."""
    import http.client
    import socket
    import threading
    import time

    import uvicorn
    from fastapi import Depends, FastAPI

    from serving.servers import auth as auth_mod
    from serving.servers.deps import get_services
    from serving.servers.routers import completions as comp_mod

    monkeypatch.setattr(auth_mod, "is_user_auth_enabled", lambda: False)

    sample_body = {
        "id": "chatcmpl-realhttp",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "demo",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    }
    services = SimpleNamespace(
        operational_store=None,
        log_store=None,
        user_concurrency_limiter=None,
        router=None,
        model_concurrency_resolver=None,
        embedding_adapters={},
        model_visibility_resolver=None,
        model_router_registry=None,
        cost_tracker=None,
        completions_logger=None,
        pricing_lookup=None,
        runtime_settings=None,
        experiment_runner=None,
    )

    async def _fake_serve(
        _body, request, http_response, *, fast_chat_response: bool = False, **_kw
    ):
        return await render_chat_http(
            ChatResponse(body=sample_body, provider_header="prov"),
            request,
            http_response,
            fast_chat_response=fast_chat_response,
        )

    monkeypatch.setattr(comp_mod, "serve_chat_http", _fake_serve)

    async def _hook(response: Response):
        if status == 201:
            response.headers["content-type"] = "application/vnd.company+json"
        response.set_cookie("k1", "1")
        response.set_cookie("k2", "2")
        response.status_code = status
        return services

    app = FastAPI()
    app.state.services = services
    app.include_router(
        comp_mod.router,
        dependencies=[Depends(_hook)] if mode == "dependency" else [],
    )
    if mode == "override":
        app.dependency_overrides[get_services] = _hook

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, http="h11", lifespan="off", log_level="critical")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(1000):  # a busy runner needs more than a second
                if server.started or not thread.is_alive():
                    break
                time.sleep(0.01)
            assert server.started
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=json.dumps(
                        {"model": "demo", "messages": [{"role": "user", "content": "hi"}]}
                    ),
                    headers={"content-type": "application/json"},
                )
                resp = conn.getresponse()
                body = resp.read()
                assert resp.status == status
                assert len(resp.headers.get_all("set-cookie") or []) == 2
                if status == 201:
                    assert resp.headers.get_all("content-type") == ["application/vnd.company+json"]
                    assert len(body) > 0
                    assert resp.getheader("content-length") == str(len(body))
                    assert json.loads(body)["id"] == "chatcmpl-realhttp"
                else:
                    assert body == b""
                    assert resp.headers.get_all("content-type") is None
                    assert resp.getheader("content-length") in (None, "0")
            finally:
                conn.close()
        finally:
            server.should_exit = True
            thread.join(timeout=3)
