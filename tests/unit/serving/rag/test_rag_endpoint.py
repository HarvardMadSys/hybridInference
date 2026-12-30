from __future__ import annotations

import asyncio
import json
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from serving.auth import on_behalf
from serving.config.distribution import get_distribution_config
from serving.config.settings import get_settings
from serving.rag.chunker import Chunk
from serving.rag.config import load_rag_settings
from serving.rag.embedder import HashEmbedder
from serving.rag.store import VectorStore
from serving.servers.concurrency import (
    INTAKE_USER_CONCURRENCY_LIMIT,
    UserConcurrencyLimiter,
    intake_slot_key,
    static_limits_provider,
)
from serving.servers.deps import (
    get_current_user,
    get_current_user_if_signed_in,
    get_operational_store,
)
from serving.servers.routers import rag as rag_module
from serving.utils import docs_question_rate_limit
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.application_documents import seed_site

# --------------------------------------------------------------------------- #
# Fakes for the gateway-as-a-user HTTP helpers (monkeypatched onto rag_module).
# --------------------------------------------------------------------------- #


def _fake_chat_json(capture, answer="Create a key from the dashboard."):
    async def _impl(settings, model, messages, on_behalf_of=None):
        capture["messages"] = messages
        capture["model"] = model
        capture["on_behalf_of"] = on_behalf_of
        return answer

    return _impl


def _fake_open_stream(pieces, capture=None):
    async def _impl(settings, model, messages, on_behalf_of=None):
        if capture is not None:
            capture["on_behalf_of"] = on_behalf_of

        async def _iter():
            yield b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            for piece in pieces:
                yield (
                    "data: " + json.dumps({"choices": [{"delta": {"content": piece}}]}) + "\n\n"
                ).encode()
            yield b"data: [DONE]\n\n"

        async def _aclose():
            return None

        return _iter(), _aclose

    return _impl


def _fake_embed(vec):
    async def _impl(settings, model, text, on_behalf_of=None):
        return vec

    return _impl


def _build_index(path):
    store = VectorStore(embed_model="hash-256", embedder_mode="hash", dim=256)
    emb = HashEmbedder(dim=256, model="hash-256")
    chunks = [
        Chunk(
            id="quickstart.md#0",
            text="Get Your API Key: register and create your API key from the dashboard.",
            source="quickstart.md",
            title="Quick Start > Get Your API Key",
        ),
        Chunk(
            id="models.md#0",
            text="Available models include qwen3.6-35b for general coding tasks.",
            source="models.md",
            title="Available Models",
        ),
    ]
    for chunk in chunks:
        store.add(chunk, emb.embed_query(chunk.text))
    store.save(path)


def _build_gateway_index(path, dim):
    store = VectorStore(embed_model="bge-m3", embedder_mode="gateway", dim=dim)
    store.add(Chunk(id="a#0", text="alpha", source="a.md", title="A"), [1.0] + [0.0] * (dim - 1))
    store.save(path)


def _make_app(index_path, monkeypatch):
    monkeypatch.setenv("RAG_INDEX_PATH", str(index_path))
    monkeypatch.delenv("RAG_API_KEY", raising=False)
    rag_module._store = None
    rag_module._store_path = None
    rag_module._store_mtime = None
    app = FastAPI()
    app.include_router(rag_module.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "u1", "role": "user"}
    # The chat route's account is whichever a test signs in above.
    app.dependency_overrides[get_current_user_if_signed_in] = lambda: app.dependency_overrides[
        get_current_user
    ]()
    return TestClient(app)


@pytest.fixture
def client(tmp_path, monkeypatch):
    _build_index(tmp_path / "idx.json")
    return _make_app(tmp_path / "idx.json", monkeypatch)


def _configure_distribution(tmp_path, monkeypatch, *, features="  rag: false"):
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(
        "schema_version: 1\ndistribution:\n  id: test\nfeatures:\n" + features + "\n"
    )
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    return manifest


def _request_rag(client, endpoint):
    if endpoint == "status":
        return client.get("/v1/rag/status")
    return client.post(
        "/v1/rag/chat",
        json={"messages": [{"role": "user", "content": "hi"}], "stream": endpoint == "stream"},
    )


@pytest.mark.parametrize(
    ("endpoint", "role"),
    [("status", "user"), ("json", "user"), ("stream", "user"), ("json", "admin")],
)
def test_disabled_rag_rejects_before_index_or_upstream(
    client, tmp_path, monkeypatch, endpoint, role
):
    _configure_distribution(tmp_path, monkeypatch)
    client.app.dependency_overrides[get_current_user] = lambda: {"user_id": "u1", "role": role}
    calls = []
    for name in ("_load_store", "_gateway_embed", "_gateway_chat_json", "_open_chat_stream"):
        spy = AsyncMock(return_value=None)
        monkeypatch.setattr(rag_module, name, spy)
        calls.append(spy)
    response = _request_rag(client, endpoint)
    assert response.status_code == 403
    assert response.json()["detail"] == "RAG is disabled for this deployment."
    for spy in calls:
        spy.assert_not_awaited()


@pytest.mark.parametrize(
    ("features", "endpoint"),
    [
        ("  rag: true", "status"),
        ("  rag: true", "json"),
        ("  rag: true", "stream"),
        ("  rag: null", "json"),
        ("  {}", "json"),
    ],
)
def test_rag_preserves_enabled_and_legacy_paths(client, tmp_path, monkeypatch, features, endpoint):
    _configure_distribution(tmp_path, monkeypatch, features=features)
    capture = {}
    monkeypatch.setattr(rag_module, "_gateway_chat_json", _fake_chat_json(capture))
    monkeypatch.setattr(rag_module, "_open_chat_stream", _fake_open_stream(["answer"], capture))
    assert _request_rag(client, endpoint).status_code == 200
    if endpoint != "status":
        assert capture["on_behalf_of"] == "u1"


@pytest.mark.parametrize("problem", ["bad-yaml", "typo-key", "root-key"])
def test_invalid_rag_policy_fails_closed(client, tmp_path, monkeypatch, problem):
    manifest = _configure_distribution(tmp_path, monkeypatch)
    if problem == "bad-yaml":
        manifest.write_text("private-secret: [")
    elif problem == "typo-key":
        manifest.write_text(manifest.read_text().replace("rag:", "RAG:"))
    elif problem == "root-key":
        manifest.write_text(manifest.read_text().replace("features:\n  rag:", "rag:"))
    seed_site(monkeypatch, manifest)
    get_distribution_config.cache_clear()
    get_settings.cache_clear()
    index = AsyncMock(return_value=None)
    monkeypatch.setattr(rag_module, "_load_store", index)
    response = _request_rag(client, "json")
    assert response.status_code == 503
    assert response.json()["detail"] == "RAG configuration is unavailable."
    index.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ["status", "json", "stream"])
def test_disabled_rag_still_requires_auth(client, tmp_path, monkeypatch, endpoint):
    _configure_distribution(tmp_path, monkeypatch)

    def _deny():
        raise HTTPException(status_code=401, detail="unauthorized")

    client.app.dependency_overrides[get_current_user] = _deny
    assert _request_rag(client, endpoint).status_code == 401


def test_chat_returns_503_when_index_missing(tmp_path, monkeypatch):
    client = _make_app(tmp_path / "missing.json", monkeypatch)
    resp = client.post("/v1/rag/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 503


def test_chat_502_on_dimension_mismatch(tmp_path, monkeypatch):
    _build_gateway_index(tmp_path / "idx.json", dim=8)
    client = _make_app(tmp_path / "idx.json", monkeypatch)
    # Gateway embed returns a 4-dim vector against an 8-dim index.
    monkeypatch.setattr(rag_module, "_gateway_embed", _fake_embed([0.1, 0.2, 0.3, 0.4]))
    resp = client.post("/v1/rag/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 502


def test_chat_503_when_api_key_unset(tmp_path, monkeypatch):
    # Gateway index + no RAG_API_KEY and no monkeypatch -> _require_api_key fires.
    _build_gateway_index(tmp_path / "idx.json", dim=8)
    client = _make_app(tmp_path / "idx.json", monkeypatch)
    resp = client.post("/v1/rag/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 503


def test_chat_passes_through_upstream_429(client, monkeypatch):
    async def _quota(settings, model, messages, on_behalf_of=None):
        raise rag_module._map_upstream_error(429, "generation")

    monkeypatch.setattr(rag_module, "_gateway_chat_json", _quota)
    resp = client.post(
        "/v1/rag/chat",
        json={"messages": [{"role": "user", "content": "hi"}], "stream": False},
    )
    assert resp.status_code == 429


def test_history_split_does_not_duplicate_query(client, monkeypatch):
    cap = {}
    monkeypatch.setattr(rag_module, "_gateway_chat_json", _fake_chat_json(cap))
    resp = client.post(
        "/v1/rag/chat",
        json={
            "messages": [
                {"role": "user", "content": "UNIQUEQUERY about api keys"},
                {"role": "assistant", "content": "partial answer"},
            ],
            "stream": False,
        },
    )
    assert resp.status_code == 200
    seen = cap["messages"]
    history = seen[:-1]
    assert all("UNIQUEQUERY" not in m["content"] for m in history)
    assert "UNIQUEQUERY" in seen[-1]["content"]


def test_map_upstream_error_mapping():
    assert rag_module._map_upstream_error(429, "x").status_code == 429
    assert rag_module._map_upstream_error(401, "x").status_code == 502
    assert rag_module._map_upstream_error(403, "x").status_code == 502
    assert rag_module._map_upstream_error(500, "x").status_code == 502


# --------------------------------------------------------------------------- #
# HTTP-transport tests: exercise the real helper bodies (URL, auth header,
# status mapping, JSON parsing) via an httpx MockTransport.
# --------------------------------------------------------------------------- #


def _patch_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(rag_module.httpx, "AsyncClient", factory)


def _settings(monkeypatch):
    monkeypatch.setenv("RAG_API_KEY", "test-key")
    monkeypatch.setenv("RAG_API_BASE_URL", "http://gw.test/v1")
    return load_rag_settings()


async def test_gateway_embed_transport_ok(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["ua"] = request.headers.get("user-agent")
        seen["obo"] = request.headers.get("x-on-behalf-of")
        seen["assertion"] = request.headers.get(on_behalf.ASSERTION_HEADER)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2, 0.3]}]})

    _patch_transport(monkeypatch, handler)
    vec = await rag_module._gateway_embed(_settings(monkeypatch), "bge-m3", "hello")
    assert vec == [0.1, 0.2, 0.3]
    assert seen["url"].endswith("/v1/embeddings")
    assert seen["auth"] == "Bearer test-key"
    # RAG self-calls are tagged so they're identifiable in api_logs.
    assert seen["ua"] == "doc_assistant"
    assert seen["body"] == {"model": "bge-m3", "input": "hello"}
    # No on-behalf-of by default: the header is only sent when a user id is passed.
    assert seen["obo"] is None
    assert seen["assertion"] is None


async def test_gateway_calls_share_one_ssl_context(monkeypatch):
    seen = []

    def handler(request):
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [0.5]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    _patch_transport(monkeypatch, handler)
    patched = httpx.AsyncClient

    def recording(*args, **kwargs):
        seen.append(kwargs.get("verify"))
        return patched(*args, **kwargs)

    monkeypatch.setattr(rag_module.httpx, "AsyncClient", recording)
    settings = _settings(monkeypatch)
    await rag_module._gateway_embed(settings, "m", "hello")
    await rag_module._gateway_chat_json(settings, "m", [])
    _, aclose = await rag_module._open_chat_stream(settings, "m", [])
    await aclose()

    assert len(seen) == 3
    assert isinstance(seen[0], ssl.SSLContext)
    assert seen[0].verify_mode is ssl.CERT_REQUIRED
    assert seen[0] is seen[1] is seen[2]


async def test_gateway_embed_sends_on_behalf_of_header(monkeypatch):
    seen = {}

    def handler(request):
        seen["obo"] = request.headers.get("x-on-behalf-of")
        seen["assertion"] = request.headers.get(on_behalf.ASSERTION_HEADER)
        return httpx.Response(200, json={"data": [{"embedding": [0.5]}]})

    monkeypatch.setenv("API_KEY_SECRET", "test-secret")
    _patch_transport(monkeypatch, handler)
    await rag_module._gateway_embed(_settings(monkeypatch), "bge-m3", "hello", "user-42")
    # Threaded so /v1/embeddings attributes the row to the real end user...
    assert seen["obo"] == "user-42"
    # ...which the gateway takes only with its own assertion of this very call.
    assert _asserted(seen["assertion"], user_id="user-42", path="/v1/embeddings", model="bge-m3")
    assert not _asserted(
        seen["assertion"], user_id="user-43", path="/v1/embeddings", model="bge-m3"
    )
    assert not _asserted(
        seen["assertion"], user_id="user-42", path="/v1/chat/completions", model="bge-m3"
    )
    assert not _asserted(seen["assertion"], user_id="user-42", path="/v1/embeddings", model="m2")


def _asserted(assertion, *, user_id, path, model) -> bool:
    """Whether the gateway takes *assertion* for a POST to *path* naming *model*."""
    route = on_behalf.route_name("POST", path)
    assert route is not None
    return on_behalf.asserted_model(assertion, user_id=user_id, route=route) == model


async def test_open_chat_stream_asserts_its_call_on_behalf_of_the_user(monkeypatch):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["obo"] = request.headers.get("x-on-behalf-of")
        seen["assertion"] = request.headers.get(on_behalf.ASSERTION_HEADER)
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    monkeypatch.setenv("API_KEY_SECRET", "test-secret")
    _patch_transport(monkeypatch, handler)
    _chunks, aclose = await rag_module._open_chat_stream(
        _settings(monkeypatch), "qwen3.6-35b", [{"role": "user", "content": "q"}], "user-42"
    )
    await aclose()

    assert seen["url"].endswith("/v1/chat/completions")
    assert seen["obo"] == "user-42"
    path = "/v1/chat/completions"
    assert _asserted(seen["assertion"], user_id="user-42", path=path, model="qwen3.6-35b")
    assert not _asserted(seen["assertion"], user_id="user-42", path=path, model="bge-m3")


async def test_without_api_key_secret_the_header_goes_unasserted(monkeypatch):
    """No secret, no key hashed either: the gateway ignores the header, as it always did."""
    seen = {}

    def handler(request):
        seen["obo"] = request.headers.get("x-on-behalf-of")
        seen["assertion"] = request.headers.get(on_behalf.ASSERTION_HEADER)
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})

    monkeypatch.setenv("API_KEY_SECRET", "")
    _patch_transport(monkeypatch, handler)
    out = await rag_module._gateway_chat_json(
        _settings(monkeypatch), "qwen3.6-35b", [{"role": "user", "content": "q"}], "user-42"
    )

    assert out == "hi"
    assert seen == {"obo": "user-42", "assertion": None}


async def test_gateway_chat_json_maps_429(monkeypatch):
    _patch_transport(monkeypatch, lambda request: httpx.Response(429, json={"error": "quota"}))
    with pytest.raises(HTTPException) as ei:
        await rag_module._gateway_chat_json(
            _settings(monkeypatch), "qwen3.6-35b", [{"role": "user", "content": "q"}]
        )
    assert ei.value.status_code == 429


async def test_gateway_embed_malformed_body_502(monkeypatch):
    _patch_transport(monkeypatch, lambda request: httpx.Response(200, json={"nope": True}))
    with pytest.raises(HTTPException) as ei:
        await rag_module._gateway_embed(_settings(monkeypatch), "bge-m3", "hi")
    assert ei.value.status_code == 502


async def test_open_chat_stream_preflight_error_raises(monkeypatch):
    _patch_transport(monkeypatch, lambda request: httpx.Response(401, json={"error": "bad key"}))
    with pytest.raises(HTTPException) as ei:
        await rag_module._open_chat_stream(
            _settings(monkeypatch), "qwen3.6-35b", [{"role": "user", "content": "q"}]
        )
    # 401 from upstream => our RAG_API_KEY is bad => 502 to the client.
    assert ei.value.status_code == 502


def _deny_auth():
    raise HTTPException(status_code=401, detail="unauthorized")


def test_chat_authenticates_before_it_parses_the_body(client):
    """An anonymous caller is refused before its body is parsed at all.

    With the body model on the route, FastAPI parsed the body before any
    dependency ran, so a malformed body answered 422 to a caller who had not
    authenticated -- and a large one was parsed for them.
    """
    client.app.dependency_overrides[get_current_user] = _deny_auth
    response = client.post(
        "/v1/rag/chat", content=b"{not json", headers={"content-type": "application/json"}
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_chat_does_not_read_an_anonymous_body(client):
    client.app.dependency_overrides[get_current_user] = _deny_auth
    read = []

    async def body():
        read.append(True)
        yield b'{"messages": [{"role": "user", "content": "hi"}]}'

    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as async_client:
        response = await async_client.post(
            "/v1/rag/chat", content=body(), headers={"content-type": "application/json"}
        )
    assert response.status_code == 401
    assert read == []


@pytest.mark.parametrize(
    ("content", "content_type", "field"),
    [
        (b'{"messages": []}', "application/json", "messages"),
        (b'{"messages": [', "application/json", None),
        (b'{"messages": [{"role": "user", "content": "hi"}]}', "text/plain", None),
        (b"", "application/json", None),
    ],
    ids=["empty-messages", "malformed-json", "not-json", "no-body"],
)
def test_chat_still_answers_an_invalid_body_with_422(client, content, content_type, field):
    response = client.post("/v1/rag/chat", content=content, headers={"content-type": content_type})
    assert response.status_code == 422
    locations = [error["loc"] for error in response.json()["detail"]]
    assert all(location[0] == "body" for location in locations)
    if field is not None:
        assert any(field in location for location in locations)


def test_chat_body_is_still_described_in_the_api_schema(client):
    spec = client.app.openapi()
    operation = spec["paths"]["/v1/rag/chat"]["post"]
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    if "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    assert schema["properties"]["messages"]["type"] == "array"
    assert schema["required"] == ["messages"]


# --------------------------------------------------------------------------- #
# Bounded bodies: how many turns, how long each, how much history is read and  #
# the intake slot the body is read under.                                      #
# --------------------------------------------------------------------------- #


def _conversation(count: int) -> list[dict[str, str]]:
    """*count* turns, alternating, that end with the question."""
    turns = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"}
        for i in range(count - 1)
    ]
    return [*turns, {"role": "user", "content": "How do I get an API key?"}]


@pytest.mark.parametrize(
    "turn",
    [{"role": "user", "content": "hi"}, {"role": "user"}],
    ids=["valid-turns", "invalid-turns"],
)
def test_chat_refuses_more_turns_than_a_request_carries_before_reading_them(
    client, monkeypatch, turn
):
    """A long list of turns is refused whole, with one error, not one per turn.

    Every turn used to become a model and, if invalid, an error of its own: a
    1 MiB body holds tens of thousands of them.
    """
    monkeypatch.setattr(rag_module, "_gateway_chat_json", _fake_chat_json({}))
    response = client.post("/v1/rag/chat", json={"messages": [turn] * 20_000, "stream": False})
    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["body", "messages"]]


def test_chat_takes_as_many_turns_as_a_request_carries(client, monkeypatch):
    monkeypatch.setattr(rag_module, "_gateway_chat_json", _fake_chat_json({}))
    turns = _conversation(rag_module.MAX_CHAT_MESSAGES)
    accepted = client.post("/v1/rag/chat", json={"messages": turns, "stream": False})
    refused = client.post(
        "/v1/rag/chat",
        json={"messages": [*turns, {"role": "user", "content": "one more"}], "stream": False},
    )
    assert accepted.status_code == 200
    assert refused.status_code == 422


@pytest.mark.parametrize(
    "raw",
    [
        # Twenty thousand brackets, 40 KB: deeper than the JSON decoder goes.
        b'{"messages":' + b"[" * 20_000 + b"]" * 20_000 + b"}",
        b'{"messages":[{"role":"user","content":"hi"}],"n":1' + b"1" * 5_000 + b"}",
        b'{"messages":"\xff"}',
    ],
    ids=["nested", "long-number", "not-utf-8"],
)
def test_chat_answers_a_body_the_decoder_gives_up_on_as_invalid_json(client, monkeypatch, raw):
    """Not a 500: a body the decoder cannot finish is not valid JSON to the route."""
    monkeypatch.setattr(rag_module, "_gateway_chat_json", _fake_chat_json({}))
    response = client.post(
        "/v1/rag/chat", content=raw, headers={"content-type": "application/json"}
    )
    assert response.status_code == 422
    assert [error["type"] for error in response.json()["detail"]] == ["json_invalid"]


def _install_limiter(client) -> UserConcurrencyLimiter:
    limiter = UserConcurrencyLimiter(static_limits_provider({"free": 8, "admin": 0}))
    client.app.state.services = SimpleNamespace(user_concurrency_limiter=limiter)
    return limiter


@pytest.mark.asyncio
async def test_chat_refuses_a_body_once_the_callers_intake_budget_is_spent(client):
    limiter = _install_limiter(client)
    for _ in range(INTAKE_USER_CONCURRENCY_LIMIT):
        granted, _, _ = await limiter.try_acquire(
            intake_slot_key("u1"), "user", False, INTAKE_USER_CONCURRENCY_LIMIT
        )
        assert granted
    read = []

    async def body():
        read.append(True)
        yield json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()

    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as async_client:
        response = await async_client.post(
            "/v1/rag/chat", content=body(), headers={"content-type": "application/json"}
        )
    assert response.status_code == 429
    assert response.json()["detail"]["error"]["code"] == "concurrency_limit_exceeded"
    assert response.headers["retry-after"] == "1"
    assert read == []


# --------------------------------------------------------------------------- #
# Visitors who are not signed in (features.rag_public).
# --------------------------------------------------------------------------- #


@pytest.fixture
def visitor(client, tmp_path, monkeypatch):
    """A client with no account, on a deployment that lets visitors ask."""
    _configure_distribution(tmp_path, monkeypatch, features="  rag_public: true")
    client.app.dependency_overrides.clear()
    client.app.dependency_overrides[get_operational_store] = lambda: None
    clock = SimpleNamespace(now=1000.0, address="192.0.2.1", resolved=True)
    monkeypatch.setattr(docs_question_rate_limit, "_now", lambda: clock.now)
    monkeypatch.setattr(
        rag_module,
        "get_client_ip_info",
        lambda _request: ClientIpInfo(
            client_ip=clock.address,
            peer_ip="10.0.0.1",
            source="test",
            trusted_proxy_headers=True,
            resolved=clock.resolved,
        ),
    )
    docs_question_rate_limit.reset_docs_question_rate_limit_state()
    client.capture = {}
    client.clock = clock
    monkeypatch.setattr(rag_module, "_gateway_chat_json", _fake_chat_json(client.capture))
    monkeypatch.setattr(
        rag_module, "_open_chat_stream", _fake_open_stream(["answer"], client.capture)
    )
    yield client
    docs_question_rate_limit.reset_docs_question_rate_limit_state()


@pytest.mark.parametrize("endpoint", ["json", "stream"])
def test_a_visitor_is_answered_on_the_assistants_own_account(visitor, endpoint):
    assert _request_rag(visitor, endpoint).status_code == 200
    assert visitor.capture["on_behalf_of"] is None


def test_a_visitor_asks_one_question_every_four_seconds(visitor):
    assert _request_rag(visitor, "json").status_code == 200

    visitor.clock.now += 1.5
    refused = _request_rag(visitor, "json")
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "3"
    assert "one question every 4 seconds" in refused.json()["detail"]

    # The refused one did not restart the wait.
    visitor.clock.now += 2.5
    assert _request_rag(visitor, "json").status_code == 200


def test_each_address_has_its_own_rate(visitor):
    assert _request_rag(visitor, "json").status_code == 200
    visitor.clock.address = "192.0.2.2"
    assert _request_rag(visitor, "json").status_code == 200

    # One IPv6 network is one visitor, whichever of its addresses it uses.
    visitor.clock.address = "2001:db8:1:2::a"
    assert _request_rag(visitor, "json").status_code == 200
    visitor.clock.address = "2001:db8:1:2::b"
    assert _request_rag(visitor, "json").status_code == 429


def test_visitors_without_a_known_address_share_one_rate(visitor):
    visitor.clock.resolved = False
    assert _request_rag(visitor, "json").status_code == 200
    visitor.clock.address = "192.0.2.9"
    assert _request_rag(visitor, "json").status_code == 429


def test_a_signed_in_user_is_not_held_to_the_visitors_rate(visitor):
    visitor.app.dependency_overrides[get_current_user_if_signed_in] = lambda: {
        "user_id": "u1",
        "role": "user",
    }
    for _ in range(3):
        assert _request_rag(visitor, "json").status_code == 200
    assert visitor.capture["on_behalf_of"] == "u1"


@pytest.mark.parametrize(
    "features",
    ["  {}", "  rag_public: null", "  rag_public: false", "  rag: false\n  rag_public: true"],
)
def test_a_visitor_must_sign_in_unless_the_deployment_lets_them_ask(
    visitor, tmp_path, monkeypatch, features
):
    _configure_distribution(tmp_path, monkeypatch, features=features)
    assert _request_rag(visitor, "json").status_code == 401
    assert visitor.capture == {}


def test_a_bad_token_is_refused_rather_than_answered_as_a_visitor(visitor, monkeypatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "a-signing-secret-long-enough-for-the-test")
    response = visitor.post(
        "/v1/rag/chat",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": "Bearer expired"},
    )
    assert response.status_code == 401
    assert visitor.capture == {}


def test_the_index_status_still_needs_an_account(visitor):
    assert _request_rag(visitor, "status").status_code == 401


@pytest.mark.asyncio
async def test_a_refused_visitors_body_is_not_read_and_a_slow_one_is_dropped(visitor, monkeypatch):
    monkeypatch.setattr(rag_module, "VISITOR_BODY_TIMEOUT_SECONDS", 0.05)
    read = []

    async def body():
        read.append(True)
        yield b'{"messages": '
        await asyncio.sleep(1)
        yield b"[]}"

    transport = httpx.ASGITransport(app=visitor.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as async_client:
        headers = {"content-type": "application/json"}
        slow = await async_client.post("/v1/rag/chat", content=body(), headers=headers)
        assert slow.status_code == 408
        read.clear()
        refused = await async_client.post("/v1/rag/chat", content=body(), headers=headers)
    assert refused.status_code == 429
    assert read == []


def test_addresses_whose_wait_is_over_are_forgotten(monkeypatch):
    docs_question_rate_limit.reset_docs_question_rate_limit_state()
    now = [0.0]
    monkeypatch.setattr(docs_question_rate_limit, "_now", lambda: now[0])
    for i in range(3000):
        now[0] += 1.0
        assert docs_question_rate_limit.seconds_until_next_question(f"client-{i}") == 0
    assert len(docs_question_rate_limit._last_question) < 1100
    docs_question_rate_limit.reset_docs_question_rate_limit_state()
