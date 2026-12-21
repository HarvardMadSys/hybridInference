"""Names administrators give built-in providers, layered over the other names."""

from __future__ import annotations

from serving.adapters import provider_registry
from serving.config.provider_labels import (
    built_in_display_name_overrides,
    display_name_overrides,
)


class _SettingsStore:
    def __init__(self, rows: list[dict[str, object]] | None = None, error: bool = False):
        self.rows = rows or []
        self.error = error

    async def list_settings(self):
        if self.error:
            raise RuntimeError("database unavailable")
        return self.rows


async def test_only_named_display_name_rows_are_read():
    store = _SettingsStore(
        [
            {"key": "provider_display_name:kimi", "value": " Kimi Coding "},
            {"key": "provider_display_name:zai", "value": "   "},
            {"key": "model_required_role:kimi", "value": "pro"},
        ]
    )

    assert await display_name_overrides(store) == {"kimi": "Kimi Coding"}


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
