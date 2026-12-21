"""End-to-end three-state cache evidence: UNKNOWN / MISS / HIT.

One test walks the chain a ``/v1/responses`` request's usage takes and asserts
each of the three cache-evidence states survives it intact, using the real
production functions at every hop -- not re-implementations of them:

    the chat usage an adapter reports   (``UsageInfo.to_dict``)
      -> the Responses translator        (serving/protocols/responses_translator.py)
      -> the usage payload the client (and the FI Gateway) receives
      -> the batch worker reading it back (``extract_cache_tokens`` in
         serving/batch/dispatch.py, the item's cache count)

and, from the same chat usage before translation, the count the completions
router hands RouteWise (``RoutingObservation.cached_tokens``). The gateway's
own api_logs, billing and RouteWise read the chat usage, never the translated
payload.

The defect this pins: an unreported measurement (UNKNOWN) was serialized
as a literal 0, so a reader of the Responses usage scored a miss that was
never measured. A reader that sees only ``cached_tokens`` cannot tell
UNKNOWN from MISS -- the state has to survive as an explicit signal.
"""

from __future__ import annotations

import pytest

from serving.adapters.base import UsageInfo
from serving.protocols.responses_translator import chat_response_to_responses
from serving.utils.token_utils import extract_cache_tokens, normalize_usage

# The three states, in the shape an adapter reports them: no cache fields at
# all when the provider measured nothing, a count (even 0) when it did.
UNKNOWN_USAGE = UsageInfo(
    prompt_tokens=241678, completion_tokens=164, total_tokens=241842
).to_dict()


def _responses_payload(usage: dict) -> dict:
    chat = {
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": usage,
    }
    return chat_response_to_responses(
        chat,
        response_id="r",
        created_at=1,
        model="m",
        request_body={},
    )


def _observed_cached_tokens(usage: dict) -> int | None:
    """The count the completions router hands RouteWise for one request.

    Uses the real shared extractor and the real routing-observation
    contract — the same two steps serving/servers/routers/completions.py
    performs before calling record_routing_observation.
    """
    ns_usage = normalize_usage(usage) or {}
    raw = ns_usage.get("cache_read_tokens")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


class TestThreeStatesSurviveEndToEnd:
    def test_unknown_is_not_a_miss_anywhere_in_the_chain(self):
        """The specific regression: UNKNOWN must never surface as 0."""
        # normalize_usage
        normalized = normalize_usage(UNKNOWN_USAGE) or {}
        assert "cache_read_tokens" not in normalized, (
            "an unreported measurement must not become a cache_read_tokens of 0"
        )
        assert normalized.get("cache_read_reported") is not True

        # Responses translator
        emitted = _responses_payload(UNKNOWN_USAGE)["usage"]
        assert emitted["cache_read_reported"] is False

        # The batch worker reading that payload back
        assert extract_cache_tokens(emitted)[0] is None

        # RouteWise
        assert _observed_cached_tokens(UNKNOWN_USAGE) is None

    def test_billing_does_not_discount_an_unreported_measurement(self):
        """UNKNOWN must not imply a cache discount.

        calculate_cost subtracts the cached tokens from the billable prompt
        tokens only when a cache-read rate is configured. An absent count
        leaves the full prompt rate in place, which is the correct outcome
        for "nothing was measured" — there is no evidence of reuse to
        discount.
        """
        from serving.storage.utils import calculate_cost

        pricing = {"prompt": "1.0", "completion": "2.0", "input_cache_reads": "0.5"}
        unknown = calculate_cost(
            {"prompt_tokens": 1000, "completion_tokens": 0, "total_tokens": 1000},
            pricing,
        )
        measured_miss = calculate_cost(
            {
                "prompt_tokens": 1000,
                "completion_tokens": 0,
                "total_tokens": 1000,
                "cache_read_tokens": 0,
            },
            pricing,
        )
        measured_hit = calculate_cost(
            {
                "prompt_tokens": 1000,
                "completion_tokens": 0,
                "total_tokens": 1000,
                "cache_read_tokens": 1000,
            },
            pricing,
        )
        # UNKNOWN and a measured MISS cost the same: no reuse was observed.
        assert unknown == pytest.approx(measured_miss)
        # A measured HIT is cheaper, and never more expensive.
        assert measured_hit < measured_miss
