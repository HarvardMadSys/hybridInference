"""A chat body an adapter cannot convert is the caller's 400, not an endpoint failure.

Regression: ``image_url: 5`` or ``tools: [{"type": "function", "function": 5}]``
raised ``AttributeError`` in the Claude, Gemini, MiniMax and Kimi request
conversions before anything was sent. It was answered as a 500 and charged to
the endpoint, so three such requests from two keys opened the circuit for every
caller of the model.
"""

from __future__ import annotations

import logging
from itertools import cycle
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from routing.endpoint_health import _CircuitState
from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.anthropic_translator import UntranslatableRequest
from serving.adapters.base import ModelConfig
from serving.adapters.claude import ClaudeAdapter
from serving.adapters.gemini import GeminiAdapter
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.profiles import ProviderProfile, normalize_tools_for_profile
from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

HI = {"role": "user", "content": "hi"}
BAD_IMAGE = {
    "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": 5}}]}]
}
BAD_TOOL = {"messages": [HI], "tools": [{"type": "function", "function": 5}]}
BAD_TOOL_CHOICE = {
    "messages": [HI],
    "tools": [{"type": "function", "function": {"name": "f"}}],
    "tool_choice": {"type": "function", "function": 5},
}
BAD_CALL_ID = {
    "messages": [
        HI,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": ["c1"], "type": "function", "function": {"name": "f"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]
}
BAD_TOOL_TEXT = {
    "messages": [{"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": 5}]}]
}


def _adapter(cls: type, profile: str | None = None):
    return cls(
        ModelConfig(
            id="m",
            name="m",
            provider="mock",
            base_url="https://mock.example",
            api_key="k",
            context_length=8192,
            max_output_length=1024,
            supports_tools=True,
            input_modalities=["text", "image"],
            provider_profile=profile,
        )
    )


@pytest.fixture
def sent(monkeypatch) -> list[str]:
    """Record every upstream call; none may be made."""
    from serving.http import AsyncHTTPClient

    calls: list[str] = []

    async def session(self):
        calls.append("sent")
        raise AssertionError("nothing may be sent")

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", session)
    return calls


@pytest_asyncio.fixture
async def client(anthropic_test_app, monkeypatch):
    """The chat and Responses routes, each request from the next of two callers."""
    import routing.endpoint_health as health
    from serving.observability import alerts
    from serving.servers.routers import completions, responses

    monkeypatch.setattr(alerts, "alert_slack", AsyncMock())
    callers = cycle(["key-a", "key-b"])
    monkeypatch.setattr(health, "_caller_key", lambda _caller_id=None: next(callers))
    anthropic_test_app.include_router(completions.router)
    anthropic_test_app.include_router(responses.router)
    async with AsyncClient(
        transport=ASGITransport(app=anthropic_test_app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {ANTHROPIC_TEST_API_KEY}"},
    ) as c:
        yield c


def _uncharged(router) -> None:
    for state in router.endpoint_health_registry.snapshot().values():
        assert state["circuit_state"] == _CircuitState.CLOSED
        assert state["availability"] == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("cls", "profile", "body"),
    [
        pytest.param(ClaudeAdapter, None, BAD_IMAGE, id="claude-image"),
        pytest.param(ClaudeAdapter, None, BAD_TOOL, id="claude-tool"),
        pytest.param(ClaudeAdapter, None, BAD_TOOL_CHOICE, id="claude-tool-choice"),
        pytest.param(AnthropicAdapter, None, BAD_IMAGE, id="anthropic-image"),
        pytest.param(AnthropicAdapter, None, BAD_CALL_ID, id="anthropic-call-id"),
        pytest.param(GeminiAdapter, None, BAD_TOOL, id="gemini-tool"),
        pytest.param(GeminiAdapter, None, BAD_TOOL_CHOICE, id="gemini-tool-choice"),
        pytest.param(GeminiAdapter, None, BAD_TOOL_TEXT, id="gemini-tool-result"),
        pytest.param(OpenAICompatAdapter, "minimax", BAD_CALL_ID, id="minimax-call-id"),
    ],
)
async def test_an_unreadable_chat_body_is_the_callers_400(
    client, anthropic_compat_router, sent, caplog, cls, profile, body, stream
):
    anthropic_compat_router.register_route("m", [(_adapter(cls, profile), 1.0)])

    with caplog.at_level(logging.WARNING, logger="serving.adapters.base"):
        for _ in range(4):
            r = await client.post(
                "/v1/chat/completions", json={"model": "m", "stream": stream, **body}
            )
            assert r.status_code == 400, r.text
            assert "unsupported shape" in r.text

    assert sent == []
    _uncharged(anthropic_compat_router)
    logged = [rec for rec in caplog.records if rec.getMessage() == "untranslatable_request"]
    assert len(logged) == 4
    assert all(rec.error_type and "raised in" in rec.source for rec in logged)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_the_same_body_through_responses_is_a_400(
    client, anthropic_compat_router, sent, stream
):
    anthropic_compat_router.register_route("m", [(_adapter(ClaudeAdapter), 1.0)])
    body = {
        "model": "m",
        "stream": stream,
        "store": False,
        "input": [{"role": "user", "content": [{"type": "input_image", "image_url": {"url": 5}}]}],
    }

    for _ in range(4):
        r = await client.post("/v1/responses", json=body)
        assert r.status_code == 400, r.text

    assert sent == []
    _uncharged(anthropic_compat_router)


@pytest.mark.asyncio
async def test_an_upstream_reply_that_cannot_be_read_is_still_the_endpoints(monkeypatch):
    """Only the request's conversion is the caller's: a bad reply keeps its own error."""
    adapter = _adapter(ClaudeAdapter)
    adapter.http = AsyncMock()
    adapter.http.json_post.return_value = {"content": [5]}

    with pytest.raises(AttributeError):
        await adapter.chat_completion([HI])


def test_a_tool_schema_nested_too_deep_to_normalize_is_the_callers_400():
    """Called directly: not every supported Python can encode the body for a request."""
    schema: dict = {}
    for _ in range(1200):
        schema = {"items": schema}
    tools = [{"type": "function", "function": {"name": "f", "parameters": schema}}]

    with pytest.raises(UntranslatableRequest) as refused:
        normalize_tools_for_profile(ProviderProfile.KIMI, tools)
    assert refused.value.status == 400
