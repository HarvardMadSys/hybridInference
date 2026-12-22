"""Tests for ``PricingLookup`` and ``CostTracker``."""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.routing_info import Pricing, RoutingInfo
from serving.utils import context as req_ctx

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _make_adapter(
    provider: str, base_url: str, pricing: dict[str, str] | None, endpoint_id: str | None = None
) -> Any:
    """Build a minimal mock adapter with .config matching real adapters."""
    config = MagicMock()
    config.provider = provider
    config.base_url = base_url
    config.endpoint_id = endpoint_id
    config.pricing = pricing
    config.pricing_currency = "USD"
    adapter = MagicMock()
    adapter.config = config
    return adapter


def _make_router(routes: dict[str, list[Any]]) -> Any:
    """Build a router whose .routes maps model_id → RouteConfig-like list."""
    router = MagicMock()
    router.routes = {}
    for model_id, adapters in routes.items():
        route = MagicMock()
        route.adapters = [(a, 1.0) for a in adapters]
        router.routes[model_id] = route
    return router


# ---------------------------------------------------------------------------
# PricingLookup
# ---------------------------------------------------------------------------


def _registered_openai(endpoint_id: str | None) -> tuple[Any, PricingLookup, RoutingInfo]:
    """One priced adapter, a lookup over it, and a routing that targets it."""
    adapter = _make_adapter(
        provider="openai",
        base_url="https://api.openai.com/v1",
        pricing={"prompt": "3.0", "completion": "15.0"},
        endpoint_id=endpoint_id,
    )
    lookup = PricingLookup(router=_make_router({"gpt-4": [adapter]}))
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        base_url="https://api.openai.com/v1",
        endpoint_id=endpoint_id,
    )
    return adapter, lookup, routing


_LOOKUP_PATHS = [
    pytest.param("openai-prod", id="by-endpoint-id"),
    pytest.param(None, id="provider-base-url-fallback"),
]


@pytest.mark.parametrize("endpoint_id", _LOOKUP_PATHS)
def test_pricing_lookup_caches(endpoint_id):
    adapter, lookup, routing = _registered_openai(endpoint_id)

    # Prime the cache.
    first = lookup.for_routing(routing)
    # Mutate the adapter's pricing post-hoc; cached value must remain.
    adapter.config.pricing = {"prompt": "999.0", "completion": "999.0"}
    second = lookup.for_routing(routing)
    assert first == second


def test_empty_attempt_snapshot_does_not_borrow_replacement_route_price():
    adapter = _make_adapter(
        provider="openai",
        base_url="https://api.openai.com/v1",
        pricing={"prompt": "9", "completion": "15"},
        endpoint_id="openai-prod",
    )
    lookup = PricingLookup(router=_make_router({"gpt-4": [adapter]}))
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        endpoint_id="openai-prod",
        extra={"pricing": {}},
    )

    assert lookup.for_routing(routing) is None
    assert lookup.raw_dict_for_routing(routing) == {}


def test_pricing_lookup_does_not_cache_across_scheduled_price_windows():
    adapter = _make_adapter(
        provider="deepseek",
        base_url="https://api.deepseek.com",
        pricing={"prompt": "0.14", "completion": "0.28"},
        endpoint_id="deepseek-v4-flash:deepseek-api",
    )
    adapter.config.pricing_schedule = {
        "effective_at": "2026-08-16T16:00:00Z",
        "timezone": "UTC",
        "default": {"prompt": "0.22", "completion": "0.66"},
        "windows": [
            {
                "start": "01:00",
                "end": "04:00",
                "pricing": {"prompt": "0.44", "completion": "1.32"},
            }
        ],
    }
    lookup = PricingLookup(router=_make_router({"deepseek-v4-flash": [adapter]}))
    routing = RoutingInfo(
        request_id="rid",
        model="deepseek-v4-flash",
        provider="deepseek",
        endpoint_id="deepseek-v4-flash:deepseek-api",
    )

    with req_ctx.push(pricing_time=dt.datetime(2026, 8, 17, 2, tzinfo=dt.UTC)):
        peak = lookup.raw_dict_for_routing(routing)
    with req_ctx.push(pricing_time=dt.datetime(2026, 8, 17, 12, tzinfo=dt.UTC)):
        off_peak = lookup.raw_dict_for_routing(routing)

    assert peak == {"prompt": "0.44", "completion": "1.32"}
    assert off_peak == {"prompt": "0.22", "completion": "0.66"}


def test_pricing_lookup_for_routing_handles_invalid_dict_gracefully():
    """Non-numeric pricing strings parse to None, not exception."""
    router = _make_router({})
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        extra={"pricing": {"prompt": "not-a-number", "completion": "1.5"}},
    )
    # Falls through to None when conversion fails.
    assert lookup.for_routing(routing) is None


@pytest.mark.parametrize("old_pricing", [{"prompt": "1", "completion": "2"}, None])
def test_pricing_lookup_follows_an_adapter_replaced_under_the_same_endpoint_id(old_pricing):
    """An admin route edit installs a new adapter and keeps the endpoint id.

    The edited route must be billed and logged at its new price from the next
    request on, including a route first seen with no pricing at all.
    """
    old = _make_adapter(
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        pricing=old_pricing,
        endpoint_id="m:openrouter-api",
    )
    router = _make_router({"m": [old]})
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="m",
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        endpoint_id="m:openrouter-api",
    )
    lookup.for_routing(routing)
    lookup.raw_dict_for_routing(routing)

    new = _make_adapter(
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        pricing={"prompt": "10", "completion": "20"},
        endpoint_id="m:openrouter-api",
    )
    router.routes["m"].adapters = [(new, 1.0)]

    pricing = lookup.for_routing(routing)
    assert pricing is not None
    assert (pricing.prompt_price, pricing.completion_price) == (10.0, 20.0)
    assert lookup.raw_dict_for_routing(routing) == {"prompt": "10", "completion": "20"}


# ---------------------------------------------------------------------------
# CostTracker — math + scheduling
# ---------------------------------------------------------------------------


@pytest.fixture
def op_store():
    op = MagicMock()
    op.increment_user_cost = AsyncMock()
    return op


@pytest.fixture
def empty_lookup():
    return PricingLookup(router=_make_router({}))


@pytest.mark.asyncio
async def test_cost_tracker_zero_cost_does_not_schedule_increment(op_store, empty_lookup):
    """When tokens * price == 0, nothing is incremented (matches today)."""
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    pricing = Pricing(prompt_price=0.5, completion_price=1.5)
    routing = RoutingInfo(request_id="rid", model="gpt-4", pricing=pricing)
    enriched = await tracker.schedule_increment(
        user_id="u1",
        routing=routing,
        prompt_tokens=0,
        completion_tokens=0,
    )
    assert enriched.charged == pytest.approx(0.0)
    assert enriched.upstream_cost_usd is None
    for _ in range(10):
        await asyncio.sleep(0)
    op_store.increment_user_cost.assert_not_awaited()


# ---------------------------------------------------------------------------
# Cost-math byte-for-byte parity with calculate_cost
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Unknown vs zero cache in the cost path
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# What a response states: the charge, and a stream's quote of it
# ---------------------------------------------------------------------------


_QUOTED_USAGES = [
    {"prompt_tokens": 1000, "completion_tokens": 500},
    {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
    # A reported total says whether completion_tokens includes reasoning.
    {"prompt_tokens": 1000, "completion_tokens": 100, "reasoning_tokens": 400},
    {
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "reasoning_tokens": 400,
        "total_tokens": 1100,
    },
    {"prompt_tokens": 10000, "completion_tokens": 200, "cache_read_tokens": 5000},
    {"prompt_tokens": 9, "completion_tokens": 3, "cache_read_tokens": None},
    {},
]


@pytest.mark.parametrize("usage", _QUOTED_USAGES)
def test_quote_is_what_charge_charges_for_the_same_usage(op_store, empty_lookup, usage):
    """A stream's usage chunk states the quote; the charge at its end must agree."""
    from serving.servers.routers.completions_cost import charge_kwargs

    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    pricing = Pricing(
        prompt_price=3.0, completion_price=15.0, cache_read_price=0.3, cache_write_price=3.75
    )
    routing = RoutingInfo(request_id="rid", model="gpt-4", pricing=pricing)

    quoted = tracker.quote(routing=routing, usage=usage)
    charged = tracker.charge(user_id="u1", routing=routing, **charge_kwargs(usage)).charged

    assert quoted == charged
    assert charged is not None


def test_an_unpriced_request_has_no_charge_or_quote(op_store, empty_lookup):
    # upstream_cost_usd may hold what the upstream reported; charged never does.
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    routing = RoutingInfo(request_id="rid", model="gpt-4", upstream_cost_usd=0.02)

    enriched = tracker.charge(
        user_id="u1", routing=routing, prompt_tokens=1000, completion_tokens=500
    )

    assert enriched.charged is None
    assert tracker.quote(routing=routing, usage={"prompt_tokens": 1000}) is None


def test_charge_kwargs_reads_usage_as_every_caller_of_charge_did():
    from serving.servers.routers.completions_cost import charge_kwargs

    assert charge_kwargs({}) == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": None,
        "cache_read_tokens": None,
        "cache_write_tokens": None,
        "reasoning_tokens": 0,
    }
    assert charge_kwargs(
        {
            "prompt_tokens": 7,
            "completion_tokens": None,
            "total_tokens": 9,
            "cache_read_tokens": 0,
            "cache_write_tokens": 2,
            "reasoning_tokens": 1,
        }
    ) == {
        "prompt_tokens": 7,
        "completion_tokens": 0,
        "total_tokens": 9,
        "cache_read_tokens": 0,
        "cache_write_tokens": 2,
        "reasoning_tokens": 1,
    }
