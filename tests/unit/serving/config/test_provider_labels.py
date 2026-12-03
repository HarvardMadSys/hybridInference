"""Names administrators give built-in providers, layered over the other names."""

from __future__ import annotations

from types import SimpleNamespace

from serving.adapters import provider_registry
from serving.config.provider_labels import (
    built_in_display_name_overrides,
    display_name_overrides,
    display_name_setting_key,
    provider_display_names,
    provider_from_display_name_setting_key,
)


class _SettingsStore:
    def __init__(self, rows: list[dict[str, object]] | None = None, error: bool = False):
        self.rows = rows or []
        self.error = error

    async def list_settings(self):
        if self.error:
            raise RuntimeError("database unavailable")
        return self.rows


def _router_naming(provider: str, display_name: str):
    """A live routing table whose one route declares a name for *provider*."""
    adapter = SimpleNamespace(
        config=SimpleNamespace(
            provider=provider,
            route_metadata={"provider_display_name": display_name},
        )
    )
    return SimpleNamespace(routes={"model": SimpleNamespace(adapters=[(adapter, 1.0)])})


def test_a_setting_key_names_its_provider():
    key = display_name_setting_key("kimi")

    assert key == "provider_display_name:kimi"
    assert provider_from_display_name_setting_key(key) == "kimi"
    assert provider_from_display_name_setting_key("provider_display_name:") is None
    assert provider_from_display_name_setting_key("model_required_role:kimi") is None


async def test_only_named_display_name_rows_are_read():
    store = _SettingsStore(
        [
            {"key": "provider_display_name:kimi", "value": " Kimi Coding "},
            {"key": "provider_display_name:zai", "value": "   "},
            {"key": "model_required_role:kimi", "value": "pro"},
        ]
    )

    assert await display_name_overrides(store) == {"kimi": "Kimi Coding"}


async def test_an_unreadable_store_leaves_the_other_names():
    assert await display_name_overrides(None) == {}
    assert await display_name_overrides(_SettingsStore(error=True)) == {}


async def test_a_custom_provider_keeps_its_own_name():
    custom = provider_registry.RuntimeProviderDefinition(
        provider="acme-labels-test",
        display_name="Acme",
        adapter_kind="openai_compat",
        default_base_url="https://api.acme.test/v1",
    )
    store = _SettingsStore(
        [
            {"key": "provider_display_name:acme-labels-test", "value": "Old Acme"},
            {"key": "provider_display_name:kimi", "value": "Kimi Coding"},
        ]
    )
    provider_registry.register_provider_definition(custom)
    try:
        assert await built_in_display_name_overrides(store) == {"kimi": "Kimi Coding"}
    finally:
        provider_registry.unregister_provider_definition(custom.provider)


async def test_a_given_name_wins_over_every_other_name():
    services = SimpleNamespace(
        router=_router_naming("local-a", "Local box A"),
        operational_store=_SettingsStore(
            [
                {"key": "provider_display_name:local-a", "value": "Lab GPU"},
                {"key": "provider_display_name:zai", "value": "Z.ai"},
            ]
        ),
    )

    names = await provider_display_names(services)

    assert names["local-a"] == "Lab GPU"
    assert names["zai"] == "Z.ai"
    # Labels nobody renamed keep their names.
    assert names["vllm"] == "vLLM"


async def test_services_without_a_store_keep_the_route_and_built_in_names():
    names = await provider_display_names(SimpleNamespace(router=_router_naming("local-a", "A")))

    assert names["local-a"] == "A"
    assert names["zai"] == "ZAI"
