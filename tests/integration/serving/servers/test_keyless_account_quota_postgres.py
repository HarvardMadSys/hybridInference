"""An account without a live API key is held to the quota its account records.

Two surfaces spend for an account without a key of its own: the docs chat
(``/v1/rag/chat``, which calls the gateway with the RAG service key and
``X-On-Behalf-Of``) and the playground (``/internal/playground/*``, on the
console session). Both read the account's quota with
``serving.servers.auth._account_quotas``. Losing the last live key -- its owner
revokes it, an administrator revokes, deletes or suspends it, it expires, or its
project is archived -- must not lift a limit an administrator set: the account
keeps the quota it records (``account_quotas``), the one its next key takes.
Only an account with no daily quota recorded and no key rows, revoked ones
included, gets its role's default.

Over HTTP on the real store: the console, admin, inference, playground and
docs chat routes on one app, the docs chat's self-calls sent back into it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport

from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.audit import AuditActor
from serving.config import runtime_settings as runtime_settings_module
from serving.config.runtime_settings import RuntimeSettings
from serving.rag.chunker import Chunk
from serving.rag.embedder import HashEmbedder
from serving.rag.store import VectorStore
from serving.servers.auth import _account_quotas, generate_api_key, hash_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import (
    admin,
    auth_routes,
    completions,
    playground,
    projects,
    rag as rag_module,
    user_routes,
)
from serving.servers.routers.user_routes import issue_account_key
from serving.storage.base import CostIncrement
from serving.utils import login_rate_limit
from tests.fixtures.completions import DummyAdapter
from tests.fixtures.sso_app import PASSWORD, existing_user

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

MODEL = "docs-model"
#: The organization of the member case; the test removes it again.
ORGANIZATION = "o-itest-keyless-quota"
_RealAsyncClient = httpx.AsyncClient


def _router() -> FixedRouter:
    """One public model, served in-process: the docs chat model and a playground model."""
    adapter = DummyAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="test",
            base_url="http://upstream.test",
            context_length=8192,
            max_output_length=4096,
            supported_params=["temperature", "top_p", "max_tokens"],
        )
    )
    router = FixedRouter()
    router.register_route(MODEL, [(adapter, 1.0)])
    return router


def _rag_index(path) -> None:
    """A two-chunk docs index embedded in-process (``hash``), so retrieval needs no call."""
    store = VectorStore(embed_model="hash-256", embedder_mode="hash", dim=256)
    embedder = HashEmbedder(dim=256, model="hash-256")
    for chunk in (
        Chunk(id="q#0", text="Create your API key from the dashboard.", source="q.md", title="Q"),
        Chunk(
            id="m#0",
            text="Available models are listed on the models page.",
            source="m.md",
            title="M",
        ),
    ):
        store.add(chunk, embedder.embed_query(chunk.text))
    store.save(path)


@pytest_asyncio.fixture
async def gateway(auth_backend, clean_auth_tables, monkeypatch, tmp_path):
    """The gateway's console, admin, inference, playground and docs chat routes on one app.

    The docs chat's self-calls to ``/v1/chat/completions`` (``RAG_API_BASE_URL``)
    are sent back into the same app, so they pass the real ``verify_api_key``.
    """
    operational_store, log_store, db_logger, _ = auth_backend
    login_rate_limit.reset_login_rate_limit_state()
    # The deployment's runtime settings, so a role's default quota is the
    # registry's (free $100/day, internal $1000/day), as in production.
    monkeypatch.setattr(
        runtime_settings_module, "_runtime_settings", RuntimeSettings(operational_store)
    )
    app = FastAPI(title="Keyless account quota")
    app.state.services = AppServices(
        router=_router(),
        db_logger=db_logger,
        operational_store=operational_store,
        log_store=log_store,
    )
    install_exception_handlers(app)
    for module in (auth_routes, user_routes, projects, admin, completions, playground, rag_module):
        app.include_router(module.router)

    # The docs chat: its index, its model, and its service account's key.
    _rag_index(tmp_path / "docs_index.json")
    monkeypatch.setenv("RAG_INDEX_PATH", str(tmp_path / "docs_index.json"))
    monkeypatch.setenv("RAG_CHAT_MODEL", MODEL)
    monkeypatch.setenv("RAG_API_BASE_URL", "http://gateway.test/v1")
    monkeypatch.setattr(rag_module, "_store", None)
    monkeypatch.setattr(rag_module, "_store_path", None)
    monkeypatch.setattr(rag_module, "_store_mtime", None)
    service_id = await existing_user(operational_store, "docs-assistant@elsewhere.org")
    service_key = generate_api_key()
    await operational_store.create_key(
        key_hash=hash_api_key(service_key),
        key_prefix=service_key[:12],
        user_id=service_id,
        account_id=service_id,
    )
    monkeypatch.setenv("RAG_API_KEY", service_key)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: _RealAsyncClient(*args, transport=ASGITransport(app=app), **kwargs),
    )

    async with _RealAsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, operational_store, db_logger.pool


async def _session(client, email: str) -> dict[str, str]:
    login = await client.post("/auth/login", json={"email": email, "password": PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _platform_admin(client, store) -> dict[str, str]:
    admin_id = await existing_user(store, "root@elsewhere.org")
    await store.update_user_fields(admin_id, role="admin")
    return await _session(client, "root@elsewhere.org")


async def _internal_account(client, store, email: str) -> tuple[str, dict[str, str]]:
    """An account with the internal role, which may use both surfaces; its default is $1000."""
    user_id = await existing_user(store, email)
    await store.update_user_fields(user_id, role="internal")
    return user_id, await _session(client, email)


async def _key_in_a_project(client, headers) -> dict[str, str]:
    """The account's only key, in a project of its own: its prefix and project."""
    project = await client.post("/user/projects", json={"name": "Research"}, headers=headers)
    assert project.status_code == 201, project.text
    created = await client.post(
        "/user/api-keys",
        json={"name": "laptop", "project_id": project.json()["id"]},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return {"prefix": created.json()["key_prefix"], "project_id": project.json()["id"]}


async def _spent_today(store, user_id: str, usd: str) -> None:
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    await store.increment_user_costs(
        [CostIncrement(user_id=user_id, day=today, api_key_id=None, cost_usd=Decimal(usd))]
    )


async def _enforced(store, user_id: str) -> tuple[Any, Any]:
    """The daily and monthly quota both surfaces enforce for the internal account."""
    daily, monthly, *_ = await _account_quotas(store, {"id": user_id, "role": "internal"})
    return daily, monthly


async def _docs_chat(client, headers) -> httpx.Response:
    return await client.post(
        "/v1/rag/chat",
        json={"messages": [{"role": "user", "content": "How do I get a key?"}], "stream": False},
        headers=headers,
    )


async def _playground_chat(client, headers) -> httpx.Response:
    return await client.post(
        "/internal/playground/chat",
        json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16},
        headers=headers,
    )


async def _owner_revokes(client, root, headers, user_id, key):
    return await client.delete(f"/user/api-keys/{key['prefix']}", headers=headers)


async def _administrator_revokes(client, root, headers, user_id, key):
    return await client.delete(f"/admin/api-keys/{user_id}", headers=root)


async def _administrator_deletes(client, root, headers, user_id, key):
    return await client.delete(
        f"/admin/api-keys/{user_id}", params={"hard_delete": "true"}, headers=root
    )


async def _administrator_suspends(client, root, headers, user_id, key):
    return await client.patch(
        f"/admin/api-keys/{user_id}", json={"status": "suspended"}, headers=root
    )


async def _it_expires(client, root, headers, user_id, key):
    return await client.patch(
        f"/admin/api-keys/{user_id}", json={"expires_at": "2020-01-01T00:00:00Z"}, headers=root
    )


async def _its_project_is_archived(client, root, headers, user_id, key):
    return await client.post(f"/user/projects/{key['project_id']}/archive", headers=headers)


@pytest.mark.parametrize(
    "lose_the_last_key",
    [
        _owner_revokes,
        _administrator_revokes,
        _administrator_deletes,
        _administrator_suspends,
        _it_expires,
        _its_project_is_archived,
    ],
    ids=[
        "owner-revokes",
        "administrator-revokes",
        "administrator-deletes",
        "administrator-suspends",
        "key-expires",
        "project-archived",
    ],
)
async def test_an_account_that_loses_its_last_key_keeps_the_quota_an_administrator_set(
    gateway, lose_the_last_key
):
    client, store, _pool = gateway
    root = await _platform_admin(client, store)
    user_id, headers = await _internal_account(client, store, "limited@elsewhere.org")
    key = await _key_in_a_project(client, headers)
    # The platform administrator holds the account to $1 a day and $5 a month,
    # far below its role's default; it has already spent $2 today.
    patched = await client.patch(
        f"/admin/api-keys/{user_id}",
        json={"quota_daily_cost_usd": "1", "quota_monthly_cost_usd": "5"},
        headers=root,
    )
    assert patched.status_code == 200, patched.text
    await _spent_today(store, user_id, "2")
    assert await _enforced(store, user_id) == (Decimal("1"), Decimal("5"))
    assert (await _docs_chat(client, headers)).status_code == 429
    assert (await _playground_chat(client, headers)).status_code == 429

    lost = await lose_the_last_key(client, root, headers, user_id, key)

    assert lost.status_code == 200, lost.text
    assert await store.get_quota_context_for_user(user_id) == []
    docs = await _docs_chat(client, headers)
    assert docs.status_code == 429, docs.text
    played = await _playground_chat(client, headers)
    assert played.status_code == 429, played.text
    assert await _enforced(store, user_id) == (Decimal("1"), Decimal("5"))


async def test_a_keyless_account_is_held_to_the_monthly_quota_it_records(gateway):
    client, store, _pool = gateway
    root = await _platform_admin(client, store)
    user_id, headers = await _internal_account(client, store, "monthly@elsewhere.org")
    key = await _key_in_a_project(client, headers)
    patched = await client.patch(
        f"/admin/api-keys/{user_id}",
        json={"quota_daily_cost_usd": "100", "quota_monthly_cost_usd": "5"},
        headers=root,
    )
    assert patched.status_code == 200, patched.text
    # Within the day's $100, past the month's $5.
    await _spent_today(store, user_id, "6")

    revoked = await _owner_revokes(client, root, headers, user_id, key)

    assert revoked.status_code == 200, revoked.text
    docs = await _docs_chat(client, headers)
    assert docs.status_code == 429, docs.text
    played = await _playground_chat(client, headers)
    assert played.status_code == 429, played.text
    assert await _enforced(store, user_id) == (Decimal("100"), Decimal("5"))


async def test_an_account_that_never_held_a_key_gets_its_roles_default_quota(gateway):
    client, store, _pool = gateway
    user_id, headers = await _internal_account(client, store, "new@elsewhere.org")
    await _spent_today(store, user_id, "2")

    docs = await _docs_chat(client, headers)
    assert docs.status_code == 200, docs.text
    played = await _playground_chat(client, headers)
    assert played.status_code == 200, played.text
    assert await _enforced(store, user_id) == (Decimal("1000"), None)


# -- the quota of a keyless account is the one its next key takes -------------------


async def _cut_then_revoked(store, pool, user_id) -> None:
    """An administrator lowers the quota, then revokes every key."""
    await issue_account_key(store, user_id=user_id, role="internal", name="laptop")
    await store.update_key(
        user_id, quota_daily_cost_usd=Decimal("1"), quota_monthly_cost_usd=Decimal("5")
    )
    await store.revoke_key(user_id)


async def _cut_then_deleted(store, pool, user_id) -> None:
    """An administrator stops the account, then deletes every key: only the record is left."""
    await issue_account_key(store, user_id=user_id, role="internal", name="laptop")
    await store.update_key(user_id, quota_daily_cost_usd=Decimal("0"))
    await store.revoke_key(user_id, hard_delete=True)


async def _keys_without_a_daily_quota(store, pool, user_id) -> None:
    """Keys with no daily quota (NULL: the store's default), all revoked."""
    await issue_account_key(store, user_id=user_id, role="internal", name="laptop")
    async with pool.acquire() as conn:
        for table in ("api_keys", "account_quotas"):
            await conn.execute(
                f"UPDATE {table} SET quota_daily_cost_usd = NULL WHERE user_id = $1", user_id
            )
    await store.revoke_key(user_id)


async def _member_of_an_organization_with_a_lower_limit(store, pool, user_id) -> None:
    """A member its organization holds below the account's own monthly quota, keys revoked."""
    await issue_account_key(store, user_id=user_id, role="internal", name="laptop")
    await store.update_key(
        user_id, quota_daily_cost_usd=Decimal("1"), quota_monthly_cost_usd=Decimal("10")
    )
    administrator = AuditActor.admin("u-root", "192.0.2.10")
    await store.create_organization(
        organization_id=ORGANIZATION,
        name="Keyless quota",
        connections=[("itest-keyless-quota", lambda _identities: [user_id])],
        actor=administrator,
    )
    await store.set_organization_member_limit(
        ORGANIZATION, user_id, usd=Decimal("3"), actor=administrator
    )
    await store.revoke_key(user_id)


async def _never_held_a_key(store, pool, user_id) -> None:
    """Nothing: no key and no record."""


@pytest.mark.parametrize(
    ("keyless", "quotas"),
    [
        (_cut_then_revoked, (Decimal("1"), Decimal("5"))),
        (_cut_then_deleted, (Decimal("0"), None)),
        (_keys_without_a_daily_quota, (None, None)),
        (_member_of_an_organization_with_a_lower_limit, (Decimal("1"), Decimal("3"))),
        (_never_held_a_key, (Decimal("1000"), None)),
    ],
    ids=[
        "cut-then-revoked",
        "cut-then-deleted",
        "no-daily-quota",
        "organization-member",
        "never-held-a-key",
    ],
)
async def test_a_keyless_account_is_held_to_the_quota_its_next_key_takes(gateway, keyless, quotas):
    """Without a key the account is held to what the console's next key gives it."""
    _client, store, pool = gateway
    user_id = await existing_user(store, "keyless@elsewhere.org")
    await store.update_user_fields(user_id, role="internal")
    user = {"id": user_id, "role": "internal"}
    try:
        await keyless(store, pool, user_id)
        assert await store.get_quota_context_for_user(user_id) == []
        without_a_key = await _account_quotas(store, user)

        await issue_account_key(store, user_id=user_id, role="internal", name="desktop")
        assert await store.get_quota_context_for_user(user_id) != []
        with_the_next_key = await _account_quotas(store, user)
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM admin_audit_log WHERE organization_id = $1", ORGANIZATION
            )
            await conn.execute("DELETE FROM orgs WHERE id = $1", ORGANIZATION)

    assert without_a_key[:2] == quotas
    # Daily and monthly, in USD and in the ledger's amounts, and the organization.
    assert without_a_key[:4] == with_the_next_key[:4]
    assert without_a_key[4].get("organization_id") == with_the_next_key[4].get("organization_id")
