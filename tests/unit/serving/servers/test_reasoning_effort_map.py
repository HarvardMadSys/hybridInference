"""A route's ``reasoning_effort_map``: public levels in, upstream names out, exactly once.

Everything here is driven through the real registry (a models document), the
real router and adapters, and the real Chat Completions, Responses and Messages
handlers, against fake OpenAI-compatible upstreams listening on localhost. What
each upstream received is read off the wire, so "sent as" means the HTTP body.

The configured route is the generic contract with a test map (``low -> high``,
``high -> xhigh``, ``max -> max``). That map is also a double-translation
detector: ``low`` translated twice would arrive as ``xhigh``.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import serving.config.runtime_settings as runtime_settings_module
from routing.model_selection import parse_auto_config
from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.adapters.reasoning_effort import (
    ReasoningEffortRefused,
    effort_contract,
    translate_effort,
    validate_effort_map,
)
from serving.auto_mode import AUTO_MODE_SETTING_KEY, AutoMode
from serving.config.runtime_settings import RuntimeSettings
from serving.exceptions import (
    scrub_error_for_user,
    user_safe_error_for_log,
    user_safe_upstream_error,
)
from serving.http import AsyncHTTPClient
from serving.servers.auth import optional_verify_api_key, verify_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import anthropic_messages, completions, models, responses
from serving.utils.errors import format_exception_for_db
from tests.fixtures.anthropic_upstream import claude_code_requests_with_thinking_off
from tests.fixtures.auto_mode_gateway import _SettingsStore
from tests.fixtures.completions import VisibilityResolver
from tests.fixtures.model_catalog import register_models_text

if TYPE_CHECKING:
    from serving.adapters.openai_compat import OpenAICompatAdapter

USER = {"user_id": "user-1", "role": "internal", "authenticated": True, "is_admin": False}
EFFORT_MAP = {"low": "high", "high": "xhigh", "max": "max"}


class _Upstream:
    """An OpenAI-compatible server on localhost that records every request body."""

    def __init__(self, *, status: int = 200) -> None:
        self.bodies: list[dict[str, Any]] = []
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                del args

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                upstream.bodies.append(body)
                if status != 200:
                    data = json.dumps({"error": {"message": "upstream down"}}).encode()
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if body.get("stream"):
                    chunks = [
                        {
                            "choices": [
                                {"index": 0, "delta": {"role": "assistant", "content": "ok"}}
                            ]
                        },
                        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                        {
                            "choices": [],
                            "usage": {
                                "prompt_tokens": 3,
                                "completion_tokens": 1,
                                "total_tokens": 4,
                            },
                        },
                    ]
                    data = b"".join(
                        b"data: "
                        + json.dumps(
                            {"id": "c", "object": "chat.completion.chunk", "model": "m", **c}
                        ).encode()
                        + b"\n\n"
                        for c in chunks
                    )
                    data += b"data: [DONE]\n\n"
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                data = json.dumps(
                    {
                        "id": "c",
                        "object": "chat.completion",
                        "model": body.get("model"),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
                    }
                ).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()

    def efforts(self) -> list[Any]:
        """``reasoning_effort`` of each request, ``<absent>`` when it was not sent."""
        return [body.get("reasoning_effort", "<absent>") for body in self.bodies]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _models_document(primary: str, down: str, healthy: str, legacy: str) -> str:
    """The models document: mapped, mapped with fallback, and two legacy routes."""
    route_map = "\n".join(f"          {k}: {v}" for k, v in EFFORT_MAP.items())
    common = """
    context_length: 32768
    max_output_length: 4096
    supported_params: [temperature, max_tokens]"""
    return f"""
models:
  - id: mapped
    name: mapped{common}
    route:
      - kind: vllm
        base_url: {primary}
        reasoning_effort_map:
{route_map}
  - id: mapped-fallback
    name: mapped-fallback{common}
    route:
      - kind: vllm
        base_url: {down}
        reasoning_effort_map:
{route_map}
      - kind: sglang
        base_url: {healthy}
        reasoning_effort_map:
{route_map}
  - id: overlap
    name: overlap{common}
    route:
      - kind: vllm
        base_url: {primary}
        reasoning_effort_map: {{low: high, high: xhigh}}
      - kind: sglang
        base_url: {healthy}
        reasoning_effort_map: {{low: low, high: high, max: max}}
  - id: partial-fallback
    name: partial-fallback{common}
    route:
      - kind: vllm
        base_url: {down}
        reasoning_effort_map:
{route_map}
      - kind: sglang
        base_url: {healthy}
        reasoning_effort_map: {{low: low, high: high}}
  - id: legacy-passthrough
    name: legacy-passthrough
    context_length: 32768
    max_output_length: 4096
    supported_params: [temperature, max_tokens, reasoning_effort, thinking]
    route:
      - kind: vllm
        base_url: {legacy}
  - id: auto-target
    name: auto-target
    context_length: 32768
    max_output_length: 4096
    supported_params: [temperature, max_tokens, reasoning_effort, thinking]
    reasoning_efforts: [low, high]
    route:
      - kind: vllm
        base_url: {legacy}
  - id: legacy-dropped
    name: legacy-dropped{common}
    route:
      - kind: vllm
        base_url: {legacy}
"""


class _Gateway:
    def __init__(self, mock_db_pools, mock_log_store) -> None:
        self.primary = _Upstream()
        self.down = _Upstream(status=500)
        self.healthy = _Upstream()
        self.legacy = _Upstream()
        self.router = FixedRouter()
        register_models_text(
            self.router,
            _models_document(self.primary.url, self.down.url, self.healthy.url, self.legacy.url),
        )
        self.app = FastAPI()
        self.app.state.services = AppServices(
            router=self.router,
            db_pools=mock_db_pools,
            log_store=mock_log_store,
            model_visibility_resolver=VisibilityResolver({}),
        )
        install_error_handlers(self.app)
        self.app.dependency_overrides[verify_api_key] = lambda: USER
        self.app.dependency_overrides[optional_verify_api_key] = lambda: USER
        for module in (completions, anthropic_messages, models, responses):
            self.app.include_router(module.router)
        runtime_settings_module._runtime_settings = RuntimeSettings(_SettingsStore({}))

    async def post(self, path: str, body: dict[str, Any]):
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(path, json=body)

    async def get(self, path: str, headers: dict[str, str] | None = None):
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path, headers=headers or {})

    def close(self) -> None:
        for upstream in (self.primary, self.down, self.healthy, self.legacy):
            upstream.close()


@pytest_asyncio.fixture
async def gateway(mock_db_pools, mock_log_store, monkeypatch):
    client = AsyncHTTPClient()  # one session per test, on this test's loop
    monkeypatch.setattr(AsyncHTTPClient, "_shared", client)
    monkeypatch.setattr(runtime_settings_module, "_runtime_settings", None)
    gw = _Gateway(mock_db_pools, mock_log_store)
    yield gw
    gw.close()
    await client.close()


def _request(surface: str, model: str, level: str | None, *, stream: bool) -> tuple[str, dict]:
    """A request on ``surface`` naming ``level`` the way that protocol spells it."""
    if surface == "chat":
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": "hi"}],
            "stream": stream,
        }
        if level is not None:
            body["reasoning_effort"] = level
        return "/v1/chat/completions", body
    if surface == "responses":
        body = {"model": model, "input": "hi", "stream": stream}
        if level is not None:
            body["reasoning"] = {"effort": level}
        return "/v1/responses", body
    body = {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
    }
    if level is not None:
        body["output_config"] = {"effort": level}
    return "/v1/messages", body


SURFACES = ["chat", "responses", "messages"]
STREAM = [pytest.param(False, id="unary"), pytest.param(True, id="stream")]


# -- the contract itself ------------------------------------------------------


def test_a_map_keeps_its_order_and_refuses_what_is_not_a_level():
    assert list(validate_effort_map({"max": "max", "low": "high"})) == ["max", "low"]
    for bad in ({}, [], {"low": ""}, {"low": "a b"}, {"": "high"}, {"low": 1}, "low=high"):
        with pytest.raises(ValueError):
            validate_effort_map(bad)
    with pytest.raises(ValueError, match="at most"):
        validate_effort_map({f"l{i}": "x" for i in range(17)})


def test_a_mapped_contract_translates_exactly_and_refuses_anything_else():
    config = ModelConfig(id="m", name="m", provider="p", base_url="http://u")
    config.reasoning_effort_map = dict(EFFORT_MAP)
    contract = effort_contract(config)
    assert contract.mapped and contract.forwards
    assert contract.levels == ("low", "high", "max")
    assert [translate_effort(contract, level) for level in contract.levels] == [
        "high",
        "xhigh",
        "max",
    ]
    for undeclared in ("xhigh", "medium", "none", "minimal", "HIGH", 5):
        with pytest.raises(ReasoningEffortRefused) as refused:
            translate_effort(contract, undeclared)
        assert refused.value.status == 400
        assert "supported: low, high, max" in refused.value.message


def test_a_refusal_names_a_long_level_by_its_start():
    """The level is the caller's own text, as long as they like: the refusal quotes its start.

    Quoted whole, 16,000 spaces came back in the message, were stored with the
    request's row and were scrubbed on the event loop, in time quadratic in
    their length, by the live answer and again each time the row was shown.
    """
    config = ModelConfig(id="m", name="m", provider="p", base_url="http://u")
    config.reasoning_effort_map = dict(EFFORT_MAP)

    with pytest.raises(ReasoningEffortRefused) as refused:
        translate_effort(effort_contract(config), " " * 16_000)

    message = refused.value.message
    assert len(message) < 200
    assert message.startswith("reasoning effort ' ")
    assert message.endswith("… is not supported by this model; supported: low, high, max")
    row = format_exception_for_db(refused.value)
    assert len(row) < 200

    # Bound the actual work: both paths scrub only the short text, once each.
    with patch(
        "serving.exceptions.user_safe_upstream_error", wraps=user_safe_upstream_error
    ) as scrub:
        shown = scrub_error_for_user(refused.value, "req_1", 400)
        logged = user_safe_error_for_log(row, 400)
    assert [call.args[0] for call in scrub.call_args_list] == [message, row]
    assert shown.endswith("supported: low, high, max (request_id: req_1)")
    assert shown == f"{logged} (request_id: req_1)"


# -- the registry -------------------------------------------------------------


def _load(document: str) -> FixedRouter:
    router = FixedRouter()
    register_models_text(router, document)
    return router


@pytest.mark.parametrize(
    ("document", "message"),
    [
        pytest.param(
            """
models:
  - id: m
    name: m
    reasoning_effort_map: {low: high}
    route:
      - kind: vllm
        base_url: http://127.0.0.1:1
""",
            "must be declared on a route",
            id="model-level",
        ),
        pytest.param(
            """
models:
  - id: m
    name: m
    route:
      - kind: vllm
        base_url: http://127.0.0.1:1
        reasoning_effort_map: [low, high]
""",
            "must map 1 to 16 distinct public levels",
            id="not-a-mapping",
        ),
        pytest.param(
            """
models:
  - id: m
    name: m
    route:
      - kind: anthropic
        base_url: http://127.0.0.1:1
        api_key: test-key
        reasoning_effort_map: {low: high}
""",
            "needs an adapter that sends reasoning_effort",
            id="native-anthropic",
        ),
    ],
)
def test_the_registry_refuses_a_map_it_cannot_honor(document, message):
    with pytest.raises(ValueError, match=message):
        _load(document)


# -- the wire: every protocol, streamed and not --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("surface", SURFACES)
async def test_each_public_level_reaches_the_upstream_as_its_mapped_name(gateway, surface, stream):
    for public, upstream in EFFORT_MAP.items():
        gateway.primary.bodies.clear()
        path, body = _request(surface, "mapped", public, stream=stream)
        response = await gateway.post(path, body)
        assert response.status_code == 200, (public, response.text)
        assert gateway.primary.efforts() == [upstream], public


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface", "stream", "undeclared"),
    [
        *((surface, stream, "xhigh") for surface in SURFACES for stream in (False, True)),
        *((surface, False, "none") for surface in SURFACES),
    ],
)
async def test_an_undeclared_level_is_refused_before_the_upstream(
    gateway, surface, stream, undeclared
):
    path, body = _request(surface, "mapped", undeclared, stream=stream)
    response = await gateway.post(path, body)
    assert response.status_code == 400, response.text
    assert "supported: low, high, max" in response.text
    assert gateway.primary.bodies == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface", "refusal"),
    [
        # A chat request's level is a short token (serving.protocols.request_limits),
        # and so is a Responses request's, which becomes one.
        ("chat", "reasoning_effort: String should have at most 32 characters"),
        ("responses", "reasoning_effort: String should have at most 32 characters"),
        ("messages", "supported: low, high, max"),
    ],
)
async def test_a_long_undeclared_level_is_refused_by_its_start(gateway, surface, refusal):
    path, body = _request(surface, "mapped", " " * 16_000, stream=False)

    response = await gateway.post(path, body)

    assert response.status_code == 400, response.text[:500]
    assert refusal in response.text
    assert len(response.text) < 1_000
    assert gateway.primary.bodies == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("surface", SURFACES)
async def test_no_level_sends_no_parameter(gateway, surface, stream):
    """Auto: the upstream's own default applies; the gateway invents none."""
    path, body = _request(surface, "mapped", None, stream=stream)
    response = await gateway.post(path, body)
    assert response.status_code == 200, response.text
    assert gateway.primary.efforts() == ["<absent>"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", STREAM)
async def test_unmapped_routes_keep_their_behavior(gateway, stream):
    # Chat passes a value through unchanged where the parameter is declared ...
    path, body = _request("chat", "legacy-passthrough", "medium", stream=stream)
    assert (await gateway.post(path, body)).status_code == 200
    # ... and drops it where it is not.
    path, body = _request("chat", "legacy-dropped", "high", stream=stream)
    assert (await gateway.post(path, body)).status_code == 200
    # Messages drops an undeclared level, as it always did (no domain declared).
    path, body = _request("messages", "legacy-passthrough", "high", stream=stream)
    assert (await gateway.post(path, body)).status_code == 200
    assert gateway.legacy.efforts() == ["medium", "<absent>", "<absent>"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("surface", ["chat", "responses"])
async def test_a_fallback_route_translates_the_public_level_once(
    gateway, monkeypatch, surface, stream
):
    # The draw picks the first route, which answers 500; the second serves.
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.0)
    path, body = _request(surface, "mapped-fallback", "low", stream=stream)
    response = await gateway.post(path, body)
    assert response.status_code == 200, response.text
    # Translated from "low" on each attempt: "xhigh" would be a second translation.
    assert gateway.down.efforts() == ["high"]
    assert gateway.healthy.efforts() == ["high"]


@pytest.mark.asyncio
async def test_a_map_changed_mid_request_does_not_split_the_request(gateway, monkeypatch):
    """The adapter reads the map once, before its first await: one map per request."""
    adapter: OpenAICompatAdapter = gateway.router.routes["mapped"].adapters[0][0]
    real_inline = adapter._inline_remote_media

    async def edit_then_inline(messages):
        adapter.config.reasoning_effort_map = {"high": "high"}
        return await real_inline(messages)

    monkeypatch.setattr(adapter, "_inline_remote_media", edit_then_inline)
    path, body = _request("chat", "mapped", "low", stream=False)
    response = await gateway.post(path, body)
    assert response.status_code == 200, response.text
    assert gateway.primary.efforts() == ["high"]
    # The next request reads the new map: "low" is no longer declared.
    path, body = _request("chat", "mapped", "low", stream=False)
    assert (await gateway.post(path, body)).status_code == 400
    assert len(gateway.primary.bodies) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_presets_publish_one_public_domain_and_translate_for_each_upstream(
    gateway, monkeypatch, surface
):
    from serving.config import reasoning_effort_presets as presets

    monkeypatch.setattr(presets, "_PRESETS", {})
    for kind, upstream, mapping in (
        ("vllm", gateway.primary, EFFORT_MAP),
        ("openai_compat", gateway.healthy, {level: level for level in EFFORT_MAP}),
    ):
        presets.register_reasoning_effort_preset(
            provider=kind,
            adapter_kind=kind,
            provider_model_id="verified-model",
            base_url=upstream.url,
            label=f"Verified {kind}",
            effort_map=mapping,
        )
    register_models_text(
        gateway.router,
        f"""
models:
  - id: preset-model
    provider_model_id: verified-model
    route:
      - kind: vllm
        base_url: {gateway.primary.url}
      - kind: openai_compat
        base_url: {gateway.healthy.url}
  - id: preset-identity
    provider_model_id: verified-model
    route:
      - kind: openai_compat
        base_url: {gateway.healthy.url}
  - id: unmatched-target
    provider_model_id: verified-model
    route:
      - kind: vllm
        base_url: {gateway.legacy.url}
  - id: mixed-with-unknown
    provider_model_id: verified-model
    route:
      - kind: vllm
        base_url: {gateway.primary.url}
      - kind: openai_compat
        base_url: {gateway.legacy.url}
""",
    )
    openai = {row["id"]: row for row in (await gateway.get("/v1/models")).json()["data"]}
    assert openai["preset-model"]["reasoning"] == {"supported_efforts": ["low", "high", "max"]}
    assert openai["unmatched-target"]["reasoning"] is None
    assert openai["mixed-with-unknown"]["reasoning"] is None

    for draw in (0.0, 0.99):
        # Messages uses its primary adapter; Chat and Responses select from
        # the mixed route. Verify both wire values on each surface.
        model_id = "preset-identity" if surface == "messages" and draw else "preset-model"
        path, body = _request(surface, model_id, "high", stream=False)
        monkeypatch.setattr("routing.routers.random.random", lambda draw=draw: draw)
        result = await gateway.post(path, body)
        assert result.status_code == 200, result.text
    assert gateway.primary.efforts() == ["xhigh"]
    assert gateway.healthy.efforts() == ["high"]


def _controls(body):
    return {
        k: body[k]
        for k in (
            "thinking",
            "reasoning_effort",
            "reasoning",
            "output_config",
            "chat_template_kwargs",
        )
        if k in body
    }


def _enable_auto_high(gateway):
    profile = {"candidates": [{"model": "auto-target", "reasoning_effort": "high"}]}
    gateway.app.state.services.auto_mode = AutoMode(
        parse_auto_config(
            {
                "default_profile": "intelligence",
                "profiles": {"intelligence": profile, "balance": profile, "fast": profile},
            }
        )
    )
    runtime_settings_module._runtime_settings = RuntimeSettings(
        _SettingsStore({AUTO_MODE_SETTING_KEY: True})
    )


def _intent_request(surface, model, choice, stream):
    if choice != "off":
        return _request(surface, model, choice, stream=stream)
    if surface == "responses":
        return _request(surface, model, "none", stream=stream)
    path, body = _request(surface, model, None, stream=stream)
    body["thinking"] = {"type": "disabled"}
    return path, body


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("choice", [None, "off", "low"])
async def test_auto_default_only_applies_when_unspecified(gateway, surface, stream, choice):
    _enable_auto_high(gateway)
    response = await gateway.post(*_intent_request(surface, "auto-intelligence", choice, stream))
    assert response.status_code == 200, response.text
    [sent] = gateway.legacy.bodies
    if choice == "off":
        assert _controls(sent) == (
            {"reasoning_effort": "none"}
            if surface == "responses"
            else {"thinking": {"type": "disabled"}}
        )
    else:
        assert _controls(sent) == {"reasoning_effort": choice or "high"}


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["legacy-passthrough", "mapped"])
@pytest.mark.parametrize("surface", ["chat", "messages"])
async def test_contradictory_controls_never_reach_a_provider(gateway, model, surface):
    path, body = _request(surface, model, None, stream=False)
    body |= {"thinking": {"type": "disabled"}, "reasoning_effort": "high"}
    response = await gateway.post(path, body)
    assert response.status_code == 400, response.text
    assert "thinking.type" in response.text
    assert "reasoning_effort" in response.text
    assert not gateway.primary.bodies and not gateway.legacy.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["mapped", "auto-target", "legacy-dropped"])
@pytest.mark.parametrize(
    "recorded",
    [pytest.param(r, id=name) for name, r in claude_code_requests_with_thinking_off()],
)
async def test_an_output_effort_beside_disabled_thinking_is_left_out(gateway, model, recorded):
    """The route gets what the same request sends it without the effort.

    The turn asks for ``xhigh``, the title for ``high``. Of the routes one maps
    ``high`` and refuses ``xhigh``, one forwards ``high``, and one takes no effort.
    """
    body = {**recorded["body"], "model": model}
    rest = {key: value for key, value in body["output_config"].items() if key != "effort"}
    for each in ({**body, "output_config": rest}, body):
        response = await gateway.post(recorded["path"], each)
        assert response.status_code == 200, response.text
    alone, pair = (gateway.primary if model == "mapped" else gateway.legacy).bodies
    assert pair == alone
    assert "reasoning_effort" not in pair


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("model", ["mapped", "legacy-passthrough", "legacy-dropped"])
@pytest.mark.parametrize("choice", [None, "off", "low"])
async def test_legacy_control_matrix(gateway, surface, stream, model, choice):
    """Keep legacy passthrough rules while honoring an advertised thinking switch."""
    response = await gateway.post(*_intent_request(surface, model, choice, stream))
    target = gateway.primary if model == "mapped" else gateway.legacy
    if model == "mapped" and surface == "responses" and choice == "off":
        assert response.status_code == 400
        assert not target.bodies
        return
    assert response.status_code == 200, response.text
    [sent] = target.bodies
    expected = {}
    if model == "legacy-passthrough":
        if choice == "off":
            expected = (
                {"reasoning_effort": "none"}
                if surface == "responses"
                else {"thinking": {"type": "disabled"}}
            )
        elif choice == "low" and surface != "messages":
            expected = {"reasoning_effort": "low"}
    if model == "mapped" and choice == "low":
        expected = {"reasoning_effort": "high"}
    assert _controls(sent) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "responses"])
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("level", ["high", "max"])
async def test_legacy_fallback_translates_each_attempt_independently(
    gateway, monkeypatch, surface, stream, level
):
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.0)
    response = await gateway.post(*_request(surface, "partial-fallback", level, stream=stream))
    if level == "high":
        assert response.status_code == 200
        assert gateway.down.efforts() == ["xhigh"]
        assert gateway.healthy.efforts() == ["high"]
    else:
        assert gateway.down.efforts() == ["max"]
        assert not gateway.healthy.bodies
        # The unmigrated router can surface the second route's local refusal.
        assert response.status_code in (400, 502, 503)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("draw", [0.0, 0.99])
@pytest.mark.parametrize("level", ["high", "max"])
async def test_legacy_mixed_routes_keep_their_intersection(
    gateway, monkeypatch, surface, stream, draw, level
):
    listing = (await gateway.get("/v1/models")).json()["data"]
    model = next(m for m in listing if m["id"] == "overlap")
    assert model["reasoning"] == {"supported_efforts": ["low", "high"]}
    monkeypatch.setattr("routing.routers.random.random", lambda: draw)
    response = await gateway.post(*_request(surface, "overlap", level, stream=stream))
    if level == "max" and surface == "messages":
        # Messages directly dispatches its first route, which does not declare Max.
        assert response.status_code == 400
        assert not gateway.primary.bodies and not gateway.healthy.bodies
        return
    assert response.status_code == 200, response.text
    if level == "max" or (draw and surface != "messages"):
        assert gateway.healthy.efforts() == [level]
        assert not gateway.primary.bodies
    else:
        assert gateway.primary.efforts() == ["xhigh"]
        assert not gateway.healthy.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
async def test_off_can_use_an_existing_none_mapping(gateway, surface, stream):
    cfg = gateway.router.routes["mapped"].adapters[0][0].config
    cfg.reasoning_effort_map = {"none": "none", "high": "xhigh"}
    response = await gateway.post(*_intent_request(surface, "mapped", "off", stream))
    assert response.status_code == 200, response.text
    [sent] = gateway.primary.bodies
    assert _controls(sent) == {"reasoning_effort": "none"}


@pytest.mark.asyncio
async def test_chat_enable_thinking_false_blocks_auto_default(gateway):
    _enable_auto_high(gateway)
    path, body = _request("chat", "auto-intelligence", None, stream=False)
    body["chat_template_kwargs"] = {"enable_thinking": False, "unrelated": "private"}
    response = await gateway.post(path, body)
    assert response.status_code == 200, response.text
    assert [_controls(b) for b in gateway.legacy.bodies] == [{"thinking": {"type": "disabled"}}]
    body["chat_template_kwargs"]["thinking"] = True
    conflict = await gateway.post(path, body)
    assert conflict.status_code == 400
    assert "invalid_reasoning" in conflict.text
    assert len(gateway.legacy.bodies) == 1


@pytest.mark.asyncio
async def test_off_aliases_send_one_control_without_forwarding_template_extensions(gateway):
    path, body = _request("chat", "legacy-passthrough", None, stream=False)
    body["chat_template_kwargs"] = {"thinking": False, "unrelated": "private"}
    assert (await gateway.post(path, body)).status_code == 200
    body["reasoning_effort"] = "none"
    assert (await gateway.post(path, body)).status_code == 200
    assert [_controls(b) for b in gateway.legacy.bodies] == [
        {"thinking": {"type": "disabled"}},
        {"reasoning_effort": "none"},
    ]


@pytest.mark.asyncio
async def test_responses_delegates_original_intent_without_reparsing(gateway, monkeypatch):
    def unexpected_chat_parse(*args):
        pytest.fail("Responses already parsed the original request")

    monkeypatch.setattr(completions, "parse_reasoning", unexpected_chat_parse)
    response = await gateway.post(
        *_request("responses", "legacy-passthrough", "none", stream=False)
    )
    assert response.status_code == 200, response.text
    assert gateway.legacy.efforts() == ["none"]


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "responses"])
async def test_none_on_a_thinking_only_route_uses_its_switch(gateway, surface):
    cfg = gateway.router.routes["legacy-passthrough"].adapters[0][0].config
    cfg.supported_params = ["thinking"]
    response = await gateway.post(*_request(surface, "legacy-passthrough", "none", stream=False))
    assert response.status_code == 200, response.text
    [sent] = gateway.legacy.bodies
    assert _controls(sent) == {"thinking": {"type": "disabled"}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        {"thinking": {"type": "disabled", "budget_tokens": 32}},
        {"output_config": {"effort": "low"}, "reasoning_effort": "high"},
    ],
)
async def test_messages_rejects_conflicts_before_streaming(gateway, extra):
    path, body = _request("messages", "mapped", None, stream=True)
    response = await gateway.post(path, {**body, **extra})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert "invalid_reasoning" in response.json()["error"]["message"]
    assert not gateway.primary.bodies
