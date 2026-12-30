"""The admin join-codes API: what it refuses, who must confirm, what it shows and audits.

Against a mocked store. The SQL is covered in
``tests/integration/serving/storage/test_join_codes_postgres.py`` and the
sign-up in ``tests/integration/serving/servers/routers/test_signup_flow.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.auth.join_codes import hash_join_code
from serving.config import app_config
from serving.servers.deps import AppServices
from serving.servers.routers import admin as admin_router
from tests.fixtures.app_config_store import FakeAppConfigStore, row
from tests.fixtures.console_admin import ADMIN_USER_ID, PASSWORD, sign_in_console_admin

AUTH = {"Authorization": "Bearer test-admin"}
NOW = datetime.now(UTC)


async def test_join_code_routes_follow_live_site_policy(client):
    http, store = client

    def site(enabled: bool):
        body = {
            "schema_version": 1,
            "distribution": {"id": "test"},
            "features": {"join_codes": enabled},
        }
        return row("SITE_CONFIGURATION", json.dumps(body))

    config = FakeAppConfigStore([site(True)])
    await app_config.load(config, bootstrap=False)
    app_config.attach(config)
    assert (await http.get("/admin/join-codes", headers=AUTH)).status_code == 200
    saved = await http.patch(
        "/admin/config",
        headers=AUTH,
        json={"values": {"SITE_CONFIGURATION": site(False).value}, "password": PASSWORD},
    )
    assert saved.status_code == 200, saved.text
    assert config.rows["SITE_CONFIGURATION"].value == site(False).value
    for method, path in (
        ("GET", "/admin/join-codes"),
        ("POST", "/admin/join-codes"),
        ("POST", "/admin/join-codes/code-1/revoke"),
        ("GET", "/admin/join-codes/code-1/accounts"),
    ):
        response = await http.request(method, path, headers=AUTH)
        assert response.status_code == 404, (method, path, response.text)
    store.list_join_codes.assert_awaited_once()
    store.create_join_code.assert_not_awaited()
    store.revoke_join_code.assert_not_awaited()
    store.list_join_code_accounts.assert_not_awaited()
    await config.write([site(True)])
    await app_config.refresh()
    assert (await http.get("/admin/join-codes", headers=AUTH)).status_code == 200


def _row(**fields: Any) -> dict[str, Any]:
    return {
        "id": "code-1",
        "label": "CS 101",
        "tag": "cs101",
        "email_domain": None,
        "max_uses": 40,
        "uses": 0,
        "expires_at": NOW + timedelta(days=7),
        "created_at": NOW,
        "created_by": ADMIN_USER_ID,
        "revoked_at": None,
        "revoked_by": None,
        "status": "live",
        **fields,
    }


@pytest.fixture
async def token_client(monkeypatch):
    """A client holding ``ADMIN_TOKEN``, and the store."""
    store = MagicMock()
    store.get_user_tag = AsyncMock(return_value={"name": "cs101"})
    store.create_join_code = AsyncMock(
        side_effect=lambda **kw: _row(id=kw["code_id"], label=kw["label"], tag=kw["tag"])
    )
    store.list_join_codes = AsyncMock(return_value=[_row()])
    store.revoke_join_code = AsyncMock(return_value=(_row(status="revoked"), True))
    store.list_join_code_accounts = AsyncMock(return_value=[])
    store.log_admin_action = AsyncMock()
    app = FastAPI()
    app.state.services = AppServices(
        router=MagicMock(),
        db_pools=MagicMock(),
        operational_store=store,
        log_store=MagicMock(),
        routing_manager=None,
    )
    app.include_router(admin_router.router)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        http.app = app
        yield http, store


@pytest.fixture
def client(token_client, monkeypatch):
    """The client signed in to the console, confirming by :data:`PASSWORD`."""
    http, store = token_client
    sign_in_console_admin(http.app, store, monkeypatch)
    return token_client


async def _create(http, **fields: Any):
    body = {
        "label": "CS 101",
        "tag": "cs101",
        "max_uses": 40,
        "expires_at": (NOW + timedelta(days=7)).isoformat(),
        "password": PASSWORD,
        **fields,
    }
    return await http.post("/admin/join-codes", headers=AUTH, json=body)


def _audited(store) -> list[str]:
    return [call.kwargs["action"] for call in store.log_admin_action.await_args_list]


async def test_the_code_is_shown_once_and_stored_as_a_hash(client):
    http, store = client
    response = await _create(http, email_domain=" *.Campus.EDU ")

    assert response.status_code == 201, response.text
    code = response.json()["code"]
    stored = store.create_join_code.await_args.kwargs
    assert stored["code_hash"] == hash_join_code(code)
    assert stored["email_domain"] == "*.campus.edu"
    assert stored["created_by"] == ADMIN_USER_ID
    assert _audited(store) == ["join_code.create"]
    # Neither the store, the log nor a later list ever holds the code.
    assert code not in str(store.mock_calls)
    assert "code" not in (await http.get("/admin/join-codes", headers=AUTH)).json()["join_codes"][0]


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"label": "  "}, 422),
        ({"max_uses": 0}, 422),
        ({"max_uses": 1001}, 422),
        ({"expires_at": (NOW - timedelta(minutes=1)).isoformat()}, 422),
        ({"expires_at": (NOW + timedelta(days=400)).isoformat()}, 422),
        ({"expires_at": "2027-01-01T00:00:00"}, 422),
        ({"email_domain": "not a domain"}, 400),
    ],
)
async def test_refuses_a_code_out_of_bounds(client, fields, status):
    http, store = client
    assert (await _create(http, **fields)).status_code == status
    store.create_join_code.assert_not_awaited()


async def test_refuses_a_tag_that_does_not_exist(client):
    http, store = client
    store.get_user_tag.return_value = None
    assert (await _create(http)).status_code == 404
    # Deleted between the check and the write.
    store.get_user_tag.return_value = {"name": "cs101"}
    store.create_join_code.side_effect = None
    store.create_join_code.return_value = None
    assert (await _create(http)).status_code == 404


async def test_making_a_code_needs_the_administrators_password(client):
    http, store = client
    assert (await _create(http, password="wrong")).status_code == 400
    store.create_join_code.assert_not_awaited()


async def test_the_admin_token_revokes_but_cannot_make_a_code(token_client):
    http, store = token_client
    assert (await _create(http)).status_code == 403

    response = await http.post("/admin/join-codes/code-1/revoke", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["status"] == "revoked"
    assert _audited(store)[-1] == "join_code.revoke"


async def test_revoking_again_is_not_audited_and_an_unknown_code_is_404(client):
    http, store = client
    store.revoke_join_code.return_value = (_row(status="revoked"), False)
    assert (await http.post("/admin/join-codes/code-1/revoke", headers=AUTH)).status_code == 200
    assert _audited(store) == []

    store.revoke_join_code.return_value = None
    store.list_join_code_accounts.return_value = None
    assert (await http.post("/admin/join-codes/nope/revoke", headers=AUTH)).status_code == 404
    assert (await http.get("/admin/join-codes/nope/accounts", headers=AUTH)).status_code == 404


async def test_lists_the_accounts_a_code_made(client):
    http, store = client
    account = {
        "user_id": "u-1",
        "redeemed_at": NOW,
        "email": "a@campus.edu",
        "user_name": "A",
        "status": "active",
        "email_verified": False,
    }
    store.list_join_code_accounts.return_value = [account]
    response = await http.get("/admin/join-codes/code-1/accounts", headers=AUTH)
    assert [a["user_id"] for a in response.json()["accounts"]] == ["u-1"]
