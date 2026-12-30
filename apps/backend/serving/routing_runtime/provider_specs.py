"""Catalog provider configuration parsing and built-in provider targets."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, MutableMapping
from dataclasses import dataclass, replace
from typing import Any

from serving.adapters import dynamic_keys, provider_registry
from serving.config.app_config import config_value
from serving.config.provider_names import current_provider_name
from serving.servers.registry import (
    RESERVED_PROVIDER_LABELS,
    parse_openrouter_kind,
    resolve_reference,
)
from serving.utils.logging import get_logger

from .errors import RoutingBadRequestError, RoutingValidationError

logger = get_logger(__name__)

__all__ = [
    "OPENROUTER_API_BASE_URL",
    "OPENROUTER_PROVIDER_RE",
    "PROVIDER_TARGETS",
    "ConfigProviderSpec",
    "ProviderTarget",
    "apply_target_adapter_defaults",
    "base_url_with_provider_default",
    "catalog_model_ids",
    "config_managed_provider_names",
    "config_route_provider_labels",
    "configured_provider_specs",
    "credential_owner",
    "is_config_managed_provider",
    "model_config_provider_for_target",
    "normalize_openrouter_sort",
    "openrouter_pin_for_target",
    "primary_provider_for_target",
    "registry_provider_names",
    "reserved_for_built_in_adapters",
    "route_provider_slug",
    "same_upstream_target",
    "stored_catalog_model_ids",
    "target_for_provider",
    "warn_of_custom_providers_under_reserved_names",
]

_OPENCODE_GO_API_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
OPENROUTER_API_BASE_URL = "https://openrouter.ai/api/v1"
OPENROUTER_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_./-]*$")
_OPENROUTER_SORT_POLICIES: frozenset[str] = frozenset({"price", "throughput", "latency"})
_ENV_TEMPLATE_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*))?\}$")
_PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "chutes": "https://llm.chutes.ai",
    "deepseek": "https://api.deepseek.com",
    "featherless": "https://api.featherless.ai",
    "kimi": "https://api.moonshot.ai/v1",
    "minimax": "https://api.minimax.io/v1",
    "ollama": "https://ollama.com/v1",
    "opencode_go": _OPENCODE_GO_API_BASE_URL,
    "openrouter": OPENROUTER_API_BASE_URL,
    "sglang": "http://host.docker.internal:8001/v1",
    "vllm": "http://host.docker.internal:8002/v1",
    "zai": "https://api.z.ai/api/paas/v4/",
}


@dataclass(frozen=True)
class ProviderTarget:
    """Static metadata for an admin-selectable provider target."""

    provider: str
    label: str
    kind: str
    key_provider: str
    default_base_url: str
    chat_path: str | None = None


def _env_default(name: str, fallback: str) -> str:
    return (config_value(name) or fallback).strip()


# Built-in targets whose default base URL a deployment may override, with the
# setting that overrides it and the built-in fallback.
_BASE_URL_SETTINGS: dict[str, tuple[str, str]] = {
    "chutes": ("CHUTES_BASE_URL", "https://llm.chutes.ai/v1"),
    "featherless": ("FEATHERLESS_BASE_URL", "https://api.featherless.ai/v1"),
    "minimax": ("MINIMAX_BASE_URL", "https://api.minimax.io/v1"),
}


class _ProviderTargets(MutableMapping[str, ProviderTarget]):
    """Extension-writable targets, with each overridable base URL read at lookup.

    A changed ``*_BASE_URL`` setting therefore applies to the next admin
    request instead of waiting for a restart.
    """

    def __init__(self, targets: dict[str, ProviderTarget]) -> None:
        self._targets = targets.copy()

    def __getitem__(self, provider: str) -> ProviderTarget:
        target = self._targets[provider]
        setting = _BASE_URL_SETTINGS.get(provider)
        if setting is None:
            return target
        return replace(target, default_base_url=_env_default(setting[0], target.default_base_url))

    def __setitem__(self, provider: str, target: ProviderTarget) -> None:
        self._targets[provider] = target

    def __delitem__(self, provider: str) -> None:
        del self._targets[provider]

    def __contains__(self, provider: object) -> bool:
        return provider in self._targets

    def __iter__(self) -> Iterator[str]:
        return iter(self._targets)

    def __len__(self) -> int:
        return len(self._targets)


_BUILT_IN_TARGETS: dict[str, ProviderTarget] = {
    "chutes": ProviderTarget(
        provider="chutes",
        label="Chutes",
        kind="chutes",
        key_provider="chutes",
        default_base_url=_BASE_URL_SETTINGS["chutes"][1],
    ),
    "featherless": ProviderTarget(
        provider="featherless",
        label="Featherless",
        kind="featherless",
        key_provider="featherless",
        default_base_url=_BASE_URL_SETTINGS["featherless"][1],
    ),
    "minimax": ProviderTarget(
        provider="minimax",
        label="MiniMax",
        kind="minimax",
        key_provider="minimax",
        default_base_url=_BASE_URL_SETTINGS["minimax"][1],
    ),
    "opencode_go": ProviderTarget(
        provider="opencode_go",
        label="OpenCode Go",
        kind="opencode_go",
        key_provider="opencode_go",
        default_base_url=_OPENCODE_GO_API_BASE_URL,
    ),
    "openrouter": ProviderTarget(
        provider="openrouter",
        label="OpenRouter",
        kind="openrouter",
        key_provider="openrouter",
        default_base_url=OPENROUTER_API_BASE_URL,
    ),
    "deepinfra": ProviderTarget(
        provider="deepinfra",
        label="DeepInfra via OpenRouter",
        kind="openrouter[deepinfra]",
        key_provider="openrouter",
        default_base_url=OPENROUTER_API_BASE_URL,
    ),
    "parasail": ProviderTarget(
        provider="parasail",
        label="Parasail via OpenRouter",
        kind="openrouter[parasail]",
        key_provider="openrouter",
        default_base_url=OPENROUTER_API_BASE_URL,
    ),
}

PROVIDER_TARGETS: MutableMapping[str, ProviderTarget] = _ProviderTargets(_BUILT_IN_TARGETS)


@dataclass(frozen=True)
class ConfigProviderSpec:
    """Provider metadata declared by MODEL_CATALOG, independent of runtime load."""

    provider: str
    adapter_kind: str
    default_base_url: str
    model_ids: frozenset[str]
    # Route-level ``provider_display_name:``, when the config declares one.
    display_name: str = ""
    # True when this slug comes from a route-level ``provider:`` label rather
    # than from a provider the gateway knows how to build on its own.
    from_route_label: bool = False
    # False when config only names the slug without routing through it: a
    # model-level ``provider:`` (the model's brand) or the kind of a route whose
    # ``route_metadata`` declares a different upstream. The slug stays reserved
    # but gets no registry row, which would otherwise show an undeletable
    # provider with no keys and a default base URL nothing calls.
    listed: bool = True
    # False when the slug appears only as the upstream a route's
    # ``route_metadata`` declares. Such a route lists under that upstream even
    # when it is not loaded (an embedding model, or a skipped credential), but
    # the name may belong to a custom provider whose key pool the route uses,
    # so it is not reserved against one.
    reserved: bool = True


def _expand_config_string(value: Any) -> str:
    """Expand a whole-value ``${VAR}`` / ``${VAR:-default}`` from MODEL_CATALOG.

    An empty value falls through to the inline default; without one, an unset
    variable resolves to its registered default (``resolve_reference``), so a
    reference such as ``${CHUTES_BASE_URL}`` reads as the registry reads it.
    """
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    match = _ENV_TEMPLATE_RE.fullmatch(raw)
    if match is None:
        return raw
    var_name, fallback = match.groups()
    if fallback is None:
        return (resolve_reference(var_name) or "").strip()
    return (config_value(var_name) or fallback).strip()


def _provider_spec_from_route_kind(
    kind: str,
    model_provider: str | None,
) -> tuple[str, str]:
    try:
        base_kind, _pinned_provider = parse_openrouter_kind(kind)
    except ValueError:
        base_kind = kind
    if base_kind == "openrouter":
        return ("openrouter", "openrouter")
    if base_kind == "openai_compat" and model_provider:
        return (dynamic_keys.normalize_key_provider(model_provider), "openai_compat")

    provider = dynamic_keys.normalize_key_provider(base_kind)
    return (provider, provider)


def base_url_with_provider_default(provider: str, base_url: str) -> str:
    """Return *base_url* or the built-in default URL for *provider*."""
    return base_url or _PROVIDER_DEFAULT_BASE_URLS.get(provider, "")


def credential_owner(value: str) -> str:
    """Reduce a provider reference to the provider that owns its credentials.

    A pinned OpenRouter route is referenced three ways — ``openrouter[parasail]``
    in config, the bare target name ``parasail`` in the Routing tab's route
    metadata, and ``openrouter`` on the adapter itself — and the credential
    owner is OpenRouter in every case; ``parasail`` is a routing preference,
    not a provider the registry can hold keys for. Any other route target
    resolves to its key provider, and everything else to its key-pool name.
    """
    try:
        base, pin = parse_openrouter_kind(value)
    except ValueError:
        base, pin = value, None
    if pin is not None:
        return "openrouter"
    target = PROVIDER_TARGETS.get(current_provider_name(base))
    if target is not None:
        return dynamic_keys.normalize_key_provider(target.key_provider)
    return dynamic_keys.normalize_key_provider(base)


def _declared_route_owner(route: dict[str, Any]) -> str | None:
    metadata = route.get("route_metadata")
    if not isinstance(metadata, dict):
        return None
    for key in ("key_provider", "upstream_provider"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return credential_owner(value.strip())
    return None


def route_provider_slug(
    route: dict[str, Any],
    raw_model_provider: str,
    model_provider: str | None,
) -> str:
    """Return the registry slug one catalog route belongs to, as the specs build it.

    A route's own ``provider:`` label wins; without one the route kind decides
    (with the model's provider for a generic ``openai_compat`` kind), and a
    declared credential owner in route metadata owns the route instead,
    unless the route is relabelled or pinned to OpenRouter.
    """
    raw_kind = str(route.get("kind") or raw_model_provider or "").strip()
    provider, _adapter_kind = _provider_spec_from_route_kind(raw_kind, model_provider)
    route_label = current_provider_name(str(route.get("provider") or "").strip())
    if route_label:
        return route_label
    try:
        _base_kind, pinned_provider = parse_openrouter_kind(raw_kind)
    except ValueError:
        pinned_provider = None
    if not pinned_provider:
        owner = _declared_route_owner(route)
        if owner is not None and owner != provider:
            return owner
    return provider


def _merge_config_provider_spec(
    specs: dict[str, ConfigProviderSpec],
    *,
    provider: str,
    adapter_kind: str,
    default_base_url: str,
    model_id: str | None,
    display_name: str = "",
    from_route_label: bool = False,
    listed: bool = True,
    reserved: bool = True,
) -> None:
    if not provider:
        return
    # A mention that routes nothing contributes no endpoint, models, or name.
    if not listed:
        default_base_url = ""
        display_name = ""
    model_ids = frozenset([model_id]) if model_id and listed else frozenset()
    if not reserved:
        from_route_label = False
    current = specs.get(provider)
    if current is None:
        specs[provider] = ConfigProviderSpec(
            provider=provider,
            adapter_kind=adapter_kind,
            default_base_url=default_base_url,
            model_ids=model_ids,
            display_name=display_name,
            from_route_label=from_route_label,
            listed=listed,
            reserved=reserved,
        )
        return
    merged_adapter_kind = current.adapter_kind
    if current.adapter_kind == provider and adapter_kind != provider:
        merged_adapter_kind = adapter_kind
    # A slug the gateway can build on its own is never label-only, even if some
    # other route also names it as a label. Only reserving mentions vote.
    if not reserved:
        merged_from_route_label = current.from_route_label
    elif not current.reserved:
        merged_from_route_label = from_route_label
    else:
        merged_from_route_label = current.from_route_label and from_route_label
    specs[provider] = ConfigProviderSpec(
        provider=provider,
        adapter_kind=merged_adapter_kind,
        default_base_url=current.default_base_url or default_base_url,
        model_ids=current.model_ids | model_ids,
        display_name=current.display_name or display_name,
        from_route_label=merged_from_route_label,
        listed=current.listed or listed,
        reserved=current.reserved or reserved,
    )


def configured_provider_specs() -> dict[str, ConfigProviderSpec]:
    """Return provider metadata declared in MODEL_CATALOG, skipping invalid entries."""
    from serving.config.documents import get as get_document
    from serving.servers.registry import RegistryConfigError, check_model_entry

    data = get_document("models")
    models = data.get("models") if isinstance(data, dict) else []
    if not isinstance(models, list):
        return {}

    specs: dict[str, ConfigProviderSpec] = {}
    for model in models:
        if not isinstance(model, dict):
            continue
        try:
            check_model_entry(model)
        except RegistryConfigError:
            continue
        model_id = str(model.get("id") or "").strip()
        raw_model_provider = str(model.get("provider") or "").strip()
        model_provider = (
            dynamic_keys.normalize_key_provider(raw_model_provider) if raw_model_provider else None
        )
        if model_provider:
            # The routes below decide which providers serve this model; a model
            # without `route:` gets a synthesized one of this kind.
            _merge_config_provider_spec(
                specs,
                provider=model_provider,
                adapter_kind=model_provider,
                default_base_url="",
                model_id=model_id,
                listed=False,
            )

        routes = model.get("route") or [
            {
                "kind": raw_model_provider,
                "base_url": model.get("base_url"),
            }
        ]
        if not isinstance(routes, list):
            continue
        for route in routes:
            if not isinstance(route, dict):
                continue
            raw_kind = str(route.get("kind") or raw_model_provider or "").strip()
            if not raw_kind:
                continue
            provider, adapter_kind = _provider_spec_from_route_kind(raw_kind, model_provider)
            # A route may relabel itself (`provider:`) so endpoints sharing a
            # kind stay separate providers in analytics. The label owns the
            # registry slug; the adapter kind still comes from `kind:`.
            route_label = current_provider_name(str(route.get("provider") or "").strip())
            is_relabelled = bool(route_label) and route_label != provider
            if route_label:
                provider = route_label
            # The route loader's precedence: the route's URL, else the model's.
            base_url = _expand_config_string(route.get("base_url") or model.get("base_url"))
            # Without a label of its own, a route whose metadata names a
            # different upstream belongs to that upstream, as it does at runtime;
            # a pinned OpenRouter route stays OpenRouter's whatever it names.
            try:
                _base_kind, pinned_provider = parse_openrouter_kind(raw_kind)
            except ValueError:
                pinned_provider = None
            owner = None if is_relabelled or pinned_provider else _declared_route_owner(route)
            if owner == provider:
                owner = None
            _merge_config_provider_spec(
                specs,
                provider=provider,
                adapter_kind=adapter_kind,
                default_base_url=base_url,
                model_id=model_id,
                display_name=str(route.get("provider_display_name") or "").strip(),
                from_route_label=bool(route_label) and route_label != adapter_kind,
                listed=owner is None,
            )
            if owner is not None:
                _merge_config_provider_spec(
                    specs,
                    provider=owner,
                    adapter_kind=adapter_kind,
                    default_base_url=base_url,
                    model_id=model_id,
                    reserved=False,
                )
    return {
        provider: replace(
            spec,
            default_base_url=base_url_with_provider_default(provider, spec.default_base_url),
        )
        for provider, spec in specs.items()
    }


def config_managed_provider_names(
    config_specs: Mapping[str, ConfigProviderSpec] | None = None,
) -> set[str]:
    """Return provider slugs managed by code or MODEL_CATALOG.

    Key-provider aliases registered by extensions count as code-managed:
    keys and routes under such a name are grouped under the alias target
    everywhere else, so a custom provider by that name would list no models
    and could be deleted while its routes still ran.
    """
    specs = config_specs if config_specs is not None else configured_provider_specs()
    return (
        set(PROVIDER_TARGETS)
        | set(dynamic_keys.aliased_key_providers())
        | {provider for provider, spec in specs.items() if spec.reserved}
    )


def reserved_for_built_in_adapters(provider: str) -> bool:
    """Return whether a new custom provider may not take *provider* as its name.

    These names are not managed providers, so a definition already stored
    under one keeps loading, with a warning at start
    (:func:`warn_of_custom_providers_under_reserved_names`); only creating one
    is refused. A name with environment key settings (``DEEPSEEK_API_KEY`` for
    ``deepseek``, and any an extension adds) pools the deployment's keys under
    it, so a custom provider by that name would list them on the Keys tab and
    could send them to its own Base URL. An adapter kind or provider label the
    gateway builds (:data:`RESERVED_PROVIDER_LABELS`, which an extension's
    adapters join) names that adapter's traffic in reports and the disable
    switch. Both are read at request time, so an extension's additions count.
    """
    return bool(dynamic_keys.provider_env_key_setting_names(provider)) or (
        provider in RESERVED_PROVIDER_LABELS
    )


def warn_of_custom_providers_under_reserved_names() -> list[str]:
    """Log a warning for each loaded custom provider whose name is reserved.

    Creating a custom provider under such a name is refused
    (:func:`reserved_for_built_in_adapters`), but one added before the name
    was reserved, or restored from a backup that holds one, still loads: a
    stored definition is never dropped unasked. It still pools the keys
    configured for its name, from the environment (``DEEPSEEK_API_KEY`` for
    ``deepseek``) or a catalog route of that name, and routes saved to it
    before then keep sending them to its Base URL. A new route cannot send
    them there unconfirmed, as its own Base URL counts only for the keys
    stored for it (``provider_routes._origins_given_keys``), but nothing moves
    what is saved, so the warning names the provider for an administrator to
    move.

    Returns:
        The names warned about, in the registry's order.
    """
    named: list[str] = []
    for definition in provider_registry.list_provider_definitions():
        provider = definition.provider
        if not reserved_for_built_in_adapters(provider):
            continue
        named.append(provider)
        env_names = dynamic_keys.provider_env_key_setting_names(provider)
        source = (
            f"keys from the environment ({env_names[0]})"
            if env_names
            else "one of its own adapters"
        )
        logger.warning(
            "Custom provider %r has a name the gateway reserves for %s. It was added "
            "before the name was reserved, or restored from a backup, and still pools the "
            "keys configured for %r, which routes saved to it may send to its Base URL %s. "
            "Add the provider again under another name, move its routes there, and delete "
            "this one.",
            provider,
            source,
            provider,
            definition.default_base_url,
        )
    return named


def config_route_provider_labels(
    config_specs: Mapping[str, ConfigProviderSpec] | None = None,
) -> set[str]:
    """Return slugs claimed by a route-level ``provider:`` label in MODEL_CATALOG.

    These are reserved against custom-provider creation like any other
    config-managed name, but they are not providers the gateway can build, so a
    stored custom definition sharing the slug must not be dropped at boot.
    """
    specs = config_specs if config_specs is not None else configured_provider_specs()
    return {
        provider
        for provider, spec in specs.items()
        if spec.from_route_label and provider not in PROVIDER_TARGETS
    }


def registry_provider_names(
    config_specs: Mapping[str, ConfigProviderSpec] | None = None,
) -> set[str]:
    """Return config-declared provider slugs that belong in the registry."""
    specs = config_specs if config_specs is not None else configured_provider_specs()
    return {provider for provider, spec in specs.items() if spec.listed}


def is_config_managed_provider(
    provider: str,
    config_specs: Mapping[str, ConfigProviderSpec],
) -> bool:
    """Return True for built-in providers sourced from code or MODEL_CATALOG.

    Deliberately excludes ``dynamic_keys.get_known_providers()``: custom
    providers register themselves there, so consulting it would misclassify a
    custom provider as built-in and take the custom delete path for it.
    Only a built-in provider's name is edited in this registry; its routes,
    and the Base URL each of them sets, are managed in the Routing tab and its
    keys in the Keys tab. Deleting one removes its catalog routes (see the
    delete endpoint).
    """
    return provider in config_managed_provider_names(config_specs)


def _openrouter_provider_label(provider_slug: str, provider_name: str | None) -> str:
    """Return a display label for an OpenRouter pinned sub-provider."""
    label = (provider_name or "").strip() or provider_slug
    return f"OpenRouter ({label})"


def target_for_provider(provider: str) -> ProviderTarget:
    """Resolve an upstream provider slug into a concrete ``ProviderTarget``."""
    cleaned = current_provider_name(str(provider or "").strip().lower())
    if not cleaned:
        raise RoutingValidationError("provider must not be blank")
    base_kind, pinned = parse_openrouter_kind(cleaned)
    if base_kind == "openrouter" and pinned:
        if not OPENROUTER_PROVIDER_RE.fullmatch(pinned):
            raise RoutingValidationError("openrouter_provider has invalid characters")
        return ProviderTarget(
            provider=cleaned,
            label=_openrouter_provider_label(pinned, None),
            kind=f"openrouter[{pinned}]",
            key_provider="openrouter",
            default_base_url=OPENROUTER_API_BASE_URL,
        )

    custom = provider_registry.get_provider_definition(cleaned)
    if custom is not None:
        return ProviderTarget(
            provider=custom.provider,
            label=custom.display_name,
            kind=custom.adapter_kind,
            key_provider=custom.provider,
            default_base_url=custom.default_base_url,
            chat_path="/chat/completions",
        )
    if cleaned in PROVIDER_TARGETS:
        return PROVIDER_TARGETS[cleaned]
    known = dynamic_keys.get_known_providers()
    if cleaned in known:
        return ProviderTarget(
            provider=cleaned,
            label=cleaned,
            kind=cleaned,
            key_provider=cleaned,
            default_base_url="",
        )
    if OPENROUTER_PROVIDER_RE.fullmatch(cleaned):
        return ProviderTarget(
            provider=cleaned,
            label=_openrouter_provider_label(cleaned, None),
            kind=f"openrouter[{cleaned}]",
            key_provider="openrouter",
            default_base_url=OPENROUTER_API_BASE_URL,
        )
    raise RoutingBadRequestError(
        f"Unknown provider {cleaned!r}: not a built-in kind, a custom provider, "
        "or a provider with a configured route or key"
    )


def openrouter_pin_for_target(target: ProviderTarget) -> str | None:
    """Return the pinned OpenRouter sub-provider slug for *target*, if any."""
    base_kind, pinned = parse_openrouter_kind(target.kind)
    return None if base_kind != "openrouter" else pinned


def primary_provider_for_target(target: ProviderTarget) -> str:
    """Return the primary upstream provider slug for *target*."""
    base_kind, _pinned = parse_openrouter_kind(target.kind)
    return "openrouter" if base_kind == "openrouter" else target.provider


def model_config_provider_for_target(target: ProviderTarget) -> str:
    """Return the provider label to store on ModelConfig for a route target."""
    base_kind, _pinned = parse_openrouter_kind(target.kind)
    if base_kind == "openrouter":
        return "openrouter"
    if base_kind == "openai_compat" and target.provider != base_kind:
        return target.provider
    return current_provider_name(base_kind)


def apply_target_adapter_defaults(cfg: dict[str, Any], target: ProviderTarget) -> None:
    """Reset target-derived adapter fields on a cloned ModelConfig dictionary."""
    cfg["chat_path"] = target.chat_path
    cfg["openrouter_pinned_provider"] = None
    cfg["provider_profile"] = None


def same_upstream_target(target: ProviderTarget, current_provider: str) -> bool:
    """Return whether *target* routes through the same upstream as *current_provider*."""
    try:
        current = target_for_provider(current_provider)
    except (RoutingBadRequestError, RoutingValidationError):
        return False
    if parse_openrouter_kind(target.kind)[0] == "openrouter":
        return target.kind == current.kind
    return target.provider == current.provider


def normalize_openrouter_sort(upstream_provider: str, openrouter_sort: str | None) -> str | None:
    """Validate and normalize an optional OpenRouter endpoint sort policy."""
    sort = openrouter_sort.strip() if openrouter_sort else None
    if not sort:
        return None
    if upstream_provider != "openrouter":
        raise RoutingValidationError(
            "openrouter_sort is only valid when upstream_provider is openrouter"
        )
    if sort not in _OPENROUTER_SORT_POLICIES:
        allowed = ", ".join(sorted(_OPENROUTER_SORT_POLICIES))
        raise RoutingValidationError(f"openrouter_sort must be one of: {allowed}")
    return sort


def stored_catalog_model_ids() -> set[str] | None:
    """Return ids in the latest stored catalog, or None when that set is not known.

    None keeps every live model. A process that has not loaded configuration,
    or a catalog the validator refuses, must not be treated as an empty catalog:
    that would drop the deployment's models. A saved empty catalog is an empty set.
    """
    from serving.config import app_config

    if not app_config.loaded_from_database():
        return None
    if app_config.validation_problem("MODEL_CATALOG"):
        return None
    return catalog_model_ids(app_config.configured_value("MODEL_CATALOG") or "")


def catalog_model_ids(raw: str) -> set[str] | None:
    """Read model IDs from a resolved catalog, distinguishing empty from invalid documents."""
    from serving.config.documents import DocumentError, parse

    try:
        document = parse(raw)
    except DocumentError:
        return None
    models = document.get("models")
    if models is None:
        return set()
    if not isinstance(models, list):
        return None
    found: set[str] = set()
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = model.get("id")
        if isinstance(model_id, str) and model_id:
            found.add(model_id)
    return found
