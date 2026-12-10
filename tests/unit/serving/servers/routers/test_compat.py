from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI, status
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.protocols.request_limits import MAX_MESSAGES, MAX_PARTS_PER_MESSAGE
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import enforce_user_concurrency
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import compat, completions
from tests.fixtures.request_bodies import record_decodes, with_too_many_values

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


class _Adapter(BaseAdapter):
    def __init__(self, cfg: ModelConfig):
        super().__init__(cfg)
        self.last_params: dict[str, Any] | None = None
        self.last_messages: list[dict[str, Any]] | None = None

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        self.last_params = dict(params)
        self.last_messages = list(messages)
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ):  # pragma: no cover
        yield self.format_stream_chunk(model=self.config.id, content="ok")


def _cfg(model_id: str) -> ModelConfig:
    return ModelConfig(id=model_id, name=model_id, provider="test", base_url="http://test")


@pytest.fixture
async def compat_app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    router = FixedRouter()
    t = _Adapter(_cfg("trk"))
    router.register_route("trk", [(t, 1.0)])

    app = FastAPI()
    install_error_handlers(app)
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(compat.router)
    app.include_router(completions.router)

    # Skip database-backed auth in unit tests; compat routes only need routing glue.
    async def _anon_user():
        return {
            "user_id": "anonymous",
            "user_name": None,
            "authenticated": False,
            "quota_remaining_cost_usd": float("inf"),
        }

    app.dependency_overrides[verify_api_key] = _anon_user
    return app


@pytest.fixture
async def compat_client(compat_app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=compat_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
async def test_compat_single_completion_endpoint(compat_client: AsyncClient):
    resp = await compat_client.post(
        "/completion",
        json={"model": "trk", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["choices"][0]["message"]["content"] == "ok"


@pytest.mark.asyncio
async def test_legacy_completions_prompt_conversion(compat_client: AsyncClient):
    resp = await compat_client.post("/v1/completions", json={"model": "trk", "prompt": "hello"})
    assert resp.status_code == status.HTTP_200_OK
    body = resp.json()
    assert body["choices"][0]["message"]["content"] == "ok"


@pytest.mark.asyncio
async def test_legacy_completions_preserves_parameters(compat_app: FastAPI):
    # Extract the tracking adapter for assertions
    router: FixedRouter = compat_app.state.services.router  # type: ignore[attr-defined]
    adapter = router.routes["trk"].adapters[0][0]

    transport = ASGITransport(app=compat_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/completions",
            json={
                "model": "trk",
                "prompt": "hello",
                "temperature": 0.5,
                "max_tokens": 100,
                "top_p": 0.9,
            },
        )
        assert resp.status_code == status.HTTP_200_OK
        assert adapter.last_params is not None and adapter.last_messages is not None
        assert adapter.last_params["temperature"] == 0.5
        assert adapter.last_params["max_tokens"] == 100
        assert adapter.last_params["top_p"] == 0.9
        assert adapter.last_messages[0]["content"] == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/completion", {"model": "trk", "messages": [{"role": "user", "content": "hi"}]}),
        ("/v1/completions", {"model": "trk", "prompt": "hi"}),
    ],
    ids=["completion", "v1-completions"],
)
async def test_compat_endpoints_read_the_runtime_settings(
    compat_app: FastAPI, compat_client: AsyncClient, path: str, body: dict[str, Any]
):
    """The legacy surfaces are served by the chat handler and follow its runtime settings."""
    from unittest.mock import AsyncMock

    settings = AsyncMock()
    settings.get_bool = AsyncMock(return_value=False)
    compat_app.state.services.runtime_settings = settings

    resp = await compat_client.post(path, json=body)

    assert resp.status_code == status.HTTP_200_OK
    settings.get_bool.assert_any_await("force_chat_completions_streaming")


_TOO_MANY_MESSAGES = [{"role": "user", "content": "hi"}] * (MAX_MESSAGES + 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body", "message"),
    [
        (
            "/v1/chat/completions",
            {"model": "trk", "messages": _TOO_MANY_MESSAGES},
            f"Too many messages: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}",
        ),
        (
            "/v1/chat/completions",
            {"model": "no-such-model", "messages": _TOO_MANY_MESSAGES},
            f"Too many messages: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}",
        ),
        (
            "/completion",
            {"model": "trk", "messages": _TOO_MANY_MESSAGES},
            f"Too many messages: {MAX_MESSAGES + 1}, at most {MAX_MESSAGES}",
        ),
        (
            "/v1/completions",
            {"model": "trk", "prompt": ["x"] * (MAX_PARTS_PER_MESSAGE + 1)},
            "Too many content parts and tool calls in messages[0]: "
            f"more than {MAX_PARTS_PER_MESSAGE}",
        ),
    ],
    ids=["chat", "chat-unknown-model", "completion", "v1-completions"],
)
async def test_a_request_over_an_element_limit_is_a_400_before_it_is_validated(
    compat_app: FastAPI, compat_client: AsyncClient, path: str, body: dict[str, Any], message: str
):
    adapter = compat_app.state.services.router.routes["trk"].adapters[0][0]  # type: ignore[attr-defined]

    resp = await compat_client.post(path, json=body)

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json()["error"]["message"] == message
    assert adapter.last_messages is None


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/completions", "/completion"])
@pytest.mark.parametrize(
    ("content", "message"),
    [
        (
            b"{not json",
            "Request body is not valid JSON: Expecting property name enclosed in double "
            "quotes (line 1, column 2)",
        ),
        (b"[1, 2]", "Request body must be a JSON object"),
        (b'"prompt"', "Request body must be a JSON object"),
    ],
    ids=["not-json", "list", "string"],
)
async def test_a_malformed_body_is_a_400_that_says_what_is_wrong(
    compat_client: AsyncClient, path: str, content: bytes, message: str
):
    resp = await compat_client.post(
        path, content=content, headers={"content-type": "application/json"}
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json()["error"]["message"] == message


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/completions", "/completion"])
async def test_a_body_that_is_not_json_is_decoded_once_by_the_gate_and_the_route(
    compat_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, path: str
):
    """The gate admits it for the route to answer, and the route decoded it again.

    Every value before the byte at fault is built each time: nested lists up to
    the end of a 16 MB body took 2 s per decode.
    """
    decoded = record_decodes(monkeypatch)

    resp = await compat_client.post(
        path,
        content=b'{"model": "trk", "messages": [[[[',
        headers={"content-type": "application/json"},
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json()["error"]["message"].startswith("Request body is not valid JSON")
    assert decoded == [path]


_HI = [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["gate", "handler"])
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", {"model": "trk", "messages": _HI}),
        ("/completion", {"model": "trk", "messages": _HI}),
        ("/v1/completions", {"model": "trk", "prompt": "hi"}),
    ],
    ids=["chat", "completion", "v1-completions"],
)
async def test_a_body_of_too_many_values_is_a_413_before_it_is_decoded(
    compat_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    body: dict[str, Any],
    reader: str,
):
    """The concurrency gate reads the body first; the handler checks it too when nothing did."""
    if reader == "handler":
        compat_app.dependency_overrides[enforce_user_concurrency] = lambda: None
    adapter = compat_app.state.services.router.routes["trk"].adapters[0][0]  # type: ignore[attr-defined]
    decoded = record_decodes(monkeypatch)

    transport = ASGITransport(app=compat_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            path,
            content=with_too_many_values(body),
            headers={"content-type": "application/json"},
        )

    assert resp.status_code == 413
    error = resp.json()["error"]
    assert (error["type"], error["code"]) == ("request_too_large", 413)
    assert decoded == []
    assert adapter.last_messages is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"model": "trk"}, "messages: Field required"),
        ({"messages": _HI}, "model: Field required"),
        ({}, "model: Field required (and 1 more)"),
        ({"model": "trk", "messages": "hi"}, "messages: Input should be a valid list"),
        (
            {"model": "trk", "messages": [{"role": "robot", "content": "hi"}]},
            "messages.0.role: Input should be 'system', 'developer', 'user', 'assistant' or 'tool'",
        ),
        (
            {"model": "trk", "messages": _HI, "temperature": "hot"},
            "temperature: Input should be a valid number, unable to parse string as a number",
        ),
        # Union fields: one problem at the field, not Pydantic's `stop.str`.
        (
            {"model": "trk", "messages": _HI, "stop": 5},
            "stop: Input should be a valid string or list",
        ),
        (
            {"model": "trk", "messages": _HI, "tool_choice": 5},
            "tool_choice: Input should be a valid string or dictionary",
        ),
    ],
    ids=[
        "no-messages",
        "no-model",
        "empty",
        "messages-string",
        "bad-role",
        "bad-temperature",
        "union-stop",
        "union-tool-choice",
    ],
)
async def test_an_invalid_chat_body_names_the_field_at_fault(
    compat_app: FastAPI, compat_client: AsyncClient, body: dict[str, Any], message: str
):
    adapter = compat_app.state.services.router.routes["trk"].adapters[0][0]  # type: ignore[attr-defined]

    resp = await compat_client.post("/v1/chat/completions", json=body)

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert resp.json()["error"]["message"] == f"Invalid request body: {message}"
    assert adapter.last_messages is None


@pytest.mark.asyncio
async def test_an_invalid_chat_body_is_described_without_the_value_it_rejected(
    compat_client: AsyncClient,
):
    resp = await compat_client.post(
        "/v1/chat/completions",
        json={"model": "trk", "messages": _HI, "max_tokens": "sk-secret-value"},
    )

    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    message = resp.json()["error"]["message"]
    assert message.startswith("Invalid request body: max_tokens: ")
    assert "sk-secret-value" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("part_type", [["image_url"], {"kind": "image_url"}])
async def test_a_content_part_whose_type_is_not_a_string_is_not_a_500(
    compat_app: FastAPI, compat_client: AsyncClient, part_type: Any
):
    adapter = compat_app.state.services.router.routes["trk"].adapters[0][0]  # type: ignore[attr-defined]
    content = [{"type": part_type, "text": "x"}]

    resp = await compat_client.post(
        "/v1/chat/completions",
        json={"model": "trk", "messages": [{"role": "user", "content": content}]},
    )

    assert resp.status_code == status.HTTP_200_OK
    assert adapter.last_messages[0]["content"] == content
