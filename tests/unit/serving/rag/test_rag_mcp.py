from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from serving.config.distribution import get_distribution_config
from serving.config.settings import get_settings
from serving.rag import docs_mcp
from serving.rag.chunker import Chunk
from serving.rag.embedder import HashEmbedder
from serving.rag.store import VectorStore
from serving.servers.auth import verify_api_key
from serving.servers.concurrency import (
    INTAKE_USER_CONCURRENCY_LIMIT,
    UserConcurrencyLimiter,
    intake_slot_key,
    static_limits_provider,
)
from serving.servers.routers import rag as rag_module
from tests.fixtures.application_documents import seed_site

if TYPE_CHECKING:
    from collections.abc import Iterator

MCP_PATH = "/v1/rag/mcp"
QUICKSTART = "# Quick Start\n\n## Get Your API Key\n\nRegister and create a key.\n"
HEADERS = {
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-06-18",
}


@pytest.fixture
def client(tmp_path, monkeypatch) -> Iterator[TestClient]:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "quickstart.md").write_text(QUICKSTART, encoding="utf-8")
    store = VectorStore(embed_model="hash-256", embedder_mode="hash", dim=256)
    embedder = HashEmbedder(dim=256, model="hash-256")
    for chunk in (
        Chunk(
            "quickstart.md#0",
            "Quick Start > Key\n\nRegister and create a key.",
            "quickstart.md",
            "Quick Start > Key",
        ),
        Chunk("models.md#0", "qwen3.6-35b serves coding.", "models.md", "Available Models"),
    ):
        store.add(chunk, embedder.embed_query(chunk.text))
    store.save(tmp_path / "idx.json")
    monkeypatch.setenv("RAG_INDEX_PATH", str(tmp_path / "idx.json"))
    monkeypatch.setenv("RAG_CORPUS_DIR", str(corpus))
    rag_module._store = None
    rag_module._store_path = None
    rag_module._store_mtime = None
    app = FastAPI(lifespan=rag_module.docs_mcp_transport)
    app.include_router(rag_module.router)
    app.dependency_overrides[verify_api_key] = lambda: {"user_id": "u1", "authenticated": True}
    with TestClient(app) as test_client:
        yield test_client


def _rpc(client: TestClient, method: str, params: dict | None = None):
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post(MCP_PATH, json=message, headers=HEADERS)


def _call(client: TestClient, name: str, arguments: dict | None = None) -> dict:
    response = _rpc(client, "tools/call", {"name": name, "arguments": arguments or {}})
    assert response.status_code == 200
    return response.json()["result"]


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _embed_recording(seen: dict):
    async def _embed(store, query, settings, on_behalf_of=None):
        seen["on_behalf_of"] = on_behalf_of
        return HashEmbedder(dim=256, model="hash-256").embed_query(query)

    return _embed


def test_initialize_names_the_server(client):
    params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    }
    result = _rpc(client, "initialize", params).json()["result"]
    assert result["serverInfo"]["name"] == "hybridinference-docs"
    assert "search_docs" in result["instructions"]


def test_lists_three_read_only_tools(client):
    tools = {tool["name"]: tool for tool in _rpc(client, "tools/list").json()["result"]["tools"]}
    assert set(tools) == {"list_docs", "search_docs", "read_doc"}
    assert all(tool["annotations"]["readOnlyHint"] for tool in tools.values())
    limit = tools["search_docs"]["inputSchema"]["properties"]["limit"]
    assert limit["anyOf"][0] == {"type": "integer", "minimum": 1, "maximum": 20}


def test_list_docs_names_every_indexed_page(client):
    text = _text(_call(client, "list_docs"))
    assert text == "quickstart.md: Quick Start\nmodels.md: Available Models"


def test_search_docs_searches_on_the_callers_behalf(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(rag_module, "_embed_query", _embed_recording(seen))
    result = _call(client, "search_docs", {"query": "create a key", "limit": 1})
    assert result["isError"] is False
    assert _text(result).startswith("quickstart.md\nQuick Start > Key\n")
    assert seen["on_behalf_of"] == "u1"


def test_search_docs_defaults_to_rag_top_k(client, monkeypatch):
    monkeypatch.setenv("RAG_TOP_K", "1")
    assert "---" not in _text(_call(client, "search_docs", {"query": "key"}))
    monkeypatch.setenv("RAG_TOP_K", "2")
    assert "---" in _text(_call(client, "search_docs", {"query": "key"}))


def test_search_docs_names_no_account_with_user_auth_off(client, monkeypatch):
    client.app.dependency_overrides[verify_api_key] = lambda: {
        "user_id": "anonymous",
        "authenticated": False,
    }
    seen = {}
    monkeypatch.setattr(rag_module, "_embed_query", _embed_recording(seen))
    _call(client, "search_docs", {"query": "key"})
    assert seen["on_behalf_of"] is None


def test_search_docs_reports_an_upstream_failure_to_the_model(client, monkeypatch):
    refusal = HTTPException(status_code=429, detail="RAG embedding: rate/quota exceeded.")
    monkeypatch.setattr(rag_module, "_embed_query", AsyncMock(side_effect=refusal))
    result = _call(client, "search_docs", {"query": "key"})
    assert result["isError"] is True
    assert _text(result).endswith("RAG embedding: rate/quota exceeded.")


def test_search_docs_sends_the_caller_to_the_embedding_gateway(client, monkeypatch):
    store = VectorStore(embed_model="bge-m3", embedder_mode="gateway", dim=2)
    store.add(Chunk("models.md#0", "qwen3.6-35b serves coding.", "models.md", "Models"), [1.0, 0.0])
    monkeypatch.setattr(rag_module, "_load_store", AsyncMock(return_value=store))
    monkeypatch.setenv("RAG_API_KEY", "test-key")
    monkeypatch.setenv("RAG_API_BASE_URL", "http://gw.test/v1")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["obo"] = request.headers.get("x-on-behalf-of")
        return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.0]}]})

    real_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(handler))

    rag_httpx = SimpleNamespace(**{**vars(httpx), "AsyncClient": mock_client})
    monkeypatch.setattr(rag_module, "httpx", rag_httpx)
    result = _call(client, "search_docs", {"query": "coding"})
    assert result["isError"] is False
    assert seen == {"url": "http://gw.test/v1/embeddings", "obo": "u1"}


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"query": ""},
        {"query": "  "},
        {"query": "key", "limit": 0},
        {"query": "key", "limit": 21},
    ],
)
def test_search_docs_reports_bad_arguments_to_the_model(client, monkeypatch, arguments):
    embed = AsyncMock()
    monkeypatch.setattr(rag_module, "_embed_query", embed)
    assert _call(client, "search_docs", arguments)["isError"] is True
    embed.assert_not_awaited()


@pytest.mark.parametrize("name", ["quickstart.md", "quickstart"])
def test_read_doc_reads_the_page_from_the_corpus(client, name):
    assert _text(_call(client, "read_doc", {"name": name})) == QUICKSTART


@pytest.mark.parametrize("name", ["../idx.json", "missing.md"])
def test_read_doc_reads_only_indexed_pages(client, name):
    result = _call(client, "read_doc", {"name": name})
    assert result["isError"] is True
    assert _text(result).endswith("No such page. Call list_docs for the page names.")


def test_read_doc_says_when_an_indexed_page_is_not_on_disk(client):
    result = _call(client, "read_doc", {"name": "models.md"})
    assert result["isError"] is True
    assert "not available" in _text(result)


def test_accepts_a_notification_with_202(client):
    message = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert client.post(MCP_PATH, json=message, headers=HEADERS).status_code == 202


def test_offers_no_server_stream(client):
    response = client.get(MCP_PATH, headers=HEADERS)
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"


def test_requires_an_api_key(client):
    def _deny():
        raise HTTPException(status_code=401, detail="unauthorized")

    client.app.dependency_overrides[verify_api_key] = _deny
    assert _rpc(client, "tools/list").status_code == 401


def test_follows_the_rag_switch(client, tmp_path, monkeypatch):
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text("schema_version: 1\ndistribution:\n  id: test\nfeatures:\n  rag: false\n")
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    index = AsyncMock(return_value=None)
    monkeypatch.setattr(rag_module, "_load_store", index)
    response = _rpc(client, "tools/list")
    assert response.status_code == 403
    index.assert_not_awaited()


def test_answers_503_without_an_index(client, tmp_path, monkeypatch):
    monkeypatch.setenv("RAG_INDEX_PATH", str(tmp_path / "missing.json"))
    assert _rpc(client, "tools/list").status_code == 503


def test_answers_503_when_the_transport_is_not_running(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(rag_module.router)
    app.dependency_overrides[verify_api_key] = lambda: {"user_id": "u1", "authenticated": True}
    response = _rpc(TestClient(app), "tools/list")
    assert response.status_code == 503
    assert response.json()["detail"] == "The docs MCP server is not running."


def test_runs_once_per_application_lifespan(client):
    # A second application gets its own transport; the first keeps answering.
    second = FastAPI(lifespan=rag_module.docs_mcp_transport)
    second.include_router(rag_module.router)
    second.dependency_overrides[verify_api_key] = lambda: {"user_id": "u1", "authenticated": True}
    with TestClient(second) as second_client:
        assert _rpc(second_client, "tools/list").status_code == 200
    assert _rpc(client, "tools/list").status_code == 200


async def test_transport_stops_from_another_task():
    # An application's lifespan may start in one task and end in another:
    # pytest-asyncio runs an async fixture's setup and teardown in separate
    # tasks, as tests/fixtures/server_app.py's auth_app does with the app's
    # lifespan. The SDK's manager holds an anyio task group, which only the
    # task that entered it may leave.
    lifetime = docs_mcp.transport()
    manager = await asyncio.create_task(lifetime.__aenter__())
    assert manager is not None
    await asyncio.create_task(lifetime.__aexit__(None, None, None))


def _install_limiter(client: TestClient) -> UserConcurrencyLimiter:
    limiter = UserConcurrencyLimiter(static_limits_provider({"free": 8, "admin": 0}))
    client.app.state.services = SimpleNamespace(user_concurrency_limiter=limiter)
    return limiter


def _intake_in_use(limiter: UserConcurrencyLimiter) -> int:
    slot = limiter._slots.get(intake_slot_key("u1"))
    return -1 if slot is None else slot.in_use


def test_refuses_a_message_once_the_callers_intake_budget_is_spent(client):
    limiter = _install_limiter(client)

    async def spend() -> None:
        for _ in range(INTAKE_USER_CONCURRENCY_LIMIT):
            granted, _, _ = await limiter.try_acquire(
                intake_slot_key("u1"), "free", False, INTAKE_USER_CONCURRENCY_LIMIT
            )
            assert granted

    asyncio.run(spend())
    response = _rpc(client, "tools/list")
    assert response.status_code == 429
    assert response.json()["detail"]["error"]["code"] == "concurrency_limit_exceeded"


def test_holds_the_intake_slot_only_while_it_reads_the_message(client, monkeypatch):
    """The slot covers the body; a search's embedding call, which takes slots of its own, does not."""
    limiter = _install_limiter(client)
    during: dict[str, int] = {}
    read_body = rag_module._read_body

    async def _reading(request):
        during["read"] = _intake_in_use(limiter)
        return await read_body(request)

    async def _embed(store, query, settings, on_behalf_of=None):
        during["search"] = _intake_in_use(limiter)
        return HashEmbedder(dim=256, model="hash-256").embed_query(query)

    monkeypatch.setattr(rag_module, "_read_body", _reading)
    monkeypatch.setattr(rag_module, "_embed_query", _embed)
    result = _call(client, "search_docs", {"query": "create a key", "limit": 1})
    assert result["isError"] is False
    assert during == {"read": 1, "search": 0}
    assert _intake_in_use(limiter) == 0
