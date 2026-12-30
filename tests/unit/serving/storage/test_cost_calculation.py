"""Unit tests for cost calculation helpers."""

from __future__ import annotations

import pytest

from serving.adapters.profiles import normalize_usage_openrouter
from serving.storage.utils import calculate_cost
from serving.utils.token_utils import normalize_usage


def test_cost_calculation_does_not_double_bill_included_reasoning() -> None:
    usage = {
        "prompt_tokens": 6000,
        "completion_tokens": 700,
        "reasoning_tokens": 200,
        "total_tokens": 6700,
        "cache_read_tokens": 5000,
    }
    pricing = {
        "prompt": "0.28",
        "completion": "0.42",
        "input_cache_reads": "0.028",
    }

    cost = calculate_cost(usage, pricing)

    expected = (1000 * 0.28 / 1_000_000) + (700 * 0.42 / 1_000_000) + (5000 * 0.028 / 1_000_000)
    assert cost == pytest.approx(expected)


def test_cost_calculation_no_cache_price_falls_back_to_prompt_rate() -> None:
    """Issue #338 review: if cache tokens are reported but no cache-specific
    price is configured (default 0), cached tokens must be billed at the
    regular prompt rate rather than silently dropped — otherwise models
    that report cache tokens but lack cache pricing get under-billed."""
    usage = {
        "prompt_tokens": 10000,
        "completion_tokens": 0,
        "cache_read_tokens": 8000,
        "cache_write_tokens": 0,
    }
    pricing = {"prompt": "3.0", "completion": "15.0"}  # no input_cache_reads/writes

    cost = calculate_cost(usage, pricing)

    # billable_prompt stays at 10000 (cache not subtracted because no cache price);
    # cache_read contributes 0 itself. Total = 10000 * $3 / 1M.
    expected = 10000 * 3.0 / 1_000_000
    assert cost == pytest.approx(expected)


@pytest.mark.parametrize("unset", [None, ""])
def test_cost_calculation_reads_an_unset_cache_price_as_none_configured(unset) -> None:
    """Chat charges such a model; Messages and embeddings must not serve it free."""
    usage = {"prompt_tokens": 1_000_000, "cache_read_tokens": 1000, "cache_write_tokens": 1000}
    pricing = {"prompt": "3", "input_cache_reads": unset, "input_cache_writes": unset}

    assert calculate_cost(usage, pricing) == pytest.approx(3.0)


def test_cost_calculation_invalid_types_returns_none() -> None:
    usage = {"prompt_tokens": "invalid"}
    pricing = {"prompt": "0.15"}

    assert calculate_cost(usage, pricing) is None


# --- End-to-end producer → calculate_cost regression tests ----------------
#
# These tests pipe a realistic upstream usage payload through the adapter-layer
# normalizers and assert that calculate_cost produces the expected billing.
# They catch contract drift: if a producer reverts to the old "prompt_tokens
# excludes cache" semantic, billable_prompt collapses to (often) 0 and cost
# under-bills silently.


@pytest.mark.parametrize(
    "normalized",
    [
        pytest.param(lambda usage: normalize_usage_openrouter(usage).to_dict(), id="whole-answer"),
        pytest.param(normalize_usage, id="stream"),
    ],
)
def test_openrouter_cache_writes_are_charged_at_their_own_price(normalized) -> None:
    usage = {
        "prompt_tokens": 100_000,
        "completion_tokens": 8,
        "total_tokens": 100_008,
        "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 99_000},
    }
    pricing = {"prompt": "3", "completion": "15", "input_cache_writes": "3.75"}

    cost = calculate_cost(normalized(usage), pricing)

    assert cost == pytest.approx((1_000 * 3 + 99_000 * 3.75 + 8 * 15) / 1_000_000)
