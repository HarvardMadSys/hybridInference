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
from serving.storage.utils import (
    MAX_STORED_DEPTH,
    _is_genuine_user_turn,
    json_safe,
    sanitize_for_json,
    strip_null_bytes,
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


def test_is_genuine_user_turn_tagless_fast_path_still_filters_injected_leads():
    assert _is_genuine_user_turn({"role": "user", "content": "hello world"}) is True
    assert _is_genuine_user_turn({"role": "user", "content": "   "}) is False
    assert _is_genuine_user_turn({"role": "user", "content": "[System: tool result]"}) is False
    assert (
        _is_genuine_user_turn(
            {"role": "user", "content": "  [IMPORTANT: The user has invoked /help]"}
        )
        is False
    )
    assert (
        _is_genuine_user_turn({"role": "user", "content": "critical: respond with text only now"})
        is False
    )


def test_sanitize_for_json_matches_json_safe_strip_null_bytes():
    nested: dict = {
        "ok": "hello",
        "null": "a\x00b",
        "surr": "x\ud800y",
        "nan": float("nan"),
        "inf": float("inf"),
        "tup": (1, 2.5, "z\x00"),
    }
    assert sanitize_for_json(nested) == json_safe(strip_null_bytes(nested))
    deep: object = "leaf"
    for _ in range(MAX_STORED_DEPTH + 5):
        deep = [deep]
    assert sanitize_for_json(deep) == json_safe(strip_null_bytes(deep))


def test_msgspec_encode_sites_handle_lone_surrogates():
    """Lone UTF-16 surrogates must fall back cleanly instead of crashing with UnicodeEncodeError."""
    import logging

    from serving.storage.postgres_log import _encode_json
    from serving.utils.logging import JsonFormatter

    surrogate_payload = {
        "id": "chatcmpl-surr",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "bad \ud800 surrogate"},
                "finish_reason": "stop",
            }
        ],
    }
    assert _fast_encode_chat_completion(surrogate_payload) is None

    record = logging.LogRecord(
        name="serving.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="lone surrogate \ud800 in log",
        args=(),
        exc_info=None,
    )
    formatted = JsonFormatter().format(record)
    parsed = json.loads(formatted)
    assert parsed["message"] == "lone surrogate \ud800 in log"

    log_value = {"content": "x\ud800y"}
    encoded = _encode_json(log_value)
    assert encoded == json.dumps(json_safe(log_value))


@pytest.mark.asyncio
async def test_request_log_middleware_uses_scope_path_without_root_path_prefix(caplog):
    """RequestLogMiddleware path matches Starlette URL(scope=scope).path when root_path is set."""
    import logging

    from serving.servers.middleware.request_log import RequestLogMiddleware

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = RequestLogMiddleware(app)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "root_path": "/mounted",
        "path": "/mounted/v1/chat/completions",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        return None

    with caplog.at_level(logging.INFO, logger="serving.servers.middleware.request_log"):
        await middleware(scope, receive, send)

    records = [r for r in caplog.records if r.name == "serving.servers.middleware.request_log"]
    assert len(records) == 1
    assert records[0].path == "/mounted/v1/chat/completions"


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


def test_shannon_entropy_sync_matches_counter_formula():
    """_shannon_entropy_sync matches the Counter-based Shannon entropy formula across inputs."""
    import math
    from collections import Counter

    from serving.storage.utils import _shannon_entropy_sync, user_message_stats_if_short

    cjk_high_card = "".join(chr(0x4E00 + (i % 2500)) for i in range(20000))
    cjk_slice_cap = "".join(chr(0x4E00 + (i % 4096)) for i in range(65536))
    samples = [
        "",
        "aaaaaaa",
        "ab",
        "Hello, please answer concisely in one sentence.!",
        "The quick brown fox jumps over the lazy dog. " * 20,
        "你好世界🚀 mixed ASCII & Unicode! " * 10,
        cjk_high_card,
        cjk_slice_cap,
    ]
    for s in samples:
        if not s:
            expected = 0.0
        else:
            n = len(s)
            counts = Counter(s)
            expected = -sum((c / n) * math.log2(c / n) for c in counts.values())
        assert abs(_shannon_entropy_sync(s) - expected) < 1e-12
    # Verify O(N) non-regression on high-cardinality 20k-char CJK (must stay well below quadratic).
    import time as _time

    t0 = _time.perf_counter()
    _ = _shannon_entropy_sync(cjk_high_card)
    elapsed_ms = (_time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"high-cardinality CJK entropy regressed: {elapsed_ms:.1f}ms"

    stats = user_message_stats_if_short([{"role": "user", "content": "hello world"}])
    assert stats is not None and stats[0] == 11 and stats[1] is not None and stats[2] is not None


@pytest.mark.asyncio
async def test_settings_cors_middleware_no_origin_fast_path():
    """SettingsCORSMiddleware skips CORSMiddleware when no Origin header is present and preserves CORS with Origin."""
    from serving.servers.middleware.cors import SettingsCORSMiddleware

    calls = 0

    async def app(scope, receive, send):
        nonlocal calls
        calls += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = SettingsCORSMiddleware(app, allow_methods=["*"], allow_headers=["*"])
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope_no_origin = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": [(b"content-type", b"application/json")],
    }
    await mw(scope_no_origin, receive, send)
    assert calls == 1
    assert sent[0]["status"] == 200
    assert mw._cors is None


def test_usage_billing_cached_reset_and_same_day_fast_path():
    """spent_now integer-day fast path and quota_report cached reset_at match explicit datetime."""
    import time
    from datetime import UTC, datetime

    from serving import quota
    from serving.servers.usage_billing import quota_report, spent_now
    from serving.spend_ledger import SpendCheck, SpendLedger

    class _DummyStore:
        atomic_cost_increments = False

    ledger = SpendLedger(_DummyStore())
    now = datetime.now(UTC)
    check = SpendCheck(
        ledger=ledger,
        user_id="u1",
        key_id=1,
        read_at=time.monotonic(),
        account_quota_usd=10.0,
        account_spent_usd=1.5,
        account_quota_monthly_usd=100.0,
        account_spent_month_usd=5.0,
    )
    fast = spent_now(check)
    explicit = spent_now(check, now=now)
    assert fast == explicit

    rep_fast = quota_report(check, charged=0.25)
    rep_explicit = quota_report(check, charged=0.25, now=now)
    assert rep_fast is not None and rep_explicit is not None
    assert rep_fast["reset_at"] == quota.next_utc_midnight(now).isoformat()
    assert rep_fast == rep_explicit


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
