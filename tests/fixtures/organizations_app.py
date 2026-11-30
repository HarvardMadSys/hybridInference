"""The organization console over HTTP on the real store: its routes beside the single
sign-on ones, clean organization tables, a provider whose members sign straight in, and
the administrators, members, sessions and usage the tests build. ``deployment_models``
deploys the models a member's access is checked against.

They lived in
``tests/integration/serving/servers/routers/test_organizations_postgres.py``, which
other test modules imported. Imported from a test module, the helpers loaded a second
copy of it; from here there is one.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from serving.audit import AuditActor
from serving.servers.deps import get_router
from serving.servers.routers import organization
from tests.fixtures.sso_app import (
    EMAIL,
    PASSWORD,
    answer,
    existing_user,
    location,
    new_browser,
    start,
)

BOB = "bob@example.edu"


SECRET_PROMPT = "the-prompt-nobody-else-reads"


SECRET_RESPONSE = "the-answer-nobody-else-reads"


PLATFORM = AuditActor.admin("u-platform", "192.0.2.10")


@pytest.fixture(autouse=True)
def organization_routes(app):
    """The organization console, beside the routes the single sign-on fixture mounts."""
    app.include_router(organization.router)


@pytest_asyncio.fixture(autouse=True)
async def clean_organizations(auth_backend, clean_auth_tables):
    _store, _log_store, db_logger, _backend = auth_backend

    async def _wipe() -> None:
        async with db_logger.pool.acquire() as conn:
            await conn.execute("DELETE FROM orgs")
            await conn.execute("DELETE FROM spend_counters WHERE scope_id LIKE 'o:%'")
            await conn.execute("DELETE FROM admin_audit_log WHERE organization_id IS NOT NULL")
            await conn.execute("DELETE FROM api_logs WHERE request_id LIKE 'org-itest-%'")
            await conn.execute("DELETE FROM user_daily_cost WHERE user_id LIKE 'org-itest-%'")

    await _wipe()
    yield db_logger.pool
    await _wipe()


@pytest.fixture
def members_sign_straight_in(sso):
    """A provider whose members get an account on their first sign-in."""
    sso.configure(auto_create=True, require_approval=False)
    return sso


async def _bearer(browser) -> dict[str, str]:
    refreshed = await browser.post("/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    return {"Authorization": f"Bearer {refreshed.json()['access_token']}"}


async def _password_session(browser, email: str) -> dict[str, str]:
    login = await browser.post("/auth/login", json={"email": email, "password": PASSWORD})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _member(app, idp, store, *, email: str = EMAIL, sub: str = "subject-1"):
    """Sign a member in through the provider in a browser of its own."""
    browser = new_browser(app)
    done = await answer(browser, idp, await start(browser, email), sub=sub, email=email, name=email)
    assert location(done)[1].get("sso") == ["complete"], done.headers["location"]
    headers = await _bearer(browser)
    user = await store.get_user_by_email(email)
    return browser, headers, user["id"]


async def _platform_admin(app, store):
    browser = new_browser(app)
    admin_id = await existing_user(store, "root@elsewhere.org")
    await store.update_user_fields(admin_id, role="admin")
    return browser, await _password_session(browser, "root@elsewhere.org"), admin_id


async def _make_organization(browser, headers, **body: Any) -> dict[str, Any]:
    payload = {"name": "Example University", "provider_ids": ["example-univ"], **body}
    created = await browser.post("/admin/organizations", json=payload, headers=headers)
    assert created.status_code == 201, created.text
    return created.json()


async def _set_role(browser, headers, organization_id: str, user_id: str, role: str = "admin"):
    """Give the role, with the administrator's password, or take it back, with nothing."""
    confirmation = {"password": PASSWORD} if role == "admin" else {}
    response = await browser.put(
        f"/admin/organizations/{organization_id}/members/{user_id}/role",
        json={"role": role, **confirmation},
        headers=headers,
    )
    assert response.status_code == 200, response.text


async def _audit_actions(pool, organization_id: str) -> list[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT action FROM admin_audit_log WHERE organization_id = $1 ORDER BY id",
            organization_id,
        )
    return [row["action"] for row in rows]


async def _organization_with_an_administrator(app, idp, store):
    """Alice administers the organization; Bob is a member. Returns their sessions."""
    root, root_headers, _ = await _platform_admin(app, store)
    await _member(app, idp, store)
    await _member(app, idp, store, email=BOB, sub="subject-2")
    made = await _make_organization(root, root_headers)
    organization_id = made["organization"]["id"]
    # The attach made them members and ended the sessions they had: they sign
    # in again, through the organization's connection.
    alice, alice_headers, alice_id = await _member(app, idp, store)
    bob, bob_headers, bob_id = await _member(app, idp, store, email=BOB, sub="subject-2")
    await _set_role(root, root_headers, organization_id, alice_id)
    return {
        "organization_id": organization_id,
        "root": (root, root_headers),
        "alice": (alice, alice_headers, alice_id),
        "bob": (bob, bob_headers, bob_id),
    }


async def _seed_usage(
    pool, store, user_id: str, *, requests: int, cost: str, at: datetime | None = None
) -> None:
    """Requests of *user_id* at *at*, by default now, with content an organization is never shown."""
    now = at or datetime.now(UTC)
    key = await store.create_key(
        key_hash=secrets.token_hex(16),
        key_prefix=f"sk-{secrets.token_hex(3)}",
        user_id=user_id,
        account_id=user_id,
        name="laptop",
        api_key_encrypted="encrypted-key-material",
    )
    async with pool.acquire() as conn:
        for index in range(requests):
            await conn.execute(
                "INSERT INTO api_logs (request_id, timestamp, model_id, provider, user_id, "
                "key_id, project_id, status_code, prompt_tokens, completion_tokens, "
                "total_tokens, cost_usd, prompt, response, request_payload) "
                "VALUES ($1, $2, $3, 'test', $4, $5, $6, $7, 100, 50, 150, $8, $9, $10, "
                "$11::jsonb)",
                f"org-itest-{secrets.token_hex(6)}",
                now,
                "model-a" if index % 2 == 0 else "model-b",
                user_id,
                key["id"],
                key.get("project_id"),
                200 if index else 500,
                float(cost) / requests,
                SECRET_PROMPT,
                SECRET_RESPONSE,
                f'{{"messages": "{SECRET_PROMPT}"}}',
            )
        await conn.execute(
            "INSERT INTO user_daily_cost (user_id, day, cost_usd, requests, last_request_at) "
            "VALUES ($1, $2, $3, $4, $5)",
            user_id,
            now.date().isoformat(),
            float(cost),
            requests,
            now,
        )


async def _carol(app, idp, store):
    return await _member(app, idp, store, email="carol@example.edu", sub="subject-3")


MODELS = ("model-a", "model-b", "model-c")


def _route(model_id: str) -> SimpleNamespace:
    adapter = SimpleNamespace(config=SimpleNamespace(id=model_id))
    return SimpleNamespace(adapters=[(adapter, 1.0)])


HIDDEN = "model-for-administrators"


@pytest.fixture
def deployment_models(app, monkeypatch):
    """A deployment with three models every account is listed, and one it lists to nobody here."""
    router = SimpleNamespace(
        routes={name: _route(name) for name in (*MODELS, HIDDEN)}, embedding_routes={}
    )
    app.dependency_overrides[get_router] = lambda: router

    async def listed(**context):
        off = context["user_ctx"]["disabled_models"]
        return SimpleNamespace(
            data=[SimpleNamespace(id=name) for name in MODELS if name not in off]
        )

    monkeypatch.setattr(organization, "_build_model_list_async", listed)
    yield router
    app.dependency_overrides.pop(get_router, None)
