"""A route whose provider has no key left falls back, and serves again once one is added.

Deleting or disabling a provider's last key empties the key pool of every route
that draws on it, and such a route refuses each request with ``KeyPoolEmpty``
before anything is sent. The router walks on to the model's next route as for
any other key-pool refusal, records the attempt as charged to no endpoint, and
leaves the breaker closed, so a key added later is used by the very next request
instead of after a cooldown.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import UpstreamConcurrencyLimiter, reset_upstream_limiter

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

MODEL = "m"
EMPTIED = f"{MODEL}:emptied-api"
_MESSAGES = [{"role": "user", "content": "hi"}]
_PATHS = pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])


class _Backup(BaseAdapter):
    """The model's other route, healthy."""

    def __init__(self) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider="backup",
                base_url="https://backup.example/v1",
                endpoint_id=f"{MODEL}:backup-api",
            )
        )
        self.calls = 0

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        self.calls += 1
        return self.format_response(content="backup", model=MODEL)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        self.calls += 1
        yield self.format_stream_chunk(content="backup", model=MODEL)


def _emptied_route() -> OpenAICompatAdapter:
    """A real route whose provider's only key was deleted, so its pool holds none."""
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="emptied",
            base_url="https://emptied.example/v1",
            provider_model_id=MODEL,
            api_keys=["sk-deleted"],
            endpoint_id=EMPTIED,
        )
    )
    # Nothing may be sent without a key: any call would be a bug.
    adapter.http = MagicMock()
    assert adapter._key_pool is not None
    adapter._key_pool.remove_key("sk-deleted")
    return adapter


@pytest.fixture(autouse=True)
def _limiter():
    """A fresh process-wide limiter with room to spare, so nothing queues by accident."""
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=8, max_limit=8, acquire_timeout=10.0)
    )
    yield
    reset_upstream_limiter()


def _router(primary: BaseAdapter, backup: BaseAdapter) -> FixedRouter:
    """Route ``m`` over both, with selection pinned to ``primary``."""
    router = FixedRouter()
    router.register_route(MODEL, [(primary, 1.0), (backup, 1.0)])
    router._select_adapter = lambda model_id, **kw: primary  # type: ignore[assignment]
    return router


async def _run(router: FixedRouter, *, stream: bool) -> tuple[str, dict[str, Any]]:
    """Send one request; return the content it got and its ``_routing`` block."""
    if not stream:
        response = await router.chat_completion(MODEL, _MESSAGES)
        return response["choices"][0]["message"]["content"], response["_routing"]
    content, routing = "", {}
    async for chunk in router.stream_chat_completion(MODEL, _MESSAGES):
        payload = json.loads(chunk.removeprefix("data: ").strip())
        routing = payload.get("_routing", routing)
        for choice in payload.get("choices") or []:
            content += (choice.get("delta") or {}).get("content") or ""
    return content, routing


@pytest.mark.asyncio
@_PATHS
async def test_a_route_with_no_key_left_falls_back_to_the_models_other_route(stream):
    primary = _emptied_route()
    backup = _Backup()
    router = _router(primary, backup)

    content, routing = await _run(router, stream=stream)

    assert content == "backup"
    assert backup.calls == 1
    assert routing["fallback"] is True
    (attempt,) = routing["failed_attempts"]
    assert attempt["endpoint_id"] == EMPTIED
    assert attempt["error_type"] == "KeyPoolEmpty"
    assert "add or re-enable one in Admin" in attempt["error"]
    # Refused before anything was sent, so no endpoint is charged with it.
    assert attempt["uncharged"] is True
    assert router.endpoint_health_registry.allow_request(EMPTIED) is True
    primary.http.json_post.assert_not_called()
    primary.http.stream_post.assert_not_called()


@pytest.mark.asyncio
async def test_a_key_added_later_is_used_by_the_very_next_request(monkeypatch):
    """The refusals opened no circuit, so the route is back the moment it holds a key.

    Charged to the endpoint, a few of them would have opened its circuit, and the
    route would have sat out a cooldown after the key was added.
    """
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "300")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.0")
    primary = _emptied_route()
    backup = _Backup()
    router = _router(primary, backup)
    for _ in range(3):
        content, _routing = await _run(router, stream=False)
        assert content == "backup"

    primary.http.json_post = AsyncMock(
        return_value={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "emptied"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )
    assert primary._key_pool is not None
    primary._key_pool.add_key("sk-added")

    content, routing = await _run(router, stream=False)

    assert content == "emptied"
    assert "failed_attempts" not in routing
    assert backup.calls == 3
    sent_headers = primary.http.json_post.call_args.kwargs["headers"]
    assert sent_headers["Authorization"] == "Bearer sk-added"
