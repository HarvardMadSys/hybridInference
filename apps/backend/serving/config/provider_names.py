"""Adapter kinds whose routes belong to another provider.

A route's provider is normally its adapter kind: ``kind: zai`` is served by the
provider ``zai``. A backend extension can add a second way to call a provider
the gateway already has, such as a subscription endpoint that needs its own
request shape. Its kind is then one of that provider's, not a provider of its
own: :func:`assign_kind_to_provider` (through ``register_adapter_factory``'s
``provider`` argument) makes the routes, keys, switch and Admin row the
provider's.

The kind's name may already be stored as a provider, from when it was one: on
a route saved in Admin, on the list of providers switched off, or in a request's
pin. :func:`current_provider_name` reads such a name as the provider it is now,
so nothing stored has to be rewritten for the change, and a release from before
it still finds the names it wrote.
"""

from __future__ import annotations

_PROVIDER_BY_KIND: dict[str, str] = {}


def assign_kind_to_provider(kind: str, provider: str) -> None:
    """Make *kind*'s routes belong to *provider*.

    Raises:
        ValueError: If *kind* already belongs to a provider, or if either name
            would make a chain, whose end would depend on registration order.
    """
    if kind == provider:
        return
    if kind in _PROVIDER_BY_KIND:
        raise ValueError(f"Adapter kind {kind!r} already belongs to {_PROVIDER_BY_KIND[kind]!r}")
    if provider in _PROVIDER_BY_KIND:
        raise ValueError(
            f"{provider!r} is itself a kind of {_PROVIDER_BY_KIND[provider]!r}, not a provider"
        )
    if kind in _PROVIDER_BY_KIND.values():
        raise ValueError(f"{kind!r} is the provider of other adapter kinds")
    _PROVIDER_BY_KIND[kind] = provider


def current_provider_name(name: str) -> str:
    """Return the provider *name* stands for: itself, unless it is an assigned kind."""
    return _PROVIDER_BY_KIND.get(name, name)


def assigned_kinds() -> frozenset[str]:
    """Return the kinds that belong to another provider; none is a provider's name."""
    return frozenset(_PROVIDER_BY_KIND)


def stored_provider_names(provider: str) -> list[str]:
    """Return every name *provider* may be stored under, its current name first."""
    current = current_provider_name(provider)
    return [current, *sorted(k for k, owner in _PROVIDER_BY_KIND.items() if owner == current)]
