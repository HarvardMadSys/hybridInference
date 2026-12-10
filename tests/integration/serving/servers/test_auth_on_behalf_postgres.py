"""``X-On-Behalf-Of`` over HTTP against the real stores: the docs assistant's key acts for nobody else.

The docs assistant (``serving/servers/routers/rag.py``) answers a signed-in user
by calling this gateway's ``/v1/embeddings`` and ``/v1/chat/completions`` with
``RAG_API_KEY``, on that user's behalf. The key is an ordinary one, which its
owner can show again in the console. These tests hold it as anyone might, and
show that by itself it names nobody, that the header is refused on every other
route, that even the gateway's own assertion reaches no model, route pin or
probe exemption above the key's own account, and that the docs assistant's own
calls still run, and are charged, as the user's.

Only the upstream model is a stub: it says which provider served each request.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig, UsageInfo
from serving.auth import on_behalf
from serving.rag.config import load_rag_settings
from serving.servers.auth import generate_api_key, hash_api_key
from serving.servers.concurrency import UserConcurrencyLimiter, static_limits_provider
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import (
    anthropic_messages,
    compat,
    completions,
    embeddings,
    rag,
    responses,
)
from serving.spend_ledger import ledger_for
from serving.storage.responses_store import ResponseStore
from serving.stream import done_sentinel, make_final_usage_chunk
from tests.fixtures import postgres
from tests.fixtures.auth_helpers import seed_test_user
from tests.fixtures.on_behalf import forged_assertion, with_claims

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

DOCS_CHAT = "docs-chat"  # RAG_CHAT_MODEL
DOCS_EMBED = "docs-embed"  # the index's embedding model
ADMIN_MODEL = "admin-only-model"  # required_role admin
ADMIN_EMBED = "admin-only-embed"
#: A client on the internet, not the docs assistant calling over loopback.
REMOTE_CLIENT = ("203.0.113.7", 40000)
#: Where the docs assistant's own calls come from.
LOOPBACK = ("127.0.0.1", 40001)
PRICE = {"prompt": "1000", "completion": "2000"}  # USD per million tokens
USAGE = UsageInfo(prompt_tokens=100, completion_tokens=100, total_tokens=200)
COST_PER_CHAT = (100 * 1000 + 100 * 2000) / 1_000_000

#: (model, provider) of every upstream call, in order.
SERVED: list[tuple[str, str]] = []


class Upstream(BaseAdapter):
    """A provider that says which provider served the request."""

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        SERVED.append((self.config.id, self.config.provider))
        content = f"served-by={self.config.provider}"
        return self.format_response(content=content, model=self.config.id, usage=USAGE)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        SERVED.append((self.config.id, self.config.provider))
        content = f"served-by={self.config.provider}"
        yield self.format_stream_chunk(model=self.config.id, content=content)
        yield make_final_usage_chunk(model=self.config.id, messages=messages, total_content=content)
        yield done_sentinel()

    async def embeddings(self, input: Any, **params) -> dict[str, Any]:
        SERVED.append((self.config.id, self.config.provider))
        return {
            "object": "list",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
            "model": self.config.id,
            "usage": {"prompt_tokens": 10, "total_tokens": 10},
        }


def _adapter(model: str, provider: str, *, model_type: str = "chat") -> Upstream:
    return Upstream(
        ModelConfig(
            id=model,
            name=model,
            provider=provider,
            base_url=f"http://{provider}.invalid",
            model_type=model_type,
            pricing=dict(PRICE),
            supported_params=["temperature", "top_p", "max_tokens"],
        )
    )


@pytest_asyncio.fixture
async def gateway(auth_backend, clean_auth_tables, monkeypatch):
    """The key routes over the real stores, with a docs model and an admin-only one."""
    op_store, log_store, db_logger, _ = auth_backend
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.delenv("RAG_API_KEY", raising=False)
    SERVED.clear()

    router_exec = FixedRouter()
    router_exec.register_route(DOCS_CHAT, [(_adapter(DOCS_CHAT, "docs-gpu"), 1.0)])
    router_exec.register_route(
        ADMIN_MODEL,
        [(_adapter(ADMIN_MODEL, "prov-a"), 1.0), (_adapter(ADMIN_MODEL, "prov-b"), 1.0)],
        required_role="admin",
    )
    docs_embed = _adapter(DOCS_EMBED, "docs-gpu", model_type="embedding")
    admin_embed = _adapter(ADMIN_EMBED, "prov-a", model_type="embedding")
    router_exec.register_embedding_route(DOCS_EMBED, [(docs_embed, 1.0)])
    router_exec.register_embedding_route(ADMIN_EMBED, [(admin_embed, 1.0)], required_role="admin")

    services = AppServices(
        router=router_exec,
        embedding_adapters={DOCS_EMBED: docs_embed, ADMIN_EMBED: admin_embed},
        db_logger=db_logger,
        operational_store=op_store,
        log_store=log_store,
        responses_store=ResponseStore(db_logger.pool, fence_secret=postgres.FENCE_SECRET),
        user_concurrency_limiter=UserConcurrencyLimiter(
            static_limits_provider({"free": 2, "pro": 4, "internal": 8, "admin": 64})
        ),
    )
    app = FastAPI()
    app.state.services = services
    install_error_handlers(app)
    install_exception_handlers(app)
    for module in (completions, compat, anthropic_messages, responses, embeddings, rag):
        app.include_router(module.router)

    transport = ASGITransport(app=app, client=REMOTE_CLIENT)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield app, client
    if services.completions_logger is not None:
        await services.completions_logger.stop()


async def _account(op_store, pool, *, role: str) -> dict[str, Any]:
    """An active, verified account with *role* and a key of its own."""
    user = await seed_test_user(op_store, email=f"{role}-{uuid.uuid4().hex[:12]}@signuptest.dev")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET role = $2 WHERE id = $1", user["id"], role)
    key = generate_api_key()
    await op_store.create_key(
        key_hash=hash_api_key(key), key_prefix=key[:12], user_id=user["id"], account_id=user["id"]
    )
    return {**user, "key": key}


@pytest_asyncio.fixture
async def accounts(gateway, auth_backend, monkeypatch):
    """The docs assistant's account (internal, as the docs advise), an administrator, a user."""
    op_store, _, db_logger, _ = auth_backend
    pool = db_logger.pool
    docs = await _account(op_store, pool, role="internal")
    admin = await _account(op_store, pool, role="admin")
    user = await _account(op_store, pool, role="pro")
    monkeypatch.setenv("RAG_API_KEY", docs["key"])
    monkeypatch.setenv("RAG_API_BASE_URL", "http://gateway/v1")
    return {"docs": docs, "admin": admin, "user": user, "pool": pool}


def _chat(model: str, text: str = "hi") -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": text}]}


def _as(key: str, on_behalf_of: str | None = None, **extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {key}", **extra}
    if on_behalf_of is not None:
        headers["X-On-Behalf-Of"] = on_behalf_of
    return headers


def _asserted(user_id: str, path: str, model: str, **extra: str) -> dict[str, str]:
    """What the docs assistant sends for *user_id*: its key, the header and the gateway's assertion."""
    route = on_behalf.ROUTES[path]
    return {
        **rag._auth_headers(load_rag_settings(), user_id, route=route, model=model),
        **extra,
    }


async def _settled(app: FastAPI) -> None:
    """Write what the requests logged and spent."""
    services = app.state.services
    if services.completions_logger is not None:  # made by the first request served
        await services.completions_logger.stop()
    await ledger_for(services.operational_store).flush()


async def _daily_cost(pool, *user_ids: str) -> dict[str, float]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, cost_usd FROM user_daily_cost WHERE user_id = ANY($1::text[]) "
            "AND day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')",
            list(user_ids),
        )
    costs = {row["user_id"]: float(row["cost_usd"]) for row in rows}
    return {user_id: costs.get(user_id, 0.0) for user_id in user_ids}


async def _log_rows(pool, user_id: str) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT model_id, provider, status_code, metadata FROM api_logs "
            "WHERE user_id = $1 ORDER BY id",
            user_id,
        )
    return [
        {**dict(row), "metadata": json.loads(row["metadata"]) if row["metadata"] else {}}
        for row in rows
    ]


async def test_the_docs_key_alone_names_nobody(gateway, accounts):
    """Without the gateway's own assertion the request is refused, and charged to no one."""
    app, client = gateway
    key, admin_id = accounts["docs"]["key"], accounts["admin"]["id"]
    # One signed with another key, and the gateway's own with the model it
    # names changed to the admin-only one.
    forged = forged_assertion(admin_id, model=DOCS_CHAT)
    genuine = on_behalf.mint_assertion(
        admin_id, on_behalf.ROUTES["/v1/chat/completions"], DOCS_CHAT
    )
    retargeted = with_claims(genuine, m=ADMIN_MODEL)

    as_admin = await client.post(
        "/v1/chat/completions",
        headers=_as(key, admin_id, **{"X-Route-Pin": "prov-b", "X-Probe": "synthetic"}),
        json=_chat(ADMIN_MODEL),
    )
    docs_model = await client.post(
        "/v1/chat/completions", headers=_as(key, admin_id), json=_chat(DOCS_CHAT)
    )
    with_a_forgery = await client.post(
        "/v1/chat/completions",
        headers=_as(key, admin_id, **{on_behalf.ASSERTION_HEADER: forged}),
        json=_chat(DOCS_CHAT),
    )
    with_a_changed_model = await client.post(
        "/v1/chat/completions",
        headers=_as(key, admin_id, **{on_behalf.ASSERTION_HEADER: retargeted}),
        json=_chat(ADMIN_MODEL),
    )
    by_x_api_key = await client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key, "X-On-Behalf-Of": admin_id},
        json={**_chat(DOCS_CHAT), "stream": True},
    )
    embedded = await client.post(
        "/v1/embeddings",
        headers=_as(key, admin_id),
        json={"model": ADMIN_EMBED, "input": "hi"},
    )

    for refused in (
        as_admin,
        docs_model,
        with_a_forgery,
        with_a_changed_model,
        by_x_api_key,
        embedded,
    ):
        assert refused.status_code == 403, refused.text
    assert SERVED == []
    await _settled(app)
    assert await _log_rows(accounts["pool"], admin_id) == []
    assert await _daily_cost(accounts["pool"], admin_id) == {admin_id: 0.0}


async def test_the_header_is_refused_on_every_other_route(gateway, accounts):
    """400 wherever the docs assistant does not call, even with an assertion it made."""
    _app, client = gateway
    key, user = accounts["docs"]["key"], accounts["user"]
    stored = await client.post(
        "/v1/responses",
        headers=_as(user["key"]),
        json={"model": DOCS_CHAT, "input": "my secret: correct-horse-battery-staple"},
    )
    assert stored.status_code == 200, stored.text
    response_id = stored.json()["id"]
    messages = {
        "model": DOCS_CHAT,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hi"}],
    }
    calls = [
        ("POST", "/v1/messages", messages),
        ("POST", "/anthropic/v1/messages", messages),
        ("POST", "/v1/messages/count_tokens", messages),
        ("POST", "/anthropic/v1/messages/count_tokens", messages),
        ("POST", "/v1/completions", {"model": DOCS_CHAT, "prompt": "hi"}),
        ("POST", "/completion", _chat(DOCS_CHAT)),
        ("POST", "/v1/responses", {"model": DOCS_CHAT, "input": "hi", "store": False}),
        (
            "POST",
            "/v1/responses",
            {"model": DOCS_CHAT, "previous_response_id": response_id, "input": "repeat"},
        ),
        ("GET", f"/v1/responses/{response_id}", None),
        ("DELETE", f"/v1/responses/{response_id}", None),
        ("POST", "/v1/rag/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
    ]
    SERVED.clear()

    answers = {}
    for method, path, body in calls:
        headers = _asserted(user["id"], "/v1/chat/completions", DOCS_CHAT)
        headers["Authorization"] = f"Bearer {key}"
        response = await client.request(method, path, headers=headers, json=body)
        answers[f"{method} {path}"] = (response.status_code, response.text)

    assert {call: status for call, (status, _) in answers.items()} == dict.fromkeys(answers, 400), (
        answers
    )
    assert SERVED == []
    # Nothing was read, continued or deleted for the user.
    kept = await client.get(f"/v1/responses/{response_id}", headers=_as(user["key"]))
    assert kept.status_code == 200
    assert not any("correct-horse-battery-staple" in text for _, text in answers.values())


async def test_the_gateways_own_assertion_reaches_nothing_above_the_docs_account(gateway, accounts):
    """For an administrator: no admin-only model, no route pin, no probe exemption."""
    app, client = gateway
    admin_id, docs_id = accounts["admin"]["id"], accounts["docs"]["id"]

    admin_model = await client.post(
        "/v1/chat/completions",
        headers=_asserted(admin_id, "/v1/chat/completions", ADMIN_MODEL),
        json=_chat(ADMIN_MODEL),
    )
    admin_embed = await client.post(
        "/v1/embeddings",
        headers=_asserted(admin_id, "/v1/embeddings", ADMIN_EMBED),
        json={"model": ADMIN_EMBED, "input": "hi"},
    )
    # An administrator's pin to a provider that does not exist is refused; this
    # one is ignored, as anyone else's is.
    pinned = await client.post(
        "/v1/chat/completions",
        headers=_asserted(
            admin_id, "/v1/chat/completions", DOCS_CHAT, **{"X-Route-Pin": "no-such-provider"}
        ),
        json=_chat(DOCS_CHAT),
    )
    probe = await client.post(
        "/v1/chat/completions",
        headers=_asserted(admin_id, "/v1/chat/completions", DOCS_CHAT, **{"X-Probe": "synthetic"}),
        json=_chat(DOCS_CHAT, "probe-marked request"),
    )

    assert admin_model.status_code == 404, admin_model.text
    assert admin_embed.status_code == 404, admin_embed.text
    assert pinned.status_code == 200, pinned.text
    assert probe.status_code == 200, probe.text
    # Only a trusted probe is told which provider answered.
    assert probe.headers.get("x-provider") is None
    assert SERVED == [(DOCS_CHAT, "docs-gpu")] * 2
    await _settled(app)
    rows = [row for row in await _log_rows(accounts["pool"], admin_id) if row["status_code"] == 200]
    # Both are logged, the probe-marked one included, and charged to the administrator.
    assert [row["model_id"] for row in rows] == [DOCS_CHAT, DOCS_CHAT]
    costs = await _daily_cost(accounts["pool"], admin_id, docs_id)
    assert costs == {admin_id: pytest.approx(2 * COST_PER_CHAT), docs_id: 0.0}


async def test_the_docs_assistant_still_answers_as_each_signed_in_user(
    gateway, accounts, monkeypatch
):
    """Its embeddings and answers run, are logged and are charged as the user's, admin included."""
    app, _client = gateway
    real_client = httpx.AsyncClient

    def into_the_gateway(*args, **kwargs):
        kwargs["transport"] = ASGITransport(app=app, client=LOOPBACK)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(rag.httpx, "AsyncClient", into_the_gateway)
    settings = load_rag_settings()
    question = [{"role": "user", "content": "How do I make a key?"}]
    readers = [accounts["user"]["id"], accounts["admin"]["id"]]

    for reader in readers:
        vector = await rag._gateway_embed(settings, DOCS_EMBED, "How do I make a key?", reader)
        answer = await rag._gateway_chat_json(settings, DOCS_CHAT, question, reader)
        chunks, aclose = await rag._open_chat_stream(settings, DOCS_CHAT, question, reader)
        streamed = b"".join([chunk async for chunk in chunks])
        await aclose()

        assert vector == [0.1, 0.2, 0.3]
        assert answer == "served-by=docs-gpu"
        assert b"served-by=docs-gpu" in streamed

    await _settled(app)
    docs_id = accounts["docs"]["id"]
    for reader in readers:
        rows = await _log_rows(accounts["pool"], reader)
        assert sorted(row["model_id"] for row in rows) == [DOCS_CHAT, DOCS_CHAT, DOCS_EMBED]
        assert {row["metadata"].get("user_agent") for row in rows} == {"doc_assistant"}
    assert await _log_rows(accounts["pool"], docs_id) == []
    costs = await _daily_cost(accounts["pool"], *readers, docs_id)
    # An answer, an answer streamed and an embedding each, charged to the reader.
    assert costs[docs_id] == 0.0
    assert costs[readers[0]] == pytest.approx(costs[readers[1]])
    assert costs[readers[0]] > COST_PER_CHAT
