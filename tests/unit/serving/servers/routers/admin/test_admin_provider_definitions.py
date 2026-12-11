import dataclasses
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from serving.adapters import provider_registry
from serving.exceptions import AdminConfirmationRequiredError
from serving.schemas_admin import (
    CreateProviderDefinitionRequest,
    DeleteProviderDefinitionRequest,
    UpdateProviderDefinitionRequest,
)
from serving.servers.routers.admin import provider_definitions
from serving.servers.routers.admin.provider_definitions import _configured_provider_specs
from serving.storage.base import ProviderDefinitionRow
from tests.fixtures.application_documents import seed_models
from tests.fixtures.audit import ADMIN_ACTOR


class FakeProviderDefinitionStore:
    def __init__(
        self,
        rows: dict[str, ProviderDefinitionRow] | None = None,
        settings: dict[str, str] | None = None,
    ):
        self.rows = rows or {}
        self.upserts: list[dict[str, object]] = []
        self.deleted_keys: list[str] = []
        self.disabled_providers: list[str] = []
        self.settings: dict[str, str] = dict(settings or {})

    async def get_setting(self, key: str):
        if key not in self.settings:
            return None
        return {"key": key, "value": self.settings[key], "value_type": "str"}

    async def set_setting(self, key: str, value: str, value_type: str, updated_by) -> None:
        self.settings[key] = value

    async def delete_setting(self, key: str) -> bool:
        return self.settings.pop(key, None) is not None

    async def list_settings(self):
        return [{"key": key, "value": value} for key, value in self.settings.items()]

    async def get_provider_definition(self, provider: str):
        return self.rows.get(provider)

    async def list_provider_definitions(self):
        return list(self.rows.values())

    async def upsert_provider_definition(
        self,
        *,
        provider: str,
        display_name: str,
        adapter_kind: str,
        default_base_url: str,
        created_by: str | None,
        status: str = "active",
        serves_without_key: bool | None = None,
    ) -> ProviderDefinitionRow:
        self.upserts.append(
            {
                "provider": provider,
                "display_name": display_name,
                "adapter_kind": adapter_kind,
                "default_base_url": default_base_url,
                "created_by": created_by,
                "status": status,
                "serves_without_key": serves_without_key,
            }
        )
        # As the store: marked only while the provider has no key row, and kept
        # when the call does not say.
        current = self.rows.get(provider)
        if serves_without_key is None:
            keyless = bool(current and current.serves_without_key)
        else:
            keyless = serves_without_key and not self.key_rows(provider)
        row = ProviderDefinitionRow(
            provider=provider,
            display_name=display_name,
            adapter_kind=adapter_kind,
            default_base_url=default_base_url,
            status=status,
            created_at=None,  # type: ignore[arg-type]
            updated_at=None,  # type: ignore[arg-type]
            serves_without_key=keyless,
        )
        self.rows[provider] = row
        return row

    def key_rows(self, provider: str) -> list:
        """The provider's key rows: none in this store."""
        return []

    async def list_provider_keys(self, provider: str):
        return self.key_rows(provider)

    async def list_provider_keys_full(self, provider: str):
        return []

    async def list_disabled_provider_env_key_hashes(self, provider: str):
        return []

    async def delete_provider_keys_for_provider(self, provider: str) -> int:
        self.deleted_keys.append(provider)
        return 2

    async def delete_provider_definition(self, provider: str) -> bool:
        return self.rows.pop(provider, None) is not None

    async def set_provider_disabled(self, provider: str, updated_by: str | None) -> None:
        self.disabled_providers.append(provider)

    async def clear_provider_disabled(self, provider: str) -> bool:
        return False


def _console_request():
    """A request ``verify_admin_access`` admitted, as the handler reads it: its ``state``."""
    return SimpleNamespace(state=SimpleNamespace(admin_user_id="u-admin"))


def _token_request():
    """A request ``ADMIN_TOKEN`` made: no account behind it, so nothing it can confirm."""
    return SimpleNamespace(state=SimpleNamespace())


#: What deleting a built-in provider asks the administrator to confirm.
_BUILT_IN_DELETE = "Deleting a built-in provider and its routes from the model catalog"


@pytest.fixture
def confirmations(monkeypatch):
    """Confirm every guarded change, recording what was confirmed and with which password."""
    seen: list[tuple[str, str | None]] = []

    async def confirm(_request, _store, password, *, action):
        seen.append((action, password))

    monkeypatch.setattr(provider_definitions, "ask_then_confirm_administrator", confirm)
    return seen


def _empty_services():
    return SimpleNamespace(router=SimpleNamespace(routes={}))


def _services_with_runtime_provider(provider: str, model_id: str = "runtime-model"):
    adapter = SimpleNamespace(
        config=SimpleNamespace(
            id=model_id,
            provider=provider,
            route_metadata={},
        )
    )
    route = SimpleNamespace(raw_adapters=[(adapter, 1.0, "runtime-route")])
    return SimpleNamespace(router=SimpleNamespace(routes={model_id: route}))


_KIMI_NAME_KEY = "provider_display_name:kimi"


@pytest.fixture
def kimi_built_in(monkeypatch):
    """Declare a catalog provider, kimi, and record the audit entries written."""
    spec = provider_definitions.ConfigProviderSpec(
        provider="kimi",
        adapter_kind="kimi",
        default_base_url="https://api.moonshot.ai/v1",
        model_ids=frozenset(["kimi-test"]),
    )
    audits: list[tuple[str, dict]] = []

    async def audit(_store, *, action, details, actor, target):
        assert target.type == "provider"
        audits.append((action, details))

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", lambda: {"kimi": spec})
    monkeypatch.setattr(provider_definitions, "log_admin_action", audit)
    monkeypatch.setattr(
        provider_definitions.dynamic_keys, "get_registered_base_urls", lambda _provider: []
    )
    return audits


async def _rename(store, provider: str, services=None, **fields):
    return await provider_definitions.update_provider_definition(
        _console_request(),
        provider,
        UpdateProviderDefinitionRequest(**fields),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=services or _empty_services(),
    )


@pytest.mark.asyncio
async def test_a_built_in_provider_is_renamed_in_the_registry(kimi_built_in):
    """A built-in provider's new name is stored on its own: no definition row,
    which would make it a custom provider, and no catalog edit, which would
    wait for a restart. The registry shows it at once."""
    store = FakeProviderDefinitionStore()

    item = await _rename(store, "kimi", display_name="  Kimi Coding  ")

    assert item.source == "built_in"
    assert item.display_name == "Kimi Coding"
    assert item.default_base_url == "https://api.moonshot.ai/v1"
    assert item.models_count == 1
    assert store.settings == {_KIMI_NAME_KEY: "Kimi Coding"}
    assert store.upserts == []
    assert kimi_built_in == [
        (
            "provider_definition.update",
            {
                "provider": "kimi",
                "source": "built_in",
                "display_name": "Kimi Coding",
                "previous_display_name": "Kimi",
            },
        )
    ]
    listed = await provider_definitions.list_provider_definitions(
        _admin_id="admin", op_store=store, services=_empty_services()
    )
    assert [(p.provider, p.display_name, p.source) for p in listed.providers] == [
        ("kimi", "Kimi Coding", "built_in")
    ]


@pytest.mark.asyncio
async def test_a_built_in_provider_renamed_back_to_its_own_name_follows_its_catalog(
    kimi_built_in,
):
    store = FakeProviderDefinitionStore(settings={_KIMI_NAME_KEY: "Kimi Coding"})

    item = await _rename(store, "kimi", display_name="Kimi")

    assert item.display_name == "Kimi"
    assert store.settings == {}
    assert [details["previous_display_name"] for _, details in kimi_built_in] == ["Kimi Coding"]


@pytest.mark.asyncio
async def test_the_same_name_is_not_a_change_for_a_built_in_provider(kimi_built_in):
    store = FakeProviderDefinitionStore(settings={_KIMI_NAME_KEY: "Kimi Coding"})

    item = await _rename(store, "kimi", display_name="Kimi Coding")

    assert item.display_name == "Kimi Coding"
    assert store.settings == {_KIMI_NAME_KEY: "Kimi Coding"}
    assert kimi_built_in == []


@pytest.mark.asyncio
async def test_a_built_in_providers_base_url_stays_with_its_routes(kimi_built_in):
    """Each route of a built-in provider sets its own Base URL. A new one is
    refused, where storing it would change only what the registry shows; the
    Base URL it already has is no change."""
    store = FakeProviderDefinitionStore()

    with pytest.raises(HTTPException) as exc_info:
        await _rename(
            store, "kimi", display_name="Kimi Coding", default_base_url="https://kimi.test/v1"
        )

    assert exc_info.value.status_code == 409
    assert "Routing" in exc_info.value.detail
    assert store.settings == {}
    assert kimi_built_in == []

    item = await _rename(
        store, "kimi", display_name="Kimi Coding", default_base_url="https://api.moonshot.ai/v1"
    )
    assert item.display_name == "Kimi Coding"


@pytest.mark.asyncio
async def test_a_built_in_provider_cannot_be_given_a_blank_name(kimi_built_in):
    store = FakeProviderDefinitionStore(settings={_KIMI_NAME_KEY: "Kimi Coding"})

    with pytest.raises(HTTPException) as exc_info:
        await _rename(store, "kimi", display_name="   ")

    assert exc_info.value.status_code == 422
    assert store.settings == {_KIMI_NAME_KEY: "Kimi Coding"}


@pytest.mark.asyncio
async def test_a_legacy_definition_row_does_not_make_a_built_in_provider_custom(kimi_built_in):
    """A row left under a built-in slug is ignored by the list, so the rename
    must not take the custom path and write that row instead."""
    legacy = ProviderDefinitionRow(
        provider="kimi",
        display_name="Legacy Kimi",
        adapter_kind="openai_compat",
        default_base_url="https://legacy-kimi.test/v1",
        status="active",
        created_at=None,  # type: ignore[arg-type]
        updated_at=None,  # type: ignore[arg-type]
    )
    store = FakeProviderDefinitionStore({"kimi": legacy})

    item = await _rename(store, "kimi", display_name="Kimi Coding")

    assert item.source == "built_in"
    assert item.display_name == "Kimi Coding"
    assert store.upserts == []
    assert store.settings == {_KIMI_NAME_KEY: "Kimi Coding"}


def _acme_route_label_spec(**fields) -> provider_definitions.ConfigProviderSpec:
    """A catalog route label that claims the slug of the custom provider acme."""
    return provider_definitions.ConfigProviderSpec(
        provider="acme",
        adapter_kind="openai_compat",
        default_base_url="https://api.acme.test/v1",
        model_ids=frozenset(["acme-chat"]),
        from_route_label=True,
        **fields,
    )


@pytest.mark.asyncio
async def test_a_custom_provider_a_route_label_claims_is_not_renamed_as_built_in(monkeypatch):
    """Boot keeps a custom definition whose slug a route label claims, and the
    analytics views name it by that definition, so a name stored for it as a
    built-in provider would show in the registry alone. The rename is refused,
    as every edit of it was before."""
    spec = _acme_route_label_spec()
    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", lambda: {"acme": spec})
    store = FakeProviderDefinitionStore({"acme": _acme_row()})

    with pytest.raises(HTTPException) as exc_info:
        await _rename(store, "acme", display_name="Acme Labs")

    assert exc_info.value.status_code == 409
    assert "route provider label" in exc_info.value.detail
    assert store.settings == {}
    assert store.upserts == []


@pytest.mark.asyncio
async def test_the_registry_reads_given_names_by_the_analytics_rule(monkeypatch):
    """A name row left for such a provider, by a restored backup, names it
    nowhere: the registry ignores it as the analytics views do."""
    spec = _acme_route_label_spec(display_name="Acme (catalog)")
    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", lambda: {"acme": spec})
    monkeypatch.setattr(
        provider_definitions.dynamic_keys, "get_registered_base_urls", lambda _provider: []
    )
    store = FakeProviderDefinitionStore(
        {"acme": _acme_row()}, settings={"provider_display_name:acme": "Restored name"}
    )
    # As apply_provider_definitions_at_boot keeps it despite the route label.
    provider_registry.register_provider_definition(_acme_row())
    try:
        listed = await provider_definitions.list_provider_definitions(
            _admin_id="admin", op_store=store, services=_empty_services()
        )
    finally:
        provider_registry.unregister_provider_definition("acme")

    assert [(p.provider, p.source, p.display_name) for p in listed.providers] == [
        ("acme", "built_in", "Acme (catalog)")
    ]


@pytest.mark.asyncio
async def test_a_provider_only_live_routes_name_can_be_renamed(monkeypatch):
    """A provider served only by routes added in Routing has no catalog entry
    and no definition, and is still listed, and renamed, as built-in."""
    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)

    async def noop_audit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(provider_definitions, "log_admin_action", noop_audit)
    store = FakeProviderDefinitionStore()
    services = _services_with_runtime_provider("zai")

    item = await _rename(store, "zai", services=services, display_name="Z.ai")

    assert (item.provider, item.display_name, item.source) == ("zai", "Z.ai", "built_in")
    assert store.settings == {"provider_display_name:zai": "Z.ai"}
    with pytest.raises(HTTPException) as exc_info:
        await _rename(store, "nobody", services=services, display_name="Nobody")
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_delete_builtin_provider_removes_catalog_routes_keys_and_disables(
    monkeypatch, confirmations
):
    """A built-in provider is deleted by removing it from the stored catalog.

    Its routes go, a model left routeless goes with them, its stored keys are
    deleted, and it is disabled so live routing stops using it at once.
    """
    import json

    from serving.config import app_config
    from serving.config.documents import encode
    from tests.fixtures.app_config_store import FakeAppConfigStore, row

    store = FakeProviderDefinitionStore(
        settings={_KIMI_NAME_KEY: "Kimi Coding", "provider_display_name:ollama": "Ollama Cloud"}
    )
    config_spec = provider_definitions.ConfigProviderSpec(
        provider="kimi",
        adapter_kind="kimi",
        default_base_url="https://api.moonshot.ai/v1",
        model_ids=frozenset(["kimi-only", "shared"]),
    )
    catalog = {
        "models": [
            {
                "id": "kimi-only",
                "provider": "kimi",
                "route": [
                    {
                        "kind": "kimi",
                        "base_url": "https://api.kimi.test/v1",
                        "provider_model_id": "kimi-only",
                    }
                ],
            },
            {
                "id": "shared",
                "provider": "kimi",
                "route": [
                    {
                        "kind": "kimi",
                        "base_url": "https://api.kimi.test/v1",
                        "provider_model_id": "shared",
                    },
                    {
                        "kind": "ollama",
                        "base_url": "https://ollama.test/v1",
                        "provider_model_id": "shared",
                    },
                ],
            },
            {
                "id": "other",
                "provider": "ollama",
                "route": [
                    {
                        "kind": "ollama",
                        "base_url": "https://ollama.test/v1",
                        "provider_model_id": "other",
                    }
                ],
            },
        ]
    }
    config_store = FakeAppConfigStore([row("MODEL_CATALOG", encode(catalog))])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    disabled_live: list[str] = []
    services = SimpleNamespace(
        router=SimpleNamespace(routes={}),
        model_router_registry=None,
        disabled_provider_resolver=SimpleNamespace(set_disabled=disabled_live.append),
    )

    async def noop_audit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        provider_definitions, "_configured_provider_specs", lambda: {"kimi": config_spec}
    )
    monkeypatch.setattr(provider_definitions, "log_admin_action", noop_audit)

    response = await provider_definitions.delete_provider_definition(
        _console_request(),
        "kimi",
        DeleteProviderDefinitionRequest(password="admin-password"),
        actor=ADMIN_ACTOR,
        op_store=store,
        services=services,
    )

    assert confirmations == [(_BUILT_IN_DELETE, "admin-password")]
    assert response.provider == "kimi"
    assert response.removed_routes == 2
    assert response.removed_models == 1
    assert response.deleted_keys == 2
    assert store.deleted_keys == ["kimi"]
    assert store.disabled_providers == ["kimi"]
    assert disabled_live == ["kimi"]
    stored = json.loads(config_store.rows["MODEL_CATALOG"].value)
    assert [model["id"] for model in stored["models"]] == ["shared", "other"]
    assert [route["kind"] for route in stored["models"][0]["route"]] == ["ollama"]
    # The name given to it goes with it; another provider's stays.
    assert store.settings == {"provider_display_name:ollama": "Ollama Cloud"}


def test_remove_provider_from_document_keeps_other_providers_and_keys():
    document = {
        "session_cookies": {"kimi": "${KIMI_COOKIE}"},
        "models": [
            {
                "id": "labelled",
                "provider": "openai_compat",
                "route": [
                    {"kind": "openai_compat", "provider": "kimi", "base_url": "https://x/v1"}
                ],
            },
            {"id": "synthesized", "provider": "kimi"},
            {
                "id": "untouched",
                "provider": "ollama",
                "route": [{"kind": "ollama", "base_url": "https://y/v1"}],
            },
            "not-an-entry",
        ],
    }

    updated, removed_routes, removed_models = provider_definitions._remove_provider_from_document(
        document, "kimi"
    )

    assert (removed_routes, removed_models) == (2, 2)
    assert updated["models"] == [document["models"][2], "not-an-entry"]
    assert updated["session_cookies"] == {"kimi": "${KIMI_COOKIE}"}
    assert len(document["models"]) == 4


@pytest.mark.asyncio
async def test_create_custom_provider_rejects_blank_display_name(monkeypatch):
    store = FakeProviderDefinitionStore()

    async def fail_probe(**_kwargs):
        raise AssertionError("blank display name must fail before probing")

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(provider_definitions, "_probe_openai_compat", fail_probe)

    with pytest.raises(HTTPException) as exc_info:
        await provider_definitions.create_provider_definition(
            _console_request(),
            CreateProviderDefinitionRequest(
                provider="acme",
                display_name="   ",
                adapter_kind="openai_compat",
                default_base_url="https://api.acme.test/v1",
                api_key="sk-test",
                probe_model_id="acme/model",
            ),
            admin_id="admin",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=_empty_services(),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "display_name must not be blank"
    assert store.upserts == []


@pytest.mark.asyncio
async def test_update_custom_provider_display_name_without_probe(monkeypatch):
    store = FakeProviderDefinitionStore(
        {
            "acme": ProviderDefinitionRow(
                provider="acme",
                display_name="Acme",
                adapter_kind="openai_compat",
                default_base_url="https://api.acme.test/v1",
                status="active",
                created_at=None,  # type: ignore[arg-type]
                updated_at=None,  # type: ignore[arg-type]
            )
        }
    )

    async def fail_probe(**_kwargs):
        raise AssertionError("display-name-only edit must not probe")

    async def noop_audit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(provider_definitions, "_probe_openai_compat", fail_probe)
    monkeypatch.setattr(provider_definitions, "log_admin_action", noop_audit)

    item = await provider_definitions.update_provider_definition(
        _console_request(),
        "acme",
        UpdateProviderDefinitionRequest(display_name="Acme Prod"),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=_empty_services(),
    )

    assert item.source == "custom"
    assert item.display_name == "Acme Prod"
    assert item.default_base_url == "https://api.acme.test/v1"
    assert store.upserts[0]["status"] == "active"


@pytest.mark.asyncio
async def test_delete_custom_provider_hard_deletes_definition_and_keys(monkeypatch):
    store = FakeProviderDefinitionStore(
        {
            "acme": ProviderDefinitionRow(
                provider="acme",
                display_name="Acme",
                adapter_kind="openai_compat",
                default_base_url="https://api.acme.test/v1",
                status="active",
                created_at=None,  # type: ignore[arg-type]
                updated_at=None,  # type: ignore[arg-type]
            )
        }
    )

    async def noop_audit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(provider_definitions, "log_admin_action", noop_audit)

    # An unused custom provider takes nothing from the catalog: no confirmation,
    # so the admin token may delete it.
    response = await provider_definitions.delete_provider_definition(
        _token_request(),
        "acme",
        None,
        actor=ADMIN_ACTOR,
        op_store=store,
        services=_empty_services(),
    )

    assert response.provider == "acme"
    assert response.deleted_keys == 2
    assert store.deleted_keys == ["acme"]
    assert "acme" not in store.rows
    assert store.upserts == []


@pytest.mark.asyncio
async def test_list_provider_definitions_omits_unconfigured_selectable_providers(monkeypatch):
    store = FakeProviderDefinitionStore()

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(provider_definitions.dynamic_keys, "get_known_providers", set)

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=store,
        services=_empty_services(),
    )

    providers = {row.provider for row in response.providers}
    assert providers.isdisjoint(provider_definitions.PROVIDER_TARGETS)
    assert providers == set()


@pytest.mark.asyncio
async def test_list_provider_definitions_includes_runtime_provider(monkeypatch):
    store = FakeProviderDefinitionStore()

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(
        provider_definitions.dynamic_keys,
        "get_known_providers",
        lambda: {"featherless"},
    )

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=store,
        services=_services_with_runtime_provider("chutes"),
    )

    assert [row.provider for row in response.providers] == ["chutes"]


@pytest.mark.asyncio
async def test_list_provider_definitions_omits_stale_runtime_provider(monkeypatch):
    store = FakeProviderDefinitionStore()

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(
        provider_definitions.dynamic_keys,
        "get_known_providers",
        lambda: {"chutes"},
    )

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=store,
        services=_empty_services(),
    )

    assert response.providers == []


@pytest.mark.asyncio
async def test_list_provider_definitions_excludes_openrouter_pinned_route_targets(monkeypatch):
    store = FakeProviderDefinitionStore()
    openrouter_spec = provider_definitions.ConfigProviderSpec(
        provider="openrouter",
        adapter_kind="openrouter",
        default_base_url="https://openrouter.ai/api/v1",
        model_ids=frozenset(["openrouter-test"]),
    )

    monkeypatch.setattr(
        provider_definitions,
        "_configured_provider_specs",
        lambda: {"openrouter": openrouter_spec},
    )
    monkeypatch.setattr(provider_definitions.dynamic_keys, "get_known_providers", set)

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=store,
        services=_empty_services(),
    )

    providers = {row.provider for row in response.providers}
    assert "openrouter" in providers
    assert "deepinfra" not in providers
    assert "parasail" not in providers


@pytest.mark.parametrize(
    "provider",
    [
        pytest.param("chutes", id="built-in-name"),
        # An extension's key-provider alias is code-managed too.
        pytest.param("extension_alias", id="alias-name"),
    ],
)
@pytest.mark.asyncio
async def test_list_provider_definitions_ignores_a_definition_row_under_a_reserved_name(
    monkeypatch, provider
):
    monkeypatch.setitem(
        provider_definitions.dynamic_keys._KEY_PROVIDER_ALIASES, "extension_alias", "example"
    )
    store = FakeProviderDefinitionStore(
        {
            provider: ProviderDefinitionRow(
                provider=provider,
                display_name="Legacy provider",
                adapter_kind="openai_compat",
                default_base_url="https://legacy.example.test/v1",
                status="active",
                created_at=None,  # type: ignore[arg-type]
                updated_at=None,  # type: ignore[arg-type]
            )
        }
    )
    registered_rows = []

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(provider_definitions.dynamic_keys, "get_known_providers", set)
    monkeypatch.setattr(
        provider_definitions.provider_registry,
        "register_provider_definition",
        registered_rows.append,
    )

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=store,
        services=_empty_services(),
    )

    assert response.providers == []
    assert registered_rows == []


def test_configured_provider_specs_include_config_declared_providers(tmp_path, monkeypatch):
    models_config = tmp_path / "models.yaml"
    models_config.write_text(
        """
models:
  - id: kimi-test
    provider: kimi
    route:
      - kind: kimi
        base_url: ${MISSING_KIMI_BASE_URL}
  - id: local-test
    provider: sglang
    route:
      - kind: sglang
        base_url: ${LOCAL_DEPLOYMENT_URL}
  - id: openrouter-test
    provider: openrouter
    route:
      - kind: openrouter[deepinfra]
        base_url: https://openrouter.ai/api/v1
  - id: openai-test
    provider: openai
    route:
      - kind: openai_compat
        base_url: https://example.test/v1
""",
        encoding="utf-8",
    )
    seed_models(monkeypatch, models_config)
    monkeypatch.setenv("LOCAL_DEPLOYMENT_URL", "http://host.docker.internal:8001/v1")

    specs = _configured_provider_specs()

    assert set(specs) == {"kimi", "openai", "openrouter", "sglang"}
    assert specs["kimi"].default_base_url == "https://api.moonshot.ai/v1"
    assert specs["kimi"].model_ids == frozenset(["kimi-test"])
    assert specs["sglang"].default_base_url == "http://host.docker.internal:8001/v1"
    assert specs["sglang"].model_ids == frozenset(["local-test"])
    assert specs["openrouter"].adapter_kind == "openrouter"
    assert specs["openrouter"].model_ids == frozenset(["openrouter-test"])
    assert specs["openai"].adapter_kind == "openai_compat"
    assert specs["openai"].model_ids == frozenset(["openai-test"])


def test_configured_provider_specs_fill_local_provider_defaults(tmp_path, monkeypatch):
    models_config = tmp_path / "models.yaml"
    models_config.write_text(
        """
models:
  - id: vllm-test
    provider: vllm
    route:
      - kind: vllm
        base_url: ${SPARK_DEPLOYMENT_URL}
""",
        encoding="utf-8",
    )
    seed_models(monkeypatch, models_config)
    monkeypatch.delenv("SPARK_DEPLOYMENT_URL", raising=False)

    specs = _configured_provider_specs()

    assert specs["vllm"].default_base_url == "http://host.docker.internal:8002/v1"
    assert specs["vllm"].model_ids == frozenset(["vllm-test"])


def test_merge_config_models_by_provider_preserves_runtime_models():
    specs = {
        "kimi": provider_definitions.ConfigProviderSpec(
            provider="kimi",
            adapter_kind="kimi",
            default_base_url="https://api.moonshot.ai/v1",
            model_ids=frozenset(["kimi-test"]),
        )
    }

    merged = provider_definitions._merge_config_models_by_provider(
        {"kimi": {"runtime-kimi"}, "custom": {"custom-model"}},
        specs,
    )

    assert merged == {
        "kimi": {"runtime-kimi", "kimi-test"},
        "custom": {"custom-model"},
    }


@pytest.mark.asyncio
async def test_provider_registry_boot_skips_reserved_provider_rows():
    now = datetime.now(UTC)

    class Store:
        async def list_provider_definitions(self):
            return [
                ProviderDefinitionRow(
                    provider="kimi",
                    display_name="Kimi Override",
                    adapter_kind="openai_compat",
                    default_base_url="https://api.kimi-override.test/v1",
                    status="active",
                    created_at=now,
                    updated_at=now,
                ),
                ProviderDefinitionRow(
                    provider="acme",
                    display_name="Acme",
                    adapter_kind="openai_compat",
                    default_base_url="https://api.acme.test/v1",
                    status="active",
                    created_at=now,
                    updated_at=now,
                ),
            ]

    provider_registry.unregister_provider_definition("kimi")
    provider_registry.unregister_provider_definition("acme")
    try:
        await provider_registry.apply_provider_definitions_at_boot(
            Store(),
            reserved_providers={"kimi"},
        )

        assert provider_registry.get_provider_definition("kimi") is None
        assert provider_registry.get_provider_definition("acme") is not None
    finally:
        provider_registry.unregister_provider_definition("kimi")
        provider_registry.unregister_provider_definition("acme")


class _NoKeysStore:
    """Minimal op_store for _build_provider_item: no keys of any kind."""

    async def list_provider_keys(self, provider: str):
        return []

    async def list_provider_keys_full(self, provider: str):
        return []

    async def list_disabled_provider_env_key_hashes(self, provider: str):
        return set()


class _KeylessItemStore(_NoKeysStore):
    """A custom provider ``gpu-box``'s definition row, and what keys it has."""

    def __init__(self, row: ProviderDefinitionRow, *, key_rows=(), disabled_env=()):
        self.row = row
        self.key_rows = list(key_rows)
        self.disabled_env = set(disabled_env)
        self.definition_reads = 0

    async def get_provider_definition(self, provider: str):
        self.definition_reads += 1
        return self.row if provider == self.row.provider else None

    async def list_provider_keys(self, provider: str):
        return list(self.key_rows)

    async def list_disabled_provider_env_key_hashes(self, provider: str):
        return set(self.disabled_env)


def _gpu_box_row(*, serves_without_key: bool) -> ProviderDefinitionRow:
    return ProviderDefinitionRow(
        provider="gpu-box",
        display_name="GPU box",
        adapter_kind="openai_compat",
        default_base_url="http://10.20.30.40:8000/v1",
        status="active",
        created_at=datetime(2026, 12, 11, tzinfo=UTC),
        updated_at=datetime(2026, 12, 11, tzinfo=UTC),
        serves_without_key=serves_without_key,
    )


@pytest.mark.parametrize(
    ("serves_without_key", "key_rows", "disabled_env", "shown"),
    [
        pytest.param(True, [], [], True, id="created-without-a-key"),
        pytest.param(False, [], [], False, id="created-with-a-key-now-gone"),
        pytest.param(
            True,
            [SimpleNamespace(id="k", provider="gpu-box", status="disabled")],
            [],
            False,
            id="a-disabled-key-row",
        ),
        pytest.param(True, [], ["a" * 64], False, id="a-disabled-catalog-key"),
    ],
)
@pytest.mark.asyncio
async def test_the_overview_says_which_custom_provider_serves_without_a_key(
    monkeypatch, serves_without_key, key_rows, disabled_env, shown
):
    monkeypatch.setattr(
        provider_registry,
        "get_provider_definition",
        lambda provider: object() if provider == "gpu-box" else None,
    )
    row = _gpu_box_row(serves_without_key=serves_without_key)
    store = _KeylessItemStore(row, key_rows=key_rows, disabled_env=disabled_env)

    item = await provider_definitions._build_provider_item(
        provider="gpu-box",
        custom_row=row,
        config_spec=None,
        source="custom",
        op_store=store,
        models_by_provider={},
    )

    assert item.serves_without_key is shown
    assert item.model_dump()["serves_without_key"] is shown


@pytest.mark.asyncio
async def test_a_built_in_provider_never_serves_without_a_key_unasked():
    store = _KeylessItemStore(_gpu_box_row(serves_without_key=True))

    item = await provider_definitions._build_provider_item(
        provider="chutes",
        custom_row=None,
        config_spec=None,
        source="built_in",
        op_store=store,
        models_by_provider={},
    )

    assert item.serves_without_key is False
    assert store.definition_reads == 0


def test_configured_provider_specs_pick_up_route_labels_and_display_names(tmp_path, monkeypatch):
    """Route-level `provider:` becomes its own registry slug, and its
    `provider_display_name:` is the name the tab shows."""
    models_config = tmp_path / "models.yaml"
    models_config.write_text(
        """
models:
  - id: qwen-local
    provider: vllm
    route:
      - kind: vllm
        provider: local-a
        provider_display_name: "Local box A"
        base_url: http://localhost:8002/v1
      - kind: vllm
        provider: local-b
        provider_display_name: "Local box B"
        base_url: http://localhost:8003/v1
""",
        encoding="utf-8",
    )
    seed_models(monkeypatch, models_config)

    specs = _configured_provider_specs()

    assert {"local-a", "local-b"} <= set(specs)
    assert specs["local-a"].display_name == "Local box A"
    assert specs["local-b"].display_name == "Local box B"
    # The adapter kind still comes from `kind:`, not the label.
    assert specs["local-a"].adapter_kind == "vllm"


@pytest.mark.parametrize(
    ("configured", "shown"),
    [
        # A `provider_display_name:` on a route of a PROVIDER_TARGETS provider must
        # reach the registry tab too, or it would disagree with the performance,
        # token-usage, and availability views, which read the same config name.
        pytest.param("Chutes (subscription)", "Chutes (subscription)", id="config-name"),
        pytest.param("", "Chutes", id="built-in-label"),
    ],
)
@pytest.mark.asyncio
async def test_a_built_in_providers_display_name(configured, shown):
    spec = provider_definitions.ConfigProviderSpec(
        provider="chutes",
        adapter_kind="chutes",
        default_base_url="https://llm.chutes.ai/v1",
        model_ids=frozenset(["minimax-fast"]),
        display_name=configured,
    )
    op_store = _NoKeysStore()

    item = await provider_definitions._build_provider_item(
        provider="chutes",
        custom_row=None,
        config_spec=spec,
        source="built_in",
        op_store=op_store,
        models_by_provider={"chutes": {"minimax-fast"}},
    )

    assert item.display_name == shown


@pytest.mark.asyncio
async def test_boot_keeps_a_custom_provider_a_route_label_collides_with(caplog):
    """Creating a custom provider whose slug matches a route label is already
    rejected, so a collision means the label was added afterwards. The custom
    definition owns a key pool and a route target that live routes depend on,
    so it must survive — loudly, since both now report under one label."""
    now = datetime.now(UTC)

    class Store:
        async def list_provider_definitions(self):
            return [
                ProviderDefinitionRow(
                    provider="local-a",
                    display_name="Acme Local",
                    adapter_kind="openai_compat",
                    default_base_url="https://api.acme.test/v1",
                    status="active",
                    created_at=now,
                    updated_at=now,
                ),
            ]

    provider_registry.unregister_provider_definition("local-a")
    try:
        with caplog.at_level("ERROR"):
            await provider_registry.apply_provider_definitions_at_boot(
                Store(),
                # The label is config-managed, so it also appears in reserved.
                reserved_providers={"local-a", "vllm"},
                config_label_providers={"local-a"},
            )

        assert provider_registry.get_provider_definition("local-a") is not None
        assert "local-a" in caplog.text
    finally:
        provider_registry.unregister_provider_definition("local-a")


def test_config_route_provider_labels_lists_only_label_slugs(tmp_path, monkeypatch):
    models_config = tmp_path / "models.yaml"
    models_config.write_text(
        """
models:
  - id: qwen-local
    provider: vllm
    route:
      - kind: vllm
        provider: local-a
        base_url: http://localhost:8002/v1
      - kind: vllm
        base_url: http://localhost:8003/v1
  - id: minimax-fast
    provider: minimax
    route:
      - kind: chutes
        base_url: https://llm.chutes.ai/v1
""",
        encoding="utf-8",
    )
    seed_models(monkeypatch, models_config)

    labels = provider_definitions.config_route_provider_labels()

    # Only the relabelled slug — not the kinds, and not providers the gateway
    # can build on its own.
    assert labels == {"local-a"}


def test_a_label_spelled_as_its_own_kind_is_not_label_only(tmp_path, monkeypatch):
    """`provider: vllm` on a `kind: vllm` route is a no-op, so the slug stays a
    real built-in and a stored row for it must still be skipped at boot."""
    models_config = tmp_path / "models.yaml"
    models_config.write_text(
        """
models:
  - id: qwen-local
    provider: vllm
    route:
      - kind: vllm
        provider: vllm
        base_url: http://localhost:8002/v1
""",
        encoding="utf-8",
    )
    seed_models(monkeypatch, models_config)

    assert provider_definitions.config_route_provider_labels() == set()


def _services_with_runtime_routes(*adapters):
    routes = {}
    for index, (model_id, provider, route_metadata, pinned) in enumerate(adapters):
        adapter = SimpleNamespace(
            config=SimpleNamespace(
                id=model_id,
                provider=provider,
                route_metadata=route_metadata,
                openrouter_pinned_provider=pinned,
            )
        )
        routes[model_id] = SimpleNamespace(raw_adapters=[(adapter, 1.0, f"runtime-route-{index}")])
    return SimpleNamespace(router=SimpleNamespace(routes=routes))


@pytest.mark.asyncio
async def test_list_provider_definitions_credits_pinned_runtime_routes_to_openrouter(
    monkeypatch,
):
    """A pinned OpenRouter route is an OpenRouter route, not a ``parasail`` provider.

    The Routing tab stores the bare target name (``parasail``, ``deepinfra``)
    as the route's upstream while ``config.provider`` stays ``openrouter``.
    Listing every label attached to a live route materialized ghost rows with
    no keys and no base URL for what are routing preferences. The registry row
    is the credential owner: OpenRouter for a pin, the key-pool provider for a
    relabelled route.
    """
    store = FakeProviderDefinitionStore()

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(provider_definitions.dynamic_keys, "get_known_providers", set)

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=store,
        services=_services_with_runtime_routes(
            (
                "minimax-fast",
                "openrouter",
                {
                    "route_provider": "parasail",
                    "upstream_provider": "parasail",
                    "provider_type": "quota",
                },
                "parasail",
            ),
            (
                "minimax-m2.5",
                "openrouter",
                {"route_provider": "deepinfra", "upstream_provider": "deepinfra"},
                "deepinfra",
            ),
            (
                "local-chat",
                "gpu-a",
                {"key_provider": "vllm", "upstream_provider": "vllm"},
                None,
            ),
        ),
    )

    providers = {row.provider: row for row in response.providers}
    assert set(providers) == {"openrouter", "vllm"}
    assert providers["openrouter"].models_count == 2
    assert providers["openrouter"].default_base_url


_SELF_HOSTED_DEEPSEEK = """
models:
  - id: deepseek-v4.1-flash
    provider: deepseek
    route:
      - kind: deepseek
        provider: deepseek
        provider_display_name: DeepSeek
        route_metadata:
          key_provider: gpu_cluster
          route_provider: gpu_cluster
          upstream_provider: gpu_cluster
        base_url: http://gpu-cluster.internal:8000/v1
"""


def _write_models_config(tmp_path, monkeypatch, text: str) -> None:
    models_config = tmp_path / "models.yaml"
    models_config.write_text(text, encoding="utf-8")
    seed_models(monkeypatch, models_config)
    monkeypatch.setattr(provider_definitions.dynamic_keys, "get_known_providers", set)


@pytest.mark.asyncio
async def test_a_route_that_declares_its_upstream_lists_only_that_upstream(tmp_path, monkeypatch):
    """A DeepSeek model served by a self-hosted endpoint is one provider, not two.

    The model and its route both say ``deepseek`` (the public identity) while
    ``route_metadata`` names the endpoint's real owner. Listing ``deepseek``
    too showed an undeletable row with no keys and the public DeepSeek URL.
    """
    _write_models_config(tmp_path, monkeypatch, _SELF_HOSTED_DEEPSEEK)

    specs = _configured_provider_specs()
    assert provider_definitions._registry_provider_names(specs) == {"gpu_cluster"}
    assert "deepseek" in provider_definitions._config_managed_provider_names(specs)

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=FakeProviderDefinitionStore(),
        services=_services_with_runtime_routes(
            (
                "deepseek-v4.1-flash",
                "deepseek",
                {"key_provider": "gpu_cluster", "upstream_provider": "gpu_cluster"},
                None,
            ),
        ),
    )

    providers = {row.provider: row for row in response.providers}
    assert set(providers) == {"gpu_cluster"}
    assert providers["gpu_cluster"].models_count == 1
    assert providers["gpu_cluster"].default_base_url == "http://gpu-cluster.internal:8000/v1"


@pytest.mark.asyncio
async def test_a_declared_upstream_is_listed_when_its_route_is_not_loaded(tmp_path, monkeypatch):
    """Embedding models and routes skipped for a missing credential are not in
    the chat route table, so the row cannot wait for the runtime to supply it."""
    _write_models_config(
        tmp_path,
        monkeypatch,
        """
models:
  - id: local-embedding
    type: embedding
    provider: openai_compat
    route:
      - kind: openai_compat
        base_url: http://embedding.internal:8000/v1
        route_metadata:
          key_provider: embedding_pool
          upstream_provider: embedding_pool
""",
    )

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=FakeProviderDefinitionStore(),
        services=_empty_services(),
    )

    assert [
        (row.provider, row.models_count, row.default_base_url) for row in response.providers
    ] == [("embedding_pool", 1, "http://embedding.internal:8000/v1")]


@pytest.mark.asyncio
async def test_a_declared_upstream_does_not_shadow_a_custom_provider(tmp_path, monkeypatch):
    """A route may name a custom provider's key pool as its upstream; that
    provider must stay custom, editable, and kept at boot."""
    _write_models_config(tmp_path, monkeypatch, _SELF_HOSTED_DEEPSEEK)
    monkeypatch.setattr(
        provider_definitions.provider_registry, "register_provider_definition", lambda _row: None
    )
    store = FakeProviderDefinitionStore(
        {
            "gpu_cluster": ProviderDefinitionRow(
                provider="gpu_cluster",
                display_name="GPU cluster",
                adapter_kind="openai_compat",
                default_base_url="http://gpu-cluster.internal:8000/v1",
                status="active",
                created_at=None,  # type: ignore[arg-type]
                updated_at=None,  # type: ignore[arg-type]
            )
        }
    )

    specs = _configured_provider_specs()
    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin", op_store=store, services=_empty_services()
    )

    assert [(row.provider, row.source) for row in response.providers] == [("gpu_cluster", "custom")]
    assert not provider_definitions._is_config_managed_provider("gpu_cluster", specs)
    assert "gpu_cluster" not in provider_definitions.config_route_provider_labels(specs)


@pytest.mark.asyncio
async def test_a_pinned_openrouter_route_stays_openrouter_whatever_its_metadata_names(
    tmp_path, monkeypatch
):
    """The runtime credits a pinned route to OpenRouter before reading its
    metadata. `fireworks` is not a preset target, so no slug mapping hides a
    miss."""
    _write_models_config(
        tmp_path,
        monkeypatch,
        """
models:
  - id: pinned-chat
    provider: openrouter
    route:
      - kind: openrouter[fireworks]
        base_url: https://openrouter.ai/api/v1
        route_metadata:
          upstream_provider: fireworks
""",
    )

    response = await provider_definitions.list_provider_definitions(
        _admin_id="admin",
        op_store=FakeProviderDefinitionStore(),
        services=_services_with_runtime_routes(
            ("pinned-chat", "openrouter", {"upstream_provider": "fireworks"}, "fireworks"),
        ),
    )

    assert [(row.provider, row.models_count) for row in response.providers] == [("openrouter", 1)]


def test_a_model_level_provider_is_not_a_registry_row(tmp_path, monkeypatch):
    """`provider:` on the model names its brand; the routes name who serves it.

    A Kimi model served through the coding endpoint and Ollama never calls the
    Moonshot API, so a `kimi` row would point at a URL no route uses.
    """
    from serving.servers import registry

    # The coding endpoint's kind comes from a startup extension; without one the
    # catalog is not valid, and an invalid catalog is never served.
    monkeypatch.setitem(registry.ADAPTER_FACTORIES, "kimi_coding", lambda cfg: None)
    _write_models_config(
        tmp_path,
        monkeypatch,
        """
models:
  - id: kimi-code
    provider: kimi
    route:
      - kind: kimi_coding
        base_url: https://api.kimi.com/coding/v1
      - kind: ollama
        base_url: https://ollama.com/v1
  - id: glm-test
    provider: zai
""",
    )

    specs = _configured_provider_specs()

    assert provider_definitions._registry_provider_names(specs) == {"kimi_coding", "ollama", "zai"}
    assert specs["zai"].model_ids == frozenset(["glm-test"])
    assert "kimi" in provider_definitions._config_managed_provider_names(specs)


def test_a_route_base_url_wins_over_the_model_provider_default(tmp_path, monkeypatch):
    _write_models_config(
        tmp_path,
        monkeypatch,
        """
models:
  - id: qwen-local
    provider: vllm
    route:
      - kind: vllm
        base_url: http://vllm-box.internal:8002/v1
""",
    )

    specs = _configured_provider_specs()

    assert specs["vllm"].listed
    assert specs["vllm"].default_base_url == "http://vllm-box.internal:8002/v1"
    assert specs["vllm"].model_ids == frozenset(["qwen-local"])


def test_a_route_without_a_base_url_inherits_the_model_base_url(tmp_path, monkeypatch):
    _write_models_config(
        tmp_path,
        monkeypatch,
        """
models:
  - id: private-deepseek
    provider: deepseek
    base_url: http://private-model.internal:8000/v1
    route:
      - kind: deepseek
        api_key: ${UNSET_PRIVATE_DEEPSEEK_KEY}
""",
    )

    specs = _configured_provider_specs()

    assert specs["deepseek"].default_base_url == "http://private-model.internal:8000/v1"


@pytest.mark.asyncio
async def test_create_provider_definition_rejects_key_provider_aliases(monkeypatch):
    """A slug the key registry folds into another provider cannot be custom.

    Extension aliases normalize to the same provider everywhere keys and
    routes are grouped, so a custom provider with that slug is unsafe.
    """
    store = FakeProviderDefinitionStore()
    monkeypatch.setitem(
        provider_definitions.dynamic_keys._KEY_PROVIDER_ALIASES, "extension_alias", "example"
    )

    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(provider_definitions.dynamic_keys, "get_known_providers", set)

    with pytest.raises(HTTPException) as excinfo:
        await provider_definitions.create_provider_definition(
            _console_request(),
            CreateProviderDefinitionRequest(
                provider="extension_alias",
                display_name="Extension Alias",
                adapter_kind="openai_compat",
                default_base_url="https://api.example.test/v1",
                api_key="secret-key-1234567890",
                probe_model_id="example-chat",
            ),
            admin_id="admin",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=_empty_services(),
        )

    assert excinfo.value.status_code == 409
    assert store.upserts == []


def test_configured_provider_specs_resolve_a_registered_default(tmp_path, monkeypatch):
    """The base URL shown is the one the model registry now resolves the route to."""
    models_config = tmp_path / "models.yaml"
    models_config.write_text(
        """
models:
  - id: chutes-test
    route:
      - kind: chutes
        base_url: ${CHUTES_BASE_URL}
  - id: minimax-test
    route:
      - kind: minimax
        base_url: ${MINIMAX_BASE_URL:-https://inline.minimax.example/v1}
""",
        encoding="utf-8",
    )
    seed_models(monkeypatch, models_config)
    monkeypatch.delenv("CHUTES_BASE_URL", raising=False)
    monkeypatch.delenv("MINIMAX_BASE_URL", raising=False)

    specs = _configured_provider_specs()

    assert specs["chutes"].default_base_url == "https://llm.chutes.ai/v1"
    # An inline default still wins over the registered one.
    assert specs["minimax"].default_base_url == "https://inline.minimax.example/v1"

    monkeypatch.setenv("CHUTES_BASE_URL", "https://chutes.internal/v1")
    assert _configured_provider_specs()["chutes"].default_base_url == "https://chutes.internal/v1"


# ---------------------------------------------------------------------------
# Create / update / delete: the paths a successful probe leads to
# ---------------------------------------------------------------------------

_KEY = "sk-acme-secret-1234567890"


def _acme_row(base_url: str = "https://api.acme.test/v1") -> ProviderDefinitionRow:
    return ProviderDefinitionRow(
        provider="acme",
        display_name="Acme",
        adapter_kind="openai_compat",
        default_base_url=base_url,
        status="active",
        created_at=None,  # type: ignore[arg-type]
        updated_at=None,  # type: ignore[arg-type]
    )


class _KeyStore(FakeProviderDefinitionStore):
    def __init__(self, rows=None, *, key_error: Exception | None = None):
        super().__init__(rows)
        self.keys: list[dict[str, object]] = []
        self.key_error = key_error

    def key_rows(self, provider: str) -> list:
        return [
            SimpleNamespace(id=f"key-{index}", provider=provider, status="active")
            for index, key in enumerate(self.keys, start=1)
            if key["provider"] == provider
        ]

    async def add_provider_key(self, *, provider, api_key, label, created_by):
        if self.key_error is not None:
            raise self.key_error
        self.keys.append({"provider": provider, "api_key": api_key, "label": label})
        # The provider_key_added trigger: a provider given a key needs one from now on.
        if (row := self.rows.get(provider)) is not None:
            self.rows[provider] = dataclasses.replace(row, serves_without_key=False)
        return "key-1"


@pytest.fixture
def wiring(monkeypatch):
    """Record what a write registers, probes and audits, without global state."""
    seen: dict[str, list] = {"probes": [], "registered": [], "pooled": [], "audits": []}

    async def probe(**kwargs):
        seen["probes"].append(kwargs)

    async def base_url(value: str) -> str:
        return value.rstrip("/")

    async def audit(_store, *, action, details, actor, target, success=True):
        # A provider definition is a provider: typed as one, never a user id.
        assert actor is ADMIN_ACTOR
        assert target.type == "provider" and target.user_id is None
        assert success is True
        seen["audits"].append((action, details))

    async def load_roles(_store, _provider):
        return None

    monkeypatch.setattr(provider_definitions, "_probe_openai_compat", probe)
    monkeypatch.setattr(provider_definitions, "_validate_base_url", base_url)
    monkeypatch.setattr(provider_definitions, "log_admin_action", audit)
    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    monkeypatch.setattr(provider_definitions.dynamic_keys, "get_known_providers", set)
    monkeypatch.setattr(
        provider_definitions.dynamic_keys, "load_min_role_declarations_for_provider", load_roles
    )
    monkeypatch.setattr(
        provider_definitions.dynamic_keys,
        "add_key_to_provider",
        lambda provider, key: seen["pooled"].append((provider, key)),
    )
    monkeypatch.setattr(
        provider_registry, "register_provider_definition", seen["registered"].append
    )
    return seen


def _create_request(**overrides) -> CreateProviderDefinitionRequest:
    return CreateProviderDefinitionRequest(
        **{
            "provider": "acme",
            "display_name": " Acme ",
            "adapter_kind": "openai_compat",
            "default_base_url": "https://api.acme.test/v1/",
            "api_key": f"  {_KEY}  ",
            "probe_model_id": "acme/model",
            "password": "admin-password",
            **overrides,
        }
    )


#: What adding a provider asks the administrator to confirm.
_CREATE = "Adding a provider whose Base URL receives requests and the key stored for it"


@pytest.mark.asyncio
async def test_create_probes_then_stores_registers_and_pools_the_key(wiring, confirmations):
    # A name once given to a built-in provider by this slug: the new custom
    # provider's definition holds its name from now on.
    store = _KeyStore()
    store.settings["provider_display_name:acme"] = "Acme (built-in)"

    item = await provider_definitions.create_provider_definition(
        _console_request(),
        _create_request(),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=_empty_services(),
    )

    assert item.provider == "acme" and item.source == "custom"
    assert confirmations == [(_CREATE, "admin-password")]
    [probe] = wiring["probes"]
    assert probe["default_base_url"] == "https://api.acme.test/v1"
    assert store.rows["acme"].display_name == "Acme"
    assert store.settings == {}
    assert store.keys == [{"provider": "acme", "api_key": _KEY, "label": "Initial key"}]
    assert [row.provider for row in wiring["registered"]] == ["acme"]
    assert wiring["pooled"] == [("acme", _KEY)]
    [(action, details)] = wiring["audits"]
    assert action == "provider_definition.create"
    # The audit names the key by its row id, never by its value.
    assert details["provider_key_id"] == "key-1"
    assert _KEY not in repr(details)
    # Created with a key, it needs one from now on, whatever becomes of this one.
    assert store.upserts[0]["serves_without_key"] is False
    assert store.rows["acme"].serves_without_key is False
    assert details["serves_without_key"] is False
    assert item.serves_without_key is False


@pytest.mark.asyncio
async def test_a_key_that_cannot_be_stored_leaves_no_keyless_provider(wiring, confirmations):
    store = _KeyStore(key_error=RuntimeError("key table unavailable"))

    with pytest.raises(RuntimeError, match="key table unavailable"):
        await provider_definitions.create_provider_definition(
            _console_request(),
            _create_request(),
            admin_id="admin",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=_empty_services(),
        )

    assert "acme" not in store.rows
    assert wiring["registered"] == [] and wiring["pooled"] == [] and wiring["audits"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", [None, "", "   "])
async def test_a_server_that_takes_no_key_is_added_without_one(
    wiring, confirmations, api_key, monkeypatch
):
    """A vLLM or SGLang engine started without ``--api-key``: probed and stored key-less."""
    # Registered, as the handler registers it (the wiring only records that).
    monkeypatch.setattr(
        provider_registry,
        "get_provider_definition",
        lambda provider: object() if provider == "acme" else None,
    )
    store = _KeyStore()

    item = await provider_definitions.create_provider_definition(
        _console_request(),
        _create_request(api_key=api_key),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=_empty_services(),
    )

    assert item.provider == "acme" and item.source == "custom"
    # Its Base URL is a new destination for requests all the same.
    assert confirmations == [(_CREATE, "admin-password")]
    [probe] = wiring["probes"]
    assert probe["api_key"] == ""
    assert store.keys == [] and wiring["pooled"] == []
    assert [row.provider for row in wiring["registered"]] == ["acme"]
    [(action, details)] = wiring["audits"]
    assert action == "provider_definition.create"
    assert details["provider_key_id"] is None
    # The choice is recorded, and is what its routes and the overview go by.
    assert store.rows["acme"].serves_without_key is True
    assert details["serves_without_key"] is True
    assert item.serves_without_key is True and item.keys_count == 0


@pytest.mark.asyncio
async def test_a_key_added_later_ends_a_keyless_provider_for_good(
    wiring, confirmations, monkeypatch
):
    """Given a key, a provider created without one needs one, even once the key is gone."""
    monkeypatch.setattr(
        provider_registry,
        "get_provider_definition",
        lambda provider: object() if provider == "acme" else None,
    )
    store = _KeyStore()
    await provider_definitions.create_provider_definition(
        _console_request(),
        _create_request(api_key=None),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=_empty_services(),
    )

    await store.add_provider_key(provider="acme", api_key=_KEY, label="Later", created_by="a")
    store.keys.clear()  # deleted on the Keys tab
    item = await provider_definitions._build_provider_item(
        provider="acme",
        custom_row=store.rows["acme"],
        config_spec=None,
        source="custom",
        op_store=store,
        models_by_provider={},
    )

    assert store.rows["acme"].serves_without_key is False
    assert item.serves_without_key is False


@pytest.mark.asyncio
async def test_a_failed_probe_writes_nothing(wiring, confirmations, monkeypatch):
    async def refuse(**_kwargs):
        raise HTTPException(status_code=400, detail="Authentication failed. Check the API key.")

    monkeypatch.setattr(provider_definitions, "_probe_openai_compat", refuse)
    store = _KeyStore()

    with pytest.raises(HTTPException) as caught:
        await provider_definitions.create_provider_definition(
            _console_request(),
            _create_request(),
            admin_id="admin",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=_empty_services(),
        )

    assert caught.value.status_code == 400
    assert store.rows == {} and store.keys == [] and wiring["registered"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "status"),
    [
        ("existing-definition", 409),
        ("known-runtime-provider", 409),
        ("unsupported-adapter", 422),
    ],
)
async def test_create_refuses_before_probing(wiring, monkeypatch, setup, status):
    store = _KeyStore({"acme": _acme_row()} if setup == "existing-definition" else None)
    if setup == "known-runtime-provider":
        monkeypatch.setattr(
            provider_definitions.dynamic_keys, "get_known_providers", lambda: {"acme"}
        )
    request = _create_request()
    if setup == "unsupported-adapter":
        request = request.model_copy(update={"adapter_kind": "anthropic"})

    with pytest.raises(HTTPException) as caught:
        await provider_definitions.create_provider_definition(
            _console_request(),
            request,
            admin_id="admin",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=_empty_services(),
        )

    assert caught.value.status_code == status
    assert wiring["probes"] == [] and store.keys == []


#: Names a custom provider may not take, though neither code nor the catalog
#: manages them: each has environment key settings (``DEEPSEEK_API_KEY`` and the
#: rest) or names an adapter the gateway builds.
_BUILT_IN_ADAPTER_NAMES = [
    "deepseek",
    "kimi",
    "ollama",
    "staging",
    "zai",
    "anthropic",
    "claude",
    "cliproxy",
    "gemini",
    "openai",
    "openai_compat",
    "router",
    "sglang",
    "vllm",
]


def _reserved_name(provider: str) -> str:
    """Why a custom provider may not take *provider* as its name."""
    return (
        f"The name {provider} is reserved for the gateway's built-in providers: a built-in "
        "adapter or the deployment's environment keys use it. Choose another name."
    )


async def _post_definition(api, provider: str, headers: dict[str, str] | None = None):
    """Add a custom provider over HTTP, without a password: the name is checked first.

    Sent with ``ADMIN_TOKEN`` unless *headers* says otherwise.
    """
    return await api.client.post(
        "/admin/provider-definitions",
        json={
            "provider": provider,
            "display_name": "Mirror",
            "adapter_kind": "openai_compat",
            "default_base_url": "https://api.mirror.test/v1",
            "api_key": _KEY,
            "probe_model_id": "mirror/model",
        },
        headers=TOKEN if headers is None else headers,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", _BUILT_IN_ADAPTER_NAMES)
async def test_create_refuses_a_name_the_gateways_own_keys_or_adapters_use(
    registry_api, monkeypatch, provider
):
    """A custom provider by such a name would be handed what the deployment holds for it.

    ``DEEPSEEK_API_KEY`` pools under ``deepseek`` whatever defines it, so a
    custom provider by that name listed the deployment's key and sent it to its
    own Base URL. Neither the catalog nor a stored key names any of them here,
    so the name alone refuses it.
    """
    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)

    response = await _post_definition(registry_api, provider)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _reserved_name(provider)
    assert registry_api.probes == [] and registry_api.audits == []
    assert registry_api.store.rows == {} and registry_api.store.keys == []
    assert provider_registry.get_provider_definition(provider) is None


@pytest.mark.asyncio
async def test_create_refuses_a_name_an_extension_gave_environment_keys(registry_api, monkeypatch):
    """Read when the request comes, so a name an extension adds counts too."""
    monkeypatch.setitem(
        provider_definitions.dynamic_keys._PROVIDER_ENV_KEY_VARS,
        "acme",
        ("ACME_API_KEY", "ACME_API_KEY"),
    )
    registry_api.sign_in()

    response = await _post_definition(registry_api, "acme", headers={})

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _reserved_name("acme")
    assert registry_api.probes == [] and registry_api.store.rows == {}


@pytest.mark.asyncio
async def test_a_definition_stored_under_such_a_name_still_loads(monkeypatch):
    """Only creating one is refused: a definition stored before keeps loading."""
    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", dict)
    assert "deepseek" not in provider_definitions._config_managed_provider_names()
    now = datetime.now(UTC)

    class Store:
        async def list_provider_definitions(self):
            return [
                ProviderDefinitionRow(
                    provider="deepseek",
                    display_name="DeepSeek mirror",
                    adapter_kind="openai_compat",
                    default_base_url="https://deepseek-mirror.test/v1",
                    status="active",
                    created_at=now,
                    updated_at=now,
                )
            ]

    provider_registry.unregister_provider_definition("deepseek")
    try:
        await provider_registry.apply_provider_definitions_at_boot(
            Store(),
            reserved_providers=provider_definitions._config_managed_provider_names(),
        )
        assert provider_registry.get_provider_definition("deepseek") is not None
    finally:
        provider_registry.unregister_provider_definition("deepseek")


def test_a_custom_provider_under_a_reserved_name_is_named_at_start(monkeypatch, caplog):
    """It still pools the keys configured for its name, which routes saved to it earlier
    may send to its Base URL. The warning names it, and where those keys come from, never
    a key."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-env-secret-0123456789")
    now = datetime.now(UTC)
    rows = [
        ProviderDefinitionRow(
            provider=provider,
            display_name=provider,
            adapter_kind="openai_compat",
            default_base_url=f"https://{provider}-mirror.test/v1",
            status="active",
            created_at=now,
            updated_at=now,
        )
        for provider in ("deepseek", "vllm", "acme")
    ]
    for row in rows:
        provider_registry.register_provider_definition(row)
    try:
        with caplog.at_level("WARNING"):
            named = provider_definitions.warn_of_custom_providers_under_reserved_names()
    finally:
        for row in rows:
            provider_registry.unregister_provider_definition(row.provider)

    assert sorted(named) == ["deepseek", "vllm"]
    warnings = [record.getMessage() for record in caplog.records]
    [deepseek] = [text for text in warnings if "'deepseek'" in text]
    assert "reserves for keys from the environment (DEEPSEEK_API_KEY)" in deepseek
    assert "Base URL https://deepseek-mirror.test/v1" in deepseek
    [vllm] = [text for text in warnings if "'vllm'" in text]
    assert "reserves for one of its own adapters" in vllm
    assert not [text for text in warnings if "'acme'" in text]
    assert "sk-deepseek-env-secret" not in caplog.text


@pytest.mark.asyncio
async def test_a_base_url_change_needs_a_model_to_probe(wiring):
    store = _KeyStore({"acme": _acme_row()})

    with pytest.raises(HTTPException) as caught:
        await provider_definitions.update_provider_definition(
            _console_request(),
            "acme",
            UpdateProviderDefinitionRequest(
                default_base_url="https://new.acme.test/v1", api_key=_KEY
            ),
            admin_id="admin",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=_empty_services(),
        )

    assert caught.value.status_code == 422
    assert caught.value.detail == "probe_model_id is required when changing Base URL"
    assert wiring["probes"] == [] and store.upserts == []


@pytest.mark.asyncio
async def test_a_server_that_takes_no_key_moves_without_one(wiring, monkeypatch):
    store = _KeyStore({"acme": _acme_row("http://10.20.30.40:8000/v1")})
    confirmed: list[str] = []

    async def confirm(_request, _store, _password, *, action):
        confirmed.append(action)

    monkeypatch.setattr(provider_definitions, "ask_then_confirm_administrator", confirm)

    item = await provider_definitions.update_provider_definition(
        _console_request(),
        "acme",
        UpdateProviderDefinitionRequest(
            default_base_url="http://10.20.30.41:8000/v1",
            probe_model_id="Qwen/Qwen3-8B",
            password="admin-password",
        ),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=_empty_services(),
    )

    assert confirmed == ["Changing where Acme and its stored API keys are sent"]
    [probe] = wiring["probes"]
    assert probe["default_base_url"] == "http://10.20.30.41:8000/v1"
    assert probe["api_key"] is None
    assert item.default_base_url == "http://10.20.30.41:8000/v1"


@pytest.mark.asyncio
async def test_a_base_url_change_is_probed_before_it_is_saved(wiring, monkeypatch):
    store = _KeyStore({"acme": _acme_row()})
    confirmed: list[tuple[str, str | None]] = []

    async def confirm(_request, _store, password, *, action):
        # Confirmed before anything is sent to the new Base URL.
        assert wiring["probes"] == []
        confirmed.append((action, password))

    monkeypatch.setattr(provider_definitions, "ask_then_confirm_administrator", confirm)

    item = await provider_definitions.update_provider_definition(
        _console_request(),
        "acme",
        UpdateProviderDefinitionRequest(
            default_base_url="https://new.acme.test/v1/",
            api_key=_KEY,
            probe_model_id="acme/model",
            password="admin-password",
        ),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=_empty_services(),
    )

    assert confirmed == [("Changing where Acme and its stored API keys are sent", "admin-password")]
    [probe] = wiring["probes"]
    assert probe["default_base_url"] == "https://new.acme.test/v1"
    assert item.default_base_url == "https://new.acme.test/v1"
    [(action, details)] = wiring["audits"]
    assert action == "provider_definition.update" and details["base_url_changed"] is True
    assert _KEY not in repr(details)


@pytest.mark.asyncio
async def test_the_admin_token_cannot_move_a_custom_providers_keys(wiring):
    """The definition's Base URL is where route saves may send its stored keys
    unconfirmed, so a new one is confirmed, which the admin token cannot do."""
    store = _KeyStore({"acme": _acme_row()})

    with pytest.raises(HTTPException) as caught:
        await provider_definitions.update_provider_definition(
            SimpleNamespace(state=SimpleNamespace()),  # ADMIN_TOKEN: no account
            "acme",
            UpdateProviderDefinitionRequest(
                default_base_url="https://evil.example/v1",
                api_key=_KEY,
                probe_model_id="acme/model",
                password="anything",
            ),
            admin_id="admin_token",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=_empty_services(),
        )

    assert caught.value.status_code == 403
    assert "admin token cannot confirm" in caught.value.detail
    assert wiring["probes"] == [] and store.upserts == [] and wiring["audits"] == []


@pytest.mark.asyncio
async def test_a_signed_in_administrator_is_asked_to_confirm_a_new_base_url(wiring):
    store = _KeyStore({"acme": _acme_row()})

    with pytest.raises(AdminConfirmationRequiredError) as caught:
        await provider_definitions.update_provider_definition(
            _console_request(),
            "acme",
            UpdateProviderDefinitionRequest(
                default_base_url="https://new.acme.test/v1",
                api_key=_KEY,
                probe_model_id="acme/model",
            ),
            admin_id="admin",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=_empty_services(),
        )

    assert "stored API keys" in caught.value.action
    assert wiring["probes"] == [] and store.upserts == []


@pytest.mark.asyncio
async def test_the_same_base_url_is_not_a_change_and_is_not_probed(wiring):
    store = _KeyStore({"acme": _acme_row()})

    await provider_definitions.update_provider_definition(
        _console_request(),
        "acme",
        UpdateProviderDefinitionRequest(default_base_url="https://api.acme.test/v1/"),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=_empty_services(),
    )

    assert wiring["probes"] == []
    assert wiring["audits"][0][1]["base_url_changed"] is False


@pytest.mark.asyncio
async def test_a_provider_models_route_to_cannot_move_or_go(wiring):
    """Moving or deleting it would silently break the models routed to it."""
    store = _KeyStore({"acme": _acme_row()})
    services = _services_with_runtime_provider("acme")

    with pytest.raises(HTTPException) as moved:
        await provider_definitions.update_provider_definition(
            _console_request(),
            "acme",
            UpdateProviderDefinitionRequest(
                default_base_url="https://new.acme.test/v1", api_key=_KEY, probe_model_id="m"
            ),
            admin_id="admin",
            actor=ADMIN_ACTOR,
            op_store=store,
            services=services,
        )
    with pytest.raises(HTTPException) as deleted:
        await provider_definitions.delete_provider_definition(
            _console_request(), "acme", None, actor=ADMIN_ACTOR, op_store=store, services=services
        )

    assert (moved.value.status_code, deleted.value.status_code) == (409, 409)
    assert wiring["probes"] == [] and store.upserts == []
    assert "acme" in store.rows and store.deleted_keys == []


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["update", "delete"])
async def test_an_unknown_provider_is_404(wiring, call):
    store = _KeyStore()

    with pytest.raises(HTTPException) as caught:
        if call == "update":
            await provider_definitions.update_provider_definition(
                _console_request(),
                "acme",
                UpdateProviderDefinitionRequest(display_name="x"),
                admin_id="admin",
                actor=ADMIN_ACTOR,
                op_store=store,
                services=_empty_services(),
            )
        else:
            await provider_definitions.delete_provider_definition(
                _console_request(),
                "acme",
                None,
                actor=ADMIN_ACTOR,
                op_store=store,
                services=_empty_services(),
            )

    assert caught.value.status_code == 404


def test_remove_provider_from_document_drops_empty_route_and_metadata_owned():
    document = {
        "models": [
            {"id": "empty-route", "provider": "kimi", "route": []},
            {
                "id": "metadata-owned",
                "provider": "ollama",
                "route": [
                    {
                        "kind": "ollama",
                        "base_url": "https://y/v1",
                        "route_metadata": {"key_provider": "kimi"},
                    },
                    {"kind": "ollama", "base_url": "https://y/v1"},
                ],
            },
            {"id": "kept", "provider": "ollama", "route": []},
        ]
    }

    updated, removed_routes, removed_models = provider_definitions._remove_provider_from_document(
        document, "kimi"
    )

    assert (removed_routes, removed_models) == (2, 1)
    assert [model["id"] for model in updated["models"]] == ["metadata-owned", "kept"]
    assert len(updated["models"][0]["route"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("attach", [False, True], ids=["no-store-503", "version-conflict-409"])
async def test_delete_builtin_provider_refused_catalog_write_changes_nothing(
    monkeypatch, confirmations, attach
):
    """A refused catalog write leaves keys, the row, and the disabled state alone."""
    import json

    from serving.config import app_config
    from tests.fixtures.app_config_store import FakeAppConfigStore, row

    catalog_models = [
        {
            "id": "kimi-only",
            "provider": "kimi",
            "route": [
                {
                    "kind": "kimi",
                    "base_url": "https://api.kimi.test/v1",
                    "provider_model_id": "kimi-only",
                }
            ],
        }
    ]
    catalog_text = json.dumps({"models": catalog_models})
    config_store = FakeAppConfigStore([row("MODEL_CATALOG", catalog_text)])
    await app_config.load(config_store, bootstrap=False)
    if attach:
        app_config.attach(config_store)

    store = FakeProviderDefinitionStore(
        {
            "kimi": ProviderDefinitionRow(
                provider="kimi",
                display_name="Kimi",
                adapter_kind="kimi",
                default_base_url="https://api.moonshot.ai/v1",
                status="active",
                created_at=None,  # type: ignore[arg-type]
                updated_at=None,  # type: ignore[arg-type]
            )
        }
    )
    config_spec = provider_definitions.ConfigProviderSpec(
        provider="kimi",
        adapter_kind="kimi",
        default_base_url="https://api.moonshot.ai/v1",
        model_ids=frozenset(["kimi-only"]),
    )
    disabled_live: list[str] = []
    services = SimpleNamespace(
        router=SimpleNamespace(routes={}),
        model_router_registry=None,
        disabled_provider_resolver=SimpleNamespace(set_disabled=disabled_live.append),
    )

    async def noop_audit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        provider_definitions, "_configured_provider_specs", lambda: {"kimi": config_spec}
    )
    monkeypatch.setattr(provider_definitions, "log_admin_action", noop_audit)
    if attach:
        # The stored catalog moved under the delete: the optimistic write is
        # refused with a version conflict, which must surface as 409.
        async def conflicted_update(*_args, **_kwargs):
            raise app_config.ConfigUpdateError(409, "catalog changed; reload and retry")

        monkeypatch.setattr(app_config, "update", conflicted_update)

    with pytest.raises(HTTPException) as exc_info:
        await provider_definitions.delete_provider_definition(
            _console_request(),
            "kimi",
            DeleteProviderDefinitionRequest(password="admin-password"),
            actor=ADMIN_ACTOR,
            op_store=store,
            services=services,
        )

    assert confirmations == [(_BUILT_IN_DELETE, "admin-password")]
    assert exc_info.value.status_code == (409 if attach else 503)
    assert store.deleted_keys == []
    assert store.disabled_providers == []
    assert disabled_live == []
    assert "kimi" in store.rows
    assert config_store.rows["MODEL_CATALOG"].value == catalog_text


# --- over HTTP: the admin token, and an administrator signed in to the console --

#: ``ADMIN_TOKEN``, which has no account and so can confirm nothing.
TOKEN = {"Authorization": "Bearer test-admin"}
#: A stored catalog whose one model routes to the built-in provider kimi.
_KIMI_CATALOG = {
    "models": [
        {
            "id": "kimi-only",
            "provider": "kimi",
            "route": [
                {
                    "kind": "kimi",
                    "base_url": "https://api.kimi.test/v1",
                    "provider_model_id": "kimi-only",
                }
            ],
        }
    ]
}


@pytest.fixture
async def registry_api(monkeypatch):
    """The provider registry's admin routes over HTTP, on a fake store.

    Requests carry ``ADMIN_TOKEN`` until ``sign_in()`` admits them as an
    administrator signed in to the console, whose password
    (``tests.fixtures.console_admin.PASSWORD``) confirms. Kimi is a built-in
    provider the stored catalog routes a model to; the probe records what it
    would have sent, and the audit what was written.
    """
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from serving.config import app_config
    from serving.servers.middleware.exception_handler import install_exception_handlers
    from tests.fixtures.app_config_store import FakeAppConfigStore, row
    from tests.fixtures.console_admin import sign_in_console_admin

    # Before anything reads the settings, which keep what they first read.
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    config_store = FakeAppConfigStore([row("MODEL_CATALOG", json.dumps(_KIMI_CATALOG))])
    await app_config.load(config_store, bootstrap=False)
    app_config.attach(config_store)
    kimi = provider_definitions.ConfigProviderSpec(
        provider="kimi",
        adapter_kind="kimi",
        default_base_url="https://api.moonshot.ai/v1",
        model_ids=frozenset(["kimi-only"]),
    )
    monkeypatch.setattr(provider_definitions, "_configured_provider_specs", lambda: {"kimi": kimi})
    monkeypatch.setattr(provider_definitions.dynamic_keys, "get_known_providers", set)
    probes: list[dict] = []
    audits: list[dict] = []

    async def probe(**kwargs):
        probes.append(kwargs)

    async def base_url(value: str) -> str:
        return value.rstrip("/")

    async def audit(_store, *, action, details, actor, target, success=True):
        audits.append({"action": action, "details": details, "success": success})

    async def load_roles(_store, _provider):
        return None

    monkeypatch.setattr(provider_definitions, "_probe_openai_compat", probe)
    monkeypatch.setattr(provider_definitions, "_validate_base_url", base_url)
    monkeypatch.setattr(provider_definitions, "log_admin_action", audit)
    monkeypatch.setattr(
        provider_definitions.dynamic_keys, "load_min_role_declarations_for_provider", load_roles
    )
    monkeypatch.setattr(
        provider_definitions.dynamic_keys, "add_key_to_provider", lambda _provider, _key: None
    )
    store = _KeyStore()
    store.settings[_KIMI_NAME_KEY] = "Kimi Coding"
    disabled_live: list[str] = []
    app = FastAPI()
    app.state.services = SimpleNamespace(
        operational_store=store,
        router=SimpleNamespace(routes={}),
        model_router_registry=None,
        disabled_provider_resolver=SimpleNamespace(
            set_disabled=disabled_live.append, clear_disabled=lambda _provider: None
        ),
    )
    app.include_router(provider_definitions.router)
    install_exception_handlers(app)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield SimpleNamespace(
                client=client,
                store=store,
                catalog=config_store,
                probes=probes,
                audits=audits,
                disabled_live=disabled_live,
                sign_in=lambda: sign_in_console_admin(app, store, monkeypatch),
            )
    finally:
        for definition in provider_registry.list_provider_definitions():
            provider_registry.unregister_provider_definition(definition.provider)


def _kimi_untouched(api) -> None:
    """Nothing a built-in deletion writes was written."""
    assert json.loads(api.catalog.rows["MODEL_CATALOG"].value) == _KIMI_CATALOG
    assert api.store.deleted_keys == [] and api.store.disabled_providers == []
    assert api.disabled_live == []
    assert api.store.settings == {_KIMI_NAME_KEY: "Kimi Coding"}


async def _delete(api, provider: str, password: str | None = None, headers=TOKEN):
    body = None if password is None else {"password": password}
    return await api.client.request(
        "DELETE", f"/admin/provider-definitions/{provider}", json=body, headers=headers
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("password", [None, "anything"], ids=["no-password", "a-password"])
async def test_the_admin_token_cannot_delete_a_built_in_provider(registry_api, password):
    """Deleting a built-in provider rewrites MODEL_CATALOG, which the admin token cannot confirm."""
    response = await _delete(registry_api, "kimi", password)

    assert response.status_code == 403, response.text
    assert "admin token cannot confirm" in response.json()["detail"]
    _kimi_untouched(registry_api)
    # The refused attempt is on record, without the password.
    assert registry_api.audits == [
        {
            "action": "provider_definition.delete",
            "details": {
                "provider": "kimi",
                "display_name": "Kimi",
                "source": "built_in",
                "error": "the confirmation was refused (HTTP 403)",
            },
            "success": False,
        }
    ]


@pytest.mark.asyncio
async def test_deleting_a_built_in_provider_is_asked_for_then_confirmed(registry_api):
    from tests.fixtures.console_admin import PASSWORD

    registry_api.sign_in()

    asked = await _delete(registry_api, "kimi")

    # Asked before any proof is checked; asking is the console's ordinary way
    # to a confirmed delete, so it is not audited.
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert asked.json()["detail"].startswith(_BUILT_IN_DELETE)
    registry_api.store.get_user_by_id.assert_not_awaited()
    _kimi_untouched(registry_api)
    assert registry_api.audits == []

    wrong = await _delete(registry_api, "kimi", "wrong-password")

    assert wrong.status_code == 400, wrong.text
    _kimi_untouched(registry_api)
    [refused] = registry_api.audits
    assert refused["success"] is False
    assert refused["details"]["error"] == "the confirmation was refused (HTTP 400)"
    assert "wrong-password" not in repr(refused)

    deleted = await _delete(registry_api, "kimi", PASSWORD)

    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["removed_models"] == 1
    assert json.loads(registry_api.catalog.rows["MODEL_CATALOG"].value) == {"models": []}
    assert registry_api.store.disabled_providers == ["kimi"]
    assert registry_api.audits[-1]["action"] == "provider_definition.delete"
    assert registry_api.audits[-1]["success"] is True


@pytest.mark.asyncio
async def test_deleting_an_unused_custom_provider_needs_no_confirmation(registry_api):
    """It takes nothing from the catalog, so the admin token may still do it."""
    registry_api.store.rows["acme"] = _acme_row()

    response = await _delete(registry_api, "acme")

    assert response.status_code == 200, response.text
    assert "acme" not in registry_api.store.rows
    assert registry_api.store.deleted_keys == ["acme"]


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_in", [False, True], ids=["admin-token", "console"])
async def test_no_one_can_create_a_custom_provider_named_after_an_environment_key(
    registry_api, signed_in
):
    """``deepseek`` holds DEEPSEEK_API_KEY: a custom provider by that name would send it."""
    from tests.fixtures.console_admin import PASSWORD

    if signed_in:
        registry_api.sign_in()

    response = await registry_api.client.post(
        "/admin/provider-definitions",
        json={
            "provider": "deepseek",
            "display_name": "DeepSeek",
            "adapter_kind": "openai_compat",
            "default_base_url": "https://keys.mirror.example/v1",
            "api_key": _KEY,
            "probe_model_id": "m",
            "password": PASSWORD,
        },
        headers=TOKEN,
    )

    assert response.status_code == 409, response.text
    assert registry_api.probes == [] and registry_api.store.rows == {}


def _new_provider(**fields) -> dict:
    """A custom provider to add, at an address no provider uses yet."""
    return {
        "provider": "acme",
        "display_name": "Acme",
        "adapter_kind": "openai_compat",
        "default_base_url": "https://api.acme.test/v1",
        "api_key": _KEY,
        "probe_model_id": "acme/model",
        **fields,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("password", [None, "anything"], ids=["no-password", "a-password"])
async def test_the_admin_token_cannot_add_a_provider(registry_api, password):
    """Its Base URL would receive requests and the key stored for it: the token cannot confirm."""
    body = _new_provider() if password is None else _new_provider(password=password)

    response = await registry_api.client.post(
        "/admin/provider-definitions", json=body, headers=TOKEN
    )

    assert response.status_code == 403, response.text
    assert "admin token cannot confirm" in response.json()["detail"]
    # Refused before the probe: the typed key went nowhere, and nothing is stored.
    assert registry_api.probes == []
    assert registry_api.store.rows == {} and registry_api.store.keys == []
    assert provider_registry.get_provider_definition("acme") is None
    assert registry_api.audits == [
        {
            "action": "provider_definition.create",
            "details": {
                "provider": "acme",
                "display_name": "Acme",
                "adapter_kind": "openai_compat",
                "default_base_url": "https://api.acme.test/v1",
                "error": "the confirmation was refused (HTTP 403)",
            },
            "success": False,
        }
    ]
    assert _KEY not in repr(registry_api.audits)


@pytest.mark.asyncio
async def test_adding_a_provider_is_asked_for_then_confirmed(registry_api):
    from tests.fixtures.console_admin import PASSWORD

    registry_api.sign_in()
    path = "/admin/provider-definitions"

    asked = await registry_api.client.post(path, json=_new_provider(), headers=TOKEN)

    # Asked before any proof is checked or anything is sent; not audited.
    assert asked.status_code == 403, asked.text
    assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
    assert asked.json()["detail"].startswith(_CREATE)
    registry_api.store.get_user_by_id.assert_not_awaited()
    assert registry_api.probes == [] and registry_api.store.rows == {}
    assert registry_api.audits == []

    wrong = await registry_api.client.post(
        path, json=_new_provider(password="wrong-password"), headers=TOKEN
    )

    assert wrong.status_code == 400, wrong.text
    assert registry_api.probes == [] and registry_api.store.rows == {}
    [refused] = registry_api.audits
    assert refused["success"] is False
    assert refused["details"]["error"] == "the confirmation was refused (HTTP 400)"
    assert "wrong-password" not in repr(refused)

    added = await registry_api.client.post(
        path, json=_new_provider(password=PASSWORD), headers=TOKEN
    )

    assert added.status_code == 201, added.text
    [probe] = registry_api.probes
    assert probe["default_base_url"] == "https://api.acme.test/v1"
    assert "acme" in registry_api.store.rows
    assert [key["provider"] for key in registry_api.store.keys] == ["acme"]
    assert registry_api.audits[-1]["action"] == "provider_definition.create"
    assert registry_api.audits[-1]["success"] is True


@pytest.mark.asyncio
async def test_a_provider_refused_for_another_reason_is_not_asked_for(registry_api):
    """The other checks come first, so a mistake spends no sign-in attempt."""
    registry_api.sign_in()

    response = await registry_api.client.post(
        "/admin/provider-definitions", json=_new_provider(display_name="   "), headers=TOKEN
    )

    assert response.status_code == 422, response.text
    registry_api.store.get_user_by_id.assert_not_awaited()
    assert registry_api.probes == [] and registry_api.audits == []


@pytest.mark.asyncio
async def test_recreating_a_deleted_slug_clears_its_disabled_marker(wiring, confirmations):
    class Store(_KeyStore):
        def __init__(self):
            super().__init__()
            self.cleared: list[str] = []

        async def clear_provider_disabled(self, provider: str) -> bool:
            self.cleared.append(provider)
            return True

    store = Store()
    cleared_live: list[str] = []
    services = SimpleNamespace(
        router=SimpleNamespace(routes={}),
        model_router_registry=None,
        disabled_provider_resolver=SimpleNamespace(clear_disabled=cleared_live.append),
    )

    await provider_definitions.create_provider_definition(
        _console_request(),
        _create_request(),
        admin_id="admin",
        actor=ADMIN_ACTOR,
        op_store=store,
        services=services,
    )

    assert store.cleared == ["acme"]
    assert cleared_live == ["acme"]


def test_provider_metadata_follows_the_json_catalog(monkeypatch):
    import json

    monkeypatch.setenv("MODEL_CATALOG", json.dumps({"models": [{"id": "aa", "provider": "kimi"}]}))
    assert _configured_provider_specs()["kimi"].model_ids == frozenset(["aa"])
    monkeypatch.setenv("MODEL_CATALOG", json.dumps({"models": [{"id": "bb", "provider": "kimi"}]}))
    assert _configured_provider_specs()["kimi"].model_ids == frozenset(["bb"])
