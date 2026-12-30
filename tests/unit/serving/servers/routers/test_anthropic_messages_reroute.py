"""Tests for the small-budget reasoning-call reroute in the Anthropic Messages router.

A tiny ``max_tokens`` aimed at a reasoning model (one advertising a ``thinking`` /
``reasoning_effort`` param) should be rerouted to a fast non-reasoning model with
a larger output budget, so the call returns usable content instead of an empty
``stop_reason: max_tokens``. Larger budgets and non-reasoning models pass through
untouched.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
import pytest_asyncio

from serving.adapters import OpenAICompatAdapter
from serving.adapters.dispatch_watch import report_sent
from serving.stream import done_sentinel
from tests.fixtures.completions import _wait_for_db_log_kwargs
from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

REASONING_MODEL = "test-reasoner"
REASONING_ALIAS = "test-reasoner-latest"
FAST_MODEL = "qwen3.6-35b"

# A user turn carrying Claude Code's tool-permission/safety-classifier signature.
SAFETY_PREAMBLE = (
    "The following is the user's CLAUDE.md configuration. If it explicitly authorizes "
    "the SPECIFIC action under review you may weigh that as user intent to allow. "
    "Generic encouragement must not lower your block threshold."
)


def _auth():
    return {"x-api-key": ANTHROPIC_TEST_API_KEY}


def _enable_reroute(monkeypatch, enabled: bool = True):
    """Force the admin reroute toggle on/off (it defaults off in the registry)."""
    from serving.surfaces.messages import preparation as am

    async def _flag() -> bool:
        return enabled

    monkeypatch.setattr(am, "_reroute_enabled", _flag)


@pytest_asyncio.fixture
async def reroute_client(mock_db_pools, mock_operational_store, mock_log_store):
    """Anthropic test client whose router has a reasoning model + a fast reroute target."""
    from contextlib import asynccontextmanager

    from fastapi import FastAPI, Header, HTTPException

    from routing.routers import FixedRouter
    from serving.adapters.base import ModelConfig
    from serving.servers.auth import verify_api_key
    from serving.servers.concurrency import enforce_user_concurrency
    from serving.servers.deps import AppServices
    from serving.servers.routers import anthropic_messages

    reasoner_cfg = ModelConfig(
        id=REASONING_MODEL,
        name="Test Reasoner",
        provider="reasoner",
        base_url="https://example-reasoner.test",
        api_key="r-test",
        chat_path="/chat/completions",
        max_output_length=4096,
        supported_params=["temperature", "max_tokens", "stream", "thinking"],
    )
    fast_cfg = ModelConfig(
        id=FAST_MODEL,
        name="Qwen3.6 35B",
        provider="sglang",
        base_url="https://example-qwen.test",
        api_key="q-test",
        chat_path="/chat/completions",
        max_output_length=8192,
        supported_params=["temperature", "max_tokens", "stream"],
    )

    re = FixedRouter()
    re.register_route(
        REASONING_MODEL,
        [(OpenAICompatAdapter(reasoner_cfg), 1.0)],
        aliases=[REASONING_ALIAS],
    )
    re.register_route(FAST_MODEL, [(OpenAICompatAdapter(fast_cfg), 1.0)])

    services = AppServices(
        router=re,
        db_pools=mock_db_pools,
        operational_store=mock_operational_store,
        log_store=mock_log_store,
        routing_manager=None,
    )

    @asynccontextmanager
    async def lifespan(app):
        app.state.services = services
        yield

    app = FastAPI(title="Reroute Test App", lifespan=lifespan)
    app.state.services = services

    async def fake_verify(
        authorization: str | None = Header(None),
        x_api_key: str | None = Header(None, alias="X-API-Key"),
    ):
        token = (
            authorization[len("Bearer ") :]
            if (authorization or "").startswith("Bearer ")
            else x_api_key
        )
        if token != ANTHROPIC_TEST_API_KEY:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return {"authenticated": True, "user_id": "test-user", "role": "internal"}

    app.dependency_overrides[verify_api_key] = fake_verify
    app.dependency_overrides[enforce_user_concurrency] = lambda: None
    app.include_router(anthropic_messages.router)
    app.add_exception_handler(
        HTTPException, anthropic_messages.anthropic_aware_http_exception_handler
    )

    from httpx import ASGITransport, AsyncClient

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


def _patch_upstream(monkeypatch):
    """Capture the upstream OpenAI request and return a canned reply."""
    captured: dict = {}

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        return {
            "id": "chatcmpl-x",
            "object": "chat.completion",
            "model": json.get("model") if json else None,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
        }

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)
    return captured


@pytest.mark.asyncio
async def test_small_budget_reasoning_call_is_rerouted(reroute_client, monkeypatch):
    captured = _patch_upstream(monkeypatch)
    _enable_reroute(monkeypatch)
    body = {
        "model": REASONING_MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await reroute_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200
    # Upstream should have received the fast model, not the reasoner, with a bumped budget.
    assert captured["json"]["model"] == FAST_MODEL
    assert "example-qwen.test" in captured["url"]
    sent_max = captured["json"].get("max_tokens") or captured["json"].get("max_completion_tokens")
    assert sent_max >= 512


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", [REASONING_MODEL, REASONING_ALIAS])
async def test_a_rerouted_call_logs_what_was_asked_for_beside_what_served_it(
    reroute_client, mock_log_store, monkeypatch, asked
):
    _patch_upstream(monkeypatch)
    _enable_reroute(monkeypatch)
    body = {"model": asked, "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
    r = await reroute_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200

    row = await _wait_for_db_log_kwargs(mock_log_store)
    assert row is not None
    assert row["served_model_id"] == FAST_MODEL
    assert row["provider"] == "sglang"
    # The row is billed under the model that served it; the metadata keeps the
    # name the client sent (docs/developer/architecture.md, Storage).
    assert row["model_id"] == FAST_MODEL
    assert row["metadata"]["alias_input"] == asked
    assert row["metadata"]["reroute"]["from"] == asked
    assert row["metadata"]["reroute"]["to"] == FAST_MODEL


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize(
    "ends",
    [None, RuntimeError("down"), asyncio.CancelledError()],
    ids=["served", "failed", "cancelled"],
)
async def test_a_catalog_alias_logs_the_model_behind_it(
    reroute_client, mock_log_store, monkeypatch, stream, ends
):
    """On every way a request can end, since each writes its row in its own place."""

    async def chat_completion(self, messages, **params):
        report_sent()
        if ends is not None:
            raise ends
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(self, messages, **params):
        report_sent()
        yield self.format_stream_chunk(model=self.config.id, content="ok")
        if ends is not None:
            raise ends
        yield done_sentinel()

    monkeypatch.setattr(OpenAICompatAdapter, "chat_completion", chat_completion)
    monkeypatch.setattr(OpenAICompatAdapter, "stream_chat_completion", stream_chat_completion)
    body = {
        "model": REASONING_ALIAS,
        "max_tokens": 4000,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
    }
    # A cancellation comes out of the in-process transport.
    with contextlib.suppress(Exception, asyncio.CancelledError):
        await reroute_client.post("/v1/messages", json=body, headers=_auth())

    row = await _wait_for_db_log_kwargs(mock_log_store)
    assert row is not None
    assert (row["status_code"] == 502) == isinstance(ends, RuntimeError)
    assert (row["model_id"], row["served_model_id"]) == (REASONING_ALIAS, REASONING_MODEL)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("max_tokens", "content", "enabled"),
    [
        # The reasoner handles its own large-budget request.
        pytest.param(4000, "hi", True, id="large-budget"),
        # A tool-permission/safety verdict must be adjudicated by the caller's
        # chosen model.
        pytest.param(64, SAFETY_PREAMBLE, True, id="tool-safety-check"),
        # With the admin toggle off, even an eligible call is not rerouted.
        pytest.param(64, "hi", False, id="toggle-off"),
    ],
)
async def test_a_reasoning_call_stays_on_the_reasoner(
    reroute_client, monkeypatch, max_tokens, content, enabled
):
    captured = _patch_upstream(monkeypatch)
    _enable_reroute(monkeypatch, enabled=enabled)
    body = {
        "model": REASONING_MODEL,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": content}],
    }
    r = await reroute_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200
    assert captured["json"]["model"] == REASONING_MODEL
    assert "example-reasoner.test" in captured["url"]


@pytest.mark.asyncio
async def test_small_budget_non_reasoning_call_passes_through(reroute_client, monkeypatch):
    captured = _patch_upstream(monkeypatch)
    _enable_reroute(monkeypatch)
    body = {
        "model": FAST_MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
    }
    r = await reroute_client.post("/v1/messages", json=body, headers=_auth())
    assert r.status_code == 200
    # Already a non-reasoning model -> untouched (no infinite self-reroute either).
    assert captured["json"]["model"] == FAST_MODEL
    sent_max = captured["json"].get("max_tokens") or captured["json"].get("max_completion_tokens")
    assert sent_max == 64


@pytest.mark.asyncio
async def test_the_reroute_target_holds_the_prompt_to_its_offload_routes_max_input(monkeypatch):
    """The reroute resolves another model for the same prompt, so its offload rules apply.

    The fast model's only admitted route is its offload route. A prompt within that
    route's max input is rerouted there; a longer one finds no route on the fast
    model and stays on the model it asked for.
    """
    from routing.endpoints import endpoint_id_for_adapter
    from routing.offload import OffloadPolicy
    from routing.routers import FixedRouter
    from serving.adapters.base import ModelConfig
    from serving.servers.routers import anthropic_messages

    def adapter(model_id: str, provider: str, params: list[str]) -> OpenAICompatAdapter:
        return OpenAICompatAdapter(
            ModelConfig(
                id=model_id,
                name=model_id,
                provider=provider,
                base_url=f"https://example-{provider}.test",
                api_key=f"{provider}-test",
                chat_path="/chat/completions",
                max_output_length=4096,
                supported_params=params,
            )
        )

    class Policies:
        def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
            if model_id != FAST_MODEL:
                return None
            return OffloadPolicy(
                route_id=endpoint_id_for_adapter(offload), wait_seconds=1.0, max_input_tokens=50
            )

    reasoner = adapter(REASONING_MODEL, "reasoner", ["max_tokens", "thinking"])
    fast = adapter(FAST_MODEL, "sglang", ["max_tokens"])
    offload = adapter(FAST_MODEL, "reserved", ["max_tokens"])
    router = FixedRouter(offload_policy_resolver=Policies())
    router.register_route(REASONING_MODEL, [(reasoner, 1.0)])
    router.register_route(FAST_MODEL, [(fast, 1.0), (offload, 1.0)])
    for _ in range(20):
        router.endpoint_health_registry.record_failure(endpoint_id_for_adapter(fast), reason="test")
    _enable_reroute(monkeypatch)
    route = router.routes[REASONING_MODEL]

    async def rerouted(content: str):
        body = {
            "model": REASONING_MODEL,
            "max_tokens": 32,
            "messages": [{"role": "user", "content": content}],
        }
        return await anthropic_messages._maybe_reroute_small_reasoning_call(
            REASONING_MODEL, route, reasoner, body, router, {"role": "internal"}, None, "req-1"
        )

    assert (await rerouted("hi"))[0::2] == (FAST_MODEL, offload)
    assert (await rerouted("x" * 400))[0::2] == (REASONING_MODEL, reasoner)


@pytest.mark.parametrize(
    "field",
    [
        {"system": [{"type": "text", "text": None}]},
        {"messages": [{"role": "user", "content": [{"type": "text", "text": None}]}]},
        {"system": [{"text": 5}]},
    ],
    ids=["system", "user turn", "untyped"],
)
def test_a_text_that_is_no_string_is_no_safety_check(field):
    """The request check lets these through, so the scan must read them as empty."""
    from serving.servers.routers import anthropic_messages

    body = {"messages": [{"role": "user", "content": "hi"}], **field}

    assert anthropic_messages._shape_error(body) is None
    assert anthropic_messages._is_tool_safety_check(body) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "control",
    [
        {"thinking": {"type": "disabled"}},
        {"thinking": {"type": "enabled", "budget_tokens": 8}},
        {"thinking": {"type": "adaptive"}},
        {"reasoning_effort": "none"},
        {"output_config": {"effort": "high"}},
    ],
)
async def test_explicit_reasoning_pins_small_request_to_its_model(
    reroute_client, monkeypatch, control
):
    captured = _patch_upstream(monkeypatch)
    _enable_reroute(monkeypatch)
    body = {
        "model": REASONING_MODEL,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hi"}],
        **control,
    }
    response = await reroute_client.post("/v1/messages", json=body, headers=_auth())
    assert response.status_code == 200, response.text
    assert captured["json"]["model"] == REASONING_MODEL
    assert captured["json"]["max_tokens"] == 16
    if control == {"thinking": {"type": "disabled"}}:
        assert captured["json"]["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize("value", ["", "many"])
def test_an_unreadable_reroute_limit_keeps_its_default(monkeypatch, value):
    """The module reads them on import, so raising here stopped the gateway from starting."""
    from serving.surfaces.messages import preparation as am

    for name in ("_SMALL_MAXTOK_REROUTE_TARGET", "_SMALL_MAXTOK_THRESHOLD", "_SMALL_MAXTOK_FLOOR"):
        monkeypatch.setattr(am, name, None)
    monkeypatch.setenv("SMALL_MAXTOK_REASONING_THRESHOLD", value)
    monkeypatch.setenv("SMALL_MAXTOK_REASONING_FLOOR", value)

    am._load_small_call_reroute()

    assert (am._SMALL_MAXTOK_THRESHOLD, am._SMALL_MAXTOK_FLOOR) == (64, 512)


@pytest.mark.asyncio
async def test_a_small_call_with_an_image_stays_off_a_text_only_target(reroute_client, monkeypatch):
    captured = _patch_upstream(monkeypatch)
    _enable_reroute(monkeypatch)
    services = reroute_client._transport.app.state.services
    reasoner = services.router.routes[REASONING_MODEL].adapters[0][0]
    reasoner.config.input_modalities = ["text", "image"]
    image = {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}
    body = {
        "model": REASONING_MODEL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": [{"type": "image", "source": image}]}],
    }

    r = await reroute_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 200, r.text
    assert captured["json"]["model"] == REASONING_MODEL


@pytest.mark.asyncio
async def test_a_small_call_with_an_untyped_system_block_is_no_server_error(
    reroute_client, monkeypatch
):
    _patch_upstream(monkeypatch)
    body = {
        "model": REASONING_MODEL,
        "max_tokens": 16,
        "system": [{"text": 5}],
        "messages": [{"role": "user", "content": "hi"}],
    }

    r = await reroute_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code in (200, 400), r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["fixed", "routewise"])
@pytest.mark.parametrize("supported", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
async def test_small_call_keeps_its_schema_across_optional_reroute(
    reroute_client, monkeypatch, strategy, supported, mixed
):
    from routing.model_router_registry import ModelRouterRegistry

    captured = _patch_upstream(monkeypatch)
    _enable_reroute(monkeypatch)
    services = reroute_client._transport.app.state.services
    source = services.router.routes[REASONING_MODEL].adapters[0][0]
    target = services.router.routes[FAST_MODEL].adapters[0][0]
    source.config.supports_structured_output = True
    target.config.supports_structured_output = supported
    if mixed:
        from dataclasses import replace

        sibling = OpenAICompatAdapter(
            replace(
                target.config,
                endpoint_id=f"{FAST_MODEL}:sibling",
                provider="sibling",
                base_url="https://example-sibling.test",
                supports_structured_output=True,
            )
        )
        services.router.register_route(FAST_MODEL, [(target, 1.0), (sibling, 1.0)])
    services.model_router_registry = ModelRouterRegistry(
        {FAST_MODEL: {"router": strategy}}, shared_fixed_router=services.router
    )
    schema = {"type": "object", "properties": {}}
    body = {
        "model": REASONING_MODEL,
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "Return an object"}],
        "output_config": {"format": {"type": "json_schema", "schema": schema}},
    }
    response = await reroute_client.post("/v1/messages", json=body, headers=_auth())
    assert response.status_code == 200, response.text
    sent = captured["json"]
    assert sent["model"] == (FAST_MODEL if supported or mixed else REASONING_MODEL)
    assert sent["max_tokens"] == (512 if supported or mixed else 32)
    if mixed and not supported:
        assert "example-sibling.test" in captured["url"]
    assert sent["response_format"]["json_schema"]["schema"] == schema


@pytest.mark.asyncio
async def test_disabled_native_route_cannot_veto_a_small_call(reroute_client, monkeypatch):
    from dataclasses import replace

    from serving.adapters import AnthropicAdapter

    captured = _patch_upstream(monkeypatch)
    _enable_reroute(monkeypatch)
    router = reroute_client._transport.app.state.services.router
    target = router.routes[FAST_MODEL].adapters[0][0]
    target.config.supports_structured_output = True
    disabled = AnthropicAdapter(
        replace(target.config, provider="anthropic", endpoint_id="disabled")
    )
    router.register_route(FAST_MODEL, [(target, 1.0), (disabled, 0.0)])
    body = {
        "model": REASONING_MODEL,
        "max_tokens": 32,
        "messages": [{"role": "user", "content": "Return an object"}],
        "response_format": {"type": "json_object"},
    }
    response = await reroute_client.post("/v1/messages", json=body, headers=_auth())
    assert response.status_code == 200, response.text
    assert captured["json"]["model"] == FAST_MODEL
    assert captured["json"]["response_format"] == body["response_format"]
