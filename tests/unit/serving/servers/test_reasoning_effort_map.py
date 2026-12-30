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


def _enable_auto(gateway, candidates):
    profile = {"candidates": candidates}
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
    _enable_auto(gateway, [{"model": "auto-target", "reasoning_effort": "high"}])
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
    _enable_auto(gateway, [{"model": "auto-target", "reasoning_effort": "high"}])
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


@pytest.fixture
def strict_gateway(gateway):
    """Publish two real adapters with disjoint Max and Off capabilities."""
    from serving.routing_runtime.reconciler import RoutingReconciler

    entries = gateway.router.routes["overlap"].adapters
    for a, _ in entries:
        a.config.strict_reasoning = True
        a.config.default_reasoning_effort = "high"
        a.config.extra_body = {
            "reasoning_effort": "stale",
            "thinking": {"type": "enabled"},
            "reasoning": {"enabled": True},
            "chat_template_kwargs": {"thinking": True, "enable_thinking": True, "keep": 1},
        }
    entries[0][0].config.reasoning_effort_map = {"none": "none", "high": "xhigh"}
    for a, _ in gateway.router.routes["partial-fallback"].adapters:
        a.config.strict_reasoning = True
    services = gateway.app.state.services
    services.routing_reconciler = RoutingReconciler(services)
    services.live_routing_table = services.routing_reconciler.live_table
    yield gateway
    assert all(not b.active_leases for b in services.live_routing_table.all_bundles().values())


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "messages"])
@pytest.mark.parametrize(
    ("choice", "offline", "status", "rows"),
    [("off", True, 503, 1), ("off", False, 503, 0), ("unavailable", False, 400, 0)],
)
async def test_auto_preserves_offline_rejection_logging(
    strict_gateway, monkeypatch, surface, choice, offline, status, rows
):
    from unittest.mock import Mock

    from serving import spend_ledger
    from serving.observability import detached_tasks
    from serving.servers.routers.completions_cost import CostTracker

    gw = strict_gateway
    _enable_auto(gw, [{"model": "overlap"}])
    services = gw.app.state.services
    services.runtime_settings = RuntimeSettings(_SettingsStore({"log_rejected_requests": True}))
    bundle = services.live_routing_table.resolve("overlap")
    # The second endpoint is online only for the early reasoning refusals.
    admitted = [] if offline else [bundle.route.adapters[1]]
    monkeypatch.setattr(bundle.route_table, "eligible_adapters", lambda *a, **kw: admitted)
    charge = Mock()
    monkeypatch.setattr(CostTracker, "charge", charge)
    monkeypatch.setattr(spend_ledger, "charge", charge)
    pending = []
    schedule = detached_tasks.rejection_log

    def capture(coro):
        task = schedule(coro)
        pending.append(task)
        return task

    monkeypatch.setattr(detached_tasks, "rejection_log", capture)
    response = await gw.post(*_intent_request(surface, "auto-intelligence", choice, False))
    for task in pending:
        await task
    await services.completions_logger.stop()
    assert response.status_code == status, response.text
    assert "overlap" not in response.text
    assert not gw.primary.bodies and not gw.healthy.bodies
    charge.assert_not_called()
    writes = services.log_store.log_request.await_args_list
    assert len(writes) == rows, response.text
    if rows:
        row = writes[0].kwargs
        assert row["model_id"] == "auto-intelligence"
        assert row["status_code"] == 503
        assert row["usage"] is None and row.get("pricing") is None
        assert not row.get("cost_usd")
    code = "reasoning_unavailable" if status == 503 else "unsupported_reasoning"
    assert code in response.text
    if surface == "chat" and status == 503:
        assert response.headers["retry-after"] == "5"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", STREAM)
async def test_strict_messages_disabled_wins_over_output_effort(strict_gateway, stream):
    gw = strict_gateway
    path, body = _intent_request("messages", "overlap", "off", stream)
    body["output_config"] = {"effort": "max"}
    response = await gw.post(path, body)
    assert response.status_code == 200, response.text
    assert gw.primary.efforts() == ["none"]
    assert not gw.healthy.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("level", [None, "off", "low", "high", "max", "unavailable"])
async def test_strict_wire_and_scope(strict_gateway, surface, stream, level, monkeypatch):
    gateway = strict_gateway
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.0)
    response = await gateway.post(*_intent_request(surface, "overlap", level, stream))
    if level == "unavailable":
        assert response.status_code == 400, response.text
        assert "unsupported_reasoning" in response.text
        assert not gateway.primary.bodies and not gateway.healthy.bodies
        return
    assert response.status_code == 200, response.text
    if level in ("max", "low"):
        assert not gateway.primary.bodies
        [sent] = gateway.healthy.bodies
        expected = level
    else:
        assert not gateway.healthy.bodies
        [sent] = gateway.primary.bodies
        expected = "none" if level == "off" else "xhigh"
    assert _controls(sent) == {"reasoning_effort": expected, "chat_template_kwargs": {"keep": 1}}


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "responses"])
@pytest.mark.parametrize("stream", STREAM)
async def test_strict_failure_does_not_retry_an_incapable_provider(strict_gateway, surface, stream):
    gw = strict_gateway
    response = await gw.post(*_request(surface, "partial-fallback", "max", stream=stream))
    assert gw.down.efforts() == ["max"]
    assert not gw.healthy.bodies
    assert response.status_code in (500, 502, 503), response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_strict_stopped_default_does_not_downgrade_or_block_low(gateway, surface):
    from serving.config.weight_overrides import WeightOverrideResolver
    from serving.routing_runtime.reconciler import RoutingReconciler

    gw = gateway
    first, second = (adapter.config for adapter, _ in gw.router.routes["overlap"].adapters)
    for cfg in (first, second):
        cfg.strict_reasoning = True
        cfg.default_reasoning_effort = "high"
    second.reasoning_effort_map = {"low": "low"}
    gw.router.weight_override_resolver = WeightOverrideResolver(None)
    gw.router.weight_override_resolver.set_override("overlap", first.endpoint_id, 0.0)
    services = gw.app.state.services
    services.routing_reconciler = RoutingReconciler(services)
    services.live_routing_table = services.routing_reconciler.live_table
    policy = services.live_routing_table.resolve("overlap").reasoning_policy
    assert policy.supported_efforts == ("low",)
    assert policy.default_effort == "high"
    models = (await gw.get("/v1/models")).json()["data"]
    assert next(m["reasoning"] for m in models if m["id"] == "overlap") == {
        "supported_efforts": ["low"],
        "default_effort": "high",
    }
    _mount_playground(gw)
    items = (await gw.get("/internal/playground/models")).json()["models"]
    item = next(m for m in items if m["id"] == "overlap")
    assert item["default_effort"] == "high"
    assert item["reasoning_efforts"] == ["low"]
    for level in (None, "high"):
        response = await gw.post(*_request(surface, "overlap", level, stream=True))
        assert response.status_code == 503, response.text
        assert "reasoning_unavailable" in response.text
    assert not gw.primary.bodies and not gw.healthy.bodies
    response = await gw.post(*_request(surface, "overlap", "low", stream=True))
    assert response.status_code == 200, response.text
    assert gw.healthy.efforts() == ["low"]
    assert not gw.primary.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", STREAM)
async def test_strict_composed_cloud_opens_after_preflight(gateway, monkeypatch, stream):
    """Only the cloud supports Max. Losing it between admission and draw costs nothing."""
    from contextvars import Context
    from unittest.mock import Mock

    from routing.hybrid import HybridRouter
    from routing.model_router_registry import ModelRouterRegistry
    from serving.routing_runtime.reconciler import RoutingReconciler
    from serving.servers.hybrid_composition import HybridFixedRouterFactory

    gw = gateway
    local, cloud = (a.config for a, _ in gw.router.routes["overlap"].adapters)
    local.strict_reasoning = cloud.strict_reasoning = True
    local.deployment_type = "self_hosted"
    cloud.deployment_type = "provider_api"
    services = gw.app.state.services
    registry = services.model_router_registry = ModelRouterRegistry(
        {"overlap": {"router": "fixed", "router_params": {"hybrid_composition": True}}},
        shared_fixed_router=gw.router,
    )
    health = gw.router.endpoint_health_registry
    registry.set_hybrid_router_factory(
        HybridFixedRouterFactory(registry=registry, health_registry=health)
    )
    registry.get_router("overlap")
    services.routing_reconciler = RoutingReconciler(services)
    services.live_routing_table = services.routing_reconciler.live_table
    bundle = services.live_routing_table.resolve("overlap")
    assert isinstance(bundle.router, HybridRouter)
    draw = bundle.router.policy.select_backend
    snapshots = []

    def open_then_draw(*args, routing_options, **kwargs):
        assert routing_options.endpoint_scope == {cloud.endpoint_id}
        assert bundle.router.policy.compute.endpoint_health_registry is health
        # Failures from a single authenticated caller cannot trip the breaker.
        background = Context()
        for _ in range(20):
            background.run(health.record_failure, cloud.endpoint_id, reason="test")
        assert not health.allow_request(cloud.endpoint_id)
        assert health.allow_request(local.endpoint_id)
        snapshots.append(health.snapshot())
        return draw(*args, routing_options=routing_options, **kwargs)

    monkeypatch.setattr(bundle.router.policy, "select_backend", open_then_draw)
    tracker = Mock()
    gw.app.dependency_overrides[completions.get_cost_tracker] = lambda: tracker
    response = await gw.post(*_request("chat", "overlap", "max", stream=stream))
    assert response.status_code == 503, (response.text, gw.primary.efforts(), gw.healthy.efforts())
    assert "reasoning_unavailable" in response.text
    assert response.headers["retry-after"] == "5"
    assert not gw.primary.bodies and not gw.healthy.bodies
    assert snapshots == [health.snapshot()]
    tracker.charge.assert_not_called()
    assert not bundle.active_leases


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_strict_unavailable_before_dispatch(strict_gateway, surface, monkeypatch):
    gw = strict_gateway
    table = gw.app.state.services.live_routing_table
    bundle = table.all_bundles()["overlap"]
    monkeypatch.setattr(bundle.route_table, "eligible_adapters", lambda *a, **kw: [])
    response = await gw.post(*_request(surface, "overlap", "max", stream=True))
    assert response.status_code == 503, response.text
    assert "reasoning_unavailable" in response.text
    assert not gw.healthy.bodies and not gw.primary.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize(
    "mode, control",
    [
        ("effort_none", {"reasoning_effort": "disabled"}),
        ("template_thinking_false", {"chat_template_kwargs": {"thinking": False}}),
        ("template_enable_thinking_false", {"chat_template_kwargs": {"enable_thinking": False}}),
        ("thinking_disabled", {"thinking": {"type": "disabled"}}),
        ("reasoning_disabled", {"reasoning": {"enabled": False}}),
    ],
)
async def test_strict_catalog_off_mode(gateway, surface, stream, mode, control):
    from serving.routing_runtime.reconciler import RoutingReconciler

    register_models_text(
        gateway.router,
        f"""
models:
  - id: switch
    name: switch
    strict_reasoning: true
    default_reasoning_effort: none
    context_length: 32768
    max_output_length: 4096
    extra_body:
      thinking: {{type: enabled}}
      reasoning: {{enabled: true}}
      reasoning_effort: high
      chat_template_kwargs: {{thinking: true, enable_thinking: true}}
    route:
      - kind: vllm
        base_url: {gateway.primary.url}
        reasoning_effort_map: [[none, disabled], [high, xhigh]]
        reasoning_off_mode: {mode}
""",
    )
    services = gateway.app.state.services
    services.routing_reconciler = RoutingReconciler(services)
    services.live_routing_table = services.routing_reconciler.live_table
    cfg = gateway.router.routes["switch"].adapters[0][0].config
    for choice in (None, "off", "high"):
        response = await gateway.post(*_intent_request(surface, "switch", choice, stream))
        assert response.status_code == 200, response.text
        sent = gateway.primary.bodies[-1]
        assert _controls(sent) == ({"reasoning_effort": "xhigh"} if choice == "high" else control)
    assert cfg.extra_body["chat_template_kwargs"] == {"thinking": True, "enable_thinking": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_strict_batch_checks_each_item_and_rechecks_dispatch(strict_gateway, surface):
    from serving.batch.dispatch import dispatch_item
    from serving.batch.profiles import PROFILES
    from serving.batch.targets import AdmissionContext, check_item

    gw = strict_gateway
    services = gw.app.state.services
    ctx = AdmissionContext(
        USER,
        gw.router.routes,
        services,
        services.model_visibility_resolver,
        None,
        profile=PROFILES["2023-06-01"],
    )
    levels = ["max", "unknown", "off"]
    if surface == "messages":
        levels.append("off-with-output-effort")
    for level in levels:
        if level == "off-with-output-effort":
            _, body = _intent_request(surface, "overlap", "off", False)
            body["output_config"] = {"effort": "max"}
        else:
            _, body = _intent_request(surface, "overlap", level, False)
        canonical, problem = await check_item(surface, body, ctx)
        if level == "unknown":
            assert problem is not None and problem.code == "unsupported_reasoning"
        else:
            assert canonical == "overlap", problem
        outcome = await dispatch_item(
            app=gw.app,
            services=services,
            user_ctx=USER,
            body=body,
            target=surface,
            batch_id="test-batch",
            item_id=4,
            attempt=1,
            protocol_profile="2023-06-01",
        )
        assert outcome.status_code == (400 if level == "unknown" else 200), outcome
    assert gw.healthy.efforts() == ["max"]
    assert gw.primary.efforts() == (["none", "none"] if surface == "messages" else ["none"])


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "messages"])
async def test_strict_media_and_effort_must_share_an_endpoint(strict_gateway, surface):
    gw = strict_gateway
    gw.router.routes["overlap"].adapters[1][0].config.input_modalities = ["text", "image"]
    path, body = _intent_request(surface, "overlap", "off", False)
    image = (
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AQ=="}}
        if surface == "messages"
        else {"type": "image_url", "image_url": {"url": "data:image/png;base64,AQ=="}}
    )
    body["messages"][0]["content"] = [image]
    response = await gw.post(path, body)
    assert response.status_code == 400 and "unsupported_reasoning" in response.text, response.text
    assert not gw.primary.bodies and not gw.healthy.bodies


@pytest.mark.asyncio
async def test_strict_admin_pin_cannot_override_effort(strict_gateway):
    gw = strict_gateway
    gw.app.dependency_overrides[verify_api_key] = lambda: {**USER, "is_admin": True}
    path, body = _request("chat", "overlap", "max", stream=False)
    pin = gw.router.routes["overlap"].adapters[0][0].config.endpoint_id
    async with AsyncClient(transport=ASGITransport(app=gw.app), base_url="http://test") as client:
        response = await client.post(path, json=body, headers={"X-Route-Pin": pin})
    assert response.status_code == 400 and "unsupported_reasoning" in response.text, response.text
    assert not gw.primary.bodies and not gw.healthy.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_strict_snapshot_keeps_bindings_even_when_config_changes(strict_gateway, surface):
    gw = strict_gateway
    config = gw.router.routes["overlap"].adapters[0][0].config
    config.reasoning_effort_map.clear()
    config.reasoning_off_mode = "thinking_disabled"
    response = await gw.post(*_intent_request(surface, "overlap", "off", True))
    assert response.status_code == 200, response.text
    assert gw.primary.efforts() == ["none"]


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("choice", [None, "off", "max"])
async def test_strict_nimbus_lease_and_spill(gateway, monkeypatch, surface, stream, choice):
    await _check_nimbus_spill(gateway, monkeypatch, surface, stream, choice)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["off", None])
async def test_strict_playground_messages_waits_for_nimbus(gateway, monkeypatch, choice):
    _mount_playground(gateway)
    await _check_nimbus_spill(gateway, monkeypatch, "messages", True, choice, playground=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "messages"])
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize(
    "control",
    [{"type": "enabled"}, {"type": "enabled", "budget_tokens": 1024}, {"type": "adaptive"}],
)
async def test_strict_native_thinking_cannot_fall_back_to_the_default(
    strict_gateway, surface, stream, control
):
    gw = strict_gateway
    path, body = _request(surface, "overlap", None, stream=stream)
    body.update(thinking=control, max_tokens=2048)
    response = await gw.post(path, body)
    assert response.status_code == 400, response.text
    assert "unsupported_reasoning" in response.text
    assert not gw.primary.bodies and not gw.healthy.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("refusal", ["circuit", "target"])
async def test_strict_messages_nimbus_cloud_refusal_before_first_frame(
    gateway, monkeypatch, stream, refusal
):
    from routing.backends import FixedCloudBackend
    from routing.routers import AllCircuitsOpenError, TargetUnavailableError

    exc = AllCircuitsOpenError if refusal == "circuit" else TargetUnavailableError
    cloud_scopes = []

    async def refuse(*args, routing_options, **kwargs):
        cloud_scopes.append(routing_options.endpoint_scope)
        raise exc("private endpoint details")

    async def refuse_stream(*args, **kwargs):
        await refuse(*args, **kwargs)
        yield  # pragma: no cover

    monkeypatch.setattr(FixedCloudBackend, "chat_completion", refuse)
    monkeypatch.setattr(FixedCloudBackend, "stream_chat_completion", refuse_stream)
    await _check_nimbus_spill(
        gateway, monkeypatch, "messages", stream, "high", cloud_scopes=cloud_scopes
    )


async def _check_nimbus_spill(
    gateway, monkeypatch, surface, stream, choice, *, playground=False, cloud_scopes=None
):
    from contextlib import asynccontextmanager

    from routing.model_router_registry import ModelRouterRegistry
    from serving.adapters import nimbus_lease
    from serving.adapters.upstream_limiter import EngineDeclined
    from serving.routing_runtime.reconciler import RoutingReconciler

    local, cloud = (a.config for a, _ in gateway.router.routes["overlap"].adapters)
    for cfg in (local, cloud):
        cfg.strict_reasoning = True
        cfg.default_reasoning_effort = "high"
    local.admission = "nimbus"
    local.admission_lease_socket = "/run/nimbus/test.sock"
    local.deployment_type = "self_hosted"
    local.reasoning_effort_map = {"none": "none", "high": "xhigh"}
    local.reasoning_off_mode = "template_thinking_false"
    cloud.deployment_type = "provider_api"
    cloud.reasoning_effort_map = {"high": "medium", "max": "max"}
    calls = []

    class Declining:
        async def acquire(self, **kw):
            calls.append(_controls(kw))
            if surface == "messages" and choice is None:
                # The retired version must remain forkable through the stream
                # owner (or the buffered execution) until cloud spill finishes.
                assert _publish_low_only(gateway) is original
                assert original.retired and original.active_leases
            raise EngineDeclined("declined_at_cutoff", ttft_left_ms=300)

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Declining()

    monkeypatch.setattr(nimbus_lease, "lease_connection", connect)
    services = gateway.app.state.services
    registry = services.model_router_registry = ModelRouterRegistry(
        {
            "overlap": {
                "router": "nimbus",
                "router_params": {"cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1}},
            }
        },
        shared_fixed_router=gateway.router,
    )
    owner = registry.get_router("overlap")
    await owner.start()
    try:
        services.routing_reconciler = RoutingReconciler(services)
        services.live_routing_table = services.routing_reconciler.live_table
        original = services.live_routing_table.resolve("overlap")
        path, body = _intent_request(surface, "overlap", choice, stream)
        response = await gateway.post("/internal/playground/messages" if playground else path, body)
        assert not gateway.primary.bodies
        if cloud_scopes is not None:
            assert calls == [{"reasoning_effort": "xhigh"}]
            assert cloud_scopes == [{cloud.endpoint_id}]
            assert not gateway.healthy.bodies
            assert response.status_code == 503, response.text
            assert response.headers["retry-after"] == "5"
            error = response.json()["error"]
            assert error["type"] == "overloaded_error"
            assert "reasoning_unavailable" in error["message"]
            assert "private endpoint details" not in response.text
        elif choice == "off":
            assert calls == [{"chat_template_kwargs": {"thinking": False}}]
            assert not gateway.healthy.bodies
            assert response.status_code == 503, response.text
            assert "reasoning_unavailable" in response.text
            if playground:
                assert response.json()["error"]["type"] == "overloaded_error"
        else:
            assert response.status_code == 200, response.text
            if playground:
                assert response.text.count("event: message_start") == 1
            assert calls == ([] if choice == "max" else [{"reasoning_effort": "xhigh"}])
            assert gateway.healthy.efforts() == ["max" if choice == "max" else "medium"]
        assert not original.active_leases
        assert not services.live_routing_table.all_bundles()["overlap"].active_leases
    finally:
        await owner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
async def test_strict_routewise_scope(gateway, surface, stream):
    from routing.model_router_registry import ModelRouterRegistry
    from serving.routing_runtime.reconciler import RoutingReconciler

    for adapter, _ in gateway.router.routes["overlap"].adapters:
        adapter.config.strict_reasoning = True
    services = gateway.app.state.services
    registry = services.model_router_registry = ModelRouterRegistry(
        {"overlap": {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=gateway.router,
    )
    registry.get_router("overlap")
    services.routing_reconciler = RoutingReconciler(services)
    services.live_routing_table = services.routing_reconciler.live_table
    response = await gateway.post(*_request(surface, "overlap", "max", stream=stream))
    assert response.status_code == 200, response.text
    assert not gateway.primary.bodies and gateway.healthy.efforts() == ["max"]
    assert not services.live_routing_table.all_bundles()["overlap"].active_leases


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_strict_auto_skips_a_model_without_off(strict_gateway, surface):
    gateway = strict_gateway
    _enable_auto(gateway, [{"model": "partial-fallback"}, {"model": "overlap"}])
    response = await gateway.post(*_intent_request(surface, "auto-intelligence", "off", False))
    assert response.status_code == 200, response.text
    assert gateway.primary.efforts() == ["none"]
    assert not gateway.down.bodies and not gateway.healthy.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("choice", [None, "off"])
async def test_strict_auto_default_supported_by_one_endpoint(strict_gateway, surface, choice):
    gateway = strict_gateway
    _enable_auto(gateway, [{"model": "overlap", "reasoning_effort": "max"}])
    response = await gateway.post(*_intent_request(surface, "auto-intelligence", choice, False))
    assert response.status_code == 200, response.text
    assert gateway.primary.efforts() == (["none"] if choice == "off" else [])
    assert gateway.healthy.efforts() == ([] if choice == "off" else ["max"])


@pytest.fixture
def playground_gateway(strict_gateway):
    _mount_playground(strict_gateway)
    return strict_gateway


def _mount_playground(gateway):
    from serving.servers.routers import playground

    app = gateway.app
    app.include_router(playground.router)
    app.dependency_overrides[playground._playground_caller] = lambda: USER


@pytest.mark.asyncio
async def test_completion_only_model_cannot_advertise_chat_efforts(gateway):
    from serving.model_catalog import agent_visible_models

    # A completion-only engine may inherit a map, but it has no chat template.
    register_models_text(
        gateway.router,
        f"""
models:
  - id: base-engine
    name: Base
    model_type: completion
    route:
      - kind: vllm
        base_url: {gateway.primary.url}
        reasoning_effort_map: {{high: high}}
""",
    )
    _mount_playground(gateway)
    models = {m["id"]: m for m in (await gateway.get("/v1/models")).json()["data"]}
    assert models["base-engine"]["supported_features"] == ["completions"]
    assert models["base-engine"]["reasoning"] is None
    anthropic = await gateway.get("/v1/models", {"anthropic-version": "2023-06-01"})
    assert "base-engine" not in {m["id"] for m in anthropic.json()["data"]}
    pg = await gateway.get("/internal/playground/models")
    assert "base-engine" not in {m["id"] for m in pg.json()["models"]}
    assert "base-engine" not in await agent_visible_models(gateway.router, user_ctx=USER)


@pytest.mark.asyncio
async def test_strict_catalog_uses_published_contract_on_every_surface(playground_gateway):
    from serving.model_catalog import agent_model_reasoning

    gw = playground_gateway
    levels = ["none", "high", "low", "max"]
    # A later config edit must not change any listing before publication.
    gw.router.routes["overlap"].adapters[0][0].config.reasoning_effort_map = {"other": "low"}
    models = {m["id"]: m for m in (await gw.get("/v1/models")).json()["data"]}
    assert models["overlap"]["reasoning"] == {"supported_efforts": levels, "default_effort": "high"}
    assert models["partial-fallback"]["reasoning"]["default_effort"] is None
    assert models["mapped"]["reasoning"] == {"supported_efforts": ["low", "high", "max"]}
    anthropic = await gw.get("/v1/models", {"anthropic-version": "2023-06-01"})
    model = next(m for m in anthropic.json()["data"] if m["id"] == "overlap")
    assert model["capabilities"]["effort"] == {
        "supported": True,
        "low": {"supported": True},
        "medium": {"supported": False},
        "high": {"supported": True},
        "xhigh": {"supported": False},
        "max": {"supported": True},
    }
    pg = {m["id"]: m for m in (await gw.get("/internal/playground/models")).json()["models"]}
    assert pg["overlap"]["reasoning_efforts"] == levels
    assert pg["overlap"]["default_effort"] == "high"
    assert pg["partial-fallback"]["default_effort"] is None
    assert "default_effort" not in pg["mapped"]
    assert not pg["overlap"]["providers"]
    from serving.routing_runtime.view import resolve_readonly_routing_snapshot

    efforts, defaults = agent_model_reasoning(
        gw.router,
        ["overlap", "mapped"],
        routing_snapshot=resolve_readonly_routing_snapshot(gw.app.state.services, gw.router),
    )
    assert efforts == {"overlap": levels, "mapped": ["low", "high", "max"]}
    assert defaults == {"overlap": "high"}


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("level", [None, "off", "max"])
async def test_strict_playground_wire(playground_gateway, surface, level, monkeypatch):
    gw = playground_gateway
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.0)
    _, body = _intent_request(surface, "overlap", level, True)
    if surface == "chat":
        body.pop("stream")
        if level == "off":
            body.pop("thinking")
            body["reasoning_effort"] = "none"
    response = await gw.post(f"/internal/playground/{surface}", body)
    assert response.status_code == 200, response.text
    [sent] = gw.primary.bodies + gw.healthy.bodies
    assert bool(gw.healthy.bodies) == (level == "max")
    expected = {None: "xhigh", "off": "none", "max": "max"}[level]
    assert _controls(sent) == {"reasoning_effort": expected, "chat_template_kwargs": {"keep": 1}}


def _publish_low_only(gw):
    """Replace overlap with a new route that cannot serve Max or Off."""
    from serving.routing_runtime.reconciler import RoutingReconciler

    router = FixedRouter()
    register_models_text(
        router, _models_document(gw.primary.url, gw.down.url, gw.healthy.url, gw.legacy.url)
    )
    for adapter, _ in router.routes["overlap"].adapters:
        adapter.config.strict_reasoning = True
        adapter.config.default_reasoning_effort = "low"
        adapter.config.reasoning_effort_map = {"low": "low"}
    replacement = RoutingReconciler(AppServices(router=router)).live_table.resolve("overlap")
    services = gw.app.state.services
    return services.live_routing_table.publish(replacement, services=services)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("choice", [None, "off"])
async def test_strict_auto_rechecks_before_committing_session(
    strict_gateway, monkeypatch, surface, choice
):
    from serving import auto_mode

    gw = strict_gateway
    _enable_auto(gw, [{"model": "overlap", "reasoning_effort": e} for e in ("max", "low")])
    sessions = gw.app.state.services.auto_mode.sessions
    saved = []
    monkeypatch.setattr(sessions, "put", lambda key, state: saved.append(state.candidate))
    checkout = auto_mode.checkout_model
    attempts = []

    def publish_then_checkout(model, **kwargs):
        if not attempts:
            _publish_low_only(gw)
        attempts.append(model)
        return checkout(model, **kwargs)

    monkeypatch.setattr(auto_mode, "checkout_model", publish_then_checkout)
    response = await gw.post(*_intent_request(surface, "auto-intelligence", choice, False))
    if choice == "off":
        assert response.status_code == 400, response.text
        assert "unsupported_reasoning" in response.text
        assert attempts == ["overlap"]
        assert not saved and not gw.primary.bodies and not gw.healthy.bodies
        return
    assert response.status_code == 200, response.text
    assert attempts == ["overlap", "overlap"]
    assert [candidate.reasoning_effort for candidate in saved] == ["low"]
    assert gw.primary.efforts() + gw.healthy.efforts() == ["low"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["publish", "refuse", "cancel", "explicit"])
async def test_strict_messages_rebind_owns_its_effort_and_lease(gateway, monkeypatch, stage):
    import asyncio

    from serving.routing_runtime.checkout import BoundRequestExecution
    from serving.routing_runtime.reconciler import RoutingReconciler

    gw = gateway
    source = gw.router.routes["mapped"].adapters[0][0].config
    source.supported_params = ["reasoning_effort", "max_tokens"]
    source.strict_reasoning = True
    source.default_reasoning_effort = "low"
    for adapter, _ in gw.router.routes["overlap"].adapters:
        adapter.config.strict_reasoning = True
        adapter.config.default_reasoning_effort = "max"
    services = gw.app.state.services
    services.routing_reconciler = RoutingReconciler(services)
    live = services.live_routing_table = services.routing_reconciler.live_table
    original = live.resolve("mapped")
    target = live.resolve("overlap")
    checked = []

    async def enabled():
        return True

    check = BoundRequestExecution.check_access

    async def during_validation(execution, *args, **kwargs):
        if execution.bundle is target:
            checked.append(execution.canonical_model_id)
            assert original.active_leases == target.active_leases == 1
            if stage == "cancel":
                raise asyncio.CancelledError
            if stage == "refuse":
                from serving.model_access import ModelAccessDenial

                return ModelAccessDenial.ROLE
            assert _publish_low_only(gw) is target
        return await check(execution, *args, **kwargs)

    from serving.surfaces.messages import preparation as messages_preparation

    monkeypatch.setattr(BoundRequestExecution, "check_access", during_validation)
    monkeypatch.setattr(messages_preparation, "_SMALL_MAXTOK_REROUTE_TARGET", "overlap")
    monkeypatch.setattr(messages_preparation, "_reroute_enabled", enabled)
    path, body = _request(
        "messages", "mapped", "high" if stage == "explicit" else None, stream=False
    )
    if stage == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await gw.post(path, body)
        assert not gw.primary.bodies and not gw.healthy.bodies
    else:
        response = await gw.post(path, body)
        assert response.status_code == 200, response.text
        if stage == "publish":
            assert not gw.primary.bodies
            assert gw.healthy.efforts() == ["max"]
            assert gw.healthy.bodies[0]["max_tokens"] == 512
        else:
            assert not gw.healthy.bodies
            assert gw.primary.efforts() == ["xhigh" if stage == "explicit" else "high"]
            assert gw.primary.bodies[0]["max_tokens"] == 64
    assert checked == ([] if stage == "explicit" else ["overlap"])
    assert original.active_leases == target.active_leases == 0
    assert not live.resolve("overlap").active_leases


@pytest.mark.asyncio
async def test_strict_playground_registration_failure_closes_stream(
    playground_gateway, monkeypatch
):
    from serving.servers.routers import playground

    gw = playground_gateway
    bundle = gw.app.state.services.live_routing_table.resolve("overlap")
    serve = playground.serve_messages_http

    class FailedRegistration(list):
        def append(self, stream):
            assert bundle.active_leases == 1
            raise RuntimeError("registration failed")

    async def reject(request, outcome, streams):
        return await serve(request, outcome, FailedRegistration())

    monkeypatch.setattr(playground, "serve_messages_http", reject)
    _, body = _request("messages", "overlap", "max", stream=True)
    with pytest.raises(RuntimeError, match="registration failed"):
        await gw.post("/internal/playground/messages", body)
    assert not bundle.active_leases
    assert not gw.primary.bodies and not gw.healthy.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["chat", "messages"])
@pytest.mark.parametrize("choice", [None, "max"])
@pytest.mark.parametrize("with_off", [False, True])
async def test_auto_image_uses_candidate_effort_before_selection(
    strict_gateway, surface, choice, with_off
):
    gw = strict_gateway
    gw.router.routes["overlap"].adapters[1][0].config.input_modalities = ["text", "image"]
    candidates = [{"model": "overlap", "reasoning_effort": "max"}]
    if with_off:
        candidates.insert(0, {"model": "overlap", "reasoning_effort": "none"})
    _enable_auto(gw, candidates)
    path, body = _intent_request(surface, "auto-intelligence", choice, False)
    body["messages"][0]["content"] = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AQ=="}}
        if surface == "messages"
        else {"type": "image_url", "image_url": {"url": "data:image/png;base64,AQ=="}}
    ]
    response = await gw.post(path, body)
    assert response.status_code == 200, response.text
    assert gw.healthy.efforts() == ["max"]
    assert not gw.primary.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", STREAM)
@pytest.mark.parametrize("choice,status", [("off", 200), ("max", 503), ("high", 503), ("bad", 400)])
async def test_strict_pricing_covers_every_possible_fallback(
    strict_gateway, stream, choice, status
):
    gw = strict_gateway
    gw.router.routes["overlap"].adapters[1][0].config.pricing_source = {"provider": "missing"}
    response = await gw.post(*_intent_request("chat", "overlap", choice, stream))
    assert response.status_code == status, response.text
    assert gw.primary.efforts() == (["none"] if status == 200 else [])
    assert not gw.healthy.bodies
    if status == 400:
        assert "unsupported_reasoning" in response.text
    if status == 503:
        assert "pricing" in response.text.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stream", STREAM)
async def test_strict_routewise_checks_out_of_scope_reference_before_dispatch(
    gateway, monkeypatch, surface, stream
):
    from routing.model_router_registry import ModelRouterRegistry
    from serving.routing_runtime.reconciler import RoutingReconciler

    first, second = (a.config for a, _ in gateway.router.routes["overlap"].adapters)
    first.strict_reasoning = second.strict_reasoning = True
    first.reasoning_effort_map = {"none": "none"}
    second.reasoning_effort_map = {"max": "max"}
    services = gateway.app.state.services
    registry = services.model_router_registry = ModelRouterRegistry(
        {"overlap": {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=gateway.router,
    )
    registry.get_router("overlap")
    services.routing_reconciler = RoutingReconciler(services)
    services.live_routing_table = services.routing_reconciler.live_table
    bundle = services.live_routing_table.resolve("overlap")
    second.pricing_source = {"provider": "missing"}

    def unexpected_commit(*args, **kwargs):
        pytest.fail("missing RouteWise reference price reached resource commitment")

    monkeypatch.setattr(bundle.router, "_commit_candidate", unexpected_commit)
    response = await gateway.post(*_intent_request(surface, "overlap", "off", stream))
    assert response.status_code == 503, response.text
    assert not gateway.primary.bodies and not gateway.healthy.bodies
    assert not bundle.active_leases


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize(
    ("level", "status", "code"),
    [("unavailable", 400, "unsupported_reasoning"), ("off", 503, "reasoning_unavailable")],
)
async def test_auto_distinguishes_impossible_effort_from_offline_support(
    strict_gateway, monkeypatch, surface, level, status, code
):
    gw = strict_gateway
    _enable_auto(gw, [{"model": "partial-fallback"}, {"model": "overlap"}])
    # The only model configured for Off is down. Neither model knows "unavailable".
    table = gw.app.state.services.live_routing_table.resolve("overlap").route_table
    eligible = table.eligible_adapters

    def offline(model, **kwargs):
        return [] if model == "overlap" else eligible(model, **kwargs)

    monkeypatch.setattr(table, "eligible_adapters", offline)
    response = await gw.post(*_intent_request(surface, "auto-intelligence", level, False))
    assert response.status_code == status, response.text
    assert code in response.text
    assert "partial-fallback" not in response.text and "overlap" not in response.text
    assert not gw.down.bodies and not gw.healthy.bodies and not gw.primary.bodies


@pytest.mark.asyncio
async def test_auto_offline_tool_capable_level_is_retryable(strict_gateway, monkeypatch):
    gw = strict_gateway
    _enable_auto(gw, [{"model": "overlap", "reasoning_effort": level} for level in ("high", "max")])
    bundle = gw.app.state.services.live_routing_table.resolve("overlap")
    first, second = bundle.route.adapters
    first[0].config.supports_tools = False
    second[0].config.supports_tools = True
    monkeypatch.setattr(bundle.route_table, "eligible_adapters", lambda *a, **kw: [first])
    path, body = _request("chat", "auto-intelligence", None, stream=False)
    body["tools"] = [{"type": "function", "function": {"name": "lookup"}}]
    response = await gw.post(path, body)
    assert response.status_code == 503, response.text
    assert "reasoning_unavailable" in response.text
    assert "overlap" not in response.text
    assert not gw.healthy.bodies and not gw.primary.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("all_offline", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize(
    ("limit", "detail"), [("tools", "supports tools"), ("context", "too long")]
)
async def test_auto_offline_level_still_checks_hard_limits(
    strict_gateway, monkeypatch, all_offline, explicit, limit, detail
):
    gw = strict_gateway
    _enable_auto(gw, [{"model": "overlap", "reasoning_effort": level} for level in ("high", "max")])
    bundle = gw.app.state.services.live_routing_table.resolve("overlap")
    first, second = bundle.route.adapters
    # Only the second endpoint maps Max. With an explicit Max, even a
    # capable High endpoint must not make the request look retryable.
    first_cfg, second_cfg = first[0].config, second[0].config
    path, body = _request("chat", "auto-intelligence", "max" if explicit else None, stream=False)
    if limit == "tools":
        body["tools"] = [{"type": "function", "function": {"name": "lookup"}}]
        first_cfg.supports_tools = explicit
        second_cfg.supports_tools = False
    else:
        body["max_tokens"] = 128
        if not explicit:
            first_cfg.context_length = 64
        second_cfg.context_length = 64
    admitted = [] if all_offline else [first]
    monkeypatch.setattr(bundle.route_table, "eligible_adapters", lambda *a, **kw: admitted)
    response = await gw.post(path, body)
    assert response.status_code == 400, response.text
    assert detail in response.text and "overlap" not in response.text
    assert not gw.healthy.bodies and not gw.primary.bodies


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["tools", "context"])
async def test_auto_offline_max_recovers_on_the_capable_endpoint(
    strict_gateway, monkeypatch, limit
):
    gw = strict_gateway
    _enable_auto(gw, [{"model": "overlap", "reasoning_effort": "high"}])
    bundle = gw.app.state.services.live_routing_table.resolve("overlap")
    first, second = bundle.route.adapters
    path, body = _request("chat", "auto-intelligence", "max", stream=False)
    if limit == "tools":
        body["tools"] = [{"type": "function", "function": {"name": "lookup"}}]
        first[0].config.supports_tools = False
        second[0].config.supports_tools = True
    else:
        body["max_tokens"] = 128
        first[0].config.context_length = 64
    with monkeypatch.context() as patch:
        patch.setattr(bundle.route_table, "eligible_adapters", lambda *a, **kw: [first])
        response = await gw.post(path, body)
        assert response.status_code == 503, response.text
        assert "reasoning_unavailable" in response.text and "overlap" not in response.text
        assert not gw.healthy.bodies and not gw.primary.bodies
    response = await gw.post(path, body)
    assert response.status_code == 200, response.text
    assert gw.healthy.efforts() == ["max"] and not gw.primary.bodies


@pytest.mark.asyncio
async def test_auto_offline_high_cannot_combine_limits_across_endpoints(
    strict_gateway, monkeypatch
):
    gw = strict_gateway
    _enable_auto(gw, [{"model": "overlap", "reasoning_effort": "high"}])
    bundle = gw.app.state.services.live_routing_table.resolve("overlap")
    first, second = bundle.route.adapters
    first[0].config.supports_tools = False
    second[0].config.supports_tools = True
    window = second[0].config.context_length
    second[0].config.context_length = 64
    monkeypatch.setattr(bundle.route_table, "eligible_adapters", lambda *a, **kw: [])
    path, body = _request("chat", "auto-intelligence", None, stream=False)
    body["tools"] = [{"type": "function", "function": {"name": "lookup"}}]
    body["max_tokens"] = 128
    response = await gw.post(path, body)
    assert response.status_code == 400, response.text
    assert "overlap" not in response.text
    # Now a single High endpoint meets both limits, but it is still offline.
    second[0].config.context_length = window
    response = await gw.post(path, body)
    assert response.status_code == 503, response.text
    assert "reasoning_unavailable" in response.text
    assert not gw.healthy.bodies and not gw.primary.bodies
