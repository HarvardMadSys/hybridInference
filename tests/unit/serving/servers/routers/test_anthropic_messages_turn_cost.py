"""The per-turn work of a streamed /v1/messages request stays bounded.

Every streamed turn seeds message_start.usage.input_tokens with a token estimate
(computed on the event loop) and snapshots the client's body for the log. Both
used to scale with the whole conversation: a full tiktoken encode and two or
three deep copies per turn.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from serving.servers.routers import anthropic_messages
from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

AUTH = {"Authorization": f"Bearer {ANTHROPIC_TEST_API_KEY}"}
OPENAI_MODEL = "glm-4.7"


@pytest.mark.asyncio
async def test_a_streamed_turn_snapshots_the_body_once(
    anthropic_test_client, mock_log_store, monkeypatch
) -> None:
    openai_sse = (
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{"content":"Hi"}}]}\n\n'
        b'data: {"id":"x","object":"chat.completion.chunk","model":"glm-4.7",'
        b'"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}\n\n'
    )

    class _Content:
        async def iter_any(self):
            yield openai_sse

        async def iter_chunked(self, n):
            yield openai_sse

    class _Response:
        status = 200
        content = _Content()
        headers: dict = {"Content-Type": "text/event-stream"}  # noqa: RUF012

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    sent: dict[str, Any] = {}

    class _Session:
        def post(self, url, json=None, headers=None, timeout=None):
            sent["json"] = json
            return _Response()

    async def fake_ensure_session(self):
        return _Session()

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure_session)
    from serving.surfaces.messages import execution as messages_execution

    copies: list[Any] = []
    copy_of = messages_execution._copy_of

    def counting_copy_of(value: Any) -> Any:
        copies.append(value)
        return copy_of(value)

    monkeypatch.setattr(messages_execution, "_copy_of", counting_copy_of)

    cached = {"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}
    body = {
        "model": OPENAI_MODEL,
        "max_tokens": 50,
        "stream": True,
        "messages": [{"role": "user", "content": [cached]}],
    }
    async with anthropic_test_client.stream(
        "POST", "/v1/messages", json=body, headers=AUTH
    ) as response:
        assert response.status_code == 200
        async for _ in response.aiter_bytes():
            pass

    assert len(copies) == 1
    deadline = time.monotonic() + 2
    while not mock_log_store.log_request.call_count:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)
    row = mock_log_store.log_request.call_args.kwargs
    # The log keeps what the client sent, from that one snapshot ...
    assert row["prompt"] == body["messages"]
    assert row["prompt"] is row["request_payload"]["messages"]
    # ... while the OpenAI-backed upstream got the sanitized copy.
    assert "cache_control" not in json.dumps(sent["json"]["messages"])
