"""A client's session reaches OpenCode Go from every surface that serves chat."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters import ModelConfig, OpenCodeGoAdapter
from serving.servers.deps import AppServices
from serving.servers.routers import anthropic_messages, completions


class _Go:
    """Stands in for the adapter's HTTP client; keeps each request's headers."""

    def __init__(self) -> None:
        self.headers: list[dict[str, str]] = []

    async def json_post(self, *, headers: dict[str, str], **_: Any) -> dict[str, Any]:
        self.headers.append(headers)
        message = {"role": "assistant", "content": "ok"}
        return {"id": "c", "choices": [{"message": message, "finish_reason": "stop"}]}

    async def stream_post(self, *, headers: dict[str, str], **_: Any):
        self.headers.append(headers)
        choice = {"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}
        yield f"data: {json.dumps({'choices': [choice]})}"
        yield "data: [DONE]"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
@pytest.mark.parametrize("stream", [False, True])
async def test_the_clients_session_reaches_go_through_each_surface(
    path: str,
    stream: bool,
    monkeypatch: pytest.MonkeyPatch,
    mock_db_pools: Any,
    mock_log_store: Any,
) -> None:
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    monkeypatch.setattr("serving.servers.auth.is_user_auth_enabled", lambda: False)
    upstream = _Go()
    go_route = OpenCodeGoAdapter(
        ModelConfig(id="glm", name="GLM", provider="opencode_go", base_url="https://go.test/v1")
    )
    go_route.http = upstream  # type: ignore[assignment]
    router = FixedRouter()
    router.register_route("glm", [(go_route, 1.0)])
    app = FastAPI()
    app.state.services = AppServices(
        router=router, db_pools=mock_db_pools, log_store=mock_log_store
    )
    app.include_router(completions.router)
    app.include_router(anthropic_messages.router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for session, content in (("a", "hi"), ("a", "other"), ("b", "hi")):
            response = await client.post(
                path,
                headers={"x-opencode-session": session},
                json={
                    "model": "glm",
                    "max_tokens": 20,
                    "stream": stream,
                    "messages": [{"role": "user", "content": content}],
                },
            )
            assert response.status_code == 200, response.text

    first, same, other = (headers["x-opencode-session"] for headers in upstream.headers)
    assert first == same != other
