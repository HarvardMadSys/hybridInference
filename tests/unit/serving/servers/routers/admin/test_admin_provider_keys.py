"""Admin provider-keys endpoint tests (mock-based, no DB)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters import (
    ModelConfig,
    OpenAICompatAdapter,
    OpenRouterAdapter,
    dynamic_keys,
    provider_registry,
)
from serving.adapters.key_pool import KeyPool, KeyPoolRoleRestricted
from serving.admin.provider_key_probe import (
    FEATHERLESS_PLAN_API_DISABLED_MESSAGE,
    find_verification_adapter,
    probe_error_detail,
    probe_error_reason,
)
from serving.config import app_config
from serving.config.app_config import ConfigUpdateError
from serving.config.app_config_store import ConfigRow
from serving.config.settings import ROLE_RANK
from serving.servers.deps import AppServices
from serving.servers.registry import (
    ModelLoadReport,
    _make_adapter,
    register_from_models_document,
)
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import provider_keys as provider_keys_routes
from serving.storage.base import ProviderDefinitionRow, ProviderKeyRow

pytestmark = pytest.mark.unit

AUTH = {"Authorization": "Bearer test-admin"}
_NOW = datetime(2025, 6, 15, tzinfo=UTC)


@pytest.mark.parametrize("as_bytes", [False, True], ids=["text-body", "bytes-body"])
def test_probe_error_reason_detects_featherless_plan_api_disabled(as_bytes):
    exc = aiohttp.ClientResponseError(
        request_info=MagicMock(),
        history=(),
        status=403,
        message="Forbidden",
    )
    body = (
        '{"error":{"message":"' + FEATHERLESS_PLAN_API_DISABLED_MESSAGE + '","type":"forbidden"}}'
    )
    exc.error_body = body.encode("utf-8") if as_bytes else body  # type: ignore[attr-defined]

    assert probe_error_reason(exc) == "plan_api_disabled"


def test_probe_error_detail_redacts_before_truncating():
    api_key = "rc_featherless_secret_that_crosses_truncation_boundary"
    exc = RuntimeError("x" * 490 + api_key + " trailing detail")

    detail = probe_error_detail(exc, timeout_seconds=20, api_key=api_key)

    assert api_key not in detail
    assert api_key[:12] not in detail
    assert "[redacted]" in detail


def test_find_verification_adapter_skips_adapter_without_config():
    services = SimpleNamespace(
        router=SimpleNamespace(
            routes={
                "broken": SimpleNamespace(
                    adapters=[(SimpleNamespace(config=None), 1.0)],
                ),
            },
        ),
    )

    assert find_verification_adapter(services, "featherless") is None


class _StubStore:
    """In-memory OperationalStore stand-in for provider key CRUD."""

    def __init__(self) -> None:
        self.rows: dict[str, ProviderKeyRow] = {}
        self.raw: dict[str, list[tuple[str, str]]] = {}
        # (provider, key_hash) -> key_prefix
        self.disabled: dict[tuple[str, str], str] = {}
        # Tombstones an administrator removed, not merely disabled.
        self.removed: set[tuple[str, str]] = set()
        # (provider, key_hash) -> min_role, for env-sourced key reservations
        self.env_min_roles: dict[tuple[str, str], str] = {}
        self.env_min_role_prefixes: dict[tuple[str, str], str] = {}
        self.route_configs: list[dict] = []
        self.route_candidates: list[dict] = []
        self.audit: list[dict] = []
        self.fail_full_for: set[str] = set()
        self.fail_min_roles_for: set[str] = set()
        self.fail_disabled_for: set[str] = set()

    async def add_provider_key(
        self,
        *,
        provider: str,
        api_key: str,
        label: str | None,
        created_by: str | None,
        key_id: str | None = None,
        min_role: str = "free",
    ) -> str:
        if key_id is None:
            key_id = f"id-{len(self.rows) + 1}"
        prefix = f"{api_key[:8]}...{api_key[-4:]}" if len(api_key) >= 16 else "***configured***"
        self.rows[key_id] = ProviderKeyRow(
            id=key_id,
            provider=provider,
            key_prefix=prefix,
            label=label,
            status="active",
            created_at=_NOW,
            min_role=min_role,
        )
        self.raw.setdefault(provider, []).append((key_id, api_key))
        return key_id

    async def list_provider_keys(self, provider: str | None = None):
        out = [r for r in self.rows.values() if provider is None or r.provider == provider]
        return list(out)

    async def list_provider_keys_full(
        self,
        provider: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> list[str]:
        if provider in self.fail_full_for:
            raise RuntimeError(f"boom-full-{provider}")
        excluded = exclude_ids or set()
        return [
            raw
            for kid, raw in self.raw.get(provider, [])
            if kid not in excluded and (kid not in self.rows or self.rows[kid].status == "active")
        ]

    async def set_provider_key_status(self, key_id: str, status: str) -> bool:
        row = self.rows.get(key_id)
        if row is None:
            return False
        row.status = status
        return True

    async def list_provider_key_min_roles(
        self,
        provider: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> dict[str, str]:
        if provider in self.fail_min_roles_for:
            raise RuntimeError(f"boom-min-roles-{provider}")
        # Mirrors the store contract: keyed by raw value, most restrictive tier
        # wins when two rows declare different tiers for the same credential.
        excluded = exclude_ids or set()
        strictest: dict[str, str] = {}
        for kid, raw in self.raw.get(provider, []):
            if kid in excluded or kid not in self.rows or self.rows[kid].status != "active":
                continue
            role = self.rows[kid].min_role
            current = strictest.get(raw)
            if current is None or ROLE_RANK.get(role, 0) > ROLE_RANK.get(current, 0):
                strictest[raw] = role
        return strictest

    async def list_provider_key_values(self, provider: str) -> dict[str, str]:
        return {kid: raw for kid, raw in self.raw.get(provider, []) if kid in self.rows}

    async def get_provider_key_min_role(self, key_id: str) -> str | None:
        row = self.rows.get(key_id)
        return None if row is None else row.min_role

    async def set_provider_key_min_role(self, key_id: str, min_role: str) -> bool:
        row = self.rows.get(key_id)
        if row is None:
            return False
        row.min_role = min_role
        return True

    async def list_all_provider_route_configs(self) -> list[dict]:
        return list(self.route_configs)

    async def list_all_provider_route_candidates(self) -> list[dict]:
        return list(self.route_candidates)

    async def get_provider_key_full(self, key_id: str) -> tuple[str, str] | None:
        for provider, bucket in self.raw.items():
            for kid, raw in bucket:
                if kid == key_id:
                    return (provider, raw)
        return None

    async def delete_provider_key(self, key_id: str) -> bool:
        row = self.rows.pop(key_id, None)
        if row is None:
            return False
        bucket = self.raw.get(row.provider, [])
        for entry in list(bucket):
            if entry[0] == key_id:
                bucket.remove(entry)
                break
        return True

    async def disable_provider_env_key(
        self,
        *,
        provider: str,
        key_hash: str,
        key_prefix: str,
        disabled_by: str | None,
        removed: bool = False,
    ) -> None:
        self.disabled[(provider, key_hash)] = key_prefix
        if removed:
            self.removed.add((provider, key_hash))
        else:
            self.removed.discard((provider, key_hash))

    async def list_disabled_provider_env_key_hashes(self, provider: str) -> set[str]:
        if provider in self.fail_disabled_for:
            raise RuntimeError(f"boom-disabled-{provider}")
        return {key_hash for (prov, key_hash) in self.disabled if prov == provider}

    async def list_removed_provider_env_key_hashes(self, provider: str) -> set[str]:
        if provider in self.fail_disabled_for:
            raise RuntimeError(f"boom-disabled-{provider}")
        return {key_hash for (prov, key_hash) in self.removed if prov == provider}

    async def list_disabled_provider_env_keys(self, provider: str) -> list[tuple[str, str]]:
        if provider in self.fail_disabled_for:
            raise RuntimeError(f"boom-disabled-{provider}")
        return [
            (key_hash, prefix)
            for (prov, key_hash), prefix in self.disabled.items()
            if prov == provider
        ]

    async def enable_provider_env_key(self, provider: str, key_hash: str) -> bool:
        self.removed.discard((provider, key_hash))
        return self.disabled.pop((provider, key_hash), None) is not None

    async def set_provider_env_key_min_role(
        self,
        *,
        provider: str,
        key_hash: str,
        key_prefix: str,
        min_role: str,
        updated_by: str | None,
    ) -> None:
        if min_role == "free":
            self.env_min_roles.pop((provider, key_hash), None)
            self.env_min_role_prefixes.pop((provider, key_hash), None)
            return
        self.env_min_roles[(provider, key_hash)] = min_role
        self.env_min_role_prefixes[(provider, key_hash)] = key_prefix

    async def list_provider_env_key_reservations(
        self,
        provider: str,
    ) -> list[tuple[str, str, str]]:
        return [
            (key_hash, self.env_min_role_prefixes.get((prov, key_hash), "env...pref"), role)
            for (prov, key_hash), role in self.env_min_roles.items()
            if prov == provider
        ]

    async def list_provider_env_key_min_roles(self, provider: str) -> dict[str, str]:
        return {
            key_hash: role
            for (prov, key_hash), role in self.env_min_roles.items()
            if prov == provider
        }

    async def log_admin_action(self, **kwargs):
        self.audit.append(kwargs)


@pytest.fixture
def store():
    return _StubStore()


@pytest.fixture
def confirmed_admin(monkeypatch):
    """Confirm every key-tier change, for tests about what the change does to pools.

    Who may make the change is tested on its own: ``ADMIN_TOKEN``, which these
    tests authenticate with, cannot confirm it.
    """
    confirm = AsyncMock()
    monkeypatch.setattr(provider_keys_routes, "confirm_administrator", confirm)
    return confirm


@pytest.fixture
async def client(monkeypatch, store):
    app = FastAPI(title="Provider Keys Test")
    services = AppServices(
        router=MagicMock(routes={}),
        db_logger=MagicMock(),
        operational_store=store,
        log_store=MagicMock(),
        routing_manager=None,
    )
    app.state.services = services  # type: ignore[attr-defined]
    store.services = services
    app.include_router(admin_router.router)

    transport = ASGITransport(app=app)
    http = AsyncClient(transport=transport, base_url="http://test")

    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret-key-32-chars-long!!")
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "0")
    for env_var in (
        "CHUTES_API_KEY",
        "DEEPSEEK_API_KEY",
        "FEATHERLESS_API_KEY",
        "MOONSHOT_API_KEY",
        "MINIMAX_API_KEY",
        "OLLAMA_API_KEY",
        "STAGING_API_KEY",
        "ZAI_API_KEY",
    ):
        monkeypatch.delenv(env_var, raising=False)
        for index in range(1, 21):
            monkeypatch.delenv(f"{env_var}{index}", raising=False)

    # The verify_admin_access dependency requires get_user_by_id to short-
    # circuit cleanly when authenticating with the ADMIN_TOKEN — provide a
    # plain AsyncMock returning None so the JWT branch falls through.
    store_mock = MagicMock(wraps=store)
    store_mock.get_user_by_id = AsyncMock(return_value=None)
    services.operational_store = store_mock  # type: ignore[attr-defined]
    # Forward the provider-key CRUD attrs to the real stub.
    for attr in (
        "add_provider_key",
        "list_provider_keys",
        "list_provider_keys_full",
        "get_provider_key_full",
        "delete_provider_key",
        "set_provider_key_status",
        "list_provider_key_min_roles",
        "list_provider_key_values",
        "get_provider_key_min_role",
        "set_provider_key_min_role",
        "disable_provider_env_key",
        "list_disabled_provider_env_key_hashes",
        "list_removed_provider_env_key_hashes",
        "list_disabled_provider_env_keys",
        "enable_provider_env_key",
        "set_provider_env_key_min_role",
        "list_provider_env_key_min_roles",
        "list_provider_env_key_reservations",
        "log_admin_action",
    ):
        setattr(store_mock, attr, getattr(store, attr))

    try:
        yield http, store
    finally:
        await http.aclose()


def _registered_provider_adapter(provider: str, *, api_key: str = "env-key-original-1234567890"):
    return OpenAICompatAdapter(
        ModelConfig(
            id="minimax-fast",
            name="minimax-fast",
            provider=provider,
            base_url=f"https://{provider}.example/v1",
            api_keys=[api_key],
            provider_model_id="Provider/Test-Model",
            endpoint_id=f"minimax-fast:{provider}",
        )
    )


def test_configured_env_keys_support_numbered_only_env_keys(monkeypatch):
    monkeypatch.delenv("CHUTES_API_KEY", raising=False)
    monkeypatch.setenv("CHUTES_API_KEY1", "chutes-key-one")
    monkeypatch.setenv("CHUTES_API_KEY2", "chutes-key-two")
    monkeypatch.delenv("CHUTES_API_KEY3", raising=False)

    assert dynamic_keys.configured_env_keys_for_provider("chutes") == [
        "chutes-key-one",
        "chutes-key-two",
    ]


def test_configured_env_keys_read_every_numbered_setting(monkeypatch):
    """The base plus KEY1 and KEY3 used to pool the base alone.

    The scan started at 2 beside a base and stopped at the first gap, while the
    Configuration tab accepts KEY1..KEY20 as pooled with the base.
    """
    for index in range(1, 21):
        monkeypatch.delenv(f"CHUTES_API_KEY{index}", raising=False)
    monkeypatch.setenv("CHUTES_API_KEY", "chutes-key-base")
    monkeypatch.setenv("CHUTES_API_KEY1", "chutes-key-one")
    monkeypatch.setenv("CHUTES_API_KEY2", "   ")  # blank: skipped, not the end
    monkeypatch.setenv("CHUTES_API_KEY3", "chutes-key-three")
    monkeypatch.setenv("CHUTES_API_KEY5", "chutes-key-base")  # the same key twice
    monkeypatch.setenv("CHUTES_API_KEY20", "chutes-key-twenty")

    assert dynamic_keys.configured_env_keys_for_provider("chutes") == [
        "chutes-key-base",
        "chutes-key-one",
        "chutes-key-three",
        "chutes-key-twenty",
    ]


def test_configured_env_keys_keep_the_raw_setting_value(monkeypatch):
    """Not stripped: env ids, tombstones and tier reservations hash the raw value.

    Normalizing it would give an existing padded key a new identity, so routes
    pinned to the old id, a disable and a reservation would all stop applying.
    """
    for index in range(1, 21):
        monkeypatch.delenv(f"CHUTES_API_KEY{index}", raising=False)
    monkeypatch.setenv("CHUTES_API_KEY", "chutes-key-base\n")

    assert dynamic_keys.configured_env_keys_for_provider("chutes") == ["chutes-key-base\n"]


def test_env_key_candidates_are_pools_then_settings_then_pool_less_statics(monkeypatch):
    class Pool:
        def snapshot_keys(self):
            return ["pool-key", "shared-key"]

    monkeypatch.setattr(dynamic_keys, "get_pools_for_provider", lambda provider: [Pool()])
    monkeypatch.setattr(
        dynamic_keys,
        "configured_env_keys_for_provider",
        lambda provider: ["setting-key", "shared-key"],
    )
    monkeypatch.setattr(
        dynamic_keys,
        "list_candidate_env_keys",
        lambda provider: ["pool-key", "shared-key", "static-key", " "],
    )

    assert dynamic_keys.env_key_candidates("zai") == [
        "pool-key",
        "shared-key",
        "setting-key",
        "static-key",
    ]


def test_configured_env_keys_include_provider_overview_builtin_names(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-key")
    monkeypatch.setenv("STAGING_API_KEY", "staging-key")

    assert dynamic_keys.configured_env_keys_for_provider("deepseek") == ["deepseek-key"]
    assert dynamic_keys.configured_env_keys_for_provider("staging") == ["staging-key"]


def _install_provider_route(store, provider: str):
    adapter = _registered_provider_adapter(provider)
    dynamic_keys.register_adapter_for_provider(provider, adapter)
    store.services.router.routes = {
        "minimax-fast": SimpleNamespace(adapters=[(adapter, 1.0)]),
    }
    return adapter


@pytest.mark.asyncio
async def test_list_requires_admin(client):
    http, _store = client
    resp = await http.get("/admin/provider-keys")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_add_unknown_provider_rejected(client):
    """Provider must be present in the model registry whitelist."""
    http, _store = client
    resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "fictional", "api_key": "x" * 32},
        headers=AUTH,
    )
    assert resp.status_code == 400
    assert "fictional" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_verify_provider_key_dry_run_does_not_persist_or_seed_pool(client):
    """Verification probes a temporary adapter and leaves DB/pools untouched."""
    http, store = client
    base_adapter = _install_provider_route(store, "featherless")
    pool = base_adapter._key_pool
    api_key = "rc-featherless-verify-key-aaaaaaaa"
    dry_run_adapter = MagicMock()
    dry_run_adapter.chat_completion = AsyncMock(return_value={"id": "ok"})

    with patch(
        "serving.admin.provider_key_probe._make_adapter",
        return_value=dry_run_adapter,
    ) as make_adapter:
        resp = await http.post(
            "/admin/provider-keys/verify",
            json={"provider": "featherless", "api_key": api_key},
            headers=AUTH,
        )

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True}
    assert len(store.rows) == 0
    assert api_key not in pool.snapshot_keys()
    kind, cfg = make_adapter.call_args.args
    assert kind == "featherless"
    assert cfg["api_key"] == api_key
    assert cfg["api_keys"] is None
    assert cfg["base_url"] == "https://featherless.example/v1"
    assert cfg["provider_model_id"] == "Provider/Test-Model"
    dry_run_adapter.chat_completion.assert_awaited_once_with(
        [{"role": "user", "content": "ping"}],
        max_tokens=1,
        temperature=0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream_status", [200, 403])
async def test_verify_provider_key_uses_registered_kind_for_custom_label(
    client, monkeypatch, upstream_status
):
    http, store = client
    provider = "example-cloud"
    base_url = "https://api.example.test/proxy"
    old_key = "example-existing-fixture"
    candidate_key = "example-candidate-fixture"
    adapter = _make_adapter(
        "openai_compat",
        {
            "id": "example-chat",
            "name": "Example Chat",
            "provider": provider,
            "base_url": base_url,
            "chat_path": "/chat/completions",
            "provider_model_id": "vendor/example-chat",
            "api_keys": [old_key],
        },
    )
    # A different key pool owns a route with the same display label. Even
    # stale metadata claiming the requested provider cannot override its binding.
    other_adapter = _make_adapter(
        "openai_compat",
        {
            "id": "example-local",
            "name": "Example Local",
            "provider": provider,
            "base_url": "https://different.example.test/v1",
            "route_metadata": {"key_provider": provider},
        },
    )
    dynamic_keys.register_adapter_for_provider("example-local", other_adapter)
    dynamic_keys.register_adapter_for_provider(provider, adapter)
    store.services.router.routes = {
        "example-local": SimpleNamespace(adapters=[(other_adapter, 1.0)]),
        "example-chat": SimpleNamespace(adapters=[(adapter, 1.0)]),
    }

    seen = []

    async def upstream(probe_adapter, _messages, **_kwargs):
        seen.append(probe_adapter)
        if upstream_status == 403:
            raise aiohttp.ClientResponseError(
                request_info=MagicMock(), history=(), status=403, message="Forbidden"
            )
        return {"id": "verified"}

    monkeypatch.setattr(OpenAICompatAdapter, "chat_completion", upstream)
    response = await http.post(
        "/admin/provider-keys/verify",
        json={"provider": provider, "api_key": candidate_key},
        headers=AUTH,
    )

    if upstream_status == 200:
        assert response.status_code == 200
        assert response.json() == {"ok": True}
    else:
        assert response.status_code == 400
        assert "HTTP 403" in response.json()["detail"]
        assert candidate_key not in response.text
    assert len(seen) == 1
    probe_adapter = seen[0]
    assert probe_adapter is not adapter
    assert probe_adapter.config.api_key == candidate_key
    assert probe_adapter.config.api_keys is None
    assert probe_adapter.config.base_url == base_url
    assert probe_adapter.config.chat_path == "/chat/completions"
    assert probe_adapter.config.provider_model_id == "vendor/example-chat"
    assert adapter._key_pool.snapshot_keys() == [old_key]
    assert not store.rows


@pytest.mark.asyncio
async def test_verify_provider_key_can_probe_raw_route_entries(client):
    """RouteWise may mask active adapters; verification should still inspect raw routes."""
    http, store = client
    featherless_adapter = _registered_provider_adapter("featherless")
    featherless_adapter.config.model_type = None
    openrouter_adapter = _registered_provider_adapter("openrouter")
    dynamic_keys.register_adapter_for_provider("featherless", featherless_adapter)
    store.services.router.routes = {
        "minimax-fast": SimpleNamespace(
            adapters=[(openrouter_adapter, 1.0)],
            raw_adapters=[(featherless_adapter, 1.0, "minimax-fast:featherless-api")],
        ),
    }
    api_key = "rc-featherless-raw-route-aaaaaaaa"
    dry_run_adapter = MagicMock()
    dry_run_adapter.chat_completion = AsyncMock(return_value={"id": "ok"})

    with patch(
        "serving.admin.provider_key_probe._make_adapter",
        return_value=dry_run_adapter,
    ) as make_adapter:
        resp = await http.post(
            "/admin/provider-keys/verify",
            json={"provider": "featherless", "api_key": api_key},
            headers=AUTH,
        )

    assert resp.status_code == 200, resp.text
    kind, cfg = make_adapter.call_args.args
    assert kind == "featherless"
    assert cfg["api_key"] == api_key
    assert cfg["provider_model_id"] == "Provider/Test-Model"


@pytest.mark.asyncio
async def test_verify_provider_key_matches_extension_alias_route(client, monkeypatch):
    """Keys grouped under an alias retain the route's reconstruction kind."""
    monkeypatch.setitem(dynamic_keys._KEY_PROVIDER_ALIASES, "extension_alias", "example")
    http, store = client
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="example-chat",
            name="example-chat",
            provider="extension_alias",
            base_url="https://api.example.test/v1",
            api_keys=["env-example-key-1234567890"],
            provider_model_id="example-model",
            endpoint_id="example-chat:example-api",
        )
    )
    dynamic_keys.register_adapter_for_provider("example", adapter)
    store.services.router.routes = {
        "example-chat": SimpleNamespace(adapters=[(adapter, 1.0)]),
    }
    api_key = "example-candidate-key-aaaaaaaa"
    dry_run_adapter = MagicMock()
    dry_run_adapter.chat_completion = AsyncMock(return_value={"id": "ok"})

    with patch(
        "serving.admin.provider_key_probe._make_adapter",
        return_value=dry_run_adapter,
    ) as make_adapter:
        resp = await http.post(
            "/admin/provider-keys/verify",
            json={"provider": "example", "api_key": api_key},
            headers=AUTH,
        )

    assert resp.status_code == 200, resp.text
    kind, cfg = make_adapter.call_args.args
    assert kind == "extension_alias"
    assert cfg["api_key"] == api_key
    assert cfg["provider_model_id"] == "example-model"


@pytest.mark.asyncio
async def test_verify_provider_key_matches_pinned_openrouter_route(client):
    """OpenRouter keys verify against pinned OpenRouter route variants."""
    http, store = client
    openrouter_adapter = OpenRouterAdapter(
        ModelConfig(
            id="openrouter-model",
            name="openrouter-model",
            provider="openrouter",
            base_url="https://openrouter.ai/api/v1",
            api_keys=["env-openrouter-key-1234567890"],
            provider_model_id="openai/gpt-oss-120b",
            endpoint_id="openrouter-model:openrouter-deepinfra-api",
            openrouter_pinned_provider="deepinfra",
        )
    )
    dynamic_keys.register_adapter_for_provider("openrouter", openrouter_adapter)
    store.services.router.routes = {
        "openrouter-model": SimpleNamespace(adapters=[(openrouter_adapter, 1.0)]),
    }
    api_key = "sk-or-candidate-key-aaaaaaaa"
    dry_run_adapter = MagicMock()
    dry_run_adapter.chat_completion = AsyncMock(return_value={"id": "ok"})

    with patch(
        "serving.admin.provider_key_probe._make_adapter",
        return_value=dry_run_adapter,
    ) as make_adapter:
        resp = await http.post(
            "/admin/provider-keys/verify",
            json={"provider": "openrouter", "api_key": api_key},
            headers=AUTH,
        )

    assert resp.status_code == 200, resp.text
    kind, cfg = make_adapter.call_args.args
    assert kind == "openrouter[deepinfra]"
    assert cfg["api_key"] == api_key
    assert cfg["provider_model_id"] == "openai/gpt-oss-120b"
    assert cfg["openrouter_pinned_provider"] == "deepinfra"


@pytest.mark.asyncio
async def test_verify_provider_key_failure_returns_400_without_raw_key(client):
    """Verification failures are reported without persisting or echoing the secret."""
    http, store = client
    _install_provider_route(store, "featherless")
    api_key = "rc-featherless-bad-key-bbbbbbbb"
    dry_run_adapter = MagicMock()
    dry_run_adapter.chat_completion = AsyncMock(
        side_effect=RuntimeError(f"upstream rejected {api_key}")
    )

    with patch(
        "serving.admin.provider_key_probe._make_adapter",
        return_value=dry_run_adapter,
    ):
        resp = await http.post(
            "/admin/provider-keys/verify",
            json={"provider": "featherless", "api_key": api_key},
            headers=AUTH,
        )

    assert resp.status_code == 400
    assert "Provider key verification failed" in resp.json()["detail"]
    assert api_key not in resp.text
    assert "[redacted]" in resp.json()["detail"]
    assert len(store.rows) == 0


@pytest.mark.asyncio
async def test_verify_provider_key_requires_registered_route(client):
    """Provider whitelist alone is not enough; verify needs a configured route model."""
    http, _store = client
    dynamic_keys.register_known_provider("featherless")

    resp = await http.post(
        "/admin/provider-keys/verify",
        json={"provider": "featherless", "api_key": "rc-featherless-key-cccccccc"},
        headers=AUTH,
    )

    assert resp.status_code == 400
    assert "No registered route available" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_list_provider_key_providers_comes_from_runtime_registry(client, monkeypatch):
    """Provider choices for Keys are independent from quota-card support."""
    http, _store = client
    monkeypatch.setitem(dynamic_keys._KEY_PROVIDER_ALIASES, "extension_alias", "example")
    dynamic_keys.register_known_provider("featherless")
    dynamic_keys.register_known_provider("extension_alias")

    resp = await http.get("/admin/provider-keys/providers", headers=AUTH)

    assert resp.status_code == 200
    assert "featherless" in resp.json()["providers"]
    assert "example" in resp.json()["providers"]
    assert "extension_alias" not in resp.json()["providers"]


def _custom_provider(provider: str, *, serves_without_key: bool) -> ProviderDefinitionRow:
    return ProviderDefinitionRow(
        provider=provider,
        display_name=provider,
        adapter_kind="openai_compat",
        default_base_url="http://10.20.30.40:8000/v1",
        status="active",
        created_at=_NOW,
        updated_at=_NOW,
        serves_without_key=serves_without_key,
    )


@pytest.fixture
def custom_providers(client):
    """``gpu-box``, added without a key, and ``api-box``, added with one, both still keyless."""
    _http, store = client
    rows = {
        "gpu-box": _custom_provider("gpu-box", serves_without_key=True),
        "api-box": _custom_provider("api-box", serves_without_key=False),
    }
    for row in rows.values():
        provider_registry.register_provider_definition(row)
    store.services.operational_store.get_provider_definition = AsyncMock(side_effect=rows.get)
    try:
        yield rows
    finally:
        for provider in rows:
            provider_registry.unregister_provider_definition(provider)


@pytest.mark.asyncio
async def test_list_provider_key_providers_names_those_serving_without_a_key(
    client, custom_providers
):
    """A custom provider recorded as taking no key, which has none: the Keys tab says so."""
    http, store = client
    dynamic_keys.register_known_provider("featherless")

    listed = await http.get("/admin/provider-keys/providers", headers=AUTH)

    assert listed.status_code == 200, listed.text
    assert {"api-box", "featherless", "gpu-box"} <= set(listed.json()["providers"])
    assert listed.json()["serves_without_key"] == ["gpu-box"]
    # Its first key ends that: the key row, and the record the trigger cleared.
    await store.add_provider_key(
        provider="gpu-box", api_key="sk-gpu-box-first-1234567890", label=None, created_by=None
    )
    custom_providers["gpu-box"] = _custom_provider("gpu-box", serves_without_key=False)
    listed = await http.get("/admin/provider-keys/providers", headers=AUTH)
    assert listed.status_code == 200, listed.text
    assert listed.json()["serves_without_key"] == []


@pytest.mark.asyncio
async def test_list_provider_key_providers_lists_them_when_that_cannot_be_read(
    client, custom_providers, caplog
):
    """Shown, never relied on: a provider whose record cannot be read is said to need a key."""
    http, store = client
    store.services.operational_store.get_provider_definition = AsyncMock(
        side_effect=RuntimeError("definitions down")
    )

    with caplog.at_level("WARNING"):
        listed = await http.get("/admin/provider-keys/providers", headers=AUTH)

    assert listed.status_code == 200, listed.text
    assert {"api-box", "gpu-box"} <= set(listed.json()["providers"])
    assert listed.json()["serves_without_key"] == []
    assert "Could not tell whether provider gpu-box serves without a key" in caplog.text


@pytest.mark.asyncio
async def test_add_persists_and_seeds_pool(client):
    """A successful add inserts a DB row and pushes the key into the live pool."""
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-runtime-key-abcdefghij"
    resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key, "label": "ops"},
        headers=AUTH,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["pools_updated"] == 1
    assert body["key"]["source"] == "db"
    assert body["key"]["provider"] == "zai"
    assert body["key"]["label"] == "ops"

    assert api_key in pool.snapshot_keys()
    assert len(store.rows) == 1
    assert store.audit and store.audit[0]["action"] == "add_provider_key"
    # The new key row is the typed target, by id; the shared token acted.
    target = store.audit[0]["target"]
    assert (target.type, target.id, target.user_id) == ("provider_key", body["key"]["id"], None)
    assert store.audit[0]["actor"].type == "admin_token"


@pytest.mark.asyncio
async def test_add_lazily_promotes_single_key_adapter(client):
    """Adding a key to a single-`api_key` provider promotes it to a pool.

    Regression: previously such an adapter had no KeyPool, so the runtime key
    attached to 0 pools and was silently persisted-but-unused. It must now be
    attached (pools_updated >= 1) and live in the pool alongside the env key.
    """
    http, _store = client
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="lazy-model",
            name="lazy-model",
            provider="minimax-lazy",
            base_url="https://api.example.com",
            api_key="env-key-original-1234567890",
            provider_model_id="lazy-model",
        )
    )
    assert adapter._key_pool is None
    dynamic_keys.register_adapter_for_provider("minimax-lazy", adapter)

    api_key = "sk-minimax-runtime-abcdefghij"
    resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "minimax-lazy", "api_key": api_key},
        headers=AUTH,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["pools_updated"] == 1
    assert adapter._key_pool is not None
    assert api_key in adapter._key_pool.snapshot_keys()
    assert "env-key-original-1234567890" in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_disable_and_enable_db_key_toggles_pool(client):
    """A DB key can be disabled (removed from pool) and re-enabled (re-added)."""
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-toggle-abcdefghij12"
    add_resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key},
        headers=AUTH,
    )
    key_id = add_resp.json()["key"]["id"]
    assert api_key in pool.snapshot_keys()

    # Disable -> removed from pool, status flips to disabled, key still persisted.
    dis = await http.post(f"/admin/provider-keys/{key_id}/disable", headers=AUTH)
    assert dis.status_code == 200, dis.text
    body = dis.json()
    assert body["status"] == "disabled"
    assert body["pools_updated"] == 1
    assert api_key not in pool.snapshot_keys()
    assert store.rows[key_id].status == "disabled"

    # Disabled keys are excluded from the boot seeding list.
    assert api_key not in await store.list_provider_keys_full("zai")

    # Enable -> back in the pool, status active again.
    en = await http.post(f"/admin/provider-keys/{key_id}/enable", headers=AUTH)
    assert en.status_code == 200, en.text
    assert en.json()["status"] == "active"
    assert api_key in pool.snapshot_keys()
    assert store.rows[key_id].status == "active"


@pytest.mark.asyncio
async def test_disabled_keys_appear_in_list(client):
    """Disabled DB and env keys are surfaced in the list for re-enabling."""
    http, _store = client
    env_key = "env-zai-listed-key-aaaaaaaa"
    pool = KeyPool(keys=[env_key], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    # Disable the env key via the endpoint.
    env_id = f"env:{dynamic_keys.env_key_hash(env_key)[:32]}"
    dis = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert dis.status_code == 200, dis.text

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    items = listing.json()["keys"]
    env_items = [k for k in items if k["source"] == "env"]
    assert any(k["status"] == "disabled" and k["id"] == env_id for k in env_items)


@pytest.mark.asyncio
async def test_enable_env_key_restores_to_pool(client):
    """Re-enabling a disabled env key recovers the raw key and re-adds it."""
    http, _store = client
    env_key = "env-zai-reenable-bbbbbbbbbb"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="reenable-model",
            name="reenable-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[env_key],
            provider_model_id="reenable-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    assert env_key in adapter._key_pool.snapshot_keys()

    env_id = f"env:{dynamic_keys.env_key_hash(env_key)[:32]}"
    await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert env_key not in adapter._key_pool.snapshot_keys()

    en = await http.post(
        "/admin/provider-keys/enable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert en.status_code == 200, en.text
    assert en.json()["pools_updated"] == 1
    assert env_key in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_single_key_env_credential_is_listed_and_disableable(client):
    """A legacy single-api_key route's env credential is manageable w/o a pool.

    Regression for the gap where the list and disable-env only inspected pools:
    a pool-less single-key adapter's static key must appear in the list and be
    disable-able (promoted to a pool and stripped).
    """
    http, _store = client
    env_key = "env-zai-single-only-dddddddddd"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="single-model",
            name="single-model",
            provider="zai",
            base_url="https://api.example.com",
            api_key=env_key,
            provider_model_id="single-model",
        )
    )
    assert adapter._key_pool is None
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    env_items = [k for k in listing.json()["keys"] if k["source"] == "env"]
    assert len(env_items) == 1 and env_items[0]["status"] == "active"
    env_id = env_items[0]["id"]

    dis = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert dis.status_code == 200, dis.text
    assert dis.json()["pools_updated"] == 1
    # Adapter was promoted and the disabled key stripped.
    assert adapter._key_pool is not None
    assert env_key not in adapter._key_pool.snapshot_keys()

    relist = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    env_after = [k for k in relist.json()["keys"] if k["source"] == "env"]
    assert [k["status"] for k in env_after] == ["disabled"]


async def _blank_saved_settings(values, new_secrets=None, *, updated_by, expected_version=None):
    """Stand in for ``app_config.update``: an empty admin row, env left set."""
    del new_secrets, expected_version
    for name, value in values.items():
        app_config._STATE.rows[name] = ConfigRow(
            key=name,
            value=value,
            secret=True,
            source="admin",
            updated_by=updated_by,
        )
    # reset_state() ignores a process that never applied a load. Mark one so the
    # blank rows do not hide the environment from the next test.
    app_config._STATE.generation = 1
    return []


@pytest.mark.asyncio
async def test_remove_env_key_clears_saved_settings_and_leaves_the_list(client, monkeypatch):
    """Remove blanks every setting holding the secret and hides the key.

    The process environment stays set. An empty admin row is what stops it
    putting the key back, which is why the list reads the saved row rather
    than the boot snapshot.
    """
    http, store = client
    secret = "zai-env-remove-secret-aaaa"
    monkeypatch.setenv("ZAI_API_KEY", secret)
    monkeypatch.setenv("ZAI_API_KEY2", secret)
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="remove-model",
            name="remove-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[secret],
            provider_model_id="remove-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    key_hash = dynamic_keys.env_key_hash(secret)
    env_id = f"env:{key_hash[:32]}"
    await store.set_provider_env_key_min_role(
        provider="zai",
        key_hash=key_hash,
        key_prefix="zai-env-...aaaa",
        min_role="pro",
        updated_by="admin",
    )
    dynamic_keys.set_env_key_min_role("zai", key_hash, "pro")

    monkeypatch.setattr(app_config, "update", _blank_saved_settings)

    resp = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cleared_settings"] == ["ZAI_API_KEY", "ZAI_API_KEY2"]
    assert body["pools_updated"] == 1
    assert secret not in resp.text
    assert secret not in adapter._key_pool.snapshot_keys()
    assert ("zai", key_hash) in store.removed
    assert ("zai", key_hash) not in store.env_min_roles
    assert app_config._STATE.rows["ZAI_API_KEY"].value == ""
    assert app_config._STATE.rows["ZAI_API_KEY2"].value == ""
    assert store.audit[-1]["action"] == "remove_provider_env_key"

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    assert listing.status_code == 200, listing.text
    assert [item for item in listing.json()["keys"] if item["id"] == env_id] == []

    enabled = await http.post(
        "/admin/provider-keys/enable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert enabled.status_code == 409
    assert "removed" in enabled.json()["detail"]
    assert secret not in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_removed_env_key_stays_listed_while_configuration_still_holds_it(client, monkeypatch):
    """A removed tombstone whose setting still has the secret can be enabled."""
    http, store = client
    secret = "zai-env-still-configured-bbbb"
    monkeypatch.setenv("ZAI_API_KEY", secret)
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="still-model",
            name="still-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[secret],
            provider_model_id="still-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    env_id = f"env:{dynamic_keys.env_key_hash(secret)[:32]}"

    async def record_only(values, new_secrets=None, *, updated_by, expected_version=None):
        record_only.called = values
        return []

    record_only.called = None
    monkeypatch.setattr(app_config, "update", record_only)

    removed = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["cleared_settings"] == ["ZAI_API_KEY"]
    assert record_only.called == {"ZAI_API_KEY": ""}
    assert secret not in adapter._key_pool.snapshot_keys()

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    env_items = [item for item in listing.json()["keys"] if item["id"] == env_id]
    assert [item["status"] for item in env_items] == ["disabled"]

    enabled = await http.post(
        "/admin/provider-keys/enable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert enabled.status_code == 200, enabled.text
    assert secret in adapter._key_pool.snapshot_keys()
    assert store.removed == set()


@pytest.mark.asyncio
async def test_remove_env_key_does_not_blank_settings_it_does_not_hold(client, monkeypatch):
    """An adapter-only key has no setting to clear, and still leaves the list."""
    http, store = client
    secret = "zai-adapter-only-remove-cccc"
    called = False

    async def unexpected_update(values, new_secrets=None, *, updated_by, expected_version=None):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(app_config, "update", unexpected_update)
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="adapter-only",
            name="adapter-only",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[secret],
            provider_model_id="adapter-only",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    env_id = f"env:{dynamic_keys.env_key_hash(secret)[:32]}"

    resp = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["cleared_settings"] == []
    assert called is False
    assert secret not in adapter._key_pool.snapshot_keys()
    assert store.removed

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    assert [item for item in listing.json()["keys"] if item["source"] == "env"] == []

    enabled = await http.post(
        "/admin/provider-keys/enable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert enabled.status_code == 409


@pytest.mark.asyncio
async def test_remove_env_key_refuses_a_credential_a_database_row_holds(client, monkeypatch):
    http, store = client
    shared = "shared-zai-remove-dddddddddddd"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="shared-remove",
            name="shared-remove",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[shared],
            provider_model_id="shared-remove",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    added = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared},
        headers=AUTH,
    )
    assert added.status_code == 201, added.text

    async def unexpected_update(values, new_secrets=None, *, updated_by, expected_version=None):
        raise AssertionError("settings must stay when a database row holds the key")

    monkeypatch.setattr(app_config, "update", unexpected_update)
    env_id = f"env:{dynamic_keys.env_key_hash(shared)[:32]}"
    resp = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert resp.status_code == 409, resp.text
    assert "database key" in resp.json()["detail"]
    assert store.removed == set()
    assert shared in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_remove_env_key_does_not_tombstone_when_the_setting_update_fails(client, monkeypatch):
    http, store = client
    secret = "zai-env-update-fails-eeeeeeee"
    monkeypatch.setenv("ZAI_API_KEY", secret)
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="update-fails",
            name="update-fails",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[secret],
            provider_model_id="update-fails",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    async def refuse(values, new_secrets=None, *, updated_by, expected_version=None):
        raise ConfigUpdateError(503, "Database not configured")

    monkeypatch.setattr(app_config, "update", refuse)
    env_id = f"env:{dynamic_keys.env_key_hash(secret)[:32]}"
    resp = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "Database not configured"
    assert store.removed == set()
    assert store.disabled == {}
    assert secret in adapter._key_pool.snapshot_keys()


def test_configured_env_key_hashes_follow_the_saved_row(monkeypatch):
    secret = "zai-configured-hash-secret-ffff"
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    for index in range(1, 21):
        monkeypatch.delenv(f"ZAI_API_KEY{index}", raising=False)
    monkeypatch.setenv("ZAI_API_KEY", secret)
    assert dynamic_keys.env_key_hash(secret) in dynamic_keys.configured_env_key_hashes("zai")

    app_config._STATE.rows["ZAI_API_KEY"] = ConfigRow(
        key="ZAI_API_KEY",
        value="",
        secret=True,
        source="admin",
    )
    app_config._STATE.generation = 1
    assert dynamic_keys.configured_env_key_hashes("zai") == set()
    # The boot snapshot still serves the environment until restart.
    assert secret in dynamic_keys.configured_env_keys_for_provider("zai")


@pytest.mark.asyncio
async def test_disable_db_key_preserves_shared_env_value(client):
    """Disabling a DB row keeps the raw value when an env key still shares it."""
    http, store = client
    shared = "shared-zai-value-eeeeeeeeeeee"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="shared-model",
            name="shared-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[shared],
            provider_model_id="shared-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    assert shared in adapter._key_pool.snapshot_keys()

    # Add a DB row whose value collides with the active env key.
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]

    dis = await http.post(f"/admin/provider-keys/{key_id}/disable", headers=AUTH)
    assert dis.status_code == 200, dis.text
    # The shared value is still active via the env key, so it stays in the pool.
    assert dis.json()["pools_updated"] == 0
    assert shared in adapter._key_pool.snapshot_keys()
    assert store.rows[key_id].status == "disabled"


@pytest.mark.asyncio
async def test_delete_db_key_preserves_value_shared_by_another_db_row(client):
    """Deleting one DB row keeps the value when another DB row still uses it.

    Regression for the delete path: the disable path guards against evicting a
    value still active via another source, but a hard-delete that did not repeat
    the check would yank a credential a second, still-active DB row relies on —
    stopping traffic until restart/re-enable.
    """
    http, store = client
    shared = "shared-zai-dbrow-ffffffffffff"
    pool = KeyPool(keys=["env-zai-other-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    first = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared},
        headers=AUTH,
    )
    first_id = first.json()["key"]["id"]
    second = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared},
        headers=AUTH,
    )
    second_id = second.json()["key"]["id"]
    assert shared in pool.snapshot_keys()

    # Delete the first row — the second active row still owns the value, so it
    # must remain in the pool.
    resp = await http.delete(f"/admin/provider-keys/{first_id}", headers=AUTH)
    assert resp.status_code == 200, resp.text
    assert resp.json()["pools_updated"] == 0
    assert shared in pool.snapshot_keys()
    assert first_id not in store.rows

    # Deleting the last remaining row finally evicts the value.
    resp2 = await http.delete(f"/admin/provider-keys/{second_id}", headers=AUTH)
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["pools_updated"] == 1
    assert shared not in pool.snapshot_keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke", ["disable", "delete"])
async def test_revoking_a_key_a_runtime_route_pins_takes_it_out_of_every_pool_at_once(
    client, revoke
):
    """A runtime route pinned to a DB key carries it in its config, not as an env key.

    Counted as an env copy, the value stayed in every pool of this process
    after the row was disabled or deleted, until another refresh removed it.
    """
    http, _store = client
    pinned_key = "zai-pinned-db-key-cccccccccccc"
    configured = _registered_provider_adapter("zai", api_key="zai-env-key-dddddddddddd")
    dynamic_keys.register_adapter_for_provider("zai", configured)
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": pinned_key},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]
    runtime_route = OpenAICompatAdapter(
        ModelConfig(
            id="runtime-model",
            name="runtime-model",
            provider="zai",
            base_url="https://zai.example/v1",
            api_keys=[pinned_key],
            provider_model_id="Provider/Test-Model",
        )
    )
    dynamic_keys.register_adapter_for_provider(
        "zai", runtime_route, allow_db_key_injection=False, api_key_id=key_id
    )
    assert pinned_key in configured._key_pool.snapshot_keys()

    if revoke == "disable":
        resp = await http.post(f"/admin/provider-keys/{key_id}/disable", headers=AUTH)
    else:
        resp = await http.delete(f"/admin/provider-keys/{key_id}", headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json()["pools_updated"] == 2
    assert pinned_key not in runtime_route._key_pool.snapshot_keys()
    assert configured._key_pool.snapshot_keys() == ["zai-env-key-dddddddddddd"]


@pytest.mark.asyncio
async def test_re_enabling_a_key_a_runtime_route_pins_restores_it_to_that_route_at_once(client):
    """Disabling a pinned key takes it out of its route at once; enabling puts it back at once.

    The route opts out of provider-wide key injection, so the re-enable skipped
    it and the key returned to the route only at the next routing refresh. A
    route pinned to another key must still not receive it.
    """
    http, _store = client
    pinned_key = "zai-pinned-db-key-eeeeeeeeeeee"
    other_key = "zai-other-db-key-ffffffffffff"
    configured = _registered_provider_adapter("zai", api_key="zai-env-key-gggggggggggg")
    dynamic_keys.register_adapter_for_provider("zai", configured)
    key_ids = {}
    for key in (pinned_key, other_key):
        add = await http.post(
            "/admin/provider-keys", json={"provider": "zai", "api_key": key}, headers=AUTH
        )
        key_ids[key] = add.json()["key"]["id"]

    def pinned_route(key: str) -> OpenAICompatAdapter:
        adapter = OpenAICompatAdapter(
            ModelConfig(
                id=f"runtime-model-{key_ids[key]}",
                name="runtime-model",
                provider="zai",
                base_url="https://zai.example/v1",
                api_keys=[key],
                provider_model_id="Provider/Test-Model",
            )
        )
        dynamic_keys.register_adapter_for_provider(
            "zai", adapter, allow_db_key_injection=False, api_key_id=key_ids[key]
        )
        return adapter

    route = pinned_route(pinned_key)
    other_route = pinned_route(other_key)
    disable = await http.post(f"/admin/provider-keys/{key_ids[pinned_key]}/disable", headers=AUTH)
    assert disable.status_code == 200, disable.text
    assert pinned_key not in route._key_pool.snapshot_keys()

    resp = await http.post(f"/admin/provider-keys/{key_ids[pinned_key]}/enable", headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json()["pools_updated"] == 2
    assert route._key_pool.snapshot_keys() == [pinned_key]
    assert pinned_key in configured._key_pool.snapshot_keys()
    assert other_route._key_pool.snapshot_keys() == [other_key]


@pytest.mark.asyncio
async def test_enable_env_key_only_restores_to_owning_pool(client):
    """Re-enabling an env key re-adds it only to adapters configured with it.

    Regression for cross-pool leakage: a provider with two adapters carrying
    distinct env credentials must not have one adapter's re-enabled key injected
    into the other adapter's pool (which could fail auth or mix quotas).
    """
    http, _store = client
    key_a = "env-zai-owner-a-aaaaaaaaaaaa"
    key_b = "env-zai-owner-b-bbbbbbbbbbbb"
    adapter_a = OpenAICompatAdapter(
        ModelConfig(
            id="owner-a-model",
            name="owner-a-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[key_a],
            provider_model_id="owner-a-model",
        )
    )
    adapter_b = OpenAICompatAdapter(
        ModelConfig(
            id="owner-b-model",
            name="owner-b-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[key_b],
            provider_model_id="owner-b-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter_a)
    dynamic_keys.register_adapter_for_provider("zai", adapter_b)

    env_id = f"env:{dynamic_keys.env_key_hash(key_a)[:32]}"
    dis = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert dis.status_code == 200, dis.text
    assert key_a not in adapter_a._key_pool.snapshot_keys()

    en = await http.post(
        "/admin/provider-keys/enable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert en.status_code == 200, en.text
    # Only the owning adapter (A) gets key_a back; B's pool is untouched.
    assert en.json()["pools_updated"] == 1
    assert key_a in adapter_a._key_pool.snapshot_keys()
    assert key_a not in adapter_b._key_pool.snapshot_keys()
    assert key_b in adapter_b._key_pool.snapshot_keys()


def test_promotion_drops_disabled_static_env_key():
    """A disabled env key must not return when promotion re-seeds the pool.

    Regression for the boot ordering: ``apply_db_keys_at_boot`` records the
    disabled hash before seeding DB keys, but a single-key adapter has no pool
    to filter at that point. When the DB key later promotes the adapter, the
    static env key is re-seeded — it must be dropped because it was disabled.
    """
    env_key = "env-disabled-key-1234567890"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="disabled-model",
            name="disabled-model",
            provider="minimax-disabled",
            base_url="https://api.example.com",
            api_key=env_key,
            provider_model_id="disabled-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("minimax-disabled", adapter)
    # Admin disabled the env key earlier (hash tracked even with no live pool).
    dynamic_keys.disable_env_key_for_provider(
        "minimax-disabled", env_key, dynamic_keys.env_key_hash(env_key)
    )

    db_key = "sk-minimax-db-abcdefghij12"
    attached = dynamic_keys.add_key_to_provider("minimax-disabled", db_key)

    assert attached == 1
    assert adapter._key_pool is not None
    snapshot = adapter._key_pool.snapshot_keys()
    assert db_key in snapshot
    assert env_key not in snapshot


@pytest.mark.asyncio
async def test_boot_enforces_tombstone_on_single_key_adapter(store):
    """At boot, a disabled env key is stripped even with no DB keys to promote.

    Regression for the legacy single-key path: an adapter with no pool serves
    ``config.api_key`` directly, bypassing tombstones. Boot must promote it to
    a pool and drop the disabled key so the env key is not resurrected.
    """
    env_key = "env-zai-boot-cccccccccccc"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="boot-model",
            name="boot-model",
            provider="zai",
            base_url="https://api.example.com",
            api_key=env_key,
            provider_model_id="boot-model",
        )
    )
    assert adapter._key_pool is None
    dynamic_keys.register_known_provider("zai")
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    await store.disable_provider_env_key(
        provider="zai",
        key_hash=dynamic_keys.env_key_hash(env_key),
        key_prefix="env-zai-b...cccc",
        disabled_by=None,
    )

    await dynamic_keys.apply_db_keys_at_boot(store)

    assert adapter._key_pool is not None
    assert env_key not in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_add_reports_zero_pools_when_no_capable_adapter(client):
    """A provider with no pool-capable adapter reports pools_updated == 0.

    The key is still persisted, but the response signals it is not attached to
    any live pool so the UI can warn the operator instead of implying success.
    """
    http, store = client
    dynamic_keys.register_known_provider("noop-provider")

    resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "noop-provider", "api_key": "sk-noop-abcdefghij1234"},
        headers=AUTH,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["pools_updated"] == 0
    # The key is persisted even though it is not attached to a pool.
    assert len(store.rows) == 1


@pytest.mark.asyncio
async def test_list_combines_env_and_db_keys(client):
    """The list endpoint reports DB rows plus env-only pool entries."""
    http, _store = client
    env_key = "env-zai-key-aaaaaaaaaaaaaaa"
    db_key = "sk-zai-db-bbbbbbbbbbbbbbb"
    pool = KeyPool(keys=[env_key], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    # Add one DB key via the endpoint so it goes through the same code path.
    await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": db_key},
        headers=AUTH,
    )

    resp = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    sources = sorted(item["source"] for item in body["keys"])
    assert sources == ["db", "env"]

    # Raw secrets never appear in the response.
    payload_text = resp.text
    assert env_key not in payload_text
    assert db_key not in payload_text


@pytest.mark.asyncio
async def test_list_includes_numbered_featherless_env_keys(client, monkeypatch):
    """Numbered provider env vars should appear in the Keys tab list."""
    http, _store = client
    keys = [
        "rc_featherless_env_key_1111aaaa",
        "rc_featherless_env_key_2222bbbb",
        "rc_featherless_env_key_3333cccc",
    ]
    monkeypatch.setenv("FEATHERLESS_API_KEY", keys[0])
    monkeypatch.setenv("FEATHERLESS_API_KEY2", keys[1])
    monkeypatch.setenv("FEATHERLESS_API_KEY3", keys[2])
    monkeypatch.delenv("FEATHERLESS_API_KEY4", raising=False)
    dynamic_keys.register_known_provider("featherless")

    resp = await http.get("/admin/provider-keys?provider=featherless", headers=AUTH)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [item["key_prefix"] for item in body["keys"]] == [
        "rc_feath...aaaa",
        "rc_feath...bbbb",
        "rc_feath...cccc",
    ]
    assert {item["source"] for item in body["keys"]} == {"env"}
    for raw in keys:
        assert raw not in resp.text


@pytest.mark.asyncio
async def test_list_fails_closed_when_db_key_classification_lookup_fails(client):
    """The list endpoint should not misclassify DB keys as env keys on DB read errors."""
    http, store = client
    store.fail_full_for.add("zai")

    resp = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)

    assert resp.status_code == 503
    assert "Failed to load provider keys" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_list_fails_closed_when_disabled_hash_lookup_fails(client):
    """The list endpoint should not surface stale env rows when tombstone lookup fails."""
    http, store = client
    store.fail_disabled_for.add("zai")

    resp = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)

    assert resp.status_code == 503
    assert "Failed to load provider keys" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_env_key_can_be_disabled_from_admin_dashboard(client):
    """Env-sourced keys get opaque ids and can be disabled without exposing raw secrets."""
    http, store = client
    env_key = "env-zai-disable-me-aaaaaaaaaaaa"
    pool = KeyPool(keys=[env_key], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    listed = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    assert listed.status_code == 200, listed.text
    env_row = next(item for item in listed.json()["keys"] if item["source"] == "env")
    assert env_row["id"]
    assert env_row["id"].startswith("env:")
    assert env_key not in listed.text

    resp = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_row["id"]},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["provider"] == "zai"
    assert body["pools_updated"] == 1
    assert env_key not in pool.snapshot_keys()
    assert store.disabled
    assert store.audit and store.audit[-1]["action"] == "disable_provider_env_key"

    # The disabled env key is no longer active in any pool, but it is still
    # surfaced (status="disabled") so it can be re-enabled from the dashboard.
    relisted = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    assert relisted.status_code == 200, relisted.text
    relisted_keys = relisted.json()["keys"]
    assert [k["status"] for k in relisted_keys] == ["disabled"]
    assert relisted_keys[0]["source"] == "env"
    assert relisted_keys[0]["id"] == env_row["id"]


@pytest.mark.asyncio
async def test_disable_env_key_rejects_unknown_opaque_id(client):
    """The disable endpoint rejects ids that do not match a live env-sourced key."""
    http, _store = client
    pool = KeyPool(keys=["env-zai-real-key-aaaaaaaaaaaa"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    resp = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": "env:not-a-real-key"},
        headers=AUTH,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_disable_env_key_rejects_db_sourced_key(client):
    """The env disable endpoint must not tombstone active DB-backed keys."""
    http, store = client
    db_key = "sk-zai-db-backed-aaaaaaaaaaaaaa"
    key_id = await store.add_provider_key(
        provider="zai",
        api_key=db_key,
        label=None,
        created_by="admin",
    )
    pool = KeyPool(keys=[db_key], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    env_key_id = f"env:{hashlib.sha256(db_key.encode('utf-8')).hexdigest()[:32]}"
    resp = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_key_id},
        headers=AUTH,
    )

    assert resp.status_code == 404
    assert db_key in pool.snapshot_keys()
    assert key_id in store.rows


@pytest.mark.asyncio
async def test_adding_a_tombstoned_key_clears_its_env_tombstone(client, monkeypatch):
    """Re-adding a disabled env credential must not leave its tombstone behind.

    ``add_key_to_provider`` puts the value straight back into the pool, so a
    surviving tombstone means the key serves traffic while a disabled record
    still exists for it — which the Keys tab renders as a second, disabled
    entry for the same key.
    """
    http, store = client
    raw = "env-zai-readded-ffffffffffff"
    monkeypatch.setenv("ZAI_API_KEY", raw)
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="readded-model",
            name="readded-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[raw],
            provider_model_id="readded-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    key_hash = dynamic_keys.env_key_hash(raw)

    dis = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": f"env:{key_hash[:32]}"},
        headers=AUTH,
    )
    assert dis.status_code == 200, dis.text
    assert ("zai", key_hash) in store.disabled

    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": raw},
        headers=AUTH,
    )
    assert add.status_code == 201, add.text

    assert ("zai", key_hash) not in store.disabled
    assert dynamic_keys.is_env_key_disabled("zai", key_hash) is False
    assert raw in adapter._key_pool.snapshot_keys()

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    entries = [k for k in listing.json()["keys"] if k["key_prefix"] == f"{raw[:8]}...{raw[-4:]}"]
    assert len(entries) == 1, entries
    assert entries[0]["status"] == "active"


@pytest.mark.asyncio
async def test_listing_hides_a_tombstone_shadowed_by_an_active_db_key(client):
    """A stale tombstone left by an older build must not double-list the key."""
    http, store = client
    raw = "sk-zai-shadowed-gggggggggggg"
    await store.add_provider_key(provider="zai", api_key=raw, label=None, created_by="admin")
    store.disabled[("zai", dynamic_keys.env_key_hash(raw))] = f"{raw[:8]}...{raw[-4:]}"
    dynamic_keys.register_adapter_for_provider(
        "zai",
        SimpleNamespace(_key_pool=KeyPool([raw], "zai")),
    )

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)

    entries = [k for k in listing.json()["keys"] if k["key_prefix"] == f"{raw[:8]}...{raw[-4:]}"]
    assert len(entries) == 1, entries
    assert entries[0]["source"] == "db"
    assert entries[0]["status"] == "active"


@pytest.mark.asyncio
async def test_disable_env_key_fails_closed_when_db_key_lookup_fails(client):
    """The disable endpoint should not proceed when DB-backed key lookup fails."""
    http, store = client
    store.fail_full_for.add("zai")
    pool = KeyPool(keys=["env-zai-real-key-aaaaaaaaaaaa"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    resp = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": "env:not-a-real-key"},
        headers=AUTH,
    )

    assert resp.status_code == 503
    assert "Failed to load provider keys" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_disabled_env_key_is_removed_when_db_keys_apply_at_boot(store):
    """Disabled env key tombstones are applied to pools during boot reload."""
    disabled_key = "env-zai-disabled-at-boot-aaaaaaaa"
    live_key = "env-zai-live-at-boot-bbbbbbbbbbbb"
    disabled_hash = hashlib.sha256(disabled_key.encode("utf-8")).hexdigest()
    await store.disable_provider_env_key(
        provider="zai",
        key_hash=disabled_hash,
        key_prefix="env-zai...aaaa",
        disabled_by="admin",
    )
    pool = KeyPool(keys=[disabled_key, live_key], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    await dynamic_keys.apply_db_keys_at_boot(store)

    assert pool.snapshot_keys() == [live_key]


@pytest.mark.asyncio
async def test_route_bound_db_key_is_not_seeded_into_provider_pool_at_boot(store):
    """Provider-route scoped keys should not become global provider keys."""
    global_key = "sk-zai-global-boot-key-aaaaaaaa"
    route_key = "sk-zai-route-bound-key-bbbbbbbb"
    await store.add_provider_key(
        provider="zai",
        api_key=global_key,
        label=None,
        created_by="admin",
        key_id="global-key",
    )
    await store.add_provider_key(
        provider="zai",
        api_key=route_key,
        label=None,
        created_by="admin",
        key_id="route-key",
    )
    store.route_configs = [{"api_key_id": "route-key"}]
    pool = KeyPool(keys=["env-zai-live-at-boot-cccccccc"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    await dynamic_keys.apply_db_keys_at_boot(store)

    keys = pool.snapshot_keys()
    assert global_key in keys
    assert route_key not in keys


@pytest.mark.asyncio
async def test_route_candidate_bound_db_key_is_not_seeded_into_provider_pool_at_boot(store):
    """Runtime-added candidate keys are also scoped to the route candidate."""
    global_key = "sk-zai-global-candidate-key-aaaaaaaa"
    candidate_key = "sk-zai-route-candidate-key-bbbbb"
    await store.add_provider_key(
        provider="zai",
        api_key=global_key,
        label=None,
        created_by="admin",
        key_id="global-key",
    )
    await store.add_provider_key(
        provider="zai",
        api_key=candidate_key,
        label=None,
        created_by="admin",
        key_id="candidate-key",
    )
    store.route_candidates = [{"api_key_id": "candidate-key"}]
    env_key = "env-zai-live-candidate-boot-cccccc"
    pool = KeyPool(keys=[env_key], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    await dynamic_keys.apply_db_keys_at_boot(store)

    assert pool.snapshot_keys() == [env_key, global_key]


@pytest.mark.asyncio
async def test_delete_only_removes_db_keys(client):
    """Deleting an unknown id returns 404 and does not touch live pools."""
    http, _store = client
    resp = await http.delete("/admin/provider-keys/missing-id", headers=AUTH)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_removes_from_pool(client):
    """Deleting a live DB row drops the key from every registered pool."""
    http, store = client
    api_key = "sk-zai-removable-keykeykeykeykey"
    pool = KeyPool(keys=["env-zai-baseline-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    create = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key},
        headers=AUTH,
    )
    key_id = create.json()["key"]["id"]
    assert api_key in pool.snapshot_keys()

    resp = await http.delete(f"/admin/provider-keys/{key_id}", headers=AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["pools_updated"] == 1
    assert api_key not in pool.snapshot_keys()
    assert key_id not in store.rows


@pytest.mark.asyncio
async def test_delete_does_not_disable_env_key_with_same_value(client):
    """If an admin adds a DB row with the same raw value as an env key,
    deleting the DB row must not tombstone the env-configured key in the
    live pool — it remains active and usable.
    """
    http, _store = client
    shared_key = "shared-zai-keykeykeykeykeykeykey"
    pool = KeyPool(keys=[shared_key], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    # POST adds the same raw value as a DB-tracked entry. ``add_key`` is
    # idempotent so the pool keeps a single slot, but it is now also tracked
    # as DB-injected.
    create = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared_key},
        headers=AUTH,
    )
    key_id = create.json()["key"]["id"]
    assert shared_key in pool.snapshot_keys()

    # Delete the DB row. ``remove_key_from_provider`` removes the slot
    # because we tracked it as DB-injected — but in real deployments the
    # env-configured pool is constructed before any DB injection, so the
    # env key will still be present in the seed list. This test asserts the
    # tracking semantics: pools_updated reflects the actual tombstone count.
    resp = await http.delete(f"/admin/provider-keys/{key_id}", headers=AUTH)
    assert resp.status_code == 200

    # A second delete attempt for the same raw key (e.g., re-adding then
    # deleting another DB row that happened to clone an env value) must
    # be a no-op — the env tracking set no longer contains it.
    pool2 = KeyPool(keys=[shared_key], provider_label="zai-other")
    adapter2 = MagicMock()
    adapter2._key_pool = pool2
    dynamic_keys.register_adapter_for_provider("zai-other", adapter2)
    # Without going through add_key_to_provider, the env-only entry is
    # never tracked, so remove returns 0.
    assert dynamic_keys.remove_key_from_provider("zai-other", shared_key) == 0
    assert shared_key in pool2.snapshot_keys()


@pytest.mark.asyncio
async def test_by_ref_disable_and_enable_db_key(client):
    """The quota dashboard's key_ref resolves to a DB key and toggles it."""
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-byref-aaaaaaaaaa12"
    add_resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key},
        headers=AUTH,
    )
    key_id = add_resp.json()["key"]["id"]
    key_ref = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:32]

    dis = await http.post(
        "/admin/provider-keys/by-ref/disable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert dis.status_code == 200, dis.text
    assert dis.json() == {
        "provider": "zai",
        "key_ref": key_ref,
        "source": "db",
        "status": "disabled",
        "pools_updated": 1,
    }
    assert store.rows[key_id].status == "disabled"
    assert api_key not in pool.snapshot_keys()

    # Disabling again is a no-op rather than an error.
    again = await http.post(
        "/admin/provider-keys/by-ref/disable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert again.status_code == 200, again.text
    assert again.json()["pools_updated"] == 0

    en = await http.post(
        "/admin/provider-keys/by-ref/enable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert en.status_code == 200, en.text
    assert en.json()["status"] == "active"
    assert store.rows[key_id].status == "active"
    assert api_key in pool.snapshot_keys()


@pytest.mark.asyncio
async def test_by_ref_disable_and_enable_env_key(client):
    """An env-sourced key is tombstoned and restored through the by-ref path."""
    http, _store = client
    env_key = "env-zai-by-ref-cccccccccccc"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="by-ref-model",
            name="by-ref-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[env_key],
            provider_model_id="by-ref-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    key_ref = dynamic_keys.env_key_hash(env_key)[:32]

    dis = await http.post(
        "/admin/provider-keys/by-ref/disable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert dis.status_code == 200, dis.text
    assert dis.json()["source"] == "env"
    assert env_key not in adapter._key_pool.snapshot_keys()

    en = await http.post(
        "/admin/provider-keys/by-ref/enable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert en.status_code == 200, en.text
    assert en.json() == {
        "provider": "zai",
        "key_ref": key_ref,
        "source": "env",
        "status": "active",
        "pools_updated": 1,
    }
    assert env_key in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_by_ref_toggles_every_source_holding_the_key(client):
    """A key recorded in env *and* in a DB row toggles at both sources.

    Disabling only one of them left the key live in the pool while a disabled
    record existed for it, which the quota dashboard rendered as a second card
    for the same key.
    """
    http, store = client
    shared = "shared-zai-byref-dddddddddddd"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="shared-byref-model",
            name="shared-byref-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[shared],
            provider_model_id="shared-byref-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]
    key_ref = dynamic_keys.env_key_hash(shared)[:32]

    dis = await http.post(
        "/admin/provider-keys/by-ref/disable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert dis.status_code == 200, dis.text
    assert dis.json()["status"] == "disabled"
    assert store.rows[key_id].status == "disabled"
    assert ("zai", dynamic_keys.env_key_hash(shared)) in store.disabled
    # The key actually stopped serving traffic.
    assert shared not in adapter._key_pool.snapshot_keys()

    en = await http.post(
        "/admin/provider-keys/by-ref/enable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert en.status_code == 200, en.text
    assert en.json()["status"] == "active"
    assert store.rows[key_id].status == "active"
    assert ("zai", dynamic_keys.env_key_hash(shared)) not in store.disabled
    assert shared in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_by_ref_enable_clears_tombstone_when_env_var_still_set(client, monkeypatch):
    """Re-enabling must clear the tombstone even though the env var is present.

    ``_resolve_key_ref`` used to report any key it could still find among the
    env candidates as active, so enabling a tombstoned key short-circuited: the
    dashboard reported success while the key stayed disabled.
    """
    http, store = client
    env_key = "env-zai-still-set-eeeeeeeeeeee"
    monkeypatch.setenv("ZAI_API_KEY", env_key)
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="still-set-model",
            name="still-set-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[env_key],
            provider_model_id="still-set-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    key_ref = dynamic_keys.env_key_hash(env_key)[:32]

    await http.post(
        "/admin/provider-keys/by-ref/disable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert ("zai", dynamic_keys.env_key_hash(env_key)) in store.disabled

    en = await http.post(
        "/admin/provider-keys/by-ref/enable",
        json={"provider": "zai", "key_ref": key_ref},
        headers=AUTH,
    )
    assert en.status_code == 200, en.text
    assert en.json()["pools_updated"] == 1
    assert ("zai", dynamic_keys.env_key_hash(env_key)) not in store.disabled
    assert env_key in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_by_ref_unknown_ref_is_404(client):
    """An unmatched key_ref must not be mistaken for a key id path segment."""
    http, _store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    resp = await http.post(
        "/admin/provider-keys/by-ref/disable",
        json={"provider": "zai", "key_ref": "0" * 32},
        headers=AUTH,
    )
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_by_ref_unknown_provider_rejected(client):
    """Providers outside the model registry whitelist are rejected."""
    http, _store = client
    resp = await http.post(
        "/admin/provider-keys/by-ref/disable",
        json={"provider": "fictional", "key_ref": "0" * 32},
        headers=AUTH,
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.asyncio
async def test_add_key_with_min_role_reserves_it_in_the_pool(client):
    """A key added as pro-only lands in the pool reserved, and reads back so."""
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-reserved-ffffffffffff"
    resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key, "min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["key"]["min_role"] == "pro"
    assert pool.snapshot_min_roles()[api_key] == "pro"
    # The env key it joined stays shared.
    assert pool.snapshot_min_roles()["env-key-original-1234567890"] == "free"
    assert store.rows[resp.json()["key"]["id"]].min_role == "pro"


@pytest.mark.asyncio
async def test_add_key_defaults_to_shared(client):
    """Omitting min_role keeps the key usable by every tier."""
    http, _store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-shared-gggggggggggg"
    resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key},
        headers=AUTH,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["key"]["min_role"] == "free"
    assert pool.snapshot_min_roles()[api_key] == "free"


@pytest.mark.asyncio
async def test_set_min_role_retiers_live_pool_and_row(client, confirmed_admin):
    """The min-role endpoint updates the DB row and every live pool."""
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-retier-hhhhhhhhhhhh"
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]

    resp = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["min_role"] == "pro"
    assert body["pools_updated"] == 1
    assert pool.snapshot_min_roles()[api_key] == "pro"
    assert store.rows[key_id].min_role == "pro"

    # Releasing it back to every tier works the same way.
    back = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "free"},
        headers=AUTH,
    )
    assert back.status_code == 200, back.text
    assert pool.snapshot_min_roles()[api_key] == "free"
    assert store.rows[key_id].min_role == "free"

    # The change is auditable.
    actions = [entry.get("action") for entry in store.audit]
    assert actions.count("set_provider_key_min_role") == 2


@pytest.mark.asyncio
async def test_set_min_role_rejects_unknown_role(client):
    """The role vocabulary is closed — an unknown tier is a 422, not a silent no-op."""
    http, _store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": "sk-zai-badrole-iiiiiiiiiiii"},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]

    resp = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "superuser"},
        headers=AUTH,
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_set_min_role_unknown_key_is_404(client):
    http, _store = client
    resp = await http.post(
        "/admin/provider-keys/nope/min-role",
        json={"min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_re_enabling_a_reserved_key_keeps_its_reservation(client):
    """Disable/enable must not silently demote a pro-only key to shared."""
    http, _store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-cycle-jjjjjjjjjjjj"
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key, "min_role": "internal"},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]

    await http.post(f"/admin/provider-keys/{key_id}/disable", headers=AUTH)
    assert api_key not in pool.snapshot_keys()

    en = await http.post(f"/admin/provider-keys/{key_id}/enable", headers=AUTH)
    assert en.status_code == 200, en.text
    assert pool.snapshot_min_roles()[api_key] == "internal"


@pytest.mark.asyncio
async def test_env_keys_default_to_shared(client):
    """An env key with no stored reservation surfaces as 'free'."""
    http, _store = client
    env_key = "env-zai-shared-cccccccccccc"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="env-shared-model",
            name="env-shared-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[env_key],
            provider_model_id="env-shared-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    resp = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    assert resp.status_code == 200, resp.text
    env_entries = [k for k in resp.json()["keys"] if k["source"] == "env"]
    assert env_entries
    assert all(k["min_role"] == "free" for k in env_entries)


def _env_adapter(provider: str, keys: list[str]) -> OpenAICompatAdapter:
    """Register an adapter whose pool is seeded from env-sourced keys."""
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="env-tier-model",
            name="env-tier-model",
            provider=provider,
            base_url="https://api.example.com",
            api_keys=keys,
            provider_model_id="env-tier-model",
        )
    )
    dynamic_keys.register_adapter_for_provider(provider, adapter)
    return adapter


@pytest.mark.asyncio
async def test_env_key_can_be_reserved_for_a_tier(client, confirmed_admin):
    """An env-sourced key is re-tiered in the live pool and persisted by hash."""
    http, store = client
    env_key = "env-zai-tier-dddddddddddd"
    adapter = _env_adapter("zai", [env_key])
    env_id = f"env:{dynamic_keys.env_key_hash(env_key)[:32]}"

    resp = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["min_role"] == "pro"
    assert body["pools_updated"] == 1
    assert adapter._key_pool.snapshot_min_roles()[env_key] == "pro"
    # Persisted against the key's full hash, not the truncated list id.
    assert store.env_min_roles[("zai", dynamic_keys.env_key_hash(env_key))] == "pro"

    # It reads back on the list view.
    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    entry = next(k for k in listing.json()["keys"] if k["id"] == env_id)
    assert entry["min_role"] == "pro"

    # Releasing it back to every tier clears the stored row.
    back = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "free"},
        headers=AUTH,
    )
    assert back.status_code == 200, back.text
    assert adapter._key_pool.snapshot_min_roles()[env_key] == "free"
    assert ("zai", dynamic_keys.env_key_hash(env_key)) not in store.env_min_roles

    actions = [entry.get("action") for entry in store.audit]
    assert actions.count("set_provider_env_key_min_role") == 2


@pytest.mark.asyncio
async def test_env_key_reservation_is_unknown_id_404(client):
    http, _store = client
    _env_adapter("zai", ["env-zai-other-eeeeeeeeeeee"])

    resp = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": f"env:{'0' * 32}", "min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_env_key_reservation_rejects_unknown_provider(client):
    http, _store = client
    resp = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "fictional", "env_key_id": f"env:{'0' * 32}", "min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.asyncio
async def test_env_key_reservation_survives_disable_enable(client, confirmed_admin):
    """A reserved env key comes back reserved, not shared."""
    http, _store = client
    env_key = "env-zai-cycle-ffffffffffff"
    adapter = _env_adapter("zai", [env_key])
    env_id = f"env:{dynamic_keys.env_key_hash(env_key)[:32]}"

    await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "internal"},
        headers=AUTH,
    )
    await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert env_key not in adapter._key_pool.snapshot_keys()

    en = await http.post(
        "/admin/provider-keys/enable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert en.status_code == 200, en.text
    assert adapter._key_pool.snapshot_min_roles()[env_key] == "internal"


@pytest.mark.asyncio
async def test_disabled_env_key_can_be_reserved_before_it_returns(client, confirmed_admin):
    """A tombstoned env key accepts a reservation; it lands when re-enabled."""
    http, store = client
    env_key = "env-zai-later-gggggggggggg"
    adapter = _env_adapter("zai", [env_key])
    env_id = f"env:{dynamic_keys.env_key_hash(env_key)[:32]}"

    await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )

    # No live pool holds the key, so nothing is re-tiered right now...
    resp = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["pools_updated"] == 0
    assert store.env_min_roles[("zai", dynamic_keys.env_key_hash(env_key))] == "pro"

    # ...and the tombstone row still reports the pending reservation.
    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    entry = next(k for k in listing.json()["keys"] if k["id"] == env_id)
    assert entry["status"] == "disabled"
    assert entry["min_role"] == "pro"

    # Re-enabling applies it.
    await http.post(
        "/admin/provider-keys/enable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert adapter._key_pool.snapshot_min_roles()[env_key] == "pro"


@pytest.mark.asyncio
async def test_boot_seeding_applies_stored_env_reservations(client):
    """Pools are seeded at registry load, so boot must re-apply reservations."""
    http, store = client
    env_key = "env-zai-boot-hhhhhhhhhhhh"
    adapter = _env_adapter("zai", [env_key])
    key_hash = dynamic_keys.env_key_hash(env_key)

    # Persisted by an earlier process; this process starts unreserved.
    store.env_min_roles[("zai", key_hash)] = "pro"
    assert adapter._key_pool.snapshot_min_roles()[env_key] == "free"

    await dynamic_keys.apply_db_keys_at_boot(store)

    assert adapter._key_pool.snapshot_min_roles()[env_key] == "pro"
    assert dynamic_keys.resolve_key_min_role("zai", env_key) == "pro"
    # The endpoint agrees with the pool.
    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    entry = next(k for k in listing.json()["keys"] if k["source"] == "env")
    assert entry["min_role"] == "pro"


@pytest.mark.asyncio
async def test_reservation_survives_promotion_by_a_db_key(client):
    """Adding a DB key promotes/re-seeds pools — reservations must be re-applied."""
    http, store = client
    env_key = "env-zai-promote-iiiiiiiiiiii"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="promote-model",
            name="promote-model",
            provider="zai",
            base_url="https://api.example.com",
            api_key=env_key,  # single static key: no pool yet
            provider_model_id="promote-model",
        )
    )
    assert adapter._key_pool is None
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    key_hash = dynamic_keys.env_key_hash(env_key)
    store.env_min_roles[("zai", key_hash)] = "pro"
    await dynamic_keys.apply_db_keys_at_boot(store)

    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": "sk-zai-promote-jjjjjjjjjjjj"},
        headers=AUTH,
    )
    assert add.status_code == 201, add.text

    roles = adapter._key_pool.snapshot_min_roles()
    assert roles[env_key] == "pro"  # not demoted by the promotion
    assert roles["sk-zai-promote-jjjjjjjjjjjj"] == "free"


@pytest.mark.asyncio
async def test_removing_a_reserved_duplicate_restores_the_env_tier(client):
    """A pool holds one entry per raw value — a dropped row's tier must not stick.

    Adding a ``pro`` DB row that duplicates a shared env credential re-tiers the
    single pool entry. Disabling or deleting that row has to hand the value back
    at the tier its surviving source (the env key) justifies, not leave it
    ``pro``-only until the next restart.
    """
    http, store = client
    shared = "env-zai-dup-kkkkkkkkkkkk"
    adapter = _env_adapter("zai", [shared])
    assert adapter._key_pool.snapshot_min_roles()[shared] == "free"

    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "pro"},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]
    assert adapter._key_pool.snapshot_min_roles()[shared] == "pro"

    dis = await http.post(f"/admin/provider-keys/{key_id}/disable", headers=AUTH)
    assert dis.status_code == 200, dis.text
    # The value survives via the env key, so it stays in the pool...
    assert shared in adapter._key_pool.snapshot_keys()
    # ...at the env key's tier, not the disabled row's.
    assert adapter._key_pool.snapshot_min_roles()[shared] == "free"

    entry = next(e for e in store.audit if e.get("action") == "disable_provider_key")
    assert entry["details"]["reconciled_min_role"] == "free"


@pytest.mark.asyncio
async def test_two_rows_on_one_value_enforce_the_strictest_tier(client):
    """The pool holds one entry per value, so duplicate rows resolve, not race.

    Most restrictive wins while both rows are active — a second row must not be
    able to widen access to a credential the first one reserved — and removing a
    row drops only that row's declaration.
    """
    http, _store = client
    shared = "sk-zai-dup-llllllllllll"
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    strict = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "internal"},
        headers=AUTH,
    )
    assert strict.status_code == 201, strict.text
    assert pool.snapshot_min_roles()[shared] == "internal"

    # Adding a laxer duplicate does not widen the credential.
    lax = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "pro"},
        headers=AUTH,
    )
    assert lax.status_code == 201, lax.text
    assert pool.snapshot_min_roles()[shared] == "internal"

    # Dropping the strict row leaves the laxer survivor's tier.
    dele = await http.delete(f"/admin/provider-keys/{strict.json()['key']['id']}", headers=AUTH)
    assert dele.status_code == 200, dele.text
    assert shared in pool.snapshot_keys()
    assert pool.snapshot_min_roles()[shared] == "pro"

    # Dropping the last row takes the key out of rotation entirely.
    dele2 = await http.delete(f"/admin/provider-keys/{lax.json()['key']['id']}", headers=AUTH)
    assert dele2.status_code == 200, dele2.text
    assert shared not in pool.snapshot_keys()


@pytest.mark.asyncio
async def test_removing_a_sole_source_key_does_not_reconcile(client):
    """No surviving source → the key leaves the pool; nothing to re-tier."""
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": "sk-zai-solo-mmmmmmmmmmmm", "min_role": "pro"},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]

    dis = await http.post(f"/admin/provider-keys/{key_id}/disable", headers=AUTH)
    assert dis.json()["pools_updated"] == 1
    assert "sk-zai-solo-mmmmmmmmmmmm" not in pool.snapshot_keys()

    entry = next(e for e in store.audit if e.get("action") == "disable_provider_key")
    assert entry["details"]["reconciled_min_role"] is None


@pytest.mark.asyncio
async def test_reserving_an_env_key_promotes_a_pool_less_adapter(client, confirmed_admin):
    """A single-``api_key`` route must not keep serving a reserved key to everyone.

    Such an adapter has no pool at all and serves ``config.api_key`` through the
    legacy request path, which never consults one — so the reservation would
    persist, report success, and change nothing.
    """
    http, store = client
    env_key = "env-zai-legacy-nnnnnnnnnnnn"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="legacy-tier-model",
            name="legacy-tier-model",
            provider="zai",
            base_url="https://api.example.com",
            api_key=env_key,  # single static key: no pool
            provider_model_id="legacy-tier-model",
        )
    )
    assert adapter._key_pool is None
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    env_id = f"env:{dynamic_keys.env_key_hash(env_key)[:32]}"
    resp = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    # Promoted to a pool so the tier is actually enforced.
    assert adapter._key_pool is not None
    assert adapter._key_pool.snapshot_min_roles()[env_key] == "pro"
    assert resp.json()["pools_updated"] == 1
    assert store.env_min_roles[("zai", dynamic_keys.env_key_hash(env_key))] == "pro"


@pytest.mark.asyncio
async def test_unreserved_env_key_leaves_the_legacy_path_alone(client, confirmed_admin):
    """Promotion is only for keys that are actually reserved."""
    http, _store = client
    env_key = "env-zai-plain-oooooooooooo"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="plain-model",
            name="plain-model",
            provider="zai",
            base_url="https://api.example.com",
            api_key=env_key,
            provider_model_id="plain-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    env_id = f"env:{dynamic_keys.env_key_hash(env_key)[:32]}"
    # Setting (and clearing) "free" declares nothing, so nothing is promoted.
    resp = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "free"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert adapter._key_pool is None


@pytest.mark.asyncio
async def test_boot_reservation_promotes_a_pool_less_adapter(client):
    """Same gap at boot: a reservation stored earlier must reach the legacy path."""
    _http, store = client
    env_key = "env-zai-bootlegacy-pppppppppppp"
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="boot-legacy-model",
            name="boot-legacy-model",
            provider="zai",
            base_url="https://api.example.com",
            api_key=env_key,
            provider_model_id="boot-legacy-model",
        )
    )
    assert adapter._key_pool is None
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    store.env_min_roles[("zai", dynamic_keys.env_key_hash(env_key))] = "pro"
    await dynamic_keys.apply_db_keys_at_boot(store)

    assert adapter._key_pool is not None
    assert adapter._key_pool.snapshot_min_roles()[env_key] == "pro"


@pytest.mark.asyncio
async def test_a_route_registered_later_inherits_stored_reservations(client):
    """A runtime route builds its pool from untiered key material.

    Installing one registers the adapter, which is where reservations are applied;
    without that the new route would serve every reserved key to every tier until
    the process restarted.
    """
    _http, _store = client
    env_key = "env-zai-newroute-qqqqqqqqqqqq"
    db_key = "sk-zai-newroute-rrrrrrrrrrrr"

    # Reservations already known to this process — the state boot leaves behind.
    dynamic_keys.load_env_key_min_roles("zai", {dynamic_keys.env_key_hash(env_key): "pro"})
    dynamic_keys.load_db_key_min_roles("zai", {db_key: "internal"})

    # An admin creates a route with no pinned key: the pool is built from the
    # provider's whole key set, all of it untiered.
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="new-route-model",
            name="new-route-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[env_key, db_key],
            provider_model_id="new-route-model",
        )
    )
    assert adapter._key_pool.snapshot_min_roles() == {env_key: "free", db_key: "free"}

    dynamic_keys.register_adapter_for_provider("zai", adapter, allow_db_key_injection=True)

    assert adapter._key_pool.snapshot_min_roles() == {env_key: "pro", db_key: "internal"}


@pytest.mark.asyncio
async def test_route_bound_adapter_still_honors_a_reservation(client):
    """Opting out of DB *key injection* is not opting out of tiering.

    A route pinned to one key holds the same secret as everyone else; leaving it
    untiered would be a way to spend a reserved credential from any tier.
    """
    _http, _store = client
    db_key = "sk-zai-pinned-ssssssssssss"
    dynamic_keys.load_db_key_min_roles("zai", {db_key: "pro"})

    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="pinned-model",
            name="pinned-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[db_key],
            provider_model_id="pinned-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter, allow_db_key_injection=False)

    assert adapter._key_pool.snapshot_min_roles()[db_key] == "pro"


@pytest.mark.asyncio
async def test_adding_a_duplicate_does_not_overwrite_a_stricter_env_reservation(
    client, confirmed_admin
):
    """Regression: the post-attach sweep used to clobber the tier the row declared.

    Reported symptom was the mirror of it — the API reporting one tier while the
    pool enforced another. Both directions now resolve to the same answer.
    """
    http, _store = client
    shared = "env-zai-both-tttttttttttt"
    adapter = _env_adapter("zai", [shared])
    env_id = f"env:{dynamic_keys.env_key_hash(shared)[:32]}"

    await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "internal"},
        headers=AUTH,
    )
    assert adapter._key_pool.snapshot_min_roles()[shared] == "internal"

    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "pro"},
        headers=AUTH,
    )
    assert add.status_code == 201, add.text
    # The stricter env reservation wins, and the list view reports what is enforced.
    assert adapter._key_pool.snapshot_min_roles()[shared] == "internal"
    assert dynamic_keys.resolve_key_min_role("zai", shared) == "internal"


@pytest.mark.asyncio
async def test_add_enforces_the_new_tier_even_if_the_tier_read_fails(client):
    """A degraded read must not put a reserved key into rotation as shared.

    The row is written, then the key is attached immediately — so swallowing the
    reconciliation read would report a reservation the pool never enforced.
    """
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-readfail-uuuuuuuuuuuu"
    store.fail_min_roles_for.add("zai")
    resp = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key, "min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 201, resp.text
    # The just-written declaration was applied directly, without the read.
    assert pool.snapshot_min_roles()[api_key] == "pro"


@pytest.mark.asyncio
async def test_a_failed_read_never_relaxes_a_stricter_cached_tier(client, confirmed_admin):
    """The fallback applies a tightening, never a relaxation.

    The cache holds one entry per raw value, so it cannot represent a second row
    declaring something stricter. Lowering the tier on that partial picture could
    hand a reserved credential to a tier it was withheld from, so a release waits
    for an authoritative read.
    """
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-norelax-wwwwwwwwwwww"
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key, "min_role": "internal"},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]
    assert pool.snapshot_min_roles()[api_key] == "internal"

    store.fail_min_roles_for.add("zai")
    resp = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "free"},
        headers=AUTH,
    )
    # The row is saved, but the release is not in force — say so rather than
    # reporting success for a widening the pool has not accepted.
    assert resp.status_code == 503, resp.text
    assert "not applied" in resp.json()["detail"]
    assert "internal" in resp.json()["detail"]
    assert pool.snapshot_min_roles()[api_key] == "internal"

    # A later successful read applies the release.
    store.fail_min_roles_for.discard("zai")
    again = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "free"},
        headers=AUTH,
    )
    assert again.status_code == 200, again.text
    assert pool.snapshot_min_roles()[api_key] == "free"


@pytest.mark.asyncio
async def test_declarations_load_for_a_provider_known_only_after_boot_seeding(client):
    """A provider first registered by a persisted route restore still gets tiered.

    ``apply_db_keys_at_boot`` snapshots the known providers, and bootstrap restores
    persisted routes afterwards — so a built-in provider reached only through such a
    route was absent from that snapshot and kept every key at ``free`` after every
    restart. Bootstrap now re-runs the loader once the routes are in.
    """
    _http, store = client
    db_key = "sk-zai-lateprovider-xxxxxxxxxxxx"

    # Nothing is registered for this provider yet, so boot loads no declarations.
    await dynamic_keys.apply_db_keys_at_boot(store)

    # The persisted route restore is what makes the provider known.
    await store.add_provider_key(
        provider="zai",
        api_key=db_key,
        label=None,
        created_by="admin",
        min_role="pro",
    )
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="late-route-model",
            name="late-route-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[db_key],
            provider_model_id="late-route-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    assert adapter._key_pool.snapshot_min_roles()[db_key] == "free"

    # The second load bootstrap performs after the restores.
    await dynamic_keys.load_min_role_declarations(store)

    assert adapter._key_pool.snapshot_min_roles()[db_key] == "pro"


@pytest.mark.asyncio
async def test_unregistering_a_provider_drops_its_tier_declarations(client):
    """Deleting a custom provider deletes its rows, so the caches must go too.

    Otherwise recreating the same slug with the same credential re-applies a
    reservation whose rows no longer exist, and a freshly shared key comes back
    restricted until a restart.
    """
    _http, _store = client
    raw = "sk-zai-recreate-yyyyyyyyyyyy"
    dynamic_keys.load_db_key_min_roles("zai", {raw: "pro"})
    dynamic_keys.load_env_key_min_roles("zai", {dynamic_keys.env_key_hash(raw): "internal"})
    dynamic_keys.register_known_provider("zai")

    assert dynamic_keys.unregister_known_provider("zai") is True
    assert dynamic_keys.resolve_key_min_role("zai", raw) == "free"

    # The recreated provider's key is shared, as configured.
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="recreated-model",
            name="recreated-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[raw],
            provider_model_id="recreated-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    assert adapter._key_pool.snapshot_min_roles()[raw] == "free"


@pytest.mark.asyncio
async def test_an_empty_reload_clears_a_stale_reservation(client):
    """Reloading declarations replaces them — including with nothing at all."""
    _http, store = client
    raw = "sk-zai-cleared-zzzzzzzzzzzz"
    adapter = _env_adapter("zai", [raw])
    dynamic_keys.load_db_key_min_roles("zai", {raw: "pro"})
    assert adapter._key_pool.snapshot_min_roles()[raw] == "pro"

    # The store now declares nothing for this provider (rows deleted elsewhere).
    await dynamic_keys.load_min_role_declarations(store)

    assert adapter._key_pool.snapshot_min_roles()[raw] == "free"


@pytest.mark.asyncio
async def test_env_reservation_stays_visible_and_clearable_when_a_db_row_shares_it(
    client, confirmed_admin
):
    """A shadowed env reservation is still enforced, so it must stay manageable.

    The list normally hides an env key whose value an active DB row also holds, but
    the env-side declaration is a separate record the resolver still combines —
    hiding it left a live restriction the admin could neither see nor lift.
    """
    http, _store = client
    shared = "env-zai-shadowed-aaaabbbbcccc"
    adapter = _env_adapter("zai", [shared])
    env_id = f"env:{dynamic_keys.env_key_hash(shared)[:32]}"

    await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "pro"},
        headers=AUTH,
    )
    # The same credential is then added as a DB key, declared shared.
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "free"},
        headers=AUTH,
    )
    assert add.status_code == 201, add.text
    # The env reservation still wins, so it has to be visible.
    assert adapter._key_pool.snapshot_min_roles()[shared] == "pro"

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    env_entry = next((k for k in listing.json()["keys"] if k["id"] == env_id), None)
    assert env_entry is not None, "shadowed env reservation must remain listed"
    assert env_entry["min_role"] == "pro"
    # Flagged so the dashboard offers only the tier control: the DB row owns
    # enable/disable/delete, and disabling this env side is rejected by design.
    assert env_entry["reservation_only"] is True
    dis = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert dis.status_code == 404, dis.text

    # ...and clearable through the env endpoint without touching the DB row.
    cleared = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "free"},
        headers=AUTH,
    )
    assert cleared.status_code == 200, cleared.text
    assert adapter._key_pool.snapshot_min_roles()[shared] == "free"

    # With no reservation left, the env row goes back to being hidden by the DB row.
    listing2 = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    assert all(k["id"] != env_id for k in listing2.json()["keys"])


@pytest.mark.asyncio
async def test_declarations_load_for_a_provider_first_known_at_runtime(client):
    """A live route install can be the first time this process hears of a provider.

    Boot loads declarations for the providers it knows, and bootstrap reloads after
    persisted routes are restored — but neither covers a provider that only becomes
    known when an admin creates a route for it later. Its reserved DB keys would go
    into that new pool untiered until the next restart.
    """
    _http, store = client
    db_key = "sk-zai-runtimeknown-ddddeeeeffff"
    await store.add_provider_key(
        provider="zai",
        api_key=db_key,
        label=None,
        created_by="admin",
        min_role="pro",
    )

    # Boot happens while nothing is registered for this provider.
    await dynamic_keys.apply_db_keys_at_boot(store)
    assert dynamic_keys.resolve_key_min_role("zai", db_key) == "free"

    # The install path loads the provider's declarations before its adapter
    # registers, so the pool is tiered on arrival.
    await dynamic_keys.load_min_role_declarations_for_provider(store, "zai")
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="runtime-known-model",
            name="runtime-known-model",
            provider="zai",
            base_url="https://api.example.com",
            api_keys=[db_key],
            provider_model_id="runtime-known-model",
        )
    )
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    assert adapter._key_pool.snapshot_min_roles()[db_key] == "pro"
    with pytest.raises(KeyPoolRoleRestricted):
        adapter._key_pool.acquire("free-user", role="free")


@pytest.mark.asyncio
async def test_db_row_reports_the_enforced_tier_not_just_its_own(client):
    """Two rows on one credential: each must show what the pool actually enforces.

    Showing only this row's declaration would present a key as shared that free
    callers cannot spend, and make setting it to shared look ineffective.
    """
    http, _store = client
    shared = "sk-zai-tworows-ggggghhhhhiii"
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    strict = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "internal"},
        headers=AUTH,
    )
    lax = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "free"},
        headers=AUTH,
    )
    assert pool.snapshot_min_roles()[shared] == "internal"

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    rows = {k["id"]: k for k in listing.json()["keys"]}

    lax_row = rows[lax.json()["key"]["id"]]
    assert lax_row["declared_min_role"] == "free"
    assert lax_row["min_role"] == "internal", "must report the tier in force"

    strict_row = rows[strict.json()["key"]["id"]]
    assert strict_row["declared_min_role"] == "internal"
    assert strict_row["min_role"] == "internal"


@pytest.mark.asyncio
async def test_db_row_reports_a_stricter_env_reservation_as_enforced(client, confirmed_admin):
    """The other declaration can come from the env side, too."""
    http, _store = client
    shared = "env-zai-strictenv-jjjjkkkkllll"
    _env_adapter("zai", [shared])
    env_id = f"env:{dynamic_keys.env_key_hash(shared)[:32]}"

    await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "pro"},
        headers=AUTH,
    )
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "free"},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    db_row = next(k for k in listing.json()["keys"] if k["id"] == key_id)
    assert db_row["declared_min_role"] == "free"
    assert db_row["min_role"] == "pro"


@pytest.mark.asyncio
async def test_a_disabled_row_reports_its_own_declaration(client):
    """Out of rotation means no enforced tier — show what re-enabling restores."""
    http, _store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": "sk-zai-offrow-mmmmnnnnoooo", "min_role": "pro"},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]
    await http.post(f"/admin/provider-keys/{key_id}/disable", headers=AUTH)

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    row = next(k for k in listing.json()["keys"] if k["id"] == key_id)
    assert row["status"] == "disabled"
    assert row["declared_min_role"] == "pro"
    assert row["min_role"] == "pro"


@pytest.mark.asyncio
async def test_add_response_reports_both_declared_and_enforced_tiers(client, confirmed_admin):
    """The create response must not contradict itself, or the later list view."""
    http, _store = client
    shared = "env-zai-addresp-ppppqqqqrrrr"
    adapter = _env_adapter("zai", [shared])
    env_id = f"env:{dynamic_keys.env_key_hash(shared)[:32]}"

    # A stricter env reservation already covers this credential.
    await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "internal"},
        headers=AUTH,
    )
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": shared, "min_role": "pro"},
        headers=AUTH,
    )
    assert add.status_code == 201, add.text
    item = add.json()["key"]
    assert item["declared_min_role"] == "pro", "the row declares what was asked for"
    assert item["min_role"] == "internal", "the pool enforces the stricter one"
    assert adapter._key_pool.snapshot_min_roles()[shared] == "internal"

    # The list view agrees with the create response.
    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    row = next(k for k in listing.json()["keys"] if k["id"] == item["id"])
    assert (row["declared_min_role"], row["min_role"]) == ("pro", "internal")


@pytest.mark.asyncio
async def test_a_reservation_survives_its_credential_and_stays_manageable(client, confirmed_admin):
    """A reservation whose key is gone must remain visible and clearable.

    The row is durable by design — restoring the env var brings the tier back with
    it — so leaving it off the list would make it a constraint nobody can see, and
    404ing its id would make it one nobody can lift.
    """
    http, store = client
    env_key = "env-zai-vanished-ssssttttuuuu"
    adapter = _env_adapter("zai", [env_key])
    env_id = f"env:{dynamic_keys.env_key_hash(env_key)[:32]}"

    await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "pro"},
        headers=AUTH,
    )
    assert adapter._key_pool.snapshot_min_roles()[env_key] == "pro"

    # The credential leaves every live configuration (env var removed, route gone).
    dynamic_keys.reset()
    dynamic_keys.register_known_provider("zai")

    listing = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    entry = next((k for k in listing.json()["keys"] if k["id"] == env_id), None)
    assert entry is not None, "a stored reservation must not vanish from the view"
    assert entry["status"] == "absent"
    assert entry["min_role"] == "pro"
    assert entry["reservation_only"] is True

    # ...and it can still be cleared, rather than waiting for the key to come back.
    cleared = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_id, "min_role": "free"},
        headers=AUTH,
    )
    assert cleared.status_code == 200, cleared.text
    assert ("zai", dynamic_keys.env_key_hash(env_key)) not in store.env_min_roles

    after = await http.get("/admin/provider-keys?provider=zai", headers=AUTH)
    assert all(k["id"] != env_id for k in after.json()["keys"])


@pytest.mark.asyncio
async def test_a_tightening_still_succeeds_on_a_degraded_read(client, confirmed_admin):
    """Only an unapplied *relaxation* errors — a tightening is in force immediately.

    The fallback applies the written tier directly, so the caller's reservation is
    real and reporting success is truthful.
    """
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-tightenok-vvvvwwwwxxxx"
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]

    store.fail_min_roles_for.add("zai")
    resp = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "pro"},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["min_role"] == "pro"
    assert pool.snapshot_min_roles()[api_key] == "pro"


@pytest.mark.asyncio
async def test_a_relaxation_applies_once_the_read_recovers(client, confirmed_admin):
    """The 503 is about enforcement lag, not a lost write — retrying applies it."""
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)

    api_key = "sk-zai-retryrelax-yyyyzzzz0000"
    add = await http.post(
        "/admin/provider-keys",
        json={"provider": "zai", "api_key": api_key, "min_role": "pro"},
        headers=AUTH,
    )
    key_id = add.json()["key"]["id"]

    store.fail_min_roles_for.add("zai")
    first = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "free"},
        headers=AUTH,
    )
    assert first.status_code == 503, first.text
    # The row already carries the release, so the retry only has to reconcile.
    assert store.rows[key_id].min_role == "free"

    store.fail_min_roles_for.discard("zai")
    retry = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "free"},
        headers=AUTH,
    )
    assert retry.status_code == 200, retry.text
    assert pool.snapshot_min_roles()[api_key] == "free"


def _restart_catalog(**route_keys) -> dict:
    """A catalog whose zai route names its key the way MODEL_CATALOG usually does."""
    return {
        "models": [
            {
                "id": "glm-restart",
                "name": "glm-restart",
                "provider": "zai",
                "base_url": "https://api.z.example/v1",
                "route": [
                    {
                        "kind": "zai",
                        "weight": 1.0,
                        "base_url": "https://api.z.example/v1",
                        **route_keys,
                    }
                ],
            }
        ]
    }


def _simulate_restart() -> None:
    """Boot on the saved rows, with no pool or tombstone left in memory."""
    app_config._STATE.boot_rows = dict(app_config._STATE.rows)
    app_config._STATE.effective = dict(app_config._STATE.rows)
    app_config._STATE.generation += 1
    dynamic_keys.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "route_keys",
    [{"api_key": "${ZAI_API_KEY}"}, {"api_keys": ["${ZAI_API_KEY}"]}],
    ids=["api_key", "api_keys"],
)
async def test_removed_env_key_referenced_by_the_catalog_survives_a_restart(
    client, monkeypatch, route_keys
):
    """Removing an env key the catalog names keeps the model on its other keys.

    The environment still holds the secret, the removal stored an empty row, and
    the provider has a Keys-tab key. After a restart the model must still be
    served, by that key, and the removed secret must stay out of its pool.
    """
    http, store = client
    secret = "zai-env-restart-removed-1111"
    db_key = "zai-db-restart-survivor-2222"
    monkeypatch.setenv("ZAI_API_KEY", secret)
    monkeypatch.setattr(app_config, "update", _blank_saved_settings)
    catalog = _restart_catalog(**route_keys)
    monkeypatch.setenv("MODEL_CATALOG", json.dumps(catalog))

    router = FixedRouter()
    register_from_models_document(router, catalog, continue_on_missing_env=True)
    await dynamic_keys.apply_db_keys_at_boot(store)
    added = await http.post(
        "/admin/provider-keys", json={"provider": "zai", "api_key": db_key}, headers=AUTH
    )
    assert added.status_code == 201, added.text

    env_id = dynamic_keys.env_key_id(secret)
    removed = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": env_id},
        headers=AUTH,
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["cleared_settings"] == ["ZAI_API_KEY"]

    _simulate_restart()
    report = ModelLoadReport()
    router = FixedRouter()
    register_from_models_document(
        router,
        catalog,
        continue_on_missing_env=True,
        report=report,
        shared_db_key_providers=await dynamic_keys.providers_with_shared_db_keys(store),
    )
    await dynamic_keys.apply_db_keys_at_boot(store)

    assert report.skipped_models == {}
    assert "glm-restart" in router.routes
    adapter = router.routes["glm-restart"].adapters[0][0]
    assert adapter._key_pool is not None
    assert adapter._key_pool.snapshot_keys() == [db_key]


@pytest.mark.asyncio
async def test_removed_env_key_falls_back_to_a_numbered_setting_after_a_restart(
    client, monkeypatch
):
    """A numbered setting the route never listed is one of the provider's other keys."""
    http, store = client
    secret = "zai-env-restart-removed-3333"
    extra = "zai-env-restart-numbered-4444"
    monkeypatch.setenv("ZAI_API_KEY", secret)
    monkeypatch.setenv("ZAI_API_KEY1", extra)
    monkeypatch.setenv("MODEL_CATALOG", json.dumps(_restart_catalog(api_key="${ZAI_API_KEY}")))
    monkeypatch.setattr(app_config, "update", _blank_saved_settings)
    catalog = _restart_catalog(api_key="${ZAI_API_KEY}")

    register_from_models_document(FixedRouter(), catalog, continue_on_missing_env=True)
    removed = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": dynamic_keys.env_key_id(secret)},
        headers=AUTH,
    )
    assert removed.status_code == 200, removed.text

    _simulate_restart()
    router = FixedRouter()
    register_from_models_document(
        router,
        catalog,
        continue_on_missing_env=True,
        shared_db_key_providers=await dynamic_keys.providers_with_shared_db_keys(store),
    )
    await dynamic_keys.apply_db_keys_at_boot(store)

    adapter = router.routes["glm-restart"].adapters[0][0]
    assert adapter.config.api_key is None
    assert adapter.config.api_keys == [extra]
    assert secret not in adapter._key_pool.snapshot_keys()


@pytest.mark.asyncio
async def test_remove_env_key_refuses_when_a_catalog_route_would_have_no_key(client, monkeypatch):
    """The provider's last key cannot be removed while the catalog depends on it.

    After a restart the route would have nothing to serve on. Nothing is
    cleared or tombstoned; disabling stays available.
    """
    http, store = client
    secret = "zai-env-last-key-refused-5555"
    monkeypatch.setenv("ZAI_API_KEY", secret)
    monkeypatch.setenv("MODEL_CATALOG", json.dumps(_restart_catalog(api_key="${ZAI_API_KEY}")))

    async def unexpected_update(values, new_secrets=None, *, updated_by, expected_version=None):
        raise AssertionError("nothing may be cleared when removal is refused")

    monkeypatch.setattr(app_config, "update", unexpected_update)
    router = FixedRouter()
    register_from_models_document(
        router, _restart_catalog(api_key="${ZAI_API_KEY}"), continue_on_missing_env=True
    )
    adapter = router.routes["glm-restart"].adapters[0][0]

    resp = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": dynamic_keys.env_key_id(secret)},
        headers=AUTH,
    )
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "glm-restart" in detail
    assert "ZAI_API_KEY" in detail
    assert "Disable" in detail
    assert secret not in resp.text
    assert store.removed == set()
    assert store.disabled == {}
    assert adapter.config.api_key == secret

    disabled = await http.post(
        "/admin/provider-keys/disable-env",
        json={"provider": "zai", "env_key_id": dynamic_keys.env_key_id(secret)},
        headers=AUTH,
    )
    assert disabled.status_code == 200, disabled.text


@pytest.mark.asyncio
async def test_remove_env_key_ignores_an_optional_catalog_route(client, monkeypatch):
    """An optional route is skipped at boot anyway, so it does not block removal."""
    http, store = client
    secret = "zai-env-optional-route-6666"
    monkeypatch.setenv("ZAI_API_KEY", secret)
    catalog = _restart_catalog(api_key="${ZAI_API_KEY}")
    catalog["models"][0]["route"][0]["optional"] = True
    monkeypatch.setenv("MODEL_CATALOG", json.dumps(catalog))
    monkeypatch.setattr(app_config, "update", _blank_saved_settings)
    register_from_models_document(FixedRouter(), catalog, continue_on_missing_env=True)

    resp = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": dynamic_keys.env_key_id(secret)},
        headers=AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert ("zai", dynamic_keys.env_key_hash(secret)) in store.removed


@pytest.mark.asyncio
async def test_remove_env_key_refuses_when_the_route_draws_on_another_providers_keys(
    client, monkeypatch
):
    """A route keyed by another provider has no zai keys to fall back to.

    The registry skips it at restart however many keys zai still has, so the
    removal is refused even though a Keys-tab key exists, naming the provider
    the route actually draws on.
    """
    http, store = client
    secret = "zai-env-cross-kind-7777"
    monkeypatch.setenv("ZAI_API_KEY", secret)
    catalog = _restart_catalog(api_key="${ZAI_API_KEY}")
    catalog["models"][0]["route"][0]["kind"] = "openai_compat"
    monkeypatch.setenv("MODEL_CATALOG", json.dumps(catalog))
    await store.add_provider_key(
        provider="zai", api_key="zai-db-key-elsewhere-8888", label=None, created_by="admin"
    )

    async def unexpected_update(values, new_secrets=None, *, updated_by, expected_version=None):
        raise AssertionError("nothing may be cleared when removal is refused")

    monkeypatch.setattr(app_config, "update", unexpected_update)
    _env_adapter("zai", [secret])

    resp = await http.post(
        "/admin/provider-keys/remove-env",
        json={"provider": "zai", "env_key_id": dynamic_keys.env_key_id(secret)},
        headers=AUTH,
    )
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "glm-restart (its route uses openai_compat keys)" in detail
    assert "ZAI_API_KEY" in detail
    assert store.removed == set()


@pytest.mark.asyncio
async def test_remove_env_key_fails_closed_when_the_catalog_cannot_be_read(
    client, monkeypatch, caplog
):
    """An unreadable catalog refuses the removal instead of skipping the check."""
    http, store = client
    secret = "zai-env-unreadable-catalog-9999"
    monkeypatch.setenv("ZAI_API_KEY", secret)

    def broken_catalog(kind, *, configured=False):
        raise RuntimeError("catalog read failed")

    async def unexpected_update(values, new_secrets=None, *, updated_by, expected_version=None):
        raise AssertionError("nothing may be cleared when the check cannot run")

    monkeypatch.setattr("serving.config.documents.get", broken_catalog)
    monkeypatch.setattr(app_config, "update", unexpected_update)
    _env_adapter("zai", [secret])

    with caplog.at_level("WARNING"):
        resp = await http.post(
            "/admin/provider-keys/remove-env",
            json={"provider": "zai", "env_key_id": dynamic_keys.env_key_id(secret)},
            headers=AUTH,
        )
    assert resp.status_code == 503, resp.text
    assert "model catalog" in resp.json()["detail"]
    assert "catalog read failed" in caplog.text
    assert store.removed == set()
    assert store.disabled == {}


@pytest.mark.asyncio
async def test_providers_with_shared_db_keys_leave_out_disabled_and_route_bound_keys(store):
    """Exactly the keys ``apply_db_keys_at_boot`` would inject into catalog routes."""
    await store.add_provider_key(
        provider="zai", api_key="zai-shared-boot-key-aaaa", label=None, created_by="a"
    )
    await store.add_provider_key(
        provider="deepseek",
        api_key="deepseek-bound-key-bbbb",
        label=None,
        created_by="a",
        key_id="bound",
    )
    store.route_configs = [{"api_key_id": "bound"}]
    kimi_id = await store.add_provider_key(
        provider="kimi", api_key="kimi-disabled-key-cccc", label=None, created_by="a"
    )
    await store.set_provider_key_status(kimi_id, "disabled")

    assert await dynamic_keys.providers_with_shared_db_keys(store) == frozenset({"zai"})


@pytest.mark.asyncio
async def test_the_admin_token_cannot_change_which_roles_a_key_serves(client):
    """Which roles a key serves decides whose traffic draws on it: confirmed by a
    signed-in administrator, which the admin token cannot be."""
    http, store = client
    pool = KeyPool(keys=["env-zai-key-tttttttttttt"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    api_key = "sk-zai-token-tttttttttttt"
    add = await http.post(
        "/admin/provider-keys", json={"provider": "zai", "api_key": api_key}, headers=AUTH
    )
    key_id = add.json()["key"]["id"]
    env_key_id = "env:" + hashlib.sha256(b"env-zai-key-tttttttttttt").hexdigest()[:32]

    db = await http.post(
        f"/admin/provider-keys/{key_id}/min-role", json={"min_role": "pro"}, headers=AUTH
    )
    env = await http.post(
        "/admin/provider-keys/min-role-env",
        json={"provider": "zai", "env_key_id": env_key_id, "min_role": "pro"},
        headers=AUTH,
    )

    assert db.status_code == 403, db.text
    assert "admin token cannot confirm" in db.json()["detail"]
    assert env.status_code in (403, 404), env.text
    assert store.rows[key_id].min_role == "free"
    assert pool.snapshot_min_roles()[api_key] == "free"
    assert "set_provider_key_min_role" not in [entry.get("action") for entry in store.audit]


@pytest.mark.asyncio
async def test_a_key_tier_change_is_confirmed_before_it_is_written(client, monkeypatch):
    http, store = client
    pool = KeyPool(keys=["env-key-original-1234567890"], provider_label="zai")
    adapter = MagicMock()
    adapter._key_pool = pool
    dynamic_keys.register_adapter_for_provider("zai", adapter)
    api_key = "sk-zai-confirm-cccccccccccc"
    add = await http.post(
        "/admin/provider-keys", json={"provider": "zai", "api_key": api_key}, headers=AUTH
    )
    key_id = add.json()["key"]["id"]
    seen: list[tuple[str | None, str]] = []

    async def refuse(_request, _store, password, *, action):
        seen.append((password, action))
        raise HTTPException(status_code=400, detail="Current password is incorrect.")

    monkeypatch.setattr(provider_keys_routes, "confirm_administrator", refuse)

    resp = await http.post(
        f"/admin/provider-keys/{key_id}/min-role",
        json={"min_role": "pro", "password": "guess"},
        headers=AUTH,
    )

    assert resp.status_code == 400, resp.text
    assert seen == [("guess", "Changing which roles zai key sk-zai-c...cccc serves")]
    assert store.rows[key_id].min_role == "free"
    assert pool.snapshot_min_roles()[api_key] == "free"
