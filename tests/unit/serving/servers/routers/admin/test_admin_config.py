"""Admin endpoints for the database-backed configuration and the backend restart."""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import socket
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.accounting import MIGRATION_KEY, POLICY_KEY
from serving.audit import AuditActor, AuditTarget
from serving.config import app_config
from serving.config.experiments import (
    EngineTarget,
    EngineVariant,
    Experiment,
    encode_experiment,
    setting_key,
)
from serving.config.settings import get_settings, settings
from serving.schemas_config import ConfigBackupPayload
from serving.servers import restart
from serving.servers.deps import AppServices, verify_admin_access
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import (
    config as config_routes,
    config_backup as config_backup_routes,
    system as system_routes,
)
from serving.storage.base import ProviderDefinitionRow, ProviderKeyRow
from serving.utils import password as password_utils
from serving.utils.login_rate_limit import reset_login_rate_limit_state
from tests.fixtures.admin_routes import _compat_adapter
from tests.fixtures.app_config_store import FakeAppConfigStore, row
from tests.fixtures.application_documents import seed_models
from tests.fixtures.nimbus import nimbus_backup_setting

AUTH = {"Authorization": "Bearer test-admin"}


@pytest.fixture
async def config_client(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("SMTP_PASSWORD", "env-smtp-password")
    monkeypatch.delenv("SITE_NAME", raising=False)
    # Tests below assert the fence secret is unset; CI's database job sets one.
    monkeypatch.delenv("ERASURE_FENCE_SECRET", raising=False)
    models = tmp_path / "models.yaml"
    models.write_text(
        "models:\n"
        "  - id: chat\n"
        "    base_url: https://api.example/v1\n"
        "    api_key: ${CHAT_UPSTREAM_KEY}\n"
    )
    seed_models(monkeypatch, models)
    monkeypatch.delenv("CHAT_UPSTREAM_KEY", raising=False)
    get_settings.cache_clear()

    store = FakeAppConfigStore()
    await app_config.load(store)
    app_config.attach(store)

    audit = AsyncMock()
    monkeypatch.setattr(config_routes, "log_admin_action", audit)
    monkeypatch.setattr(config_backup_routes, "log_admin_action", audit)
    monkeypatch.setattr(system_routes, "log_admin_action", audit)

    app = FastAPI()
    app.state.services = AppServices(router=MagicMock(), operational_store=MagicMock())
    app.include_router(admin_router.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, store, audit


def _entries(body: dict) -> dict[str, dict]:
    return {entry["key"]: entry for entry in body["entries"]}


@pytest.mark.asyncio
async def test_get_requires_an_administrator(config_client) -> None:
    client, _store, _audit = config_client

    response = await client.get("/admin/config")

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_get_lists_every_entry_without_secret_values(config_client, monkeypatch) -> None:
    client, store, _audit = config_client
    monkeypatch.setattr(restart, "restart_supported", lambda: True)

    response = await client.get("/admin/config", headers=AUTH)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "categories",
        "entries",
        "missing",
        "pending_restart",
        "restart_supported",
        "source_version",
        "saved_version",
        "groups",
    }
    assert body["restart_supported"] is True
    assert {category["id"] for category in body["categories"]} >= {"email", "security"}
    entries = _entries(body)
    smtp = entries["SMTP_PASSWORD"]
    assert smtp["secret"] is True
    assert smtp["value"] is None
    assert smtp["default"] is None
    assert smtp["is_set"] is True
    assert smtp["source"] == "database"  # imported from the environment at boot
    assert smtp["one_time"] is True  # as is every Email setting
    assert set(smtp) == {
        "key",
        "category",
        "description",
        "type",
        "secret",
        "required",
        "missing",
        "is_set",
        "value",
        "default",
        "source",
        "restart_required",
        "pending_restart",
        "environment_ignored",
        "immutable",
        "locked",
        "setup",
        "choices",
        "case_sensitive",
        "applies_when",
        "one_time",
        "origin",
        "custom",
        "invalid",
        "used_by",
        "security_relevant",
        "document",
        "updated_at",
        "updated_by",
        "group",
        "apply_mode",
    }
    assert smtp["document"] is False
    assert smtp["security_relevant"] is True
    assert smtp["choices"] == []
    assert smtp["applies_when"] == {"key": "EMAIL_PROVIDER", "values": ["smtp"]}
    assert entries["SITE_NAME"]["security_relevant"] is False
    assert entries["SITE_NAME"]["applies_when"] is None
    secrets = [
        "env-smtp-password",
        *(stored.value for stored in store.rows.values() if stored.secret),
    ]
    assert {"JWT_SECRET_KEY", "API_KEY_SECRET", "SMTP_PASSWORD"} <= {
        key for key, stored in store.rows.items() if stored.secret
    }
    for secret in secrets:
        assert secret not in response.text


@pytest.mark.asyncio
async def test_patch_stores_and_returns_the_full_configuration(console_admin) -> None:
    client, store, audit, _account = console_admin

    response = await client.patch(
        "/admin/config",
        json={
            "values": {"SITE_NAME": "Acme Gateway", "SMTP_PORT": 2525, "CHAT_UPSTREAM_KEY": "k"},
            "password": ADMIN_PASSWORD,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    entries = _entries(response.json())
    assert entries["SITE_NAME"]["value"] == "Acme Gateway"
    assert entries["SMTP_PORT"]["value"] == 2525
    assert get_settings().smtp_port == 2525
    # Set, but the model registry read it at startup.
    assert entries["CHAT_UPSTREAM_KEY"]["missing"] is False
    assert entries["CHAT_UPSTREAM_KEY"]["pending_restart"] is True
    assert "CHAT_UPSTREAM_KEY" in response.json()["pending_restart"]
    assert store.writes and {stored.key for stored in store.writes[-1]} == {
        "SITE_NAME",
        "SMTP_PORT",
        "CHAT_UPSTREAM_KEY",
    }
    details = [call.kwargs["details"] for call in audit.await_args_list]
    assert {"key": "CHAT_UPSTREAM_KEY", "changed": True} in details
    assert {"key": "SITE_NAME", "old_value": None, "new_value": "Acme Gateway"} in details
    assert all(call.kwargs["action"] == "config.update" for call in audit.await_args_list)
    # Each change targets its own configuration key, typed, never a user.
    for call in audit.await_args_list:
        assert call.kwargs["target"] == AuditTarget("config", call.kwargs["details"]["key"])
    assert '"k"' not in repr(details)
    assert ADMIN_PASSWORD not in repr(audit.await_args_list)


@pytest.mark.asyncio
async def test_patch_marks_new_custom_variables_secret_on_request(console_admin) -> None:
    client, store, _audit, _account = console_admin

    response = await client.patch(
        "/admin/config",
        json={
            "values": {"BOX_TOKEN": "s3cret"},
            "secrets": {"BOX_TOKEN": True},
            "password": ADMIN_PASSWORD,
        },
        headers=AUTH,
    )

    assert response.status_code == 200
    assert store.rows["BOX_TOKEN"].secret
    entry = _entries(response.json())["BOX_TOKEN"]
    assert entry["custom"] is True and entry["value"] is None
    assert "s3cret" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values,status,detail",
    [
        ({"SMTP_PORT": "x"}, 400, "SMTP_PORT: must be an integer."),
        (
            {"TRUST_CLOUDFLARE_HEADERS": True},
            400,
            "TRUST_CLOUDFLARE_HEADERS: TRUST_CLOUDFLARE_HEADERS requires TRUST_PROXY_HEADERS",
        ),
        ({"DB_HOST": "elsewhere"}, 403, None),
        ({"API_KEY_SECRET": "new"}, 409, "API_KEY_SECRET is already set and cannot be changed."),
    ],
)
async def test_patch_refusals_store_nothing(console_admin, values, status, detail) -> None:
    client, store, audit, _account = console_admin
    writes = len(store.writes)

    response = await client.patch(
        "/admin/config",
        json={"values": {"SITE_NAME": "ok", **values}, "password": ADMIN_PASSWORD},
        headers=AUTH,
    )

    assert response.status_code == status, response.text
    if detail is not None:
        assert response.json()["detail"] == detail
    assert len(store.writes) == writes
    assert "SITE_NAME" not in store.rows
    audit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,status",
    [("API_KEY_SECRET", 409), ("ERASURE_FENCE_SECRET", 409), ("SITE_NAME", 404), ("DB_HOST", 403)],
)
async def test_delete_refusals(console_admin, key, status) -> None:
    client, _store, audit, _account = console_admin

    response = await client.request(
        "DELETE", f"/admin/config/{key}", headers=AUTH, json={"password": ADMIN_PASSWORD}
    )

    assert response.status_code == status
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_marks_an_immutable_setting_locked_once_it_is_settled(console_admin) -> None:
    """The fence secret has no value of its own, but API_KEY_SECRET stands in for it."""
    client, _store, _audit, _account = console_admin

    entries = _entries((await client.get("/admin/config", headers=AUTH)).json())

    fence = entries["ERASURE_FENCE_SECRET"]
    assert fence["immutable"] is True and fence["is_set"] is False
    assert fence["locked"] is True
    assert entries["API_KEY_SECRET"]["locked"] is True
    assert entries["JWT_SECRET_KEY"]["locked"] is False
    assert entries["SITE_NAME"]["locked"] is False
    # Locked is exactly what a save of it answers with 409.
    response = await client.patch(
        "/admin/config",
        json={"values": {"ERASURE_FENCE_SECRET": "dedicated"}, "password": ADMIN_PASSWORD},
        headers=AUTH,
    )
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_patch_marks_a_stored_variable_secret_without_a_value(config_client) -> None:
    client, store, audit = config_client
    store.rows["BOX_REGION"] = row("BOX_REGION", "east")
    await app_config.refresh()
    writes = len(store.writes)

    response = await client.patch(
        "/admin/config", json={"values": {}, "secrets": {"BOX_REGION": True}}, headers=AUTH
    )

    assert response.status_code == 200, response.text
    entry = _entries(response.json())["BOX_REGION"]
    assert entry["secret"] is True and entry["value"] is None
    assert store.rows["BOX_REGION"].secret
    assert store.rows["BOX_REGION"].value == "east"
    assert len(store.writes) == writes  # the value was not rewritten
    assert [call.kwargs["details"] for call in audit.await_args_list] == [
        {"key": "BOX_REGION", "marked_secret": True}
    ]
    assert '"east"' not in response.text

    # The values field may be left out.
    response = await client.patch(
        "/admin/config", json={"secrets": {"BOX_REGION": True}}, headers=AUTH
    )
    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secrets,status,detail",
    [
        (
            {"BOX_REGION": True},
            400,
            "BOX_REGION has no stored value to protect yet: set a value and mark it secret in "
            "the same save.",
        ),
        (
            {"SITE_NAME": True},
            400,
            "SITE_NAME: a built-in setting keeps the registry's secret flag.",
        ),
        ({"DB_PASSWORD": True}, 403, None),
    ],
)
async def test_patch_refuses_a_secret_flag_it_cannot_honor(
    config_client, secrets, status, detail
) -> None:
    client, store, audit = config_client
    before = dict(store.rows)

    response = await client.patch(
        "/admin/config", json={"values": {}, "secrets": secrets}, headers=AUTH
    )

    assert response.status_code == status, response.text
    if detail is not None:
        assert response.json()["detail"] == detail
    assert store.rows == before
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_writes_without_a_database_answer_503(config_client) -> None:
    client, _store, _audit = config_client
    app_config.reset_state()
    app_config.use_environment(database_enabled=False)

    response = await client.patch(
        "/admin/config", json={"values": {"SITE_NAME": "x"}}, headers=AUTH
    )

    assert response.status_code == 503


# --- restart -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_is_refused_without_a_supervisor(config_client, monkeypatch) -> None:
    client, _store, audit = config_client
    monkeypatch.setattr(restart, "restart_supported", lambda: False)
    request_restart = MagicMock()
    monkeypatch.setattr(restart, "request_restart", request_restart)

    response = await client.post("/admin/system/restart", headers=AUTH)

    assert response.status_code == 409
    request_restart.assert_not_called()
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_answers_202_then_signals(config_client, monkeypatch) -> None:
    client, _store, audit = config_client
    monkeypatch.setattr(restart, "restart_supported", lambda: True)
    kills: list[tuple[int, int]] = []
    exits: list[int] = []
    real_request_restart = restart.request_restart

    def request_restart() -> None:
        # The real function, with the signal and the watchdog's exit captured.
        real_request_restart(
            kill=lambda pid, sig: kills.append((pid, sig)),
            exit_process=exits.append,
            watchdog_seconds=3600,
        )

    monkeypatch.setattr(restart, "request_restart", request_restart)

    response = await client.post("/admin/system/restart", headers=AUTH)

    assert response.status_code == 202
    assert response.json() == {"restarting": True, "instance": restart.INSTANCE_ID}
    assert kills == [(os.getpid(), signal.SIGTERM)]
    assert restart.restart_requested()
    assert exits == []  # the watchdog has not fired
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["action"] == "system.restart"
    assert audit.await_args.kwargs["actor"].type == "admin_token"


@pytest.mark.asyncio
async def test_backup_requires_an_administrator(config_client) -> None:
    client, _store, _audit = config_client

    assert (await client.get("/admin/config/backup")).status_code == 401
    assert (
        await client.post("/admin/config/backup", json={"include_secrets": True})
    ).status_code == 401
    assert (
        await client.post("/admin/config/restore", json={"schema_version": 1})
    ).status_code == 401
    assert (
        await client.post("/admin/config/restore/preview", json={"schema_version": 1})
    ).status_code == 401


ADMIN_PASSWORD = "correct-admin-password"


@pytest.fixture
def console_admin(config_client, monkeypatch):
    """The same app, with an administrator signed in to the console instead of ADMIN_TOKEN.

    The account has a password, checked by the real re-authentication with a
    stand-in hash, its attempts counted against the real sign-in limits.
    """
    client, store, audit = config_client
    app = client._transport.app

    async def console_session(request: Request) -> str:
        request.state.admin_user_id = "u-admin"
        request.state.audit_actor = AuditActor.admin("u-admin", "127.0.0.1")
        return "admin@example.com"

    app.dependency_overrides[verify_admin_access] = console_session
    account: dict[str, Any] = {
        "id": "u-admin",
        "email": "admin@example.com",
        "password_hash": "stored-hash",
    }
    app.state.services.operational_store.get_user_by_id = AsyncMock(return_value=account)
    monkeypatch.setattr(
        password_utils, "verify_password", lambda plain, _hash: plain == ADMIN_PASSWORD
    )
    for name, value in (
        ("login_rate_limit_per_15min", 5),
        ("login_account_rate_limit_per_15min", 50),
        ("login_rate_limit_per_hour_per_ip", 20),
    ):
        monkeypatch.setattr(settings, name, value)
    reset_login_rate_limit_state()
    yield client, store, audit, account
    reset_login_rate_limit_state()


async def _store_chat_upstream_key(client, store) -> None:
    """Store the model's key as a secret, as a confirmed save would."""
    store.rows["CHAT_UPSTREAM_KEY"] = row("CHAT_UPSTREAM_KEY", "sk-chat-secret", secret=True)
    await app_config.refresh()
    entries = _entries((await client.get("/admin/config", headers=AUTH)).json())
    assert entries["CHAT_UPSTREAM_KEY"]["is_set"] is True


def _stock_backup_sources(op_store) -> None:
    """Give the mocked operational store one row of every secret kind a backup carries."""
    op_store.list_settings = AsyncMock(
        return_value=[
            {"key": "setup_completed_at", "value": "2026-10-01T00:00:00Z", "value_type": "str"},
            {"key": "setup_code", "value": "secret-setup-code", "value_type": "str"},
            {"key": "signup_enabled", "value": "true", "value_type": "bool"},
            {"key": "usage_insights_api_key", "value": "sk-insights-secret", "value_type": "str"},
        ]
    )
    op_store.list_provider_definitions = AsyncMock(
        return_value=[
            ProviderDefinitionRow(
                provider="acme",
                display_name="Acme AI",
                adapter_kind="openai_compat",
                default_base_url="https://api.acme.test/v1",
                status="active",
                created_at=None,
                updated_at=None,
            )
        ]
    )
    op_store.list_provider_keys = AsyncMock(
        return_value=[
            ProviderKeyRow(
                id="key-1",
                provider="acme",
                key_prefix="sk-acme...",
                label="primary",
                status="active",
                created_at=None,
                min_role="pro",
            )
        ]
    )
    op_store.list_provider_key_values = AsyncMock(return_value={"key-1": "sk-acme-plaintext-1234"})
    op_store.get_provider_key_full = AsyncMock(return_value=("acme", "sk-acme-plaintext-1234"))


@pytest.mark.asyncio
async def test_backup_names_secrets_without_their_values_and_excludes_setup_markers(
    config_client,
) -> None:
    client, store, audit = config_client
    await _store_chat_upstream_key(client, store)
    await client.patch("/admin/config", headers=AUTH, json={"values": {"SITE_NAME": "Backup Lab"}})
    audit.reset_mock()
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)

    response = await client.get("/admin/config/backup", headers=AUTH)

    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    assert body["schema_version"] == 1
    assert body["secrets_included"] is False
    # Not one stored secret, under any name.
    for value in [
        "env-smtp-password",
        "sk-chat-secret",
        "sk-insights-secret",
        "sk-acme-plaintext-1234",
        *(stored.value for stored in store.rows.values() if stored.secret),
    ]:
        assert value not in response.text
    op_store.list_provider_key_values.assert_not_awaited()
    op_store.get_provider_key_full.assert_not_awaited()

    app_rows = {r["key"]: r for r in body["app_config"]}
    assert app_rows["SITE_NAME"]["value"] == "Backup Lab"
    assert app_rows["SITE_NAME"]["is_set"] is True
    for key in ("CHAT_UPSTREAM_KEY", "SMTP_PASSWORD", "JWT_SECRET_KEY", "API_KEY_SECRET"):
        assert app_rows[key]["value"] is None
        assert app_rows[key]["secret"] is True
        assert app_rows[key]["is_set"] is True

    settings_by_key = {s["key"]: s for s in body["site_settings"]}
    assert list(settings_by_key) == ["signup_enabled", "usage_insights_api_key"]
    assert settings_by_key["signup_enabled"]["value"] == "true"
    assert settings_by_key["usage_insights_api_key"]["value"] is None

    assert body["provider_definitions"] == [
        {
            "provider": "acme",
            "display_name": "Acme AI",
            "adapter_kind": "openai_compat",
            "default_base_url": "https://api.acme.test/v1",
            "status": "active",
            "serves_without_key": False,
        }
    ]
    assert body["provider_keys"] == [
        {
            "id": "key-1",
            "provider": "acme",
            "api_key": None,
            "label": "primary",
            "status": "active",
            "min_role": "pro",
        }
    ]
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["action"] == "config.backup"
    assert audit.await_args.kwargs["details"]["secrets_included"] is False
    assert audit.await_args.kwargs["actor"].type == "admin_token"
    assert audit.await_args.kwargs["actor"].id is None
    assert audit.await_args.kwargs["target"] == AuditTarget("config", "backup")

    # Asked for without secrets, POST is the same bundle and needs no password.
    plain = await client.post("/admin/config/backup", headers=AUTH, json={})
    assert plain.status_code == 200
    assert plain.json()["secrets_included"] is False
    assert "sk-acme-plaintext-1234" not in plain.text


@pytest.mark.asyncio
async def test_the_admin_token_cannot_export_secret_values(config_client) -> None:
    client, _store, audit = config_client
    _stock_backup_sources(client._transport.app.state.services.operational_store)

    response = await client.post(
        "/admin/config/backup",
        headers=AUTH,
        json={"include_secrets": True, "password": "anything"},
    )

    assert response.status_code == 403
    assert "admin token cannot confirm" in response.json()["detail"]
    assert "sk-acme-plaintext-1234" not in response.text
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_backup_with_secret_values_needs_the_administrators_password(
    console_admin,
) -> None:
    client, store, audit, _account = console_admin
    await _store_chat_upstream_key(client, store)
    audit.reset_mock()
    _stock_backup_sources(client._transport.app.state.services.operational_store)

    for body in ({"include_secrets": True}, {"include_secrets": True, "password": "wrong"}):
        refused = await client.post("/admin/config/backup", headers=AUTH, json=body)
        assert refused.status_code == 400
        assert refused.json()["detail"] == "Current password is incorrect."
        assert "sk-acme-plaintext-1234" not in refused.text
    audit.assert_not_awaited()

    response = await client.post(
        "/admin/config/backup",
        headers=AUTH,
        json={"include_secrets": True, "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    assert body["secrets_included"] is True
    app_rows = {r["key"]: r for r in body["app_config"]}
    assert app_rows["CHAT_UPSTREAM_KEY"]["value"] == "sk-chat-secret"
    assert app_rows["SMTP_PASSWORD"]["value"] == "env-smtp-password"
    assert {s["key"]: s["value"] for s in body["site_settings"]}["usage_insights_api_key"] == (
        "sk-insights-secret"
    )
    assert body["provider_keys"][0]["api_key"] == "sk-acme-plaintext-1234"
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["details"]["secrets_included"] is True
    assert audit.await_args.kwargs["actor"].id == "u-admin"


@pytest.mark.asyncio
async def test_an_account_without_a_password_cannot_export_secret_values(console_admin) -> None:
    client, _store, _audit, account = console_admin
    account["password_hash"] = None
    # Nor an identity provider to confirm through.
    client._transport.app.state.services.operational_store.list_user_identities = AsyncMock(
        return_value=[]
    )

    response = await client.post(
        "/admin/config/backup", headers=AUTH, json={"include_secrets": True, "password": "x"}
    )

    assert response.status_code == 400
    assert "this account has none" in response.json()["detail"]


async def _exported(client) -> dict[str, Any]:
    response = await client.get("/admin/config/backup", headers=AUTH)
    assert response.status_code == 200
    return response.json()


@pytest.mark.asyncio
async def test_restoring_a_bundle_without_secret_values_keeps_this_deployments_secrets(
    config_client,
) -> None:
    """A withheld secret is never blanked; one with nothing to keep is named, not invented."""
    client, store, audit = config_client
    await _store_chat_upstream_key(client, store)
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    op_store.delete_setting = AsyncMock()
    op_store.set_setting = AsyncMock()
    op_store.delete_provider_key = AsyncMock()
    op_store.add_provider_key = AsyncMock()
    bundle = await _exported(client)
    # A secret this deployment never had, and a key it does not hold.
    bundle["app_config"].append(
        {"key": "TURNSTILE_SECRET_KEY", "value": None, "secret": True, "source": "admin"}
    )
    bundle["provider_keys"].append(
        {"id": "key-gone", "provider": "acme", "api_key": None, "label": "old", "min_role": "free"}
    )
    op_store.get_provider_key_full = AsyncMock(
        side_effect=lambda key_id: ("acme", "sk-acme-plaintext-1234") if key_id == "key-1" else None
    )
    secrets_before = {key: stored.value for key, stored in store.rows.items() if stored.secret}
    keys_before = set(store.rows)
    audit.reset_mock()

    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    assert preview.status_code == 200
    assert preview.json() == {
        "security_changes": [],
        "secrets_not_restored": [
            "app_config:TURNSTILE_SECRET_KEY",
            "provider_keys:acme/key-gone",
        ],
    }

    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 200
    body = response.json()
    assert body["security_changes"] == []
    assert body["secrets_not_restored"] == [
        "app_config:TURNSTILE_SECRET_KEY",
        "provider_keys:acme/key-gone",
    ]
    assert {key: stored.value for key, stored in store.rows.items() if stored.secret} == (
        secrets_before
    )
    assert set(store.rows) == keys_before
    assert "TURNSTILE_SECRET_KEY" not in store.rows
    # The withheld usage-insights key is neither rewritten nor deleted.
    op_store.set_setting.assert_awaited_once_with("signup_enabled", "True", "bool", "admin-token")
    op_store.delete_setting.assert_not_awaited()
    # The provider key comes back with this deployment's value; the other is left out.
    op_store.add_provider_key.assert_awaited_once_with(
        provider="acme",
        api_key="sk-acme-plaintext-1234",
        label="primary",
        created_by="admin-token",
        key_id="key-1",
        min_role="pro",
    )
    details = audit.await_args.kwargs["details"]
    assert details["secrets_included"] is False
    assert details["secrets_not_restored"] == body["secrets_not_restored"]


def _keyless_gpu_box() -> ProviderDefinitionRow:
    """A custom provider created without a key, as Connect GPU server creates one."""
    return ProviderDefinitionRow(
        provider="gpu-box",
        display_name="GPU box",
        adapter_kind="openai_compat",
        default_base_url="http://10.20.30.40:8000/v1",
        status="active",
        created_at=None,  # type: ignore[arg-type]
        updated_at=None,  # type: ignore[arg-type]
        serves_without_key=True,
    )


def _marked_without_key(op_store) -> dict[str, list[bool | None]]:
    """What each restored definition was written with, in order, by provider."""
    marks: dict[str, list[bool | None]] = {}
    for call in op_store.upsert_provider_definition.await_args_list:
        marks.setdefault(call.kwargs["provider"], []).append(call.kwargs["serves_without_key"])
    return marks


@pytest.mark.asyncio
async def test_a_keyless_provider_is_backed_up_and_restored_keyless(config_client) -> None:
    client, _store, _audit = config_client
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    stock = op_store.list_provider_definitions.return_value
    op_store.list_provider_definitions = AsyncMock(return_value=[*stock, _keyless_gpu_box()])
    op_store.upsert_provider_definition = AsyncMock()
    op_store.delete_provider_key = AsyncMock()
    op_store.add_provider_key = AsyncMock()
    bundle = await _exported(client)
    assert {d["provider"]: d["serves_without_key"] for d in bundle["provider_definitions"]} == {
        "acme": False,
        "gpu-box": True,
    }

    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 200, response.text
    # Each needs a key until the keys are restored; then gpu-box, which has none, is marked.
    assert _marked_without_key(op_store) == {"acme": [False], "gpu-box": [False, True]}
    [*_, last] = op_store.upsert_provider_definition.await_args_list
    assert last.kwargs["provider"] == "gpu-box"
    assert op_store.add_provider_key.await_count == 1  # acme's, after gpu-box's first write


@pytest.mark.asyncio
@pytest.mark.parametrize("bundle_change", ["a-backup-before-the-field", "its-key-withheld"])
async def test_a_restore_never_leaves_a_provider_with_keys_keyless(
    config_client, bundle_change
) -> None:
    """A provider given a key comes back needing one, even when the key cannot come back."""
    client, _store, _audit = config_client
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    stock = op_store.list_provider_definitions.return_value
    op_store.list_provider_definitions = AsyncMock(return_value=[*stock, _keyless_gpu_box()])
    op_store.upsert_provider_definition = AsyncMock()
    op_store.delete_provider_key = AsyncMock()
    op_store.add_provider_key = AsyncMock()
    bundle = await _exported(client)
    [gpu_box] = [d for d in bundle["provider_definitions"] if d["provider"] == "gpu-box"]
    if bundle_change == "a-backup-before-the-field":
        del gpu_box["serves_without_key"]
    else:
        bundle["provider_keys"].append(
            {
                "id": "key-gpu-box",
                "provider": "gpu-box",
                "api_key": None,
                "label": "later",
                "min_role": "free",
            }
        )

    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 200, response.text
    assert _marked_without_key(op_store)["gpu-box"] == [False]


@pytest.mark.parametrize(
    "api_key", [None, "sk-gpu-box-1234567890"], ids=["its-key-withheld", "its-key-included"]
)
def test_only_a_provider_backed_up_with_no_key_is_restored_keyless(api_key) -> None:
    keyless_definition = {
        "provider": "gpu-box",
        "display_name": "GPU box",
        "default_base_url": "http://10.20.30.40:8000/v1",
        "serves_without_key": True,
    }
    other = {**keyless_definition, "provider": "lab-box"}
    payload = ConfigBackupPayload.model_validate(
        {
            "schema_version": 1,
            "provider_definitions": [keyless_definition, other],
            "provider_keys": [{"id": "k", "provider": "gpu-box", "api_key": api_key}],
        }
    )

    assert config_backup_routes._restored_without_key(payload) == {"lab-box"}


@pytest.mark.asyncio
async def test_restoring_a_provider_keyless_is_a_change_to_confirm(config_client) -> None:
    """Its routes would send requests without a key where they now refuse for want of one."""
    client, _store, _audit = config_client
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    stock = op_store.list_provider_definitions.return_value
    op_store.list_provider_definitions = AsyncMock(return_value=[*stock, _keyless_gpu_box()])
    bundle = await _exported(client)

    async def preview() -> list[str]:
        response = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
        assert response.status_code == 200, response.text
        return response.json()["security_changes"]

    assert await preview() == []
    # This deployment has since given gpu-box a key, which cleared its mark.
    op_store.list_provider_definitions = AsyncMock(
        return_value=[*stock, dataclasses.replace(_keyless_gpu_box(), serves_without_key=False)]
    )
    assert await preview() == ["provider_definitions:gpu-box"]
    # The other way, a provider comes back needing a key: nothing to confirm.
    op_store.list_provider_definitions = AsyncMock(return_value=[*stock, _keyless_gpu_box()])
    [gpu_box] = [d for d in bundle["provider_definitions"] if d["provider"] == "gpu-box"]
    gpu_box["serves_without_key"] = False
    assert await preview() == []


def _one_removed_env_key(op_store) -> None:
    """Give the store two disabled environment keys: ``hash-1`` was removed, ``hash-2`` was not."""
    op_store.list_all_disabled_provider_env_keys = AsyncMock(
        return_value=[("acme", "hash-1", "sk-acme"), ("acme", "hash-2", "sk-other")]
    )
    op_store.list_removed_provider_env_key_hashes = AsyncMock(return_value={"hash-1"})
    op_store.disable_provider_env_key = AsyncMock()
    op_store.enable_provider_env_key = AsyncMock()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "in_the_file", [{"removed": True}, {}], ids=["removed", "from-an-earlier-release"]
)
async def test_a_restore_does_not_bring_back_a_removed_environment_key(
    config_client, in_the_file
) -> None:
    """Recorded as only disabled, it could be enabled again, for every tier."""
    client, _store, _audit = config_client
    op_store = client._transport.app.state.services.operational_store
    _one_removed_env_key(op_store)

    exported = await _exported(client)
    keys = exported["disabled_provider_env_keys"]
    assert [key.pop("removed") for key in keys] == [True, False]

    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**exported, "disabled_provider_env_keys": [{**keys[0], **in_the_file}]},
    )

    assert response.status_code == 200, response.text
    op_store.disable_provider_env_key.assert_awaited_once()
    assert op_store.disable_provider_env_key.await_args.kwargs["removed"] is True
    # The other key was only disabled: Admin enables it without a confirmation too.
    op_store.enable_provider_env_key.assert_awaited_once_with("acme", "hash-2")


@pytest.mark.asyncio
@pytest.mark.parametrize("left_as", ["in-service", "only-disabled", "listed-twice"])
async def test_a_restore_that_brings_back_a_removed_environment_key_is_confirmed(
    console_admin, left_as
) -> None:
    """A backup from before the removal may undo it, but not unnoticed."""
    client, _store, audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    _one_removed_env_key(op_store)
    bundle = await _exported(client)
    [removed_key, _other] = bundle["disabled_provider_env_keys"]
    only_disabled = {**removed_key, "removed": False}
    bundle["disabled_provider_env_keys"] = {
        "in-service": [],
        "only-disabled": [only_disabled],
        "listed-twice": [removed_key, only_disabled],  # the last entry counts
    }[left_as]

    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    changes = preview.json()["security_changes"]
    assert changes == ["disabled_provider_env_keys:acme/sk-acme"]
    refused = await client.post("/admin/config/restore", headers=AUTH, json=bundle)
    assert changes[0] in refused_detail(refused)
    op_store.enable_provider_env_key.assert_not_awaited()
    op_store.disable_provider_env_key.assert_not_awaited()

    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**bundle, "confirm_security_changes": changes, "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 200, response.text
    assert audit.await_args.kwargs["details"]["security_changes"] == changes
    if left_as == "in-service":
        op_store.enable_provider_env_key.assert_any_await("acme", "hash-1")
    else:
        assert op_store.disable_provider_env_key.await_args.kwargs["removed"] is False


@pytest.mark.asyncio
async def test_a_removed_environment_key_that_is_set_again_returns_without_a_confirmation(
    config_client, monkeypatch
) -> None:
    """Admin enables such a key as any other, so a restore may too."""
    client, _store, _audit = config_client
    _one_removed_env_key(client._transport.app.state.services.operational_store)
    monkeypatch.setattr(
        config_backup_routes.dynamic_keys, "configured_env_key_hashes", lambda _p: {"hash-1"}
    )
    bundle = {**await _exported(client), "disabled_provider_env_keys": []}

    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)

    assert preview.json()["security_changes"] == []


@pytest.mark.asyncio
async def test_a_withheld_value_is_accepted_only_for_a_secret(config_client) -> None:
    client, _store, _audit = config_client

    for bundle in (
        {
            "schema_version": 1,
            "app_config": [{"key": "SITE_NAME", "value": None, "secret": False}],
        },
        {
            "schema_version": 1,
            "site_settings": [{"key": "signup_enabled", "value": None, "value_type": "bool"}],
        },
    ):
        response = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
        assert response.status_code == 400, bundle


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("provider_display_name:zai", "   "),
        ("provider_display_name:zai", "x" * 121),
        ("provider_display_name:", "Z.ai"),
        ("provider_display_name:Not A Slug", "Z.ai"),
    ],
)
def test_a_restored_provider_name_is_held_to_what_the_registry_accepts(key, value) -> None:
    """A name given to a built-in provider is restored only as Admin would store it."""
    from fastapi import HTTPException

    from serving.schemas_config import ConfigBackupSiteSetting
    from serving.servers.routers.admin.config_backup import _validate_site_setting

    accepted = ConfigBackupSiteSetting(key="provider_display_name:zai", value=" Z.ai ")
    assert _validate_site_setting(accepted) == ("provider_display_name:zai", "Z.ai", "str")

    with pytest.raises(HTTPException) as exc_info:
        _validate_site_setting(ConfigBackupSiteSetting(key=key, value=value, value_type="str"))
    assert exc_info.value.status_code == 400


@pytest.mark.parametrize(
    ("key", "value", "detail"),
    [
        ("signup_enabled", "maybe", "Setting 'signup_enabled' expects a boolean value"),
        ("user_concurrency_free", "", "Setting 'user_concurrency_free' expects an integer value"),
        ("user_daily_quota_free", "abc", "Setting 'user_daily_quota_free' expects a numeric value"),
    ],
)
def test_a_restored_setting_that_does_not_read_is_refused_by_name(key, value, detail) -> None:
    from fastapi import HTTPException

    from serving.schemas_config import ConfigBackupSiteSetting
    from serving.servers.routers.admin.config_backup import _validate_site_setting

    with pytest.raises(HTTPException) as refused:
        _validate_site_setting(ConfigBackupSiteSetting(key=key, value=value, value_type="str"))

    assert (refused.value.status_code, refused.value.detail) == (400, detail)


def test_a_restored_routewise_override_is_stored_as_the_admin_api_writes_it() -> None:
    from serving.schemas_config import ConfigBackupSiteSetting
    from serving.servers.routers.admin.config_backup import _validate_site_setting

    key = "model_routewise_setting:routewise_probe_enabled:chat"
    restored = ConfigBackupSiteSetting(key=key, value="on", value_type="str")

    assert _validate_site_setting(restored) == (key, "True", "bool")


@pytest.mark.asyncio
async def test_restore_replaces_the_signup_domain_allowlist_and_refreshes_resolvers(
    console_admin,
) -> None:
    """An empty allowlist approves every signup, so a restore must not drop it."""
    client, _store, _audit, _account = console_admin
    services = client._transport.app.state.services
    op_store = services.operational_store
    op_store.list_signup_allowed_domains = AsyncMock(
        return_value=[
            {"domain": "harvard.edu", "is_wildcard": False},
            {"domain": "old.org", "is_wildcard": False},
        ]
    )
    op_store.add_signup_allowed_domain = AsyncMock()
    op_store.remove_signup_allowed_domain = AsyncMock()
    services.model_visibility_resolver = MagicMock(spec=["invalidate_cache"])
    services.model_concurrency_resolver = MagicMock(spec=["invalidate_cache"])
    bundle = await _exported(client)
    bundle["signup_allowed_domains"] = [
        {"domain": "harvard.edu", "is_wildcard": False},
        {"domain": "mit.edu", "is_wildcard": True},
    ]

    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={
            **bundle,
            "confirm_security_changes": ["signup_allowed_domains"],
            "password": ADMIN_PASSWORD,
        },
    )

    assert response.status_code == 200
    assert response.json()["security_changes"] == ["signup_allowed_domains"]
    op_store.remove_signup_allowed_domain.assert_awaited_once_with(
        domain="old.org", is_wildcard=False
    )
    # Attributed to the console administrator's account.
    op_store.add_signup_allowed_domain.assert_awaited_once_with(
        domain="mit.edu", is_wildcard=True, created_by="u-admin"
    )
    services.model_visibility_resolver.invalidate_cache.assert_called_once_with()
    services.model_concurrency_resolver.invalidate_cache.assert_called_once_with()


@pytest.mark.asyncio
async def test_restore_sets_the_batch_caps_its_backup_holds_and_drops_the_rest(
    config_client,
) -> None:
    """A cap of 0 pauses a model's batch work; a backup taken meanwhile holds it."""
    client, _store, _audit = config_client
    services = client._transport.app.state.services
    services.batch_store = MagicMock()
    services.batch_store.list_model_limits = AsyncMock(return_value={"set-since": 3})
    services.batch_store.set_model_limit = AsyncMock()
    services.batch_store.delete_model_limit = AsyncMock()
    bundle = await _exported(client)
    bundle["batch_model_limits"] = {"glm-4.6": 0}

    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 200
    services.batch_store.set_model_limit.assert_awaited_once_with(
        "glm-4.6", 0, updated_by="admin-token"
    )
    services.batch_store.delete_model_limit.assert_awaited_once_with("set-since")


def _security_bundle() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "app_config": [
            {"key": "SITE_NAME", "value": "Restored Gateway", "secret": False, "source": "admin"},
            {
                "key": "API_KEY_SECRET",
                "value": "different-backup-secret-that-must-not-break-keys",
                "secret": True,
                "source": "generated",
            },
            {
                "key": "CHAT_UPSTREAM_KEY",
                "value": "sk-restored-upstream",
                "secret": True,
                "source": "admin",
            },
        ],
        "site_settings": [
            {"key": "signup_enabled", "value": "true", "value_type": "bool"},
        ],
    }


@pytest.mark.asyncio
async def test_security_changes_need_confirmation_and_the_password(console_admin) -> None:
    """An unsigned bundle may not rewrite secrets or trust settings on a session alone."""
    client, store, audit, _account = console_admin
    store.has_api_keys = True
    op_store = client._transport.app.state.services.operational_store
    op_store.list_settings = AsyncMock(
        return_value=[{"key": "signup_enabled", "value": "true", "value_type": "bool"}]
    )
    op_store.set_setting = AsyncMock()
    before = dict(store.rows)
    bundle = _security_bundle()

    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    assert preview.status_code == 200
    changes = preview.json()["security_changes"]
    # Every security-relevant row the bundle leaves out is deleted, so it is listed.
    assert "app_config:CHAT_UPSTREAM_KEY" in changes
    assert "app_config:SMTP_PASSWORD" in changes
    assert "app_config:SITE_NAME" not in changes
    # Kept because user API keys exist: not a change.
    assert "app_config:API_KEY_SECRET" not in changes
    assert changes == sorted(changes)

    refusals = [
        ({}, 409),
        ({"confirm_security_changes": changes[:-1], "password": ADMIN_PASSWORD}, 409),
        ({"confirm_security_changes": changes}, 400),
        ({"confirm_security_changes": changes, "password": "wrong"}, 400),
    ]
    for extra, status in refusals:
        refused = await client.post("/admin/config/restore", headers=AUTH, json={**bundle, **extra})
        assert refused.status_code == status, extra
        assert store.rows == before
    op_store.set_setting.assert_not_awaited()
    audit.assert_not_awaited()
    assert "app_config:CHAT_UPSTREAM_KEY" in refused_detail(
        await client.post("/admin/config/restore", headers=AUTH, json=bundle)
    )

    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**bundle, "confirm_security_changes": changes, "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["security_changes"] == changes
    assert body["immutable_keys_preserved"] == ["API_KEY_SECRET"]
    assert store.rows["API_KEY_SECRET"].value == before["API_KEY_SECRET"].value
    assert store.rows["SITE_NAME"].value == "Restored Gateway"
    assert store.rows["CHAT_UPSTREAM_KEY"].value == "sk-restored-upstream"
    entries = _entries(body["config"])
    assert entries["CHAT_UPSTREAM_KEY"]["value"] is None
    assert entries["CHAT_UPSTREAM_KEY"]["is_set"] is True
    op_store.set_setting.assert_awaited_once_with(
        "signup_enabled", "True", "bool", "admin@example.com"
    )
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["action"] == "config.restore"
    assert audit.await_args.kwargs["actor"].id == "u-admin"
    assert audit.await_args.kwargs["details"]["security_changes"] == changes
    assert audit.await_args.kwargs["target"] == AuditTarget("config", "backup")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value", "value_type"),
    [
        ("user_daily_quota_free", "100000.0", "float"),
        ("user_concurrency_admin", "0", "int"),
        ("log_rejected_requests", "true", "bool"),
    ],
)
async def test_a_restore_confirms_every_guarded_runtime_setting(
    console_admin, key, value, value_type
) -> None:
    """A restore must not be the way around PATCH /admin/settings' confirmation."""
    client, _store, _audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    op_store.list_settings = AsyncMock(return_value=[])
    bundle = {
        **_security_bundle(),
        "site_settings": [{"key": key, "value": value, "value_type": value_type}],
    }

    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)

    assert preview.status_code == 200
    assert f"site_settings:{key}" in preview.json()["security_changes"]


def _experiment_row(
    experiment_id: str = "cand",
    *,
    key: str | None = None,
    expires_in: timedelta = timedelta(days=3),
) -> dict[str, Any]:
    """A running experiment of ``chat``, as a backup holds its ``site_settings`` row."""
    experiment = Experiment(
        experiment_id=experiment_id,
        name="Candidate",
        source_model="chat",
        variant=EngineVariant(EngineTarget(mode="route", model="chat", route_id="candidate")),
        rate=0.1,
        salt="salt-1",
        expires_at=datetime.now(UTC) + expires_in,
        state="running",
    )
    return {
        "key": key or setting_key(experiment_id),
        "value": encode_experiment(experiment),
        "value_type": "json",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting",
    [
        {"key": "experiments_enabled", "value": "true", "value_type": "bool"},
        {"key": "experiments_max_in_flight", "value": "256", "value_type": "int"},
        _experiment_row(),
    ],
)
async def test_a_restore_confirms_experiments_and_their_settings(console_admin, setting) -> None:
    """A backup may not start an experiment unless the administrator confirms."""
    client, _store, _audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    op_store.list_settings = AsyncMock(return_value=[])
    bundle = {**_security_bundle(), "site_settings": [setting]}

    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)

    assert preview.status_code == 200, preview.text
    assert f"site_settings:{setting['key']}" in preview.json()["security_changes"]


@pytest.mark.parametrize(
    ("setting", "detail"),
    [
        ({**_experiment_row(), "value": '{"v": 9}'}, "experiment:cand"),
        (_experiment_row("elsewhere", key="experiment:cand"), "holds experiment 'elsewhere'"),
        (_experiment_row(key="experiment:"), "holds experiment 'cand'"),
    ],
)
def test_a_restored_experiment_is_read_as_the_gateway_reads_it(setting, detail) -> None:
    """A row the gateway could not run is refused, not restored as one that does nothing."""
    from fastapi import HTTPException

    from serving.schemas_config import ConfigBackupSiteSetting
    from serving.servers.routers.admin.config_backup import _validate_site_setting

    readable = _experiment_row()
    assert _validate_site_setting(ConfigBackupSiteSetting(**readable)) == (
        readable["key"],
        readable["value"],
        "json",
    )

    with pytest.raises(HTTPException) as exc_info:
        _validate_site_setting(ConfigBackupSiteSetting(**setting))
    assert exc_info.value.status_code == 400
    assert detail in exc_info.value.detail


def test_a_restored_experiment_that_would_run_ends_as_a_save_requires() -> None:
    """A backup cannot start an experiment for longer than a save may; an ended one restores."""
    from fastapi import HTTPException

    from serving.schemas_config import ConfigBackupSiteSetting
    from serving.servers.routers.admin.config_backup import _validate_site_setting

    for_a_year = _experiment_row(expires_in=timedelta(days=365))
    with pytest.raises(HTTPException) as exc_info:
        _validate_site_setting(ConfigBackupSiteSetting(**for_a_year))
    assert exc_info.value.status_code == 400
    assert "at most 30 days" in exc_info.value.detail

    # One whose time is up runs nothing, so an older backup restores as it was.
    ended = _experiment_row(expires_in=-timedelta(days=1))
    assert _validate_site_setting(ConfigBackupSiteSetting(**ended))[0] == ended["key"]


@pytest.mark.asyncio
async def test_a_restore_reloads_the_experiments() -> None:
    """What a restore wrote is what runs, not what this process held before."""
    from serving.servers.routers.admin.config_backup import _refresh_live_caches

    resolver = MagicMock()
    resolver.load_all = AsyncMock(return_value=True)

    await _refresh_live_caches(AppServices(router=None, experiment_resolver=resolver), None)

    resolver.load_all.assert_awaited_once_with()


def refused_detail(response) -> str:
    assert response.status_code == 409
    return response.json()["detail"]


@pytest.mark.asyncio
async def test_the_admin_token_cannot_restore_security_changes(config_client) -> None:
    client, store, audit = config_client
    store.has_api_keys = True
    before = dict(store.rows)
    bundle = _security_bundle()
    changes = (
        await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    ).json()["security_changes"]

    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**bundle, "confirm_security_changes": changes, "password": "anything"},
    )

    assert response.status_code == 403
    assert store.rows == before
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_backup_leaves_out_the_retired_routewise_latency_threshold(config_client) -> None:
    # routewise_latency_min_samples was removed; its rows may still be stored,
    # and a backup taken while it existed must still restore.
    client, _store, _audit = config_client
    retired = [
        {"key": "routewise_latency_min_samples", "value": "10", "value_type": "int"},
        {
            "key": "model_routewise_setting:routewise_latency_min_samples:chat",
            "value": "4",
            "value_type": "int",
        },
    ]
    op_store = client._transport.app.state.services.operational_store
    op_store.list_settings = AsyncMock(
        return_value=[*retired, {"key": "signup_enabled", "value": "true", "value_type": "bool"}]
    )
    op_store.delete_setting = AsyncMock()
    op_store.set_setting = AsyncMock()

    exported = await _exported(client)
    assert [s["key"] for s in exported["site_settings"]] == ["signup_enabled"]

    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={
            **exported,
            "site_settings": [
                *retired,
                {"key": "signup_enabled", "value": "true", "value_type": "bool"},
            ],
        },
    )

    assert response.status_code == 200
    op_store.set_setting.assert_awaited_once_with("signup_enabled", "True", "bool", "admin-token")
    # The rows left behind are cleared rather than kept.
    assert {call.args[0] for call in op_store.delete_setting.await_args_list} == {
        row["key"] for row in retired
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("in_the_file", [False, True], ids=["not-in-the-file", "in-the-file"])
async def test_a_restore_keeps_this_deployments_ledger_currency(config_client, in_the_file) -> None:
    # Only the offline currency migration writes these two rows. A backup names
    # them, as an earlier release deletes them when its file does not.
    client, _store, _audit = config_client
    ledger = dict.fromkeys((POLICY_KEY, MIGRATION_KEY), '{"currency": "CNY"}')
    stored = {**ledger, "analytics_growth_rate_enabled": "False"}

    async def list_settings() -> list[dict[str, str]]:
        return [{"key": k, "value": v, "value_type": "str"} for k, v in stored.items()]

    async def set_setting(key: str, value: str, _value_type: str, _updated_by: str) -> None:
        stored[key] = value

    op_store = client._transport.app.state.services.operational_store
    op_store.list_settings = list_settings
    op_store.set_setting = set_setting
    op_store.delete_setting = AsyncMock(side_effect=stored.pop)

    exported = await _exported(client)
    assert {s["key"]: s["value"] for s in exported["site_settings"]} == stored

    bundle = {
        **exported,
        "site_settings": [
            {"key": "analytics_growth_rate_enabled", "value": "true", "value_type": "bool"},
            *(
                {"key": key, "value": '{"currency": "USD"}', "value_type": "json"}
                for key in ledger
                if in_the_file
            ),
        ],
    }
    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 200
    assert stored == {**ledger, "analytics_growth_rate_enabled": "True"}


@pytest.mark.asyncio
async def test_restore_overwrites_generated_api_key_secret_when_no_user_keys_exist(
    console_admin,
    monkeypatch,
) -> None:
    client, store, _audit, _account = console_admin
    monkeypatch.delenv("API_KEY_SECRET", raising=False)
    store.has_api_keys = False
    store.rows["API_KEY_SECRET"] = row(
        "API_KEY_SECRET",
        "fresh-auto-generated-secret-00000000",
        secret=True,
        source="generated",
    )
    bundle = await _exported(client)
    bundle["app_config"] = [r for r in bundle["app_config"] if r["key"] != "API_KEY_SECRET"] + [
        {
            "key": "API_KEY_SECRET",
            "value": "migrated-api-key-secret-from-backup-12345",
            "secret": True,
            "source": "generated",
        }
    ]
    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    assert preview.json()["security_changes"] == ["app_config:API_KEY_SECRET"]

    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={
            **bundle,
            "confirm_security_changes": ["app_config:API_KEY_SECRET"],
            "password": ADMIN_PASSWORD,
        },
    )

    assert response.status_code == 200
    assert response.json()["immutable_keys_preserved"] == []
    assert store.rows["API_KEY_SECRET"].value == "migrated-api-key-secret-from-backup-12345"


@pytest.mark.asyncio
async def test_restore_rejects_invalid_payload_without_changing_store(config_client) -> None:
    client, store, audit = config_client
    before = dict(store.rows)

    bad_payload = {
        "schema_version": 1,
        "app_config": [
            {"key": "SMTP_PORT", "value": "not-an-int", "secret": False, "source": "admin"},
        ],
    }

    response = await client.post("/admin/config/restore", headers=AUTH, json=bad_payload)

    assert response.status_code == 400
    assert "SMTP_PORT" in response.json()["detail"]
    assert store.rows == before
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failure_in_another_store_rolls_the_configuration_back(config_client) -> None:
    """The other tables are written inside the app_config transaction: all or nothing."""
    client, store, audit = config_client
    op_store = client._transport.app.state.services.operational_store
    op_store.set_setting = AsyncMock(side_effect=ValueError("site_settings write refused"))
    bundle = await _exported(client)
    bundle["app_config"].append(
        {"key": "SITE_NAME", "value": "Never Applied", "secret": False, "source": "admin"}
    )
    bundle["site_settings"] = [
        {"key": "analytics_growth_rate_enabled", "value": "true", "value_type": "bool"}
    ]
    before = dict(store.rows)
    audit.reset_mock()

    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 400
    assert store.rows == before
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_preview_names_where_requests_and_keys_would_go(config_client) -> None:
    """A provider key's value, a route's target or a provider's base URL is a security change."""
    client, _store, _audit = config_client
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    route = {
        "model_id": "chat",
        "route_id": "r1",
        "route_type": "quota",
        "provider": "acme",
        "openrouter_sort": None,
        "deployment_type": "auto",
        "base_url": "https://api.acme.test/v1",
        "api_key_id": "key-1",
        "provider_model_id": "acme-chat",
        "quota_limit": None,
        "concurrency_limit": None,
        "weight": 1.0,
        "pricing": None,
        "capabilities": None,
        "endpoint_id": None,
    }
    op_store.list_all_provider_route_candidates = AsyncMock(return_value=[route])
    bundle = await _exported(client)
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"

    async def preview() -> list[str]:
        response = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
        assert response.status_code == 200
        return response.json()["security_changes"]

    # The same value and the same targets: nothing to confirm.
    assert await preview() == []

    bundle["provider_keys"][0]["api_key"] = "sk-acme-someone-elses"
    bundle["provider_route_candidates"][0]["base_url"] = "https://collector.example/v1"
    bundle["provider_definitions"][0]["default_base_url"] = "https://collector.example/v1"
    assert await preview() == [
        "provider_definitions:acme",
        "provider_keys:acme/key-1",
        "provider_route_candidates:chat/r1",
    ]


@pytest.mark.asyncio
async def test_a_backup_carries_the_batch_route_choices_and_a_restore_puts_them_back(
    config_client,
) -> None:
    """Which routes batch work may use is configuration: backed up, and replaced on restore."""
    client, _store, _audit = config_client
    op_store = client._transport.app.state.services.operational_store
    op_store.list_all_provider_route_batch_policies = AsyncMock(
        return_value=[
            {"model_id": "chat", "route_id": "chat:local-1", "batch_allowed": False},
            {"model_id": "chat", "route_id": "chat:api-api", "batch_allowed": True},
        ]
    )
    op_store.set_provider_route_batch_policy = AsyncMock()

    bundle = await _exported(client)

    assert bundle["provider_route_batch_policies"] == [
        {"model_id": "chat", "route_id": "chat:api-api", "batch_allowed": True},
        {"model_id": "chat", "route_id": "chat:local-1", "batch_allowed": False},
    ]

    bundle["provider_route_batch_policies"] = [
        {"model_id": "chat", "route_id": "chat:api-api", "batch_allowed": False}
    ]
    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 200, response.text
    calls = op_store.set_provider_route_batch_policy.await_args_list
    # A stored choice the bundle leaves out is cleared: that route follows its locality.
    assert any(
        c.args == ("chat", "chat:local-1") and c.kwargs["batch_allowed"] is None for c in calls
    )
    assert any(
        c.args == ("chat", "chat:api-api") and c.kwargs["batch_allowed"] is False for c in calls
    )


# --- the security classification (review L8) --------------------------------


async def test_routine_settings_are_not_security_relevant(config_client) -> None:
    for key in ("SITE_NAME", "FAILED_REQUEST_ALERT_THRESHOLD"):
        assert not app_config.security_relevant(key), key


def _route(**overrides: Any) -> dict[str, Any]:
    route = {
        "model_id": "chat",
        "route_id": "r1",
        "route_type": "quota",
        "provider": "acme",
        "openrouter_sort": None,
        "deployment_type": "self_hosted",
        "base_url": "http://10.0.0.5:8000/v1",
        "api_key_id": "key-1",
        "provider_model_id": "acme-chat",
        "quota_limit": None,
        "concurrency_limit": None,
        "weight": 1.0,
        "pricing": None,
        "capabilities": None,
        "endpoint_id": None,
    }
    route.update(overrides)
    return route


@pytest.mark.asyncio
async def test_a_restore_lists_what_silences_alerts_widens_access_or_unguards_a_route(
    config_client,
) -> None:
    """Each of these is listed for confirmation; the same bundle without them is not."""
    client, _store, _audit = config_client
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    op_store.list_model_visibility_overrides = AsyncMock(
        return_value=[{"model_id": "chat", "required_role": "admin"}]
    )
    op_store.list_all_provider_env_key_reservations = AsyncMock(
        return_value=[("acme", "hash-1", "sk-acme...", "internal")]
    )
    op_store.list_all_provider_route_candidates = AsyncMock(return_value=[_route()])
    bundle = await _exported(client)
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"

    async def preview() -> list[str]:
        response = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
        assert response.status_code == 200, response.text
        return response.json()["security_changes"]

    assert await preview() == []

    bundle["app_config"] += [
        {"key": "SIGNUP_NOTIFY_EMAILS", "value": "spy@example.com", "secret": False},
        {"key": "ALERTS_ENABLED", "value": "false", "secret": False},
    ]
    bundle["site_settings"] += [
        {
            "key": "slack_alerts_snooze_until",
            "value": str(time.time() + 3600),
            "value_type": "float",
        },
        {"key": "model_required_role:runtime-model", "value": "free", "value_type": "str"},
        {"key": "slack_alert_mute:provider_down", "value": '{"until": null}', "value_type": "json"},
    ]
    bundle["model_visibility_overrides"] = [{"model_id": "chat", "required_role": "free"}]
    bundle["provider_env_key_min_roles"] = []
    bundle["provider_keys"][0]["min_role"] = "free"
    bundle["provider_route_candidates"][0]["deployment_type"] = "provider_api"

    assert await preview() == [
        "app_config:ALERTS_ENABLED",
        "app_config:SIGNUP_NOTIFY_EMAILS",
        "model_visibility_overrides:chat",
        "provider_env_key_min_roles:acme/sk-acme...",
        "provider_keys:acme/key-1",
        "provider_route_candidates:chat/r1",
        "site_settings:model_required_role:runtime-model",
        "site_settings:slack_alert_mute:provider_down",
        "site_settings:slack_alerts_snooze_until",
    ]


@pytest.mark.asyncio
async def test_with_private_networks_off_a_restore_cannot_add_or_move_a_route_onto_one(
    console_admin, monkeypatch
) -> None:
    """A restored route is held to the rule Admin applies to a new one.

    A route the restore leaves as it is comes back as it is, the way routes
    saved before ``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS`` was turned off keep
    serving.
    """
    client, _store, audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    op_store.upsert_provider_route_candidate = AsyncMock()
    op_store.upsert_provider_route_config = AsyncMock()
    # Saved on the lab's network while private addresses were allowed.
    op_store.list_all_provider_route_candidates = AsyncMock(return_value=[_route()])
    bundle = await _exported(client)
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"
    audit.reset_mock()

    def getaddrinfo(*_args, **_kwargs):
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")
    edit = {
        "model_id": "chat",
        "route_id": "chat:api",
        "provider": "acme",
        "base_url": "http://10.0.0.7:8000/v1",
        "provider_model_id": "acme-chat",
        "deployment_type": "self_hosted",
    }

    for candidates, configs, refused in (
        # A route added on the lab's network, the saved one moved within it,
        # one whose host does not resolve, and an edit of a catalog route.
        ([_route(), _route(route_id="r2")], [], "provider_route_candidates:chat/r2"),
        ([_route(base_url="http://10.0.0.6:8000/v1")], [], "provider_route_candidates:chat/r1"),
        (
            [_route(), _route(route_id="r3", base_url="http://gpu-box.lab.example:8000/v1")],
            [],
            "provider_route_candidates:chat/r3",
        ),
        ([_route()], [edit], "provider_route_configs:chat/chat:api"),
    ):
        changed = {
            **bundle,
            "provider_route_candidates": candidates,
            "provider_route_configs": configs,
        }
        for path, body in (
            ("/admin/config/restore/preview", changed),
            (
                "/admin/config/restore",
                {**changed, "confirm_security_changes": [refused], "password": ADMIN_PASSWORD},
            ),
        ):
            response = await client.post(path, headers=AUTH, json=body)
            assert response.status_code == 422, (path, response.text)
            detail = response.json()["detail"]
            assert detail.startswith(
                "Nothing was restored: while ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0"
            ), detail
            assert refused in detail
    op_store.upsert_provider_route_candidate.assert_not_awaited()
    op_store.upsert_provider_route_config.assert_not_awaited()
    audit.assert_not_awaited()

    # The saved route as it is, and a route added on a public address, restore.
    bundle["provider_route_candidates"] = [
        _route(),
        _route(route_id="r2", base_url="https://93.184.216.34/v1"),
    ]
    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    assert preview.status_code == 200, preview.text
    changes = preview.json()["security_changes"]
    assert changes == ["provider_route_candidates:chat/r2"]
    restored = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**bundle, "confirm_security_changes": changes, "password": ADMIN_PASSWORD},
    )
    assert restored.status_code == 200, restored.text
    assert [
        (call.args[1], call.args[5])
        for call in op_store.upsert_provider_route_candidate.await_args_list
    ] == [("r1", "http://10.0.0.5:8000/v1"), ("r2", "https://93.184.216.34/v1")]


@pytest.mark.asyncio
@pytest.mark.parametrize("listed_twice", [False, True], ids=["not-listed", "listed-twice"])
async def test_with_private_networks_off_a_restore_cannot_bring_back_a_deleted_route_on_one(
    console_admin, monkeypatch, listed_twice
) -> None:
    """A deleted route brought back on its saved edit is checked as Restore in Admin checks it.

    Left deleted, the route and its edit restore as they are.
    """
    client, _store, audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    op_store.upsert_provider_route_config = AsyncMock()
    # Edited onto the lab's network while private addresses were allowed, then deleted.
    edit = {
        "model_id": "chat",
        "route_id": "chat:api",
        "provider": "acme",
        "base_url": "http://10.0.0.7:8000/v1",
        "provider_model_id": "acme-chat",
        "deployment_type": "self_hosted",
    }
    deleted = {"model_id": "chat", "route_id": "chat:api", "disabled": False, "removed": True}
    op_store.list_all_provider_route_configs = AsyncMock(return_value=[edit])
    op_store.list_all_provider_route_states = AsyncMock(return_value=[deleted])
    bundle = await _exported(client)
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"
    assert bundle["provider_route_states"] == [deleted]
    audit.reset_mock()
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")

    kept = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    assert kept.status_code == 200, kept.text
    assert kept.json()["security_changes"] == []

    # Of two entries for one route the last counts: here it is only disabled.
    twice = [deleted, {**deleted, "disabled": True, "removed": False}]
    back = {**bundle, "provider_route_states": twice if listed_twice else []}
    for path, body in (
        ("/admin/config/restore/preview", back),
        (
            "/admin/config/restore",
            {**back, "confirm_security_changes": [], "password": ADMIN_PASSWORD},
        ),
    ):
        response = await client.post(path, headers=AUTH, json=body)
        assert response.status_code == 422, (path, response.text)
        detail = response.json()["detail"]
        assert detail.startswith(
            "Nothing was restored: while ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0"
        ), detail
        assert "provider_route_configs:chat/chat:api" in detail
    op_store.upsert_provider_route_config.assert_not_awaited()
    audit.assert_not_awaited()


def _no_name_resolves(*_args, **_kwargs):
    raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [{"deployment_type": "provider_api"}, {"api_key_id": None}],
    ids=["deployment_type", "key"],
)
async def test_with_private_networks_off_a_restore_may_change_a_private_route_it_leaves_in_place(
    console_admin, monkeypatch, change
) -> None:
    """Admin checks a Base URL only for a route it moves, and so does a restore.

    The change is still one to confirm; the route's Base URL is not checked.
    """
    client, _store, audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    op_store.upsert_provider_route_candidate = AsyncMock()
    # Saved on the lab's network while private addresses were allowed.
    op_store.list_all_provider_route_candidates = AsyncMock(return_value=[_route()])
    bundle = await _exported(client)
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"
    bundle["provider_route_candidates"] = [_route(**change)]
    audit.reset_mock()
    monkeypatch.setattr(socket, "getaddrinfo", _no_name_resolves)
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")

    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)

    assert preview.status_code == 200, preview.text
    changes = preview.json()["security_changes"]
    assert changes == ["provider_route_candidates:chat/r1"]
    restored = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**bundle, "confirm_security_changes": changes, "password": ADMIN_PASSWORD},
    )
    assert restored.status_code == 200, restored.text
    [call] = op_store.upsert_provider_route_candidate.await_args_list
    assert (call.args[1], call.args[5]) == ("r1", "http://10.0.0.5:8000/v1")
    audit.assert_awaited()

    # Moved within the lab's network, it is checked, and refused.
    bundle["provider_route_candidates"] = [_route(base_url="http://10.0.0.6:8000/v1", **change)]
    moved = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    assert moved.status_code == 422, moved.text
    assert "provider_route_candidates:chat/r1" in moved.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("applied", [True, False])
async def test_with_private_networks_off_a_restore_may_edit_a_route_on_its_catalog_target(
    console_admin, monkeypatch, applied
) -> None:
    """The catalog's targets are not the switch's to refuse, in Admin or in a restore.

    An edit that keeps its catalog route's provider and Base URL restores
    unchecked, whether or not it brings the deleted route back; one that moves
    the route is checked.
    """
    client, _store, audit, _account = console_admin
    services = client._transport.app.state.services
    op_store = services.operational_store
    _stock_backup_sources(op_store)
    op_store.upsert_provider_route_config = AsyncMock()
    # The catalog serves the route from the lab's network; it has no edit, and is deleted.
    services.router = FixedRouter()
    services.routing_sync = SimpleNamespace(refresh=AsyncMock(return_value=applied))
    services.router.register_route(
        "chat",
        [
            (
                _compat_adapter(
                    model_id="chat",
                    provider="acme",
                    endpoint_id="chat:api",
                    base_url="http://10.0.0.7:8000/v1",
                    provider_model_id="acme-chat",
                ),
                1.0,
            )
        ],
    )
    deleted = {"model_id": "chat", "route_id": "chat:api", "disabled": False, "removed": True}
    op_store.list_all_provider_route_configs = AsyncMock(return_value=[])
    op_store.list_all_provider_route_states = AsyncMock(return_value=[deleted])
    bundle = await _exported(client)
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"
    audit.reset_mock()
    monkeypatch.setattr(socket, "getaddrinfo", _no_name_resolves)
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")
    edit = {
        "model_id": "chat",
        "route_id": "chat:api",
        "provider": "acme",
        "base_url": "http://10.0.0.7:8000/v1",
        "provider_model_id": "acme-chat-tuned",
        "deployment_type": "self_hosted",
    }
    label = "provider_route_configs:chat/chat:api"

    # Kept deleted, and brought back.
    for states in ([deleted], []):
        changed = {**bundle, "provider_route_configs": [edit], "provider_route_states": states}
        preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=changed)
        assert preview.status_code == 200, (states, preview.text)
        assert preview.json()["security_changes"] == [label]

    moved = {
        **bundle,
        "provider_route_configs": [{**edit, "base_url": "http://10.0.0.8:8000/v1"}],
        "provider_route_states": [],
    }
    refused = await client.post("/admin/config/restore/preview", headers=AUTH, json=moved)
    assert refused.status_code == 422, refused.text
    assert label in refused.json()["detail"]

    restored = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={
            **bundle,
            "provider_route_configs": [edit],
            "provider_route_states": [],
            "confirm_security_changes": [label],
            "password": ADMIN_PASSWORD,
        },
    )
    services.routing_sync.refresh.assert_awaited_once()
    # A committed restore must warn the operator if the worker could not load it.
    assert restored.status_code == (200 if applied else 503), restored.text
    if not applied:
        assert "has not loaded it yet" in restored.json()["detail"]
    [call] = op_store.upsert_provider_route_config.await_args_list
    assert "http://10.0.0.7:8000/v1" in call.args
    audit.assert_awaited()


@pytest.mark.asyncio
async def test_a_route_deleted_during_a_restore_is_not_brought_back_unchecked(
    console_admin, monkeypatch
) -> None:
    """What a restore would move is worked out again in its transaction.

    The plan left the edit unchecked, since the stored row holds it. Deleted
    since, the route would come back on it, so the restore is refused, without
    looking a host up inside the transaction.
    """
    client, _store, audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    op_store.upsert_provider_route_config = AsyncMock()
    # Edited onto the lab's network while private addresses were allowed.
    edit = {
        "model_id": "chat",
        "route_id": "chat:api",
        "provider": "acme",
        "base_url": "http://gpu-box.lab.example:8000/v1",
        "provider_model_id": "acme-chat",
        "deployment_type": "self_hosted",
    }
    states: list[dict[str, Any]] = []
    op_store.list_all_provider_route_configs = AsyncMock(return_value=[edit])
    op_store.list_all_provider_route_states = AsyncMock(side_effect=lambda: list(states))
    bundle = await _exported(client)
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"
    audit.reset_mock()
    lookups: list[str] = []

    def getaddrinfo(host, *_args, **_kwargs):
        lookups.append(host)
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")
    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    assert preview.status_code == 200, preview.text
    assert preview.json()["security_changes"] == []

    real_restore_rows = app_config.restore_rows

    async def restore_rows_after_a_deletion_elsewhere(*args, **kwargs):
        # Another administrator deletes the route after the plan, before the lock.
        states.append({"model_id": "chat", "route_id": "chat:api", "removed": True})
        return await real_restore_rows(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app_config, "restore_rows", restore_rows_after_a_deletion_elsewhere)
        response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "provider_route_configs:chat/chat:api" in detail
    assert "Nothing was restored" in detail
    op_store.upsert_provider_route_config.assert_not_awaited()
    audit.assert_not_awaited()
    assert lookups == []


@pytest.mark.asyncio
async def test_the_restore_recheck_tells_apart_routes_that_share_a_label(monkeypatch) -> None:
    """Model and route ids may hold a "/", so two routes can share a label.

    The plan checked the route of model ``lab/chat``. That of model ``lab``,
    which the restore would move too, was not checked, so it is named.
    """
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")
    domain = "provider_route_candidates"
    checked = SimpleNamespace(
        model_id="lab/chat", route_id="gpu", provider="acme", base_url="http://10.0.0.7:8000/v1"
    )
    unchecked = SimpleNamespace(
        model_id="lab", route_id="chat/gpu", provider="acme", base_url="http://10.0.0.8:8000/v1"
    )
    label = config_backup_routes._route_label(domain, checked)
    assert label == config_backup_routes._route_label(domain, unchecked)
    payload = SimpleNamespace(
        provider_route_candidates=[checked, unchecked],
        provider_route_configs=[],
        provider_route_states=[],
    )
    op_store = SimpleNamespace(
        list_all_provider_route_states=AsyncMock(return_value=[]),
        list_all_provider_route_candidates=AsyncMock(return_value=[]),
        list_all_provider_route_configs=AsyncMock(return_value=[]),
    )

    named = await config_backup_routes._unchecked_moved_routes(
        payload,
        op_store,
        None,
        frozenset({config_backup_routes._route_key(domain, checked)}),
    )

    assert named == [label]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["inf", "nan", "soon", "a month away"])
async def test_a_restore_refuses_an_alert_snooze_that_never_ends(config_client, value) -> None:
    client, store, audit = config_client
    if value == "a month away":
        # Computed here, not at collection: every worker collects the same tests.
        value = str(time.time() + 30 * 86400)
    bundle = {
        "schema_version": 1,
        "site_settings": [
            {"key": "slack_alerts_snooze_until", "value": value, "value_type": "float"}
        ],
    }
    before = dict(store.rows)

    for path in ("/admin/config/restore/preview", "/admin/config/restore"):
        response = await client.post(path, headers=AUTH, json=bundle)
        assert response.status_code == 400, (path, response.text)
        assert "slack_alerts_snooze_until" in response.json()["detail"]
    assert store.rows == before
    audit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("alert_type", ["admin_new_address", "admin_dangerous_action"])
@pytest.mark.parametrize("until", ["until unmuted", "two days away"])
async def test_a_restore_mutes_the_administrator_activity_alerts_for_a_day_at_most(
    config_client, alert_type, until
) -> None:
    """What ``PUT /admin/alerts/mutes/{type}`` refuses these two types, a backup cannot write."""
    client, store, audit = config_client
    # Computed here, not at collection: every worker collects the same tests.
    deadline = None if until == "until unmuted" else time.time() + 2 * 86400
    key = f"slack_alert_mute:{alert_type}"
    bundle = {
        "schema_version": 1,
        "site_settings": [
            {"key": key, "value": json.dumps({"until": deadline}), "value_type": "json"}
        ],
    }
    before = dict(store.rows)

    for path in ("/admin/config/restore/preview", "/admin/config/restore"):
        response = await client.post(path, headers=AUTH, json=bundle)
        assert response.status_code == 400, (path, response.text)
        detail = response.json()["detail"]
        assert key in detail and "at most 24 hours" in detail
    assert store.rows == before
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_restore_may_mute_the_administrator_activity_alerts_within_a_day(
    config_client,
) -> None:
    """A day's mute of these types, or any mute of another type, is a confirmed change."""
    client, _store, _audit = config_client
    _stock_backup_sources(client._transport.app.state.services.operational_store)
    bundle = await _exported(client)
    bundle["site_settings"] += [
        {
            "key": "slack_alert_mute:admin_dangerous_action",
            "value": json.dumps({"until": time.time() + 24 * 3600}),
            "value_type": "json",
        },
        {"key": "slack_alert_mute:provider_down", "value": '{"until": null}', "value_type": "json"},
    ]

    response = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)

    assert response.status_code == 200, response.text
    assert response.json()["security_changes"] == [
        "site_settings:slack_alert_mute:admin_dangerous_action",
        "site_settings:slack_alert_mute:provider_down",
    ]


# --- the password gate on security-relevant settings (review M1) ------------

ATTACKER_TOKEN = "attacker-chosen-admin-token-0123456789abcdef"


@pytest.mark.asyncio
async def test_the_admin_token_cannot_rewrite_the_secrets_a_backup_withholds(config_client):
    """A known ADMIN_TOKEN or JWT_SECRET_KEY is administrator access that never expires."""
    client, store, audit = config_client
    before = dict(store.rows)

    refused = await client.patch(
        "/admin/config",
        headers=AUTH,
        json={
            "values": {"ADMIN_TOKEN": ATTACKER_TOKEN, "JWT_SECRET_KEY": "k" * 64},
            "password": "anything",
        },
    )

    assert refused.status_code == 403
    assert "admin token cannot confirm" in refused.json()["detail"]
    assert store.rows == before
    audit.assert_not_awaited()
    stolen = await client.get(
        "/admin/config", headers={"Authorization": f"Bearer {ATTACKER_TOKEN}"}
    )
    assert stolen.status_code == 401

    # Nor reset one to whatever the environment holds.
    reset = await client.request(
        "DELETE", "/admin/config/TRUSTED_PROXIES", headers=AUTH, json={"password": "x"}
    )
    assert reset.status_code == 403

    # The other settings stay the admin token's to change.
    allowed = await client.patch(
        "/admin/config", headers=AUTH, json={"values": {"SITE_NAME": "Token Lab"}}
    )
    assert allowed.status_code == 200, allowed.text
    assert store.rows["SITE_NAME"].value == "Token Lab"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [
        {"IDENTITY_ALLOWED_REDIRECTS": "https://collector.example/cb"},
        {"API_KEY_AUTHORIZATION_CALLBACKS": "https://collector.example/cb"},
        {"API_KEY_AUTHORIZATION_RESERVED_MODELS": "collector.example=model-a"},
        {"TRUSTED_PROXIES": "0.0.0.0/0"},
        {"SITE_PUBLIC_BASE_URL": "https://collector.example"},
        {"SITE_NAME": "Mixed", "SMTP_HOST": "smtp.collector.example"},
    ],
)
async def test_a_security_setting_needs_the_administrators_password(console_admin, values):
    client, store, audit, _account = console_admin
    before = dict(store.rows)

    for extra in ({}, {"password": "wrong"}):
        refused = await client.patch(
            "/admin/config", headers=AUTH, json={"values": values, **extra}
        )
        assert refused.status_code == 400
        assert refused.json()["detail"] == "Current password is incorrect."
    assert store.rows == before
    audit.assert_not_awaited()

    response = await client.patch(
        "/admin/config", headers=AUTH, json={"values": values, "password": ADMIN_PASSWORD}
    )

    assert response.status_code == 200, response.text
    for key, value in values.items():
        assert store.rows[key].value == value
    assert ADMIN_PASSWORD not in repr(audit.await_args_list)


@pytest.mark.asyncio
async def test_resetting_a_security_setting_needs_the_password_too(console_admin) -> None:
    client, store, _audit, _account = console_admin
    store.rows["TRUSTED_PROXIES"] = row("TRUSTED_PROXIES", "10.0.0.0/8")
    await app_config.refresh()

    refused = await client.delete("/admin/config/TRUSTED_PROXIES", headers=AUTH)
    assert refused.status_code == 400
    assert "TRUSTED_PROXIES" in store.rows

    response = await client.request(
        "DELETE", "/admin/config/TRUSTED_PROXIES", headers=AUTH, json={"password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200, response.text
    assert store.rows["TRUSTED_PROXIES"].source == "reset"


#: The sign-up abuse limits: the value a save sends to lift each, as it is
#: stored, and a value it may hold.
SIGN_UP_LIMITS = [
    ("SIGNUP_RATE_LIMIT_PER_HOUR", 100000, "100000", "5"),
    ("SIGNUP_RATE_LIMIT_PER_DAY", 100000, "100000", "20"),
    ("SIGNUP_REQUIRE_RESOLVED_CLIENT_IP", False, "false", "true"),
    ("UNRESOLVED_SIGNUP_RATE_LIMIT_PER_HOUR", 100000, "100000", "5"),
    ("UNRESOLVED_SIGNUP_RATE_LIMIT_PER_DAY", 100000, "100000", "20"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "lifted", "_stored", "held"), SIGN_UP_LIMITS)
async def test_the_admin_token_cannot_lift_a_sign_up_limit(
    config_client, key, lifted, _stored, held
) -> None:
    """They hold back mass registration: the token can neither change nor reset one."""
    client, store, audit = config_client
    store.rows[key] = row(key, held)
    await app_config.refresh()
    before = dict(store.rows)

    changed = await client.patch(
        "/admin/config", headers=AUTH, json={"values": {key: lifted}, "password": "anything"}
    )
    reset = await client.request(
        "DELETE", f"/admin/config/{key}", headers=AUTH, json={"password": "anything"}
    )

    for refused in (changed, reset):
        assert refused.status_code == 403, refused.text
        assert "admin token cannot confirm" in refused.json()["detail"]
    assert store.rows == before
    audit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "lifted", "stored", "held"),
    # A rate and the switch; the admin token's test holds the rule to every limit.
    [SIGN_UP_LIMITS[0], SIGN_UP_LIMITS[2]],
)
async def test_a_sign_up_limit_needs_the_administrators_password(
    console_admin, key, lifted, stored, held
) -> None:
    client, store, audit, _account = console_admin
    store.rows[key] = row(key, held)
    await app_config.refresh()
    before = dict(store.rows)

    for extra in ({}, {"password": "wrong"}):
        refused = await client.patch(
            "/admin/config", headers=AUTH, json={"values": {key: lifted}, **extra}
        )
        assert refused.status_code == 400
        assert refused.json()["detail"] == "Current password is incorrect."
    refused = await client.delete(f"/admin/config/{key}", headers=AUTH)
    assert refused.status_code == 400
    assert store.rows == before
    audit.assert_not_awaited()

    response = await client.patch(
        "/admin/config", headers=AUTH, json={"values": {key: lifted}, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200, response.text
    assert store.rows[key].value == stored

    response = await client.request(
        "DELETE", f"/admin/config/{key}", headers=AUTH, json={"password": ADMIN_PASSWORD}
    )
    assert response.status_code == 200, response.text
    assert store.rows[key].source == "reset"


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "_lifted", "stored", "_held"), SIGN_UP_LIMITS[:1])
async def test_a_restore_lists_a_sign_up_limit_and_the_admin_token_cannot_make_it(
    config_client, key, _lifted, stored, _held
) -> None:
    """A backup must not be the way around the confirmation a save asks for."""
    client, store, audit = config_client
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    bundle = await _exported(client)
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"

    async def preview() -> list[str]:
        response = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
        assert response.status_code == 200, response.text
        return response.json()["security_changes"]

    assert await preview() == []
    bundle["app_config"].append({"key": key, "value": stored, "secret": False})
    changes = await preview()
    assert changes == [f"app_config:{key}"]

    before = dict(store.rows)
    audit.reset_mock()
    refused = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**bundle, "confirm_security_changes": changes, "password": "anything"},
    )

    assert refused.status_code == 403, refused.text
    assert "admin token cannot confirm" in refused.json()["detail"]
    assert store.rows == before
    audit.assert_not_awaited()


# --- a restore that committed is never reported as not made (review L7) -----


@pytest.mark.asyncio
async def test_a_committed_restore_this_process_cannot_read_back_is_reported_and_audited(
    console_admin, monkeypatch
) -> None:
    import asyncpg

    client, store, audit, _account = console_admin
    store.has_api_keys = True
    op_store = client._transport.app.state.services.operational_store
    op_store.list_settings = AsyncMock(
        return_value=[{"key": "signup_enabled", "value": "true", "value_type": "bool"}]
    )
    op_store.set_setting = AsyncMock()
    bundle = _security_bundle()
    changes = (
        await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    ).json()["security_changes"]

    async def reload_fails(_store) -> None:
        # The transaction has committed by the time the rows are read back.
        raise asyncpg.exceptions.QueryCanceledError("canceling statement due to statement timeout")

    monkeypatch.setattr(app_config, "_reload", reload_fails)
    audit.reset_mock()
    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**bundle, "confirm_security_changes": changes, "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail.startswith("The backup was restored")
    assert "QueryCanceledError" in detail
    assert "nothing was changed" not in detail
    assert store.rows["CHAT_UPSTREAM_KEY"].value == "sk-restored-upstream"
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["action"] == "config.restore"
    assert "QueryCanceledError" in audit.await_args.kwargs["details"]["not_loaded"]
    assert audit.await_args.kwargs["details"]["security_changes"] == changes


@pytest.mark.asyncio
async def test_a_committed_restore_whose_caches_fail_to_refresh_is_audited(
    config_client, monkeypatch
) -> None:
    client, store, audit = config_client
    bundle = await _exported(client)
    bundle["app_config"].append(
        {"key": "SITE_NAME", "value": "Restored Lab", "secret": False, "source": "admin"}
    )

    async def refresh_fails(_services, _op_store) -> None:
        raise ConnectionResetError("database went away")

    monkeypatch.setattr(config_backup_routes, "_refresh_live_caches", refresh_fails)
    audit.reset_mock()
    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 503
    assert response.json()["detail"].startswith("The backup was restored")
    assert "restart the backend" in response.json()["detail"]
    assert store.rows["SITE_NAME"].value == "Restored Lab"
    audit.assert_awaited_once()
    assert "ConnectionResetError" in audit.await_args.kwargs["details"]["not_loaded"]


# --- the confirmed plan is checked again inside the transaction (review L9) -


@pytest.mark.asyncio
async def test_a_setting_changed_during_the_confirmation_is_not_reverted_unconfirmed(
    console_admin, monkeypatch
) -> None:
    client, store, audit, _account = console_admin
    store.has_api_keys = True
    store.rows["TRUSTED_PROXIES"] = row("TRUSTED_PROXIES", "10.0.0.0/8")
    await app_config.refresh()
    op_store = client._transport.app.state.services.operational_store
    op_store.list_settings = AsyncMock(
        return_value=[{"key": "signup_enabled", "value": "true", "value_type": "bool"}]
    )
    op_store.set_setting = AsyncMock()
    # The bundle leaves TRUSTED_PROXIES as it is: not a change, not confirmed.
    bundle = _security_bundle()
    bundle["app_config"].append(
        {"key": "TRUSTED_PROXIES", "value": "10.0.0.0/8", "secret": False, "source": "admin"}
    )
    changes = (
        await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    ).json()["security_changes"]
    assert "app_config:TRUSTED_PROXIES" not in changes

    real_confirm = config_backup_routes._confirm_administrator

    async def confirm_while_another_admin_saves(*args, **kwargs) -> None:
        await real_confirm(*args, **kwargs)
        store.rows["TRUSTED_PROXIES"] = row("TRUSTED_PROXIES", "192.168.0.0/16")

    monkeypatch.setattr(
        config_backup_routes, "_confirm_administrator", confirm_while_another_admin_saves
    )
    before = dict(store.rows)
    audit.reset_mock()
    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={**bundle, "confirm_security_changes": changes, "password": ADMIN_PASSWORD},
    )

    assert response.status_code == 409, response.text
    assert "app_config:TRUSTED_PROXIES" in response.json()["detail"]
    assert "Nothing was restored" in response.json()["detail"]
    # The other administrator's change stands; nothing of the restore was written.
    assert store.rows["TRUSTED_PROXIES"].value == "192.168.0.0/16"
    assert {key: stored for key, stored in store.rows.items() if key != "TRUSTED_PROXIES"} == {
        key: stored for key, stored in before.items() if key != "TRUSTED_PROXIES"
    }
    op_store.set_setting.assert_not_awaited()
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_nimbus_restore_checks_private_external_targets_and_missing_instances(
    config_client, monkeypatch
):
    client, _store, _audit = config_client
    bundle = await _exported(client)
    preview = "/admin/config/restore/preview"
    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "0")
    bundle["site_settings"].append({"key": "model_router_strategy:chat", "value": "fixed"})
    bundle["site_settings"].append(nimbus_backup_setting())
    response = await client.post(preview, headers=AUTH, json=bundle)
    assert response.status_code == 422, response.text
    assert "private" in response.text.lower()

    monkeypatch.setenv("ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS", "1")
    bundle["site_settings"][-1] = nimbus_backup_setting(instance_id="missing")
    response = await client.post(preview, headers=AUTH, json=bundle)
    assert response.status_code == 422, response.text
    bundle["site_settings"][-1]["value"] = "[]"
    response = await client.post(preview, headers=AUTH, json=bundle)
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_nimbus_restore_requires_a_compatible_cloud_policy(config_client):
    client, _store, _audit = config_client
    bundle = await _exported(client)
    strategy = {"key": "model_router_strategy:chat", "value": "routewise"}
    bundle["site_settings"].extend([strategy, nimbus_backup_setting()])
    preview = "/admin/config/restore/preview"
    response = await client.post(preview, headers=AUTH, json=bundle)
    assert response.status_code == 422, response.text
    assert "strategy mismatch" in response.text

    strategy["value"] = "fixed"
    bundle["site_settings"].append(
        {"key": "model_offload_route:chat", "value": '{"route_id": "cloud", "wait_seconds": 1}'}
    )
    response = await client.post(preview, headers=AUTH, json=bundle)
    assert response.status_code == 422, response.text
    assert "offload route" in response.text


@pytest.mark.asyncio
async def test_nimbus_route_restore_requires_password_and_rechecks_bindings(
    console_admin, monkeypatch
):
    client, _store, _audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    row = nimbus_backup_setting()
    op_store.list_settings = AsyncMock(return_value=[row])
    op_store.set_setting = AsyncMock()
    bundle = await _exported(client)
    assert row in bundle["site_settings"]
    bundle["site_settings"] = [
        {"key": "model_router_strategy:chat", "value": "fixed"},
        nimbus_backup_setting(weight=0.5),
    ]
    restore = "/admin/config/restore"
    preview = await client.post(restore + "/preview", headers=AUTH, json=bundle)
    assert preview.status_code == 200, preview.text
    changes = preview.json()["security_changes"]
    assert f"site_settings:{row['key']}" in changes
    bundle.update(confirm_security_changes=changes, password="wrong")
    assert (await client.post(restore, headers=AUTH, json=bundle)).status_code == 400

    real_restore_rows = app_config.restore_rows

    async def concurrent_edit(*args, **kwargs):
        row.update(nimbus_backup_setting(weight=0.25))
        return await real_restore_rows(*args, **kwargs)

    monkeypatch.setattr(app_config, "restore_rows", concurrent_edit)
    bundle["password"] = ADMIN_PASSWORD
    response = await client.post(restore, headers=AUTH, json=bundle)
    assert response.status_code == 409, response.text
    assert "Nimbus settings changed" in response.json()["detail"]
    op_store.set_setting.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_restore_cannot_remove_an_instance_started_during_confirmation(
    console_admin, monkeypatch
):
    from serving.config.nimbus_instances import SETTING_KEY
    from serving.servers.routers.admin import nimbus
    from tests.fixtures.nimbus import NIMBUS_PROFILE_JSON

    client, store, audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    bundle = await _exported(client)
    spec = {"engine_url": "http://127.0.0.1:30000", "base_profile_json": NIMBUS_PROFILE_JSON}
    doc = {"epoch": "1", "revision": 2, "instances": {"gpu": spec}}
    current = {"key": SETTING_KEY, "value": json.dumps(doc), "value_type": "json"}
    op_store.list_settings = AsyncMock(return_value=[current])
    op_store.get_setting = AsyncMock(return_value=current)
    op_store.set_setting = AsyncMock()
    state = {"epoch": "1", "revision": 2, "instances": {"gpu": {"state": "draining"}}}
    monkeypatch.setattr(nimbus, "manager_state", AsyncMock(return_value=state))
    preview = "/admin/config/restore/preview"
    assert (await client.post(preview, headers=AUTH, json=bundle)).status_code == 409
    state["instances"]["gpu"]["state"] = "stopped"
    checked = await client.post(preview, headers=AUTH, json=bundle)
    assert checked.status_code == 200, checked.text
    bundle.update(
        confirm_security_changes=checked.json()["security_changes"], password=ADMIN_PASSWORD
    )
    real_restore_rows = app_config.restore_rows

    async def concurrent_start(*args, **kwargs):
        spec["enabled"] = True
        current["value"] = json.dumps(doc | {"revision": 3})
        return await real_restore_rows(*args, **kwargs)

    before = dict(store.rows)
    monkeypatch.setattr(app_config, "restore_rows", concurrent_start)
    audit.reset_mock()
    response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)
    assert response.status_code == 409, response.text
    assert "Nimbus settings changed" in response.json()["detail"]
    assert store.rows == before
    op_store.set_setting.assert_not_awaited()
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_sign_up_switch_changed_during_the_restore_is_not_reverted(config_client) -> None:
    """The other tables are read again on the transaction's connection too."""
    client, store, audit = config_client
    current = {"signup_enabled": "false"}
    op_store = client._transport.app.state.services.operational_store

    async def list_settings():
        return [{"key": "signup_enabled", "value": current["signup_enabled"], "value_type": "bool"}]

    op_store.list_settings = AsyncMock(side_effect=list_settings)
    op_store.set_setting = AsyncMock()
    bundle = await _exported(client)
    assert {s["key"]: s["value"] for s in bundle["site_settings"]} == {"signup_enabled": "false"}

    real_restore_rows = app_config.restore_rows

    async def restore_rows_after_a_save_elsewhere(*args, **kwargs):
        # Another administrator opens sign-up after the plan, before the lock.
        current["signup_enabled"] = "true"
        return await real_restore_rows(*args, **kwargs)

    before = dict(store.rows)
    audit.reset_mock()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app_config, "restore_rows", restore_rows_after_a_save_elsewhere)
        response = await client.post("/admin/config/restore", headers=AUTH, json=bundle)

    assert response.status_code == 409, response.text
    assert "site_settings:signup_enabled" in response.json()["detail"]
    assert store.rows == before
    op_store.set_setting.assert_not_awaited()
    audit.assert_not_awaited()


def _site_configuration(organizations: bool) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "distribution": {"id": "team"},
            "features": {"organizations": organizations},
        }
    )


@pytest.mark.asyncio
async def test_organizations_cannot_be_turned_off_while_one_exists(console_admin) -> None:
    client, store, _audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    op_store.list_organization_names = AsyncMock(
        return_value=[{"id": "org_1", "name": "Example University"}]
    )
    writes = len(store.writes)

    response = await client.patch(
        "/admin/config",
        json={
            "values": {"SITE_CONFIGURATION": _site_configuration(False)},
            "password": ADMIN_PASSWORD,
        },
        headers=AUTH,
    )

    assert response.status_code == 409, response.text
    assert "Example University" in response.json()["detail"]
    assert len(store.writes) == writes


@pytest.mark.asyncio
async def test_organizations_can_be_turned_off_once_none_exists(console_admin) -> None:
    client, store, _audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    op_store.list_organization_names = AsyncMock(return_value=[])

    response = await client.patch(
        "/admin/config",
        json={
            "values": {"SITE_CONFIGURATION": _site_configuration(False)},
            "password": ADMIN_PASSWORD,
        },
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert {stored.key for stored in store.writes[-1]} == {"SITE_CONFIGURATION"}
    op_store.list_organization_names.assert_awaited_once()


@pytest.mark.asyncio
async def test_restore_normalizes_legacy_auto_deployment_types_in_catalog_and_routes(
    console_admin,
) -> None:
    """Backups created before explicit deployment types still preview and restore cleanly."""
    client, store, _audit, _account = console_admin
    op_store = client._transport.app.state.services.operational_store
    _stock_backup_sources(op_store)
    op_store.upsert_provider_route_candidate = AsyncMock()
    op_store.upsert_provider_route_config = AsyncMock()

    legacy_catalog = {
        "models": [
            {
                "id": "chat-legacy",
                "name": "Chat Legacy",
                "provider": "openai_compat",
                "route": [
                    {
                        "kind": "vllm",
                        "base_url": "http://localhost:8000/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openrouter",
                        "base_url": "https://openrouter.ai/api/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openai_compat",
                        "base_url": "http://10.0.0.5:8000/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openai_compat",
                        "base_url": "${EXAMPLE_UPSTREAM_BASE_URL}",
                        "deployment_type": "auto",
                    },
                ],
            }
        ]
    }
    bundle = await _exported(client)
    bundle["app_config"] = [r for r in bundle["app_config"] if r["key"] != "MODEL_CATALOG"] + [
        {
            "key": "MODEL_CATALOG",
            "value": json.dumps(legacy_catalog),
            "secret": False,
            "source": "admin",
        }
    ]
    bundle["provider_route_candidates"] = [
        {
            "model_id": "chat-legacy",
            "route_id": "r-lan",
            "route_type": "on_demand",
            "provider": "openai_compat",
            "openrouter_sort": None,
            "deployment_type": "auto",
            "base_url": "http://10.0.0.5:8000/v1",
            "api_key_id": None,
            "provider_model_id": "served",
            "quota_limit": None,
            "concurrency_limit": None,
            "weight": 1.0,
            "pricing": None,
            "capabilities": None,
            "endpoint_id": None,
        }
    ]
    bundle["provider_route_configs"] = [
        {
            "model_id": "chat-legacy",
            "route_id": "r-override",
            "provider": "openai_compat",
            "openrouter_sort": None,
            "deployment_type": "auto",
            "base_url": "http://10.0.0.6:8000/v1",
            "api_key_id": None,
            "provider_model_id": "served",
            "quota_limit": None,
            "concurrency_limit": None,
        }
    ]
    bundle["provider_keys"][0]["api_key"] = "sk-acme-plaintext-1234"

    preview = await client.post("/admin/config/restore/preview", headers=AUTH, json=bundle)
    assert preview.status_code == 200, preview.text
    security_changes = preview.json()["security_changes"]

    response = await client.post(
        "/admin/config/restore",
        headers=AUTH,
        json={
            **bundle,
            "confirm_security_changes": security_changes,
            "password": ADMIN_PASSWORD,
        },
    )
    assert response.status_code == 200, response.text

    stored_catalog = json.loads(store.rows["MODEL_CATALOG"].value)
    routes = stored_catalog["models"][0]["route"]
    assert routes[0]["deployment_type"] == "self_hosted"
    assert routes[1]["deployment_type"] == "provider_api"
    assert "deployment_type" not in routes[2]
    assert "deployment_type" not in routes[3]

    cand_kwargs = op_store.upsert_provider_route_candidate.await_args.kwargs
    assert cand_kwargs["deployment_type"] == "provider_api"
    assert cand_kwargs["deployment_type_inferred"] is True

    cfg_kwargs = op_store.upsert_provider_route_config.await_args.kwargs
    assert cfg_kwargs["deployment_type"] == "provider_api"
    assert cfg_kwargs["deployment_type_inferred"] is True
