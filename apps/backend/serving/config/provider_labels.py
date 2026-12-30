"""Provider label → human-readable display name resolution.

A provider *label* is the slug that lands in ``api_logs.provider`` and
``provider_hourly_stats.provider``; it is what every provider-scoped admin view
groups on. By default the label is the route ``kind`` (``vllm``, ``zai``, …),
but the model catalog can override it per route so two endpoints of the
same kind — e.g. two local GPU boxes both served by vLLM — stay separate
cohorts in the dashboard instead of collapsing into one row. See
``serving.servers.registry`` for the parsing side.

An administrator can rename a built-in provider in Admin → Routing → Providers. That
name is a ``site_settings`` row, read on every request so each backend process
shows it as soon as it is saved, and it wins over every other name a built-in
provider has. A custom provider keeps its name on its definition instead.

This module is deliberately a leaf: it imports no admin router, so both the
routing layer and the admin endpoints can use it without an import cycle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable

    from serving.routing_runtime.view import ReadOnlyRoutingSnapshot

logger = get_logger(__name__)

# Display names for labels that ship with the gateway. A route-level
# ``provider_display_name`` in the model catalog and admin-created custom provider
# definitions both take precedence over this table.
BUILT_IN_DISPLAY_NAMES: dict[str, str] = {
    "anthropic": "Anthropic",
    "chutes": "Chutes",
    "claude": "Claude (Vertex)",
    "cliproxy": "CLI Proxy",
    "deepseek": "DeepSeek",
    "featherless": "Featherless",
    "gemini": "Gemini",
    "kimi": "Kimi",
    "minimax": "MiniMax",
    "ollama": "Ollama",
    "openai": "OpenAI",
    "openai_compat": "OpenAI-compatible",
    "opencode_go": "OpenCode Go",
    "openrouter": "OpenRouter",
    "sglang": "SGLang",
    "staging": "staging",
    "vllm": "vLLM",
    "zai": "ZAI",
}

# route_metadata key carrying the operator-supplied display name for a
# relabelled route. Written by the registry, read here.
DISPLAY_NAME_METADATA_KEY = "provider_display_name"

#: ``site_settings`` key prefix of the name an administrator gave a built-in
#: provider; the provider label follows it.
DISPLAY_NAME_SETTING_PREFIX = "provider_display_name:"


def display_name_setting_key(provider: str) -> str:
    """Return the ``site_settings`` key holding the name given to *provider*."""
    return f"{DISPLAY_NAME_SETTING_PREFIX}{provider}"


def provider_from_display_name_setting_key(key: str) -> str | None:
    """Return the provider a display-name setting key names; None for any other key."""
    if not key.startswith(DISPLAY_NAME_SETTING_PREFIX):
        return None
    return key[len(DISPLAY_NAME_SETTING_PREFIX) :] or None


def humanize_provider(provider: str) -> str:
    """Return a readable fallback name for an otherwise unknown label."""
    return provider.replace("_", " ").replace("-", " ").title()


def display_names_from_router(router_obj: Any) -> dict[str, str]:
    """Map provider label → display name declared by catalog routes.

    Walks the live routing table looking for the display name the registry
    stashed in ``route_metadata``. When several routes claim the same label,
    the first one encountered wins so the result is stable across calls.
    """
    return _display_names_from_configs(
        getattr(adapter, "config", None)
        for route in getattr(router_obj, "routes", {}).values()
        for adapter, _weight in getattr(route, "adapters", [])
    )


def _display_names_from_configs(configs: Iterable[Any]) -> dict[str, str]:
    names: dict[str, str] = {}
    for config in configs:
        provider = getattr(config, "provider", None)
        if not isinstance(provider, str) or not provider:
            continue
        if provider in names:
            continue
        metadata = getattr(config, "route_metadata", None) or {}
        display_name = metadata.get(DISPLAY_NAME_METADATA_KEY)
        if isinstance(display_name, str) and display_name.strip():
            names[provider] = display_name.strip()
    return names


def _custom_display_names() -> dict[str, str]:
    """Map provider label → display name for admin-created custom providers."""
    from serving.adapters import provider_registry

    return {
        definition.provider: definition.display_name
        for definition in provider_registry.list_provider_definitions()
        if definition.display_name
    }


def resolve_display_names(router_obj: Any) -> dict[str, str]:
    """Return every provider label the gateway can name, mapped to its name.

    Precedence, highest first: a route-level ``provider_display_name`` in
    the model catalog, an admin-created custom provider definition, then the built-in
    table. Labels with no known name are absent from the result — callers fall
    back to showing the raw label rather than a guessed one. A view that has
    the operational store uses :func:`provider_display_names`, which adds the
    names administrators gave built-in providers.
    """
    names = dict(BUILT_IN_DISPLAY_NAMES)
    names.update(_custom_display_names())
    names.update(display_names_from_router(router_obj))
    return names


async def display_name_overrides(op_store: Any) -> dict[str, str]:
    """Map provider label → the name an administrator gave it in the registry.

    Read from *op_store* on every call, with one scan of ``site_settings``:
    every caller is an admin view. A hot or non-admin path would need a cached
    read instead. The names are cosmetic, so a store that cannot be read leaves
    every provider its other names instead of failing the view that asked.
    """
    if op_store is None:
        return {}
    try:
        rows = await op_store.list_settings()
    except Exception:
        logger.warning("Provider names could not be read; showing the defaults", exc_info=True)
        return {}
    names: dict[str, str] = {}
    for row in rows:
        provider = provider_from_display_name_setting_key(str(row.get("key") or ""))
        value = row.get("value")
        if provider and isinstance(value, str) and value.strip():
            names[provider] = value.strip()
    return names


async def built_in_display_name_overrides(op_store: Any) -> dict[str, str]:
    """Return :func:`display_name_overrides` less the labels of custom providers.

    A custom provider's definition holds its name, so a row left for one, from
    before it was created or by a restored backup, does not rename it. That
    includes a definition kept at boot although a route label claims its slug,
    which the registry lists as built-in; the registry reads names by this same
    rule, and refuses to store one for such a provider.
    """
    from serving.adapters import provider_registry

    names = await display_name_overrides(op_store)
    for definition in provider_registry.list_provider_definitions():
        names.pop(definition.provider, None)
    return names


async def provider_display_names(
    services: Any, *, snapshot: ReadOnlyRoutingSnapshot | None = None
) -> dict[str, str]:
    """Return :func:`resolve_display_names` with administrator-given names on top."""
    if snapshot is None and services is not None:
        from serving.routing_runtime.view import (
            resolve_active_live_routing_table,
            resolve_readonly_routing_snapshot,
        )

        router_obj = getattr(services, "router", None)
        if resolve_active_live_routing_table(services, router_obj) is not None:
            snapshot = resolve_readonly_routing_snapshot(services, router_obj)
    if snapshot is None:
        names = resolve_display_names(getattr(services, "router", None))
    else:
        names = resolve_display_names(None)
        names.update(
            _display_names_from_configs(
                endpoint.config
                for model in snapshot.models.values()
                if model.model_type != "embedding"
                for endpoint in model.active_endpoints
            )
        )
    names.update(
        await built_in_display_name_overrides(getattr(services, "operational_store", None))
    )
    return names
