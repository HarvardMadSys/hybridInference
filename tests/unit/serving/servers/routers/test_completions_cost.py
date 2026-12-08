"""Tests for ``PricingLookup`` and ``CostTracker``."""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest

from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.routing_info import Pricing, RoutingInfo
from serving.storage.utils import calculate_cost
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


def test_pricing_lookup_returns_none_when_routing_has_no_keys():
    router = _make_router({})
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(request_id="rid", model="gpt-4")
    assert lookup.for_routing(routing) is None


def test_pricing_lookup_picks_up_embedded_dict_from_extra():
    """Adapter-emitted pricing in routing.extra wins over registry lookup."""
    router = _make_router({})  # registry empty
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        base_url="https://api.openai.com/v1",
        extra={"pricing": {"prompt": "0.5", "completion": "1.5"}},
    )
    pricing = lookup.for_routing(routing)
    assert isinstance(pricing, Pricing)
    assert pricing.prompt_price == 0.5
    assert pricing.completion_price == 1.5
    assert pricing.cache_read_price == 0.0
    assert pricing.cache_write_price == 0.0


def test_pricing_lookup_fetches_from_registered_adapter_by_endpoint_id():
    adapter = _make_adapter(
        provider="openai",
        base_url="https://api.openai.com/v1",
        pricing={"prompt": "3.0", "completion": "15.0"},
        endpoint_id="openai-prod",
    )
    router = _make_router({"gpt-4": [adapter]})
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        base_url="https://api.openai.com/v1",
        endpoint_id="openai-prod",
    )
    pricing = lookup.for_routing(routing)
    assert pricing is not None
    assert pricing.prompt_price == 3.0
    assert pricing.completion_price == 15.0


def test_pricing_lookup_caches_by_endpoint_id():
    adapter = _make_adapter(
        provider="openai",
        base_url="https://api.openai.com/v1",
        pricing={"prompt": "3.0", "completion": "15.0"},
        endpoint_id="openai-prod",
    )
    router = _make_router({"gpt-4": [adapter]})
    # Use a counter to detect repeated walks.
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        base_url="https://api.openai.com/v1",
        endpoint_id="openai-prod",
    )

    # Prime the cache.
    first = lookup.for_routing(routing)
    # Mutate the adapter's pricing post-hoc; cached value must remain.
    adapter.config.pricing = {"prompt": "999.0", "completion": "999.0"}
    second = lookup.for_routing(routing)
    assert first == second


def test_pricing_lookup_falls_back_to_provider_base_url_when_no_endpoint_id():
    adapter = _make_adapter(
        provider="anthropic",
        base_url="https://api.anthropic.com/v1",
        pricing={"prompt": "8.0", "completion": "24.0"},
        endpoint_id=None,
    )
    router = _make_router({"claude-sonnet": [adapter]})
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="claude-sonnet",
        provider="anthropic",
        base_url="https://api.anthropic.com/v1",
        endpoint_id=None,
    )
    pricing = lookup.for_routing(routing)
    assert pricing is not None
    assert pricing.prompt_price == 8.0
    assert pricing.completion_price == 24.0


def test_pricing_lookup_returns_none_when_adapter_has_no_pricing():
    adapter = _make_adapter(
        provider="local",
        base_url="http://localhost:8080",
        pricing=None,  # adapter without pricing config
        endpoint_id="local-vllm",
    )
    router = _make_router({"local": [adapter]})
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="local",
        provider="local",
        base_url="http://localhost:8080",
        endpoint_id="local-vllm",
    )
    assert lookup.for_routing(routing) is None


def test_pricing_lookup_raw_dict_for_routing_returns_dict_for_log_payload():
    """The log row needs the original adapter dict — same shape as today."""
    adapter = _make_adapter(
        provider="openai",
        base_url="https://api.openai.com/v1",
        pricing={"prompt": "3.0", "completion": "15.0"},
        endpoint_id="openai-prod",
    )
    router = _make_router({"gpt-4": [adapter]})
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        base_url="https://api.openai.com/v1",
        endpoint_id="openai-prod",
    )
    raw = lookup.raw_dict_for_routing(routing)
    assert raw == {"prompt": "3.0", "completion": "15.0"}


def test_pricing_lookup_raw_dict_prefers_embedded_extra_over_registry():
    """Adapter-emitted dict in extra overrides registry-config pricing."""
    adapter = _make_adapter(
        provider="openai",
        base_url="https://api.openai.com/v1",
        pricing={"prompt": "3.0", "completion": "15.0"},
        endpoint_id="openai-prod",
    )
    router = _make_router({"gpt-4": [adapter]})
    lookup = PricingLookup(router=router)
    embedded = {"prompt": "0.5", "completion": "1.5"}
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        base_url="https://api.openai.com/v1",
        endpoint_id="openai-prod",
        extra={"pricing": embedded},
    )
    assert lookup.raw_dict_for_routing(routing) == embedded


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


def test_pricing_lookup_caches_provider_base_url_fallback():
    """Cache hits even on the (provider, base_url) fallback path."""
    adapter = _make_adapter(
        provider="anthropic",
        base_url="https://api.anthropic.com/v1",
        pricing={"prompt": "8.0", "completion": "24.0"},
        endpoint_id=None,
    )
    router = _make_router({"claude-sonnet": [adapter]})
    lookup = PricingLookup(router=router)
    routing = RoutingInfo(
        request_id="rid",
        model="claude-sonnet",
        provider="anthropic",
        base_url="https://api.anthropic.com/v1",
        endpoint_id=None,
    )
    first = lookup.for_routing(routing)
    adapter.config.pricing = {"prompt": "999.0", "completion": "999.0"}
    second = lookup.for_routing(routing)
    assert first == second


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
async def test_cost_tracker_no_pricing_no_increment(op_store, empty_lookup):
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    routing = RoutingInfo(request_id="rid", model="gpt-4")  # no pricing
    enriched = await tracker.schedule_increment(
        user_id="u1",
        routing=routing,
        prompt_tokens=1000,
        completion_tokens=500,
    )
    # No cost computed → routing unchanged.
    assert enriched.upstream_cost_usd is None
    # Allow any background task to settle.
    for _ in range(10):
        await asyncio.sleep(0)
    op_store.increment_user_cost.assert_not_awaited()


@pytest.mark.asyncio
async def test_cost_tracker_uses_typed_routing_pricing_first(op_store, empty_lookup):
    from serving.utils import context as req_ctx

    req_ctx.update({req_ctx.PROJECT_ID: "proj_admitted"})
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    pricing = Pricing(prompt_price=0.5, completion_price=1.5)
    routing = RoutingInfo(request_id="rid", model="gpt-4", pricing=pricing)
    enriched = await tracker.schedule_increment(
        user_id="u1",
        routing=routing,
        prompt_tokens=1000,
        completion_tokens=500,
        api_key_id=12,
    )
    req_ctx.reset_request_scope()
    expected = calculate_cost(
        {"prompt_tokens": 1000, "completion_tokens": 500},
        {"prompt": "0.5", "completion": "1.5"},
    )
    assert enriched.charged == pytest.approx(expected)
    assert enriched.upstream_cost_usd is None
    for _ in range(10):
        await asyncio.sleep(0)
    op_store.increment_user_cost.assert_awaited_once()
    call_args = op_store.increment_user_cost.call_args
    assert call_args[0][0] == "u1"
    assert call_args[0][1] == pytest.approx(expected)
    assert call_args.kwargs == {
        "api_key_id": 12,
        "day": ANY,
        "requests": 1,
        "project_id": "proj_admitted",
    }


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


@pytest.mark.asyncio
async def test_cost_tracker_falls_back_to_lookup_when_routing_pricing_none(op_store):
    """If routing.pricing is None, fall back to PricingLookup."""
    adapter = _make_adapter(
        provider="openai",
        base_url="https://api.openai.com/v1",
        pricing={"prompt": "0.5", "completion": "1.5"},
        endpoint_id="openai-prod",
    )
    router = _make_router({"gpt-4": [adapter]})
    lookup = PricingLookup(router=router)
    tracker = CostTracker(op_store=op_store, pricing=lookup)
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        base_url="https://api.openai.com/v1",
        endpoint_id="openai-prod",
    )
    enriched = await tracker.schedule_increment(
        user_id="u1",
        routing=routing,
        prompt_tokens=1000,
        completion_tokens=500,
    )
    expected = calculate_cost(
        {"prompt_tokens": 1000, "completion_tokens": 500},
        {"prompt": "0.5", "completion": "1.5"},
    )
    assert enriched.charged == pytest.approx(expected)
    assert enriched.upstream_cost_usd is None


@pytest.mark.asyncio
async def test_cost_tracker_swallows_increment_errors(op_store, empty_lookup, caplog):
    op_store.increment_user_cost.side_effect = RuntimeError("DB down")
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    pricing = Pricing(prompt_price=0.5, completion_price=1.5)
    routing = RoutingInfo(request_id="rid", model="gpt-4", pricing=pricing)
    enriched = await tracker.schedule_increment(
        user_id="u1",
        routing=routing,
        prompt_tokens=1000,
        completion_tokens=500,
    )
    assert enriched.charged is not None
    assert enriched.upstream_cost_usd is None
    # Drain the background task; should not raise.
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_cost_tracker_no_op_store_skips_increment(empty_lookup):
    tracker = CostTracker(op_store=None, pricing=empty_lookup)
    pricing = Pricing(prompt_price=0.5, completion_price=1.5)
    routing = RoutingInfo(request_id="rid", model="gpt-4", pricing=pricing)
    enriched = await tracker.schedule_increment(
        user_id="u1",
        routing=routing,
        prompt_tokens=1000,
        completion_tokens=500,
    )
    # Cost is still computed (so the log row gets it) but no DB call.
    assert enriched.charged is not None
    assert enriched.upstream_cost_usd is None


# ---------------------------------------------------------------------------
# Cost-math byte-for-byte parity with calculate_cost
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("usage", "pricing_dict"),
    [
        # Plain prompt + completion.
        (
            {"prompt_tokens": 1000, "completion_tokens": 500},
            {"prompt": "0.15", "completion": "1.25"},
        ),
        # With cache_read pricing > 0 (subtracts from billable prompt).
        (
            {
                "prompt_tokens": 6000,
                "completion_tokens": 500,
                "reasoning_tokens": 200,
                "total_tokens": 6700,
                "cache_read_tokens": 5000,
            },
            {
                "prompt": "0.28",
                "completion": "0.42",
                "input_cache_reads": "0.028",
            },
        ),
        # Reasoning reported separately but already included in completion_tokens.
        (
            {
                "prompt_tokens": 6000,
                "completion_tokens": 700,
                "reasoning_tokens": 200,
                "total_tokens": 6700,
                "cache_read_tokens": 5000,
            },
            {
                "prompt": "0.28",
                "completion": "0.42",
                "input_cache_reads": "0.028",
            },
        ),
        # cache_read price 0 → cached tokens fall back to prompt rate.
        (
            {
                "prompt_tokens": 10000,
                "completion_tokens": 0,
                "cache_read_tokens": 8000,
            },
            {"prompt": "3.0", "completion": "15.0"},
        ),
        # cache > prompt clamps to 0.
        (
            {
                "prompt_tokens": 100,
                "completion_tokens": 0,
                "cache_read_tokens": 500,
            },
            {
                "prompt": "3.0",
                "completion": "15.0",
                "input_cache_reads": "0.30",
            },
        ),
        # Both cache_read and cache_write prices set.
        (
            {
                "prompt_tokens": 10000,
                "completion_tokens": 200,
                "cache_read_tokens": 5000,
                "cache_write_tokens": 1000,
            },
            {
                "prompt": "3.0",
                "completion": "15.0",
                "input_cache_reads": "0.30",
                "input_cache_writes": "3.75",
            },
        ),
        # Reasoning tokens charged at completion rate.
        (
            {
                "prompt_tokens": 1000,
                "completion_tokens": 100,
                "reasoning_tokens": 500,
            },
            {"prompt": "0.5", "completion": "2.0"},
        ),
        # Zero usage.
        (
            {"prompt_tokens": 0, "completion_tokens": 0},
            {"prompt": "1.0", "completion": "2.0"},
        ),
    ],
)
def test_cost_tracker_compute_cost_matches_calculate_cost_byte_for_byte(usage, pricing_dict):
    """Equivalence test: CostTracker._compute_cost must equal calculate_cost output."""
    pricing = Pricing(
        prompt_price=float(pricing_dict.get("prompt", "0")),
        completion_price=float(pricing_dict.get("completion", "0")),
        cache_read_price=float(pricing_dict.get("input_cache_reads", "0")),
        cache_write_price=float(pricing_dict.get("input_cache_writes", "0")),
    )
    expected = calculate_cost(usage, pricing_dict)
    actual = CostTracker._compute_cost(
        prompt_tokens=int(usage.get("prompt_tokens", 0)),
        completion_tokens=int(usage.get("completion_tokens", 0)),
        total_tokens=(
            int(usage["total_tokens"]) if usage.get("total_tokens") is not None else None
        ),
        pricing=pricing,
        cache_read_tokens=int(usage.get("cache_read_tokens", 0)),
        cache_write_tokens=int(usage.get("cache_write_tokens", 0)),
        reasoning_tokens=int(usage.get("reasoning_tokens", 0)),
    )
    if expected is None:
        assert actual is None or actual == 0.0
    else:
        assert actual == pytest.approx(expected)


# ---------------------------------------------------------------------------
# Unknown vs zero cache in the cost path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cost_tracker_unknown_cache_uses_full_prompt_rate(op_store, empty_lookup):
    """Unreported cache usage earns no discount in billing arithmetic.

    The persisted usage dict owns the distinction between an unknown cache
    state and a measured miss; CostTracker only calculates the bill.
    """
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    pricing = Pricing(prompt_price=0.60, completion_price=2.40, cache_read_price=0.03)
    routing = RoutingInfo(request_id="rid", model="deepseek-v4.1-flash", pricing=pricing)

    # Unknown cache: no cache field was reported at all.
    enriched = await tracker.schedule_increment(
        user_id="u1",
        routing=routing,
        prompt_tokens=259400,
        completion_tokens=0,
        cache_read_tokens=None,
    )
    # Full input rate: no discount, because there is no cached count to discount.
    assert enriched.charged == pytest.approx(259400 * 0.60 / 1_000_000)


@pytest.mark.asyncio
async def test_cost_tracker_reported_zero_and_unknown_cost_the_same(op_store, empty_lookup):
    """A measured miss and an unknown state bill identically, but differ in meaning.

    Both apply no cache discount. The distinction is preserved upstream (log
    NULL vs 0); this pins that the *arithmetic* is deliberately identical so
    the earlier fix is not mistaken for a billing change.
    """
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    pricing = Pricing(prompt_price=0.60, completion_price=2.40, cache_read_price=0.03)

    zero = await tracker.schedule_increment(
        user_id="u1",
        routing=RoutingInfo(request_id="r1", model="m", pricing=pricing),
        prompt_tokens=1000,
        completion_tokens=0,
        cache_read_tokens=0,
    )
    unknown = await tracker.schedule_increment(
        user_id="u1",
        routing=RoutingInfo(request_id="r2", model="m", pricing=pricing),
        prompt_tokens=1000,
        completion_tokens=0,
        cache_read_tokens=None,
    )
    assert zero.charged == pytest.approx(unknown.charged)


@pytest.mark.asyncio
async def test_cost_tracker_reported_cache_hit_earns_the_discount(op_store, empty_lookup):
    """A real reported hit at a configured cache rate is discounted."""
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    pricing = Pricing(prompt_price=0.60, completion_price=2.40, cache_read_price=0.03)
    enriched = await tracker.schedule_increment(
        user_id="u1",
        routing=RoutingInfo(request_id="rid", model="m", pricing=pricing),
        prompt_tokens=1000,
        completion_tokens=0,
        cache_read_tokens=900,
    )
    expected = (100 * 0.60 / 1_000_000) + (900 * 0.03 / 1_000_000)
    assert enriched.charged == pytest.approx(expected)
    assert enriched.upstream_cost_usd is None


def test_calculate_cost_unknown_cache_uses_full_prompt_rate():
    """The billing function applies no cache discount without a reported count."""
    usage = {"prompt_tokens": 1000, "completion_tokens": 0}  # no cache key at all
    pricing = {"prompt": "0.60", "completion": "2.40", "input_cache_reads": "0.03"}
    cost = calculate_cost(usage, pricing)
    assert cost == pytest.approx(1000 * 0.60 / 1_000_000)


def test_calculate_cost_explicit_none_cache_does_not_crash():
    """An explicit None (not merely absent) must not raise."""
    usage = {"prompt_tokens": 1000, "completion_tokens": 0, "cache_read_tokens": None}
    pricing = {"prompt": "0.60", "completion": "2.40", "input_cache_reads": "0.03"}
    cost = calculate_cost(usage, pricing)
    assert cost == pytest.approx(1000 * 0.60 / 1_000_000)


def test_calculate_cost_explicit_none_for_all_token_fields_is_unreported():
    """Explicit nulls for ordinary and cache usage fields are handled uniformly."""
    usage = {
        "prompt_tokens": None,
        "completion_tokens": None,
        "reasoning_tokens": None,
        "total_tokens": None,
        "cache_read_tokens": None,
        "cache_write_tokens": None,
    }
    pricing = {
        "prompt": "0.60",
        "completion": "2.40",
        "input_cache_reads": "0.03",
        "input_cache_writes": "0.03",
    }

    assert calculate_cost(usage, pricing) == pytest.approx(0.0)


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


def test_charge_keeps_what_it_computed_on_the_routing(op_store, empty_lookup):
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    routing = RoutingInfo(
        request_id="rid", model="gpt-4", pricing=Pricing(prompt_price=0.5, completion_price=1.5)
    )

    enriched = tracker.charge(
        user_id="u1", routing=routing, prompt_tokens=1000, completion_tokens=500
    )

    assert routing.charged is None
    assert enriched.charged == pytest.approx(0.00125)
    assert enriched.upstream_cost_usd is None


def test_charge_preserves_upstream_reported_cost(op_store, empty_lookup):
    """OpenRouter's usage.cost on upstream_cost_usd must survive CostTracker.charge."""
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    routing = RoutingInfo(
        request_id="rid",
        model="glm-5.3-flash",
        provider="openrouter",
        pricing=Pricing(prompt_price=0.5, completion_price=1.5),
        upstream_cost_usd=0.00342,
    )

    enriched = tracker.charge(
        user_id="u1", routing=routing, prompt_tokens=1000, completion_tokens=500
    )

    assert enriched.charged == pytest.approx(0.00125)
    assert enriched.upstream_cost_usd == pytest.approx(0.00342)


def test_an_unpriced_request_has_no_charge_or_quote(op_store, empty_lookup):
    # upstream_cost_usd may hold what the upstream reported; charged never does.
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    routing = RoutingInfo(request_id="rid", model="gpt-4", upstream_cost_usd=0.02)

    enriched = tracker.charge(
        user_id="u1", routing=routing, prompt_tokens=1000, completion_tokens=500
    )

    assert enriched.charged is None
    assert tracker.quote(routing=routing, usage={"prompt_tokens": 1000}) is None


def test_a_quote_charges_nothing(op_store, empty_lookup):
    tracker = CostTracker(op_store=op_store, pricing=empty_lookup)
    routing = RoutingInfo(
        request_id="rid", model="gpt-4", pricing=Pricing(prompt_price=0.5, completion_price=1.5)
    )

    assert tracker.quote(routing=routing, usage={"prompt_tokens": 1000}) == pytest.approx(0.0005)
    op_store.increment_user_cost.assert_not_called()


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
