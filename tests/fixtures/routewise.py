"""RouteWise routers for tests, and the route table, adapters, quota pool and
warm latency envelope they are built from.

They lived in ``tests/unit/routing/routewise/test_routewise_router.py``, which other test modules imported. Imported from a
test module, the helpers loaded a second copy of it; from here there is one.
"""

from __future__ import annotations

import datetime as dt
import itertools
import time
from typing import Any
from unittest.mock import MagicMock

from routing.route_table import EffectiveRoute
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import (
    RouteWiseRouter,
)

_ADAPTER_COUNTER = itertools.count()


def _make_model_config(
    model_id: str = "test-model",
    provider: str = "openai_compat",
    provider_type: str = "on_demand",
    prompt_price: str = "0.001",
    completion_price: str = "0.002",
    endpoint_id: str | None = None,
    quota_source: dict[str, str] | None = None,
    quota: dict[str, object] | None = None,
    concurrency: dict[str, object] | None = None,
    quota_pool: str | None = None,
    concurrency_pool: str | None = None,
    route_metadata: dict[str, object] | None = None,
    on_demand: bool = False,
) -> MagicMock:
    """Create a mock ModelConfig.

    Quota/concurrency routes get a default route-level resource block so most
    tests do not have to spell one out.
    """
    cfg = MagicMock()
    cfg.id = model_id
    cfg.provider = provider
    cfg.provider_type = provider_type
    cfg.endpoint_id = endpoint_id or f"{model_id}:{provider}:{next(_ADAPTER_COUNTER)}"
    # Concrete (JSON-serializable) base_url so the synthetic _routing chunk
    # emitted by FixedRouter.stream_chat_completion can be json.dumps()'d.
    cfg.base_url = f"https://{provider}.example/v1"
    cfg.pricing = {"prompt": prompt_price, "completion": completion_price}
    cfg.pricing_currency = "USD"
    if quota_source is not None:
        cfg.quota_source = quota_source
    elif provider_type == "quota":
        # Quota routes require a usage truth source; default a stub one.
        cfg.quota_source = {
            "provider": "stub",
            "usage_label": "Daily requests",
            "unit": "requests",
        }
    else:
        cfg.quota_source = None
    cfg.quota = (
        quota if quota is not None else ({"limit": 10_000} if provider_type == "quota" else None)
    )
    cfg.concurrency = (
        concurrency
        if concurrency is not None
        else ({"limit": 4} if provider_type == "concurrency" else None)
    )
    cfg.quota_pool = quota_pool
    cfg.concurrency_pool = concurrency_pool
    cfg.route_metadata = route_metadata or {}
    # Explicit False, not a Mock attribute: the probe path skips on the literal
    # True, and a bare MagicMock attribute must not read as "flagged on-demand"
    # to any future truthiness check either.
    cfg.on_demand = on_demand
    return cfg


def _make_adapter(
    model_id: str = "test-model",
    provider: str = "openai_compat",
    provider_type: str = "on_demand",
    prompt_price: str = "0.001",
    completion_price: str = "0.002",
    endpoint_id: str | None = None,
    quota_source: dict[str, str] | None = None,
    quota: dict[str, object] | None = None,
    concurrency: dict[str, object] | None = None,
    quota_pool: str | None = None,
    concurrency_pool: str | None = None,
    route_metadata: dict[str, object] | None = None,
    on_demand: bool = False,
) -> MagicMock:
    """Create a mock adapter with a mock ModelConfig."""
    adapter = MagicMock()
    adapter.config = _make_model_config(
        model_id=model_id,
        provider=provider,
        provider_type=provider_type,
        prompt_price=prompt_price,
        completion_price=completion_price,
        endpoint_id=endpoint_id,
        quota_source=quota_source,
        quota=quota,
        concurrency=concurrency,
        quota_pool=quota_pool,
        concurrency_pool=concurrency_pool,
        route_metadata=route_metadata,
        on_demand=on_demand,
    )
    return adapter


class _FakeRouteTable:
    """Minimal RouteTableView double with mutable effective-weight fixtures."""

    def __init__(self) -> None:
        self._routes: dict[str, tuple[tuple[Any, float], ...]] = {}
        self.weight_overrides: dict[str, float] = {}

    def add(self, model_id: str, adapters_with_weights: list[tuple[Any, float]]) -> None:
        self._routes[model_id] = tuple(adapters_with_weights)

    def iter_effective_routes(self) -> tuple[EffectiveRoute, ...]:
        return tuple(
            EffectiveRoute(
                route_key=model_id,
                canonical_model_id=model_id,
                adapters=tuple(
                    (
                        adapter,
                        float(self.weight_overrides.get(adapter.config.endpoint_id, weight)),
                    )
                    for adapter, weight in adapters
                ),
            )
            for model_id, adapters in self._routes.items()
        )

    def canonical_id(self, model_id: str) -> str:
        return model_id


def _quota_pool(router: RouteWiseRouter):
    """Return the router's only quota pool (single-pool test fixtures)."""
    return next(iter(router.quota_pools.values()))


def _seed_quota_snapshots(router: RouteWiseRouter, *, used: float = 0.0) -> None:
    """Install a ready provider snapshot for every quota pool on the router.

    Quota pools are snapshot-backed; unit tests seed the store directly
    instead of running the async refresh loop.
    """
    from datetime import datetime

    from routing.routewise.quota import ProviderQuotaSnapshot

    now = datetime.now(dt.UTC)
    for pool in router.quota_pools.values():
        router.quota_snapshots._snapshots[pool.source] = ProviderQuotaSnapshot(
            source=pool.source,
            used=used,
            limit=float(pool.policy.limit),
            reset_at=None,
            fetched_at=now,
        )
        router.quota_snapshots._local_increments[pool.source] = 0


def _make_router_with_quota_and_api(
    config: RouteWiseConfig | None = None,
    prompt_price: str = "3.0",
    completion_price: str = "15.0",
    quota_limit: int = 10_000,
) -> tuple[RouteWiseRouter, MagicMock, MagicMock]:
    """Build a RouteWiseRouter with one S_Q and one S_A adapter.

    Prices are per-1M-token (matching models.yaml convention).

    Returns:
        (router, quota_adapter, api_adapter)
    """
    if config is None:
        config = RouteWiseConfig()
    quota_adapter = _make_adapter(
        provider_type="quota",
        prompt_price=prompt_price,
        completion_price=completion_price,
        endpoint_id="test-model:quota-provider",
        quota={"limit": quota_limit},
    )
    api_adapter = _make_adapter(
        provider_type="on_demand",
        prompt_price=prompt_price,
        completion_price=completion_price,
        endpoint_id="test-model:api-provider",
    )
    fr = _FakeRouteTable()
    fr.add("test-model", [(quota_adapter, 0.5), (api_adapter, 0.5)])
    router = RouteWiseRouter(route_table=fr, config=config)
    _seed_quota_snapshots(router)
    return router, quota_adapter, api_adapter


def _warm_envelope(
    router: RouteWiseRouter,
    *,
    lower: float,
    upper: float,
    model_id: str = "test-model",
    n: int = 50,
) -> None:
    """Pre-populate the cost envelope so its P10/P90 ≈ (lower, upper).

    Tests previously injected a deterministic envelope by setting
    ``shadow_price_L_seed`` / ``shadow_price_U_seed`` on ``RouteWiseConfig``,
    relying on the now-removed seed fallback in ``CostEnvelopeEstimator``.
    With the seed path gone, deterministic envelopes are constructed by
    feeding observations directly: ``n // 2`` samples at ``lower`` and
    ``n // 2`` at ``upper`` produce P10 = lower and P90 = upper for the
    default 10 / 90 percentiles.
    """

    pool = router._routewise_pool(model_id)
    half = max(n // 2, 1)
    base_ts = time.time() - 1.0
    for _ in range(half):
        router.envelope.observe(pool, lower, now=base_ts)
    for _ in range(half):
        router.envelope.observe(pool, upper, now=base_ts)


def _make_router_with_two_api(
    config: RouteWiseConfig | None = None,
) -> tuple[RouteWiseRouter, MagicMock, MagicMock]:
    """Build a RouteWiseRouter with two S_A adapters (no S_Q).

    Returns:
        (router, api_adapter_a, api_adapter_b)
    """
    if config is None:
        config = RouteWiseConfig()
    api_a = _make_adapter(
        provider_type="on_demand",
        prompt_price="3.0",
        completion_price="15.0",
        endpoint_id="test-model:api-a",
    )
    api_b = _make_adapter(
        provider_type="on_demand",
        prompt_price="4.0",
        completion_price="20.0",
        endpoint_id="test-model:api-b",
    )
    fr = _FakeRouteTable()
    fr.add("test-model", [(api_a, 0.5), (api_b, 0.5)])
    router = RouteWiseRouter(route_table=fr, config=config)
    return router, api_a, api_b
