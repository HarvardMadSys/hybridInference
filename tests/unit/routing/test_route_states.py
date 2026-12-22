"""Per-route admin disable in FixedRouter (``serving.config.route_states``).

A disabled route keeps its configuration and weights but is selected by
nothing: not the weighted draw, not a fallback after a failure, not the
offload route, and not RouteWise's candidate set. Enabling it again restores
the weight it had.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from routing.offload import OffloadPolicy
from routing.routers import (
    EXCLUSION_PROVIDER_DISABLED,
    EXCLUSION_ROUTE_DISABLED,
    FixedRouter,
)
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.config.route_states import RouteState, RouteStateResolver

MODEL = "m"
MESSAGES = [{"role": "user", "content": "hi"}]


class _Adapter(BaseAdapter):
    def __init__(self, name: str, *, fail: bool = False) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider=name,
                base_url=f"https://{name}.example/v1",
                endpoint_id=f"{MODEL}:{name}-api",
                route_metadata={"route_id": f"route-{name}"},
            )
        )
        self.fail = fail
        self.calls = 0

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any):
        self.calls += 1
        if self.fail:
            raise RuntimeError("upstream 500")
        return self.format_response(content=self.config.provider, model=MODEL)

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any):
        self.calls += 1
        yield self.format_stream_chunk(content=self.config.provider, model=MODEL)


class _Policies:
    def __init__(self, route_id: str) -> None:
        self.policy = OffloadPolicy(route_id=route_id, wait_seconds=0.05)

    def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
        return self.policy if model_id == MODEL else None


def _states(*disabled_route_ids: str) -> RouteStateResolver:
    resolver = RouteStateResolver(store=None)
    for route_id in disabled_route_ids:
        resolver.set_state(MODEL, route_id, RouteState(disabled=True))
    return resolver


@pytest.fixture(autouse=True)
def _first_draw_wins(monkeypatch):
    monkeypatch.setattr("random.random", lambda: 0.0)


def test_a_disabled_route_is_never_drawn():
    first, second = _Adapter("first"), _Adapter("second")
    router = FixedRouter(route_state_resolver=_states("route-first"))
    router.register_route(MODEL, [(first, 1.0), (second, 1.0)])

    for _ in range(20):
        assert router.select_adapter(MODEL) is second


async def test_a_disabled_route_is_not_a_fallback():
    primary = _Adapter("primary", fail=True)
    disabled = _Adapter("disabled")
    backup = _Adapter("backup")
    router = FixedRouter(route_state_resolver=_states("route-disabled"))
    router.register_route(MODEL, [(primary, 1.0), (disabled, 1.0), (backup, 1.0)])

    resp = await router.chat_completion(MODEL, MESSAGES)

    assert resp["choices"][0]["message"]["content"] == "backup"
    assert disabled.calls == 0
    assert [a["endpoint_id"] for a in resp["_routing"]["failed_attempts"]] == ["m:primary-api"]


async def test_a_disabled_route_is_not_the_offload_route():
    primary = _Adapter("primary", fail=True)
    reserved = _Adapter("reserved")
    states = RouteStateResolver(store=None)
    router = FixedRouter(
        offload_policy_resolver=_Policies("route-reserved"),
        route_state_resolver=states,
    )
    router.register_route(MODEL, [(primary, 1.0), (reserved, 1.0)])

    # Enabled, the offload route is the last resort once the primary fails.
    resp = await router.chat_completion(MODEL, MESSAGES)
    assert resp["choices"][0]["message"]["content"] == "reserved"
    assert reserved.calls == 1

    states.set_state(MODEL, "route-reserved", RouteState(disabled=True))
    with pytest.raises(RuntimeError, match="upstream 500"):
        await router.chat_completion(MODEL, MESSAGES)
    assert reserved.calls == 1


def test_a_disabled_route_is_reported_as_an_exclusion():
    first, second = _Adapter("first"), _Adapter("second")
    router = FixedRouter(route_state_resolver=_states("route-second"))
    router.register_route(MODEL, [(first, 1.0), (second, 1.0)])

    (fact,) = router.get_route_exclusions()

    assert fact["endpoint_id"] == "m:second-api"
    assert fact["reasons"] == [EXCLUSION_ROUTE_DISABLED]


class _DisabledProviders:
    def __init__(self, *providers: str) -> None:
        self.providers = set(providers)

    def is_disabled(self, provider: str) -> bool:
        return provider in self.providers


def test_the_exclusion_says_why_a_route_is_out_and_matches_its_weight():
    """A weight of 0 alone cannot tell a disabled route from one given no share."""
    kept, idle, disabled, off = (_Adapter(name) for name in ("kept", "idle", "disabled", "off"))
    router = FixedRouter(
        route_state_resolver=_states("route-disabled"),
        disabled_provider_resolver=_DisabledProviders("off"),
    )
    router.register_route(MODEL, [(kept, 1.0), (idle, 0.0), (disabled, 1.0), (off, 1.0)])

    reasons = [router.route_admin_exclusion(MODEL, a) for a in (kept, idle, disabled, off)]

    assert reasons == [None, None, EXCLUSION_ROUTE_DISABLED, EXCLUSION_PROVIDER_DISABLED]
    (effective,) = router.iter_effective_routes()
    for (adapter, weight), reason in zip(effective.adapters, reasons, strict=True):
        assert (weight == 0.0) == (reason is not None or adapter is idle)
    # A route is disabled per model; a provider for every model.
    assert router.route_admin_exclusion("another-model", disabled) is None
    assert router.route_admin_exclusion("another-model", off) == EXCLUSION_PROVIDER_DISABLED
    assert router.route_admin_exclusion(None, disabled) is None


async def test_a_resolver_whose_first_load_failed_is_not_ready_until_one_succeeds():
    """An unread snapshot is unknown, not empty; a later failure keeps the last good one."""
    rows = [{"model_id": MODEL, "route_id": "a", "disabled": True, "removed": False}]
    store = SimpleNamespace(
        list_all_provider_route_states=AsyncMock(
            side_effect=[RuntimeError("down"), rows, RuntimeError("down again")]
        )
    )
    resolver = RouteStateResolver(store)
    # One never asked to load holds exactly what it is given.
    assert resolver.ready is True

    with pytest.raises(RuntimeError):
        await resolver.load_all()
    assert resolver.ready is False

    assert await resolver.load_all() is True
    assert resolver.ready is True

    with pytest.raises(RuntimeError):
        await resolver.load_all()
    assert resolver.ready is True
    assert resolver.is_excluded(MODEL, "a")
