"""The OpenCode Go kind: where it sends, and the headers Go requires."""

from __future__ import annotations

from typing import Any

import aiohttp
import pytest
from yarl import URL

from serving.adapters import OpenCodeGoAdapter, dynamic_keys
from serving.adapters.opencode_go import OPENCODE_GO_USER_AGENT, is_opencode_url, opencode_session
from serving.routing_runtime.provider_specs import PROVIDER_TARGETS
from serving.servers.registry import _make_adapter
from serving.servers.routers.admin import provider_routes
from serving.utils import context as req_ctx

_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
_OPENING = [
    {"role": "system", "content": "You are a coding agent."},
    {"role": "user", "content": "Fix the failing test."},
]
_ANSWER = {
    "id": "c1",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
}
_FRAMES = [
    '{"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}',
    '{"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
    '{"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}',
    "[DONE]",
]


class _Upstream:
    """Records each request; refuses the first ``refusals`` with a 429."""

    def __init__(self, refusals: int = 0) -> None:
        self.sent: list[dict[str, Any]] = []
        self._refusals = refusals

    def _take(self, url: str, json: dict[str, Any], headers: dict[str, str]) -> None:
        self.sent.append({"url": url, "json": json, "headers": headers})
        if len(self.sent) <= self._refusals:
            info = aiohttp.RequestInfo(URL(url), "POST", {}, URL(url))  # type: ignore[arg-type]
            raise aiohttp.ClientResponseError(info, (), status=429, message="usage limit reached")

    async def json_post(self, url: str, json: Any, headers: Any, **_: Any) -> dict[str, Any]:
        self._take(url, json, headers)
        return _ANSWER

    async def stream_post(self, url: str, json: Any, headers: Any, **_: Any):
        self._take(url, json, headers)
        for frame in _FRAMES:
            yield f"data: {frame}"


def _adapter(upstream: _Upstream, **overrides: Any) -> OpenCodeGoAdapter:
    cfg = {
        "id": "glm",
        "name": "GLM",
        "provider": "opencode_go",
        "base_url": _BASE_URL,
        "api_key": "go-key",
        "provider_model_id": "glm-5.4",
        **overrides,
    }
    adapter = _make_adapter("opencode_go", cfg)
    assert isinstance(adapter, OpenCodeGoAdapter)
    adapter.http = upstream  # type: ignore[assignment]
    return adapter


async def _send(adapter: OpenCodeGoAdapter, *, stream: bool) -> None:
    if stream:
        async for _ in adapter.stream_chat_completion(_OPENING):
            pass
    else:
        await adapter.chat_completion(_OPENING)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_request_goes_to_go_with_its_headers(stream: bool) -> None:
    upstream = _Upstream()
    with req_ctx.push(client_session="client-session"):
        await _send(_adapter(upstream), stream=stream)

    (sent,) = upstream.sent
    assert sent["url"] == f"{_BASE_URL}/chat/completions"
    assert sent["json"]["model"] == "glm-5.4"
    assert sent["headers"]["Authorization"] == "Bearer go-key"
    assert sent["headers"]["User-Agent"] == OPENCODE_GO_USER_AGENT
    session = sent["headers"]["x-opencode-session"]
    assert session.startswith("ses_")
    assert "client-session" not in session
    if stream:
        assert sent["json"]["stream_options"] == {"include_usage": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_key_rotation_keeps_the_session(stream: bool) -> None:
    upstream = _Upstream(refusals=1)
    await _send(_adapter(upstream, api_key=None, api_keys=["k1", "k2"]), stream=stream)

    first, second = (request["headers"] for request in upstream.sent)
    assert first["Authorization"] != second["Authorization"]
    assert first["x-opencode-session"] == second["x-opencode-session"]


@pytest.mark.asyncio
async def test_route_user_agent_wins() -> None:
    upstream = _Upstream()
    await _send(
        _adapter(upstream, extra_headers={"user-agent": "my-agent/2.0"}),
        stream=False,
    )
    headers = upstream.sent[0]["headers"]
    assert headers["user-agent"] == "my-agent/2.0"
    assert "User-Agent" not in headers


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (_BASE_URL, True),
        ("https://OpenCode.ai/zen/go/v1/", True),
        ("https://opencode.ai.example.com/v1", False),
        ("https://proxy.example.com/opencode.ai/v1", False),
        ("https://[broken/v1", False),
        ("", False),
        (None, False),
    ],
)
def test_opencode_is_told_by_its_host(base_url: str | None, expected: bool) -> None:
    assert is_opencode_url(base_url) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_custom_provider_at_opencode_sends_the_session(stream: bool) -> None:
    upstream = _Upstream()
    cfg = {"id": "glm", "name": "GLM", "provider": "my-go", "api_key": "go-key"}
    adapter = _make_adapter("openai_compat", {**cfg, "base_url": _BASE_URL})
    adapter.http = upstream
    await _send(adapter, stream=stream)
    [sent] = upstream.sent
    assert sent["headers"]["x-opencode-session"].startswith("ses_")
    assert sent["headers"]["User-Agent"] == OPENCODE_GO_USER_AGENT

    elsewhere = _make_adapter("openai_compat", {**cfg, "base_url": "https://api.example.com/v1"})
    assert not isinstance(elsewhere, OpenCodeGoAdapter)


def _session(messages: list[dict[str, Any]], **context: Any) -> str:
    with req_ctx.push(**context):
        return opencode_session(messages)


def test_session_follows_the_conversation() -> None:
    later = [*_OPENING, {"role": "assistant", "content": "Done."}, {"role": "user", "content": "?"}]
    other = [_OPENING[0], {"role": "user", "content": "Write the docs."}]
    # Without a declared session, later turns keep the opening's id.
    assert _session(_OPENING) == _session(later) != _session(other)
    # A declared one decides, whatever the messages.
    assert _session(_OPENING, client_session="s1") == _session(other, client_session="s1")
    assert _session(_OPENING, client_session="s1") != _session(_OPENING, client_session="s2")
    # With neither, each request is its own conversation.
    assert _session([]) != _session([])


def test_two_callers_never_share_a_session() -> None:
    first, second = (
        _session(_OPENING, client_session="same", affinity_key=caller)
        for caller in ("key-hash-a", "key-hash-b")
    )
    assert first != second


def test_admin_offers_go_once_its_key_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    def offered() -> dict[str, Any]:
        return {option.provider: option for option in provider_routes._provider_options()}

    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    assert "opencode_go" not in offered()
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-key")
    option = offered()["opencode_go"]
    assert (option.label, option.default_base_url) == ("OpenCode Go", _BASE_URL)
    assert dynamic_keys.configured_env_keys_for_provider("opencode_go") == ["go-key"]
    assert PROVIDER_TARGETS["opencode_go"].kind == "opencode_go"
