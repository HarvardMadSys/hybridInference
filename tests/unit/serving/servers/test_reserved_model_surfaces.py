"""A model reserved for an application, on the surfaces a caller meets it.

The reservation is a reason of the shared access check
(``tests/unit/serving/test_reserved_models.py``). These tests hold the handlers
and the auth dependency to it: only the application's requests are served or
shown the model, and administrators; everyone else is answered as for a model that does not exist,
and a request comes from the application only with its key and its secret.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request, status
from httpx import ASGITransport, AsyncClient
from starlette.datastructures import Headers

from routing.routers import FixedRouter
from serving.reserved_models import (
    ENV_APPLICATION_SECRETS,
    ENV_RESERVED_MODELS,
    KEY_APPLICATION_KEY,
    SECRET_HEADER,
)
from serving.servers import auth as auth_module
from serving.servers.auth import optional_verify_api_key, verify_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import anthropic_messages, completions, models
from serving.storage.base import OperationalStore
from tests.fixtures.completions import DummyAdapter, _mk_cfg
from tests.fixtures.on_behalf import on_behalf_request

AGENT = "agent.example.org"
RESERVED = "reserved-model"
OPEN = "open-model"
KEY = "hyi-agent-key"
SECRET = "s3cret-" + "a" * 32


@pytest.fixture(autouse=True)
def _reserved(monkeypatch):
    monkeypatch.setenv(ENV_RESERVED_MODELS, f"{AGENT}={RESERVED}")
    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{AGENT}={SECRET}")
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")
    monkeypatch.delenv("RAG_API_KEY", raising=False)


def _key_ctx(application: str | None) -> dict:
    ctx = {
        "user_id": "owner-1",
        "role": "pro",
        "authenticated": True,
        "is_admin": False,
        "api_key_id": 21,
    }
    if application is not None:
        ctx[KEY_APPLICATION_KEY] = application
    return ctx


def _app(router_cls, user_ctx: dict | None, mock_db_pools) -> FastAPI:
    router_exec = FixedRouter()
    for model in (RESERVED, OPEN):
        router_exec.register_route(model, [(DummyAdapter(_mk_cfg(model)), 1.0)])

    app = FastAPI()
    app.state.services = AppServices(router=router_exec, db_pools=mock_db_pools)
    install_error_handlers(app)
    app.dependency_overrides[verify_api_key] = lambda: user_ctx
    app.dependency_overrides[optional_verify_api_key] = lambda: user_ctx
    app.include_router(router_cls.router)
    return app


async def _post(app: FastAPI, path: str, body: dict):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(path, json=body)


async def _listed(app: FastAPI) -> list[str]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return [model["id"] for model in (await client.get("/v1/models")).json()["data"]]


_SURFACES = (
    pytest.param(
        completions,
        "/v1/chat/completions",
        lambda model: {"model": model, "messages": [{"role": "user", "content": "Hi"}]},
        id="chat-completions",
    ),
    pytest.param(
        anthropic_messages,
        "/anthropic/v1/messages",
        lambda model: {
            "model": model,
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "Hi"}],
        },
        id="anthropic-messages",
    ),
)


@pytest.mark.parametrize(("module", "path", "body"), _SURFACES)
async def test_the_applications_key_can_call_the_model(module, path, body, mock_db_pools):
    app = _app(module, _key_ctx(AGENT), mock_db_pools)

    for model in (RESERVED, OPEN):
        assert (await _post(app, path, body(model))).status_code != status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("application", [None, "other.example.org"])
@pytest.mark.parametrize(("module", "path", "body"), _SURFACES)
async def test_any_other_key_is_told_the_model_does_not_exist(
    module, path, body, application, mock_db_pools
):
    app = _app(module, _key_ctx(application), mock_db_pools)

    refused = await _post(app, path, body(RESERVED))
    unknown = await _post(app, path, body("no-such-model"))

    assert refused.status_code == status.HTTP_404_NOT_FOUND
    # Indistinguishable from a model that does not exist, apart from the name
    # it quotes back.
    assert refused.json() == json.loads(
        json.dumps(unknown.json()).replace("no-such-model", RESERVED)
    )
    assert (await _post(app, path, body(OPEN))).status_code != status.HTTP_404_NOT_FOUND


async def test_the_model_listing_shows_the_model_to_the_applications_key_only(mock_db_pools):
    assert await _listed(_app(models, _key_ctx(AGENT), mock_db_pools)) == [RESERVED, OPEN]
    for user_ctx in (_key_ctx(None), _key_ctx("other.example.org"), None):
        assert await _listed(_app(models, user_ctx, mock_db_pools)) == [OPEN]


@pytest.mark.parametrize(("module", "path", "body"), _SURFACES)
async def test_an_administrators_own_key_calls_and_lists_the_model(
    module, path, body, mock_db_pools
):
    admin = {**_key_ctx(None), "role": "admin", "is_admin": True}

    response = await _post(_app(module, admin, mock_db_pools), path, body(RESERVED))
    assert response.status_code != status.HTTP_404_NOT_FOUND
    assert await _listed(_app(models, admin, mock_db_pools)) == [RESERVED, OPEN]


# --- where the application comes from ------------------------------------------


def _row(**overrides) -> dict:
    """An auth-context row as the key lookups return it."""
    row = {
        "id": 21,
        "user_id": "owner-1",
        "user_name": "Owner",
        "quota_daily_cost_usd": 100.0,
        "role": "free",
        "email": "owner@example.com",
        "email_verified": True,
        "preferences": {},
        "max_concurrent_requests": None,
        "key_prefix": "hyi-agent-ke",
        "key_name": AGENT,
        "budget_daily_usd": None,
        "budget_monthly_usd": None,
        "allowed_models": None,
        "key_application": AGENT,
        "key_spent_today_usd": 0,
        "key_spent_month_usd": 0,
        "cost_usd": 0.0,
    }
    row.update(overrides)
    return row


def _store(row: dict) -> MagicMock:
    store = MagicMock(spec=OperationalStore)
    store.get_auth_context_with_spend = AsyncMock(return_value=row)
    store.get_auth_context_by_key_hash = AsyncMock(return_value=row)
    store.get_auth_context_lightweight = AsyncMock(return_value=row)
    store.get_user_cost_today = AsyncMock(return_value=0.0)
    store.get_key_spend = AsyncMock(return_value=(0.0, 0.0))
    store.update_key_last_used = AsyncMock()
    # An account no live key answers for records no quota and holds no key rows.
    store.get_account_quota = AsyncMock(return_value=None)
    return store


def _request(secret: str | None) -> MagicMock:
    request = MagicMock(spec=Request)
    request.headers = Headers({} if secret is None else {SECRET_HEADER: secret})
    return request


async def _verify(store, *, secret: str | None = SECRET, x_on_behalf_of: str | None = None) -> dict:
    # A request made on someone's behalf is the docs assistant's, with the
    # gateway's own assertion for it (tests/fixtures/on_behalf.py).
    request = (
        _request(secret)
        if x_on_behalf_of is None
        else on_behalf_request(
            x_on_behalf_of, headers={} if secret is None else {SECRET_HEADER: secret}
        )
    )
    return await verify_api_key(
        request=request,
        authorization=f"Bearer {KEY}",
        x_api_key=None,
        x_on_behalf_of=x_on_behalf_of,
        op_store=store,
    )


async def _listing_context(store, *, secret: str | None = SECRET) -> dict | None:
    return await optional_verify_api_key(
        request=_request(secret),
        authorization=f"Bearer {KEY}",
        x_api_key=None,
        op_store=store,
    )


async def test_the_inference_context_names_the_application_the_request_comes_from():
    assert (await _verify(_store(_row())))[KEY_APPLICATION_KEY] == AGENT


async def test_the_listing_context_names_the_application_the_request_comes_from():
    ctx = await _listing_context(_store(_row()))

    assert ctx is not None and ctx[KEY_APPLICATION_KEY] == AGENT


@pytest.mark.parametrize("secret", [None, "", SECRET[:-1]])
async def test_the_applications_key_without_its_secret_names_no_application(secret):
    """A key copied out of the application is an ordinary key everywhere else."""
    store = _store(_row())

    ctx = await _verify(store, secret=secret)
    listing = await _listing_context(store, secret=secret)

    # Still a working key: only the reserved models are out of reach.
    assert ctx["user_id"] == "owner-1" and KEY_APPLICATION_KEY not in ctx
    assert listing is not None and KEY_APPLICATION_KEY not in listing


async def test_an_ordinary_key_names_no_application_even_with_the_secret():
    store = _store(_row(key_application=None))

    assert KEY_APPLICATION_KEY not in await _verify(store)
    ctx = await _listing_context(store)
    assert ctx is not None and KEY_APPLICATION_KEY not in ctx


async def test_a_request_on_behalf_of_someone_else_names_no_application(monkeypatch):
    """The model is reserved for the key's own requests, not for whoever it names."""
    store = _store(_row())
    store.get_user_by_id = AsyncMock(
        return_value={"id": "end-user-1", "status": "active", "role": "free", "preferences": {}}
    )
    store.get_quota_context_for_user = AsyncMock(return_value=None)
    monkeypatch.setattr(
        auth_module,
        "_impersonation_service_key_hashes",
        lambda: {auth_module.hash_api_key(KEY)},
    )

    ctx = await _verify(store, x_on_behalf_of="end-user-1")

    assert ctx["user_id"] == "end-user-1"
    assert KEY_APPLICATION_KEY not in ctx


async def test_an_internal_model_reserved_for_the_application_serves_its_free_users(
    mock_db_pools,
):
    """Kept for internal accounts everywhere else; offered to every user of the application."""
    router_exec = FixedRouter()
    router_exec.register_route(
        RESERVED, [(DummyAdapter(_mk_cfg(RESERVED)), 1.0)], required_role="internal"
    )
    router_exec.register_route(OPEN, [(DummyAdapter(_mk_cfg(OPEN)), 1.0)])

    def app_for(user_ctx):
        app = FastAPI()
        app.state.services = AppServices(router=router_exec, db_pools=mock_db_pools)
        install_error_handlers(app)
        app.dependency_overrides[verify_api_key] = lambda: user_ctx
        app.dependency_overrides[optional_verify_api_key] = lambda: user_ctx
        app.include_router(completions.router)
        app.include_router(models.router)
        return app

    body = {"model": RESERVED, "messages": [{"role": "user", "content": "Hi"}]}
    free_through_agent = {**_key_ctx(AGENT), "role": "free"}
    served = await _post(app_for(free_through_agent), "/v1/chat/completions", body)
    assert served.status_code != status.HTTP_404_NOT_FOUND
    assert await _listed(app_for(free_through_agent)) == [RESERVED, OPEN]

    # The same free user's own key, and even an internal one's, reach it only that way.
    for user_ctx in ({**_key_ctx(None), "role": "free"}, {**_key_ctx(None), "role": "internal"}):
        refused = await _post(app_for(user_ctx), "/v1/chat/completions", body)
        assert refused.status_code == status.HTTP_404_NOT_FOUND
        assert await _listed(app_for(user_ctx)) == [OPEN]
