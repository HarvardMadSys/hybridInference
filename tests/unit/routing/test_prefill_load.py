"""Unit tests for in-flight prefill accounting and prefill-aware selection."""

from __future__ import annotations

import contextlib
import logging
import random
import time
from typing import TYPE_CHECKING, Any

import pytest

from routing import prefill_load
from routing.prefill_load import (
    PrefillLoadTracker,
    estimate_prefill_tokens,
)
from routing.routers import FixedRouter, _Affinity
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.dispatch_watch import report_sent
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _cfg(
    mid: str, provider: str = "p", base_url: str = "http://test", context_length: int = 8192
) -> ModelConfig:
    return ModelConfig(
        id=mid,
        name=mid,
        provider=provider,
        base_url=base_url,
        context_length=context_length,
        max_output_length=4096,
    )


class _EchoAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        yield self.format_stream_chunk(model=self.config.id, content="ok")


class _KeepAliveAdapter(BaseAdapter):
    """Emits an empty delta before any real token, so prefill is still in flight.

    Reports the request sent first, as a real adapter's outbound slot does.
    """

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        report_sent()
        yield self.format_stream_chunk(model=self.config.id, content="")
        yield self.format_stream_chunk(model=self.config.id, content="ok")


class _FailAdapter(BaseAdapter):
    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        raise RuntimeError("fail")

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        raise RuntimeError("fail")
        yield  # pragma: no cover


class _TransactionRecordingPrefillLoad(PrefillLoadTracker):
    """Record whether each lease reservation is serialized with selection."""

    def __init__(self) -> None:
        super().__init__()
        self.transaction_depth = 0
        self.acquire_depths: list[int] = []

    @contextlib.contextmanager
    def routing_transaction(self):
        with super().routing_transaction():
            self.transaction_depth += 1
            try:
                yield
            finally:
                self.transaction_depth -= 1

    def acquire(self, *args: Any, **kwargs: Any):
        self.acquire_depths.append(self.transaction_depth)
        return super().acquire(*args, **kwargs)


class _TransactionCheckingEchoAdapter(_EchoAdapter):
    def __init__(self, config: ModelConfig, tracker: _TransactionRecordingPrefillLoad) -> None:
        super().__init__(config)
        self._tracker = tracker
        self.dispatch_depths: list[int] = []

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        self.dispatch_depths.append(self._tracker.transaction_depth)
        return await super().chat_completion(messages, **params)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        self.dispatch_depths.append(self._tracker.transaction_depth)
        async for chunk in super().stream_chat_completion(messages, **params):
            yield chunk


def _fixed_rand(*values: float):
    """Return a rand() callable yielding ``values`` in order, then repeating the last."""
    seq = list(values)

    def _rand() -> float:
        return seq.pop(0) if len(seq) > 1 else seq[0]

    return _rand


# ---------------------------------------------------------------------------
# estimate_prefill_tokens
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_estimate_empty_and_none():
    assert estimate_prefill_tokens(None) == 0
    assert estimate_prefill_tokens([]) == 0


@pytest.mark.unit
def test_estimate_scales_with_text_length():
    small = estimate_prefill_tokens([{"role": "user", "content": "x" * 400}])
    large = estimate_prefill_tokens([{"role": "user", "content": "x" * 4000}])
    assert small == 100
    assert large == 1000


@pytest.mark.unit
def test_estimate_sums_across_messages():
    messages = [
        {"role": "system", "content": "y" * 40},
        {"role": "user", "content": "z" * 40},
    ]
    assert estimate_prefill_tokens(messages) == 20


@pytest.mark.unit
def test_estimate_multimodal_blocks_do_not_char_count_base64():
    """A base64 image must contribute a flat cost, not its payload length."""
    huge_b64 = "A" * 500_000
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "hi"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{huge_b64}"}},
            ],
        }
    ]
    # Flat image cost (85 tokens) plus the 2-char text, never the 500k payload.
    assert estimate_prefill_tokens(messages) < 200


@pytest.mark.unit
def test_estimate_tolerates_malformed_messages():
    assert estimate_prefill_tokens([None, 5, {"role": "user"}]) == 0  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# Tracker accounting
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_acquire_and_release_roundtrip():
    t = PrefillLoadTracker()
    assert t.backlog("e1") == 0
    lease = t.acquire("e1", 1000)
    assert t.backlog("e1") == 1000
    t.release(lease)
    assert t.backlog("e1") == 0


@pytest.mark.unit
def test_release_is_idempotent():
    """The stream path releases on first token and again in finally."""
    t = PrefillLoadTracker()
    lease = t.acquire("e1", 500)
    t.release(lease)
    t.release(lease)
    t.release(lease)
    assert t.backlog("e1") == 0


@pytest.mark.unit
def test_release_none_is_noop():
    PrefillLoadTracker().release(None)


@pytest.mark.unit
def test_concurrent_leases_accumulate():
    t = PrefillLoadTracker()
    a = t.acquire("e1", 100)
    t.acquire("e1", 250)
    assert t.backlog("e1") == 350
    t.release(a)
    assert t.backlog("e1") == 250


@pytest.mark.unit
def test_elephant_counters():
    t = PrefillLoadTracker(elephant_tokens=1000, elephant_limit=1)
    assert not t.is_elephant(999)
    assert t.is_elephant(1000)
    small = t.acquire("e1", 10)
    assert t.elephants("e1") == 0
    big = t.acquire("e1", 5000)
    assert t.elephants("e1") == 1
    t.release(big)
    assert t.elephants("e1") == 0
    t.release(small)


@pytest.mark.unit
def test_negative_tokens_clamped():
    t = PrefillLoadTracker()
    lease = t.acquire("e1", -50)
    assert t.backlog("e1") == 0
    t.release(lease)
    assert t.backlog("e1") == 0


@pytest.mark.unit
def test_snapshot_reports_load():
    t = PrefillLoadTracker(elephant_tokens=100)
    t.acquire("e1", 500)
    assert t.snapshot() == {"e1": {"prefill_tokens": 500, "elephants": 1}}


# ---------------------------------------------------------------------------
# select_index
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_select_single_candidate():
    t = PrefillLoadTracker()
    assert t.select_index(["a"], [1.0], 10, _fixed_rand(0.99)) == 0


@pytest.mark.unit
def test_select_rejects_empty():
    with pytest.raises(ValueError, match="at least one candidate"):
        PrefillLoadTracker().select_index([], [], 0, _fixed_rand(0.0))


@pytest.mark.unit
def test_select_prefers_lighter_endpoint():
    """Power-of-two-choices must break toward the endpoint holding less prefill."""
    t = PrefillLoadTracker()
    t.acquire("busy", 500_000)
    # Two draws land on index 0 (busy) then index 1 (idle); idle must win.
    chosen = t.select_index(["busy", "idle"], [0.5, 0.5], 100, _fixed_rand(0.1, 0.9))
    assert chosen == 1


@pytest.mark.unit
def test_select_keeps_choice_when_both_draws_match():
    t = PrefillLoadTracker()
    chosen = t.select_index(["a", "b"], [0.5, 0.5], 100, _fixed_rand(0.1, 0.1))
    assert chosen == 0


@pytest.mark.unit
def test_select_respects_weights_over_many_draws():
    """A 10x weight must still be drawn far more often when load is equal."""
    import random

    t = PrefillLoadTracker()
    rng = random.Random(1234)
    counts = [0, 0]
    for _ in range(2000):
        counts[t.select_index(["a", "b"], [0.9, 0.1], 100, rng.random)] += 1
    assert counts[0] > counts[1] * 3


@pytest.mark.unit
def test_elephant_avoids_saturated_endpoint():
    """A second elephant must not stack onto the endpoint already prefilling one."""
    t = PrefillLoadTracker(elephant_tokens=1000, elephant_limit=1)
    t.acquire("a", 5000)  # 'a' now holds one elephant
    # Even with a draw that would otherwise pick index 0, 'a' is excluded.
    chosen = t.select_index(["a", "b"], [0.5, 0.5], 5000, _fixed_rand(0.0))
    assert chosen == 1


@pytest.mark.unit
def test_elephant_falls_back_when_all_saturated():
    """Routing degrades to least-loaded, never to refusing to route."""
    t = PrefillLoadTracker(elephant_tokens=1000, elephant_limit=1)
    t.acquire("a", 900_000)
    t.acquire("b", 200_000)
    chosen = t.select_index(["a", "b"], [0.5, 0.5], 5000, _fixed_rand(0.0, 0.9))
    assert chosen == 1  # both saturated -> lighter one wins


@pytest.mark.unit
def test_no_intervention_below_backlog_floor():
    """Ordinary load must leave configured weights alone."""
    t = PrefillLoadTracker()
    t.acquire("a", prefill_load.INTERVENE_TOKENS - 1)
    # 'a' is busier, but not blocked, so the weighted draw stands.
    assert t.select_index(["a", "b"], [0.5, 0.5], 100, _fixed_rand(0.1, 0.9)) == 0


@pytest.mark.unit
def test_intervention_engages_at_backlog_floor():
    t = PrefillLoadTracker()
    t.acquire("a", prefill_load.INTERVENE_TOKENS)
    assert t.select_index(["a", "b"], [0.5, 0.5], 100, _fixed_rand(0.1, 0.9)) == 1


@pytest.mark.unit
def test_small_request_not_restricted_by_elephant_limit():
    t = PrefillLoadTracker(elephant_tokens=1000, elephant_limit=1)
    t.acquire("a", 5000)
    # A small request may still be drawn onto 'a' when it is the only draw.
    assert t.select_index(["a"], [1.0], 10, _fixed_rand(0.0)) == 0


@pytest.mark.unit
def test_avoid_excludes_named_endpoint():
    """A weighted draw must not hand the caller back the endpoint it just left."""
    t = PrefillLoadTracker()
    # Draw values that would otherwise land on index 0 both times.
    assert t.select_index(["a", "b"], [0.9, 0.1], 100, _fixed_rand(0.0), None, "a") == 1


@pytest.mark.unit
def test_avoid_ignored_when_it_is_the_only_candidate():
    t = PrefillLoadTracker()
    assert t.select_index(["a", "b"], [0.5, 0.5], 100, _fixed_rand(0.0), None, "zz") in (0, 1)
    # Only 'a' is a real candidate; avoiding it would mean routing nowhere.
    assert t.select_index(["a"], [1.0], 100, _fixed_rand(0.0), None, "a") == 0


@pytest.mark.unit
@pytest.mark.parametrize("keys", [["a", "b"], ["a", "b", "c"]])
@pytest.mark.parametrize("avoided", ["a", "b", "c"])
def test_avoid_with_elephant_prompt_does_not_index_past_candidates(keys, avoided):
    """``avoid`` shrinks the candidate list; the elephant map must follow it.

    Dropping the avoided endpoint leaves ``eligible`` shorter than ``keys``, so
    anything keyed by position rather than by candidate index goes out of range
    as soon as an elephant-sized prompt engages the saturation filter. That
    combination -- an affinity pin dropped for backlog plus a mega-prefill --
    failed every such request in production for 18 days.

    Both pool sizes are covered: two endpoints is the commoner topology, and
    only a three-endpoint pool can avoid a *middle* candidate.
    """
    if avoided not in keys:
        pytest.skip("avoided endpoint is not in this pool")
    t = PrefillLoadTracker(elephant_tokens=1000)
    chosen = t.select_index(keys, [1.0] * len(keys), 500_000, _fixed_rand(0.99), "caller", avoided)
    # Not merely "did not raise": the avoided endpoint must not be handed back.
    assert keys[chosen] != avoided


@pytest.mark.unit
def test_avoid_with_elephant_prompt_still_skips_saturated_endpoints():
    """The saturation filter keeps working once ``avoid`` has shrunk the pool."""
    t = PrefillLoadTracker(elephant_tokens=1000, elephant_limit=1)
    t.acquire("b", 500_000)  # 'b' is now at the elephant limit
    # 'a' is avoided and 'b' is saturated, so the draw must land on 'c'.
    assert (
        t.select_index(["a", "b", "c"], [1.0, 1.0, 1.0], 500_000, _fixed_rand(0.0), "caller", "a")
        == 2
    )


@pytest.mark.unit
def test_avoid_with_mixed_elephant_and_saturated_candidates():
    """The case a positional map gets *silently* wrong, not just out of range.

    Here the surviving candidates disagree: 'b' is warm (not an elephant) and
    'c' is cold and saturated. A map keyed by position would read 'b' entry for
    'c' -- so the bug class is a mis-route, not only a crash, whenever the
    lookup happens to stay in range.
    """
    t = PrefillLoadTracker(elephant_tokens=200_000, elephant_limit=1)
    # 'b' holds this caller's warm prefix, so its un-cached remainder is small.
    t.release(t.acquire("b", 490_000, affinity_key="caller"), prefill_confirmed=True)
    t.acquire("c", 500_000)  # 'c' is cold and now at the elephant limit
    # 'a' avoided, 'c' saturated -> only the warm 'b' survives.
    assert (
        t.select_index(["a", "b", "c"], [1.0, 1.0, 1.0], 500_000, _fixed_rand(0.0), "caller", "a")
        == 1
    )


@pytest.mark.unit
def test_avoid_with_all_candidates_saturated_still_routes():
    """All-saturated must degrade to "least loaded", never to a crash or a stall."""
    t = PrefillLoadTracker(elephant_tokens=1000, elephant_limit=1)
    for key in ("a", "b", "c"):
        t.acquire(key, 500_000)
    chosen = t.select_index(
        ["a", "b", "c"], [1.0, 1.0, 1.0], 500_000, _fixed_rand(0.0), "caller", "a"
    )
    assert chosen in (1, 2)


@pytest.mark.unit
def test_avoid_with_elephant_prompt_under_kill_switch(monkeypatch):
    """The ops rollback path (ROUTING_PREFILL_AWARE_ENABLED=0) over the same input."""
    monkeypatch.setattr(prefill_load, "PREFILL_AWARE_ENABLED", False)
    t = PrefillLoadTracker(elephant_tokens=1000)
    assert (
        t.select_index(["a", "b", "c"], [1.0, 1.0, 1.0], 500_000, _fixed_rand(0.0), "caller", "a")
        != 0
    )


@pytest.mark.unit
def test_zero_weights_do_not_divide_by_zero():
    t = PrefillLoadTracker()
    assert t.select_index(["a", "b"], [0.0, 0.0], 10, _fixed_rand(0.5)) == 1


@pytest.mark.unit
def test_kill_switch_restores_single_weighted_draw(monkeypatch):
    monkeypatch.setattr(prefill_load, "PREFILL_AWARE_ENABLED", False)
    t = PrefillLoadTracker()
    t.acquire("busy", 500_000)
    # With the switch off the busy endpoint is chosen anyway: pure weighted draw.
    assert t.select_index(["busy", "idle"], [0.5, 0.5], 100, _fixed_rand(0.1, 0.9)) == 0


# ---------------------------------------------------------------------------
# Locality-aware selection
# ---------------------------------------------------------------------------
#
# Two separate questions, deliberately tested apart:
#
# 1. *Evidence.* ``affinity_key`` is the API-key hash and spans every
#    conversation one key sends, while the hint table keeps one prefix per
#    (key, endpoint). A locality verdict moves the request *and* records
#    affinity for the next turn, so unlike the load estimate it does not
#    self-correct: it needs the conversation fingerprint, and the anchor when
#    messages are available.
# 2. *Authority.* Weights encode cost and operator preference as well as load.
#    Locality may refine a choice between comparable candidates; it may not
#    overturn a strong one.


class _LocalityCountingTracker(PrefillLoadTracker):
    """Count selections where locality actually overrode the weighted draw."""

    def __init__(self) -> None:
        super().__init__()
        self.locality_moves = 0

    def _prefer_cached(self, chosen, *args: Any, **kwargs: Any) -> int:
        result = super()._prefer_cached(chosen, *args, **kwargs)
        if result != chosen:
            self.locality_moves += 1
        return result


def _remember(tracker, endpoint, tokens, *, fingerprint, messages=None, affinity_key="caller"):
    """Record a completed prefill on ``endpoint`` for one conversation.

    The key must be the *same* one the selection will pass. Passing the
    test-suite default here made the ratio tests vacuous: no hint ever matched
    the ``caller-{n}`` key used by the selection, so locality never ran.
    """
    lease = tracker.acquire(
        endpoint,
        tokens,
        affinity_key=affinity_key,
        fingerprint=fingerprint,
        anchor=None if messages is None else prefill_load.prompt_anchor(messages),
    )
    tracker.release(lease, prefill_confirmed=True)
    return lease


@pytest.mark.unit
def test_select_prefers_the_endpoint_holding_the_callers_prefix():
    """A warm conversation must not be handed to a cold replica by the draw.

    Both draws land on index 1, and nothing else in the tracker would redirect
    them: the backlog is trivial. The only reason to choose index 1 is that this
    conversation's prefix is already resident there, which is exactly the signal
    route selection used to ignore. Weights are equal, so the locality term is
    deciding between comparable candidates rather than overriding a preference.
    """
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    chosen = t.select_index(
        ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a"
    )
    assert chosen == 1


@pytest.mark.unit
def test_select_does_not_override_a_strong_weight_preference():
    """The reviewer's P1: a 10%-weighted replica must not outbid the 90%.

    A cache hit saves one prefill. It does not make an endpoint the operator
    weighted ten times lower the right destination for every turn -- on a remote
    provider those weights are cost, and on a local fleet they are a capacity
    decision. The saving here is material (5k of 10k), so the only thing keeping
    the request on the drawn candidate is the weight contract.
    """
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    chosen = t.select_index(
        ["preferred", "warm"],
        [0.9, 0.1],
        10_000,
        _fixed_rand(0.0),
        "caller",
        fingerprint="conv-a",
    )
    assert chosen == 0


@pytest.mark.unit
def test_select_may_move_between_comparable_weights():
    """40/60 is still comparable, so locality may break the tie either way."""
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    chosen = t.select_index(
        ["drawn", "warm"], [0.6, 0.4], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a"
    )
    assert chosen == 1


@pytest.mark.unit
@pytest.mark.parametrize("weights", [(0.5, 0.5), (0.65, 0.35), (0.7, 0.3), (0.9, 0.1)])
def test_locality_preserves_configured_traffic_ratios(weights):
    """A cache-warm endpoint must not become absorbing at an asymmetric ratio.

    Each conversation keeps its own remembered prefix and reuses the tracker's
    routing path across ten turns. The endpoints are named by weight: index 0
    carries ``weights[0]``, so it is the *heavier* of the pair when the first
    weight is larger.

    The hint is written under the *same* affinity key the selection reads.
    The old test wrote it under the literal ``"caller"`` while selecting as
    ``"caller-{n}"``, so no hint ever matched and the test passed with locality
    off. The move counter makes that vacuity impossible: every parameterisation
    must show real locality overrides where the symmetric weight gate permits
    one (50/50 and 65/35); at 70/30 and 90/10 the gate correctly forbids any
    override, so zero moves is the expected proof of the weight contract.

    Tolerance is the sample size's own resolution. A conversation that lands
    on one endpoint stays there, so 400 conversations are about 400 independent
    observations, not 4 000: at 50/50 the standard error is ~2.5 points, and
    the observed shares (0.505 / 0.649 / 0.702 / 0.901 in the review) sit within
    three points of the configured ones. The old asymmetric gate put 89% / 98%
    on the heavy endpoint at 70/30 and 90/10, far outside this bound.
    """
    rng = random.Random(1_636)
    counts = [0, 0]
    endpoints = ("heavy", "light")
    moved = 0
    for conversation in range(400):
        affinity_key = f"caller-{conversation}"
        fingerprint = f"conversation-{conversation}"
        warm_index: int | None = None
        tracker = _LocalityCountingTracker()
        for _turn in range(10):
            if warm_index is not None:
                _remember(
                    tracker,
                    endpoints[warm_index],
                    5_000,
                    fingerprint=fingerprint,
                    affinity_key=affinity_key,
                )
            chosen = tracker.select_index(
                endpoints,
                weights,
                10_000,
                rng.random,
                affinity_key,
                fingerprint=fingerprint,
            )
            counts[chosen] += 1
            warm_index = chosen
        moved += tracker.locality_moves
    observed_heavy = counts[0] / sum(counts)
    assert (min(weights) / max(weights)) >= prefill_load.LOCALITY_MIN_WEIGHT_SHARE or moved == 0
    if (min(weights) / max(weights)) >= prefill_load.LOCALITY_MIN_WEIGHT_SHARE:
        assert moved > 0, "comparable weights must exercise locality, not a plain draw"
    observed_heavy = counts[0] / sum(counts)
    assert observed_heavy == pytest.approx(weights[0], abs=0.03)


@pytest.mark.unit
@pytest.mark.parametrize("weights", [(0.65, 0.35), (0.6, 0.4)])
def test_locality_does_not_absorb_a_key_with_several_conversations(weights):
    """Several conversations on one key must not all pile onto one endpoint.

    The hint table keeps one prefix per (key, endpoint), so once two
    conversations from one key sit on different endpoints, each stays on its
    own. That narrows the configured split -- the heavy endpoint draws more
    than its weight -- but does not make it absorbing. The old assertion
    ``observed_heavy < weights[0]`` was a coin flip on a plain draw: with the
    hint written under the wrong key it failed on 23 of 40 seeds. The bound
    below is the measured stable band: 150 keys x 2 conversations is ~300
    observations (SE ~2.8 points at 65/35), so five points covers the 0.657 /
    0.610 shares seen here while excluding an absorbing endpoint.
    """
    rng = random.Random(1_636)
    counts = [0, 0]
    endpoints = ("heavy", "light")
    conversations_per_key = 2
    moved = 0
    for key in range(150):
        affinity_key = f"caller-{key}"
        tracker = _LocalityCountingTracker()
        warm_index: dict[str, int] = {}
        for conversation in range(conversations_per_key):
            fingerprint = f"conversation-{key}-{conversation}"
            for _turn in range(10):
                if fingerprint in warm_index:
                    _remember(
                        tracker,
                        endpoints[warm_index[fingerprint]],
                        5_000,
                        fingerprint=fingerprint,
                        affinity_key=affinity_key,
                    )
                chosen = tracker.select_index(
                    endpoints,
                    weights,
                    10_000,
                    rng.random,
                    affinity_key,
                    fingerprint=fingerprint,
                )
                counts[chosen] += 1
                warm_index[fingerprint] = chosen
        moved += tracker.locality_moves
    observed_heavy = counts[0] / sum(counts)
    assert moved > 0, "shared-key conversations must still exercise locality"
    assert observed_heavy == pytest.approx(weights[0], abs=0.05)


@pytest.mark.unit
def test_select_does_not_move_from_light_to_strong_heavy_preference():
    """The weight gate is symmetric: a heavy draw is protected like a light one."""
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    chosen = t.select_index(
        ["light", "warm"],
        [0.1, 0.9],
        10_000,
        _fixed_rand(0.0),
        "caller",
        fingerprint="conv-a",
    )
    assert chosen == 0


@pytest.mark.unit
def test_select_ignores_another_conversations_prefix_on_the_same_key():
    """The P1 defect, directly: one API key, two conversations, one hint.

    The hint belongs to ``conv-a``. ``conv-b`` shares only the API key, so that
    prefix is not resident for it at all -- following it would send the request
    to a cold replica *and* re-pin the key's next turn there, which is worse
    than the draw it replaced.
    """
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    chosen = t.select_index(
        ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-b"
    )
    assert chosen == 0
    # And the loose caller-scoped number would still have said "warm".
    assert t.uncached_estimate("warm", 10_000, "caller") == 5_000


@pytest.mark.unit
def test_select_falls_back_to_the_draw_without_a_fingerprint():
    """No conversation identity means no locality, not the caller-scoped guess."""
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    chosen = t.select_index(["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller")
    assert chosen == 0


@pytest.mark.unit
def test_select_ignores_a_fork_of_the_same_conversation():
    """Same conversation, diverged prompt: the shared head is not the prompt.

    A fork or an edited turn keeps the fingerprint but not the resident KV, so
    the anchor check must reject it. The continuation below it -- the same
    conversation with the measured prompt as its prefix -- passes.
    """
    t = PrefillLoadTracker()
    measured = [{"role": "user", "content": "a" * 40_000}]
    _remember(t, "warm", 5_000, fingerprint="conv-a", messages=measured)

    fork = [{"role": "user", "content": "b" * 40_000}]
    assert (
        t.select_index(
            ["cold", "warm"],
            [0.5, 0.5],
            10_000,
            _fixed_rand(0.0),
            "caller",
            fingerprint="conv-a",
            messages=fork,
        )
        == 0
    )

    continuation = [{"role": "user", "content": "a" * 40_000 + "c" * 200}]
    assert (
        t.select_index(
            ["cold", "warm"],
            [0.5, 0.5],
            10_000,
            _fixed_rand(0.0),
            "caller",
            fingerprint="conv-a",
            messages=continuation,
        )
        == 1
    )


@pytest.mark.unit
def test_select_validates_the_drawn_prefix_before_comparing_a_locality_alternative():
    """A stale sibling branch on the drawn endpoint cannot hide a warm one."""
    t = PrefillLoadTracker()
    prefix = "same opening " * 300
    branch_a = [{"role": "user", "content": prefix + "A" * 8_000}]
    branch_b = [{"role": "user", "content": prefix + "B" * 8_000}]
    fingerprint = prefill_load.conversation_fingerprint(branch_a)
    assert fingerprint == prefill_load.conversation_fingerprint(branch_b)

    # The drawn endpoint remembers a longer but different branch. The warm
    # endpoint has less nominal history, so its cheap fingerprint-only estimate
    # looks worse until the drawn endpoint's own anchor is checked.
    _remember(t, "drawn", 7_000, fingerprint=fingerprint, messages=branch_a)
    _remember(t, "warm", 5_000, fingerprint=fingerprint, messages=branch_b)

    chosen = t.select_index(
        ["drawn", "warm"],
        [0.5, 0.5],
        10_000,
        _fixed_rand(0.0),
        "caller",
        fingerprint=fingerprint,
        messages=branch_b,
    )

    assert chosen == 1


@pytest.mark.unit
def test_select_keeps_the_draw_when_the_locality_saving_is_immaterial():
    """A few shared tokens is jitter, not the conversation; weights still decide."""
    t = PrefillLoadTracker()
    resident = prefill_load.LOCALITY_MIN_SAVING_TOKENS - 1
    _remember(t, "warm", resident, fingerprint="conv-a")
    prompt = resident + prefill_load.LOCALITY_MIN_SAVING_TOKENS
    assert (
        t.uncached_estimate("warm", prompt, "caller", fingerprint="conv-a")
        == prefill_load.LOCALITY_MIN_SAVING_TOKENS
    )
    chosen = t.select_index(
        ["cold", "warm"], [0.5, 0.5], prompt, _fixed_rand(0.0), "caller", fingerprint="conv-a"
    )
    assert chosen == 0


@pytest.mark.unit
def test_select_keeps_the_draw_when_the_cached_endpoint_is_backlogged():
    """Past the affinity ceiling the queue costs more than the prefill it saves."""
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    # Someone else's cold mega-prefill is now queued on the warm endpoint.
    t.acquire("warm", prefill_load.AFFINITY_BACKLOG_CEILING + 1, affinity_key="other")
    chosen = t.select_index(
        ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a"
    )
    assert chosen == 0


@pytest.mark.unit
def test_select_moves_to_the_next_warm_candidate_when_the_cheapest_fails_the_weight_gate():
    """Gates filter candidates; they do not veto the single cheapest one.

    Three ordinary candidates: the drawn one is cold, the *cheapest* warm one is
    weighted below the locality share, and a second warm one is comparable. The
    cheapest-first ordering would inspect only the 0.4-weighted endpoint, fail it
    on the weight contract, and hand the conversation back to the cold replica --
    even though an eligible warm endpoint was sitting right there. Filter first,
    then take the lowest strict cost among the survivors.
    """
    t = PrefillLoadTracker()
    _remember(t, "teaser", 8_000, fingerprint="conv-a")
    _remember(t, "warm", 4_096, fingerprint="conv-a")
    chosen = t.select_index(
        ["drawn", "teaser", "warm"],
        [1.0, 0.4, 0.6],
        10_000,
        _fixed_rand(0.0),
        "caller",
        fingerprint="conv-a",
    )
    assert chosen == 2


@pytest.mark.unit
def test_select_moves_to_the_next_warm_candidate_when_the_cheapest_is_backlogged():
    """Same filter-then-select shape, with the backlog ceiling as the failing gate."""
    t = PrefillLoadTracker()
    _remember(t, "packed", 5_000, fingerprint="conv-a")
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    # Someone else's cold mega-prefill is queued on the cheapest warm endpoint;
    # ties on cost resolve to the first survivor, so "packed" is inspected first.
    t.acquire("packed", prefill_load.AFFINITY_BACKLOG_CEILING + 1, affinity_key="other")
    chosen = t.select_index(
        ["drawn", "packed", "warm"],
        [1.0, 1.0, 1.0],
        10_000,
        _fixed_rand(0.0),
        "caller",
        fingerprint="conv-a",
    )
    assert chosen == 2


@pytest.mark.unit
def test_select_stands_when_every_warm_candidate_is_disqualified():
    """All alternates failing gates -- each a different one -- leaves the draw.

    The cheapest warm endpoint is weighted below the locality share and the
    second is past the backlog ceiling, so the survivor set is the drawn
    candidate alone: filtering, not vetoing, means an exhausted warm pool
    degrades to the plain weighted draw rather than to "no route".
    """
    t = PrefillLoadTracker()
    _remember(t, "teaser", 8_000, fingerprint="conv-a")
    _remember(t, "packed", 5_000, fingerprint="conv-a")
    t.acquire("packed", prefill_load.AFFINITY_BACKLOG_CEILING + 1, affinity_key="other")
    chosen = t.select_index(
        ["drawn", "teaser", "packed"],
        [1.0, 0.4, 1.0],
        10_000,
        _fixed_rand(0.0),
        "caller",
        fingerprint="conv-a",
    )
    assert chosen == 0


@pytest.mark.unit
def test_select_has_no_locality_without_a_caller():
    """No caller identity means no prefix history: the draw stands, as before."""
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    assert (
        t.select_index(["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), fingerprint="conv-a")
        == 0
    )


@pytest.mark.unit
def test_select_does_not_revisit_an_avoided_warm_endpoint():
    """Locality must not override ``avoid`` and hand back the endpoint just left."""
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    chosen = t.select_index(
        ["cold", "warm"],
        [0.5, 0.5],
        10_000,
        _fixed_rand(0.0),
        "caller",
        "warm",
        fingerprint="conv-a",
    )
    assert chosen == 0


# ---------------------------------------------------------------------------
# Warm-continuation discounting
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_uncached_estimate_charges_full_prompt_when_cold():
    t = PrefillLoadTracker()
    assert t.uncached_estimate("a", 500_000, "caller") == 500_000
    # No caller identity means no history to discount against.
    assert t.uncached_estimate("a", 500_000, None) == 500_000


@pytest.mark.unit
def test_warm_continuation_charges_only_the_growth():
    """The core fix: a warm 500k continuation must not read as 500k of prefill."""
    t = PrefillLoadTracker()
    lease = t.acquire("a", 490_000, affinity_key="caller")
    # A completed prefill is what makes the prefix resident, and therefore what
    # writes the hint; see test_in_flight_prefix_is_not_treated_as_cached.
    t.release(lease, prefill_confirmed=True)
    # Next turn is the same conversation plus a tool result.
    assert t.uncached_estimate("a", 500_000, "caller") == 10_000
    warm = t.acquire("a", 500_000, affinity_key="caller")
    assert t.backlog("a") == 10_000
    assert warm.elephant is False


@pytest.mark.unit
def test_warm_prefix_is_per_endpoint():
    """Moving a warm session to another endpoint must cost a full prefill."""
    t = PrefillLoadTracker()
    t.release(t.acquire("a", 490_000, affinity_key="caller"), prefill_confirmed=True)
    assert t.uncached_estimate("a", 500_000, "caller") == 10_000
    assert t.uncached_estimate("b", 500_000, "caller") == 500_000


@pytest.mark.unit
def test_warm_prefix_is_per_caller():
    t = PrefillLoadTracker()
    t.release(t.acquire("a", 490_000, affinity_key="caller1"), prefill_confirmed=True)
    # caller1's hint exists (so this is not vacuous) and does not reach caller2.
    assert t.uncached_estimate("a", 500_000, "caller1") == 10_000
    assert t.uncached_estimate("a", 500_000, "caller2") == 500_000


@pytest.mark.unit
def test_prefix_hint_expires():
    now = [1000.0]
    t = PrefillLoadTracker(clock=lambda: now[0])
    t.release(t.acquire("a", 490_000, affinity_key="caller"), prefill_confirmed=True)
    assert t.uncached_estimate("a", 500_000, "caller") == 10_000
    now[0] += prefill_load._PREFIX_HINT_TTL_SEC + 1
    assert t.uncached_estimate("a", 500_000, "caller") == 500_000


@pytest.mark.unit
def test_shrinking_prompt_never_charges_negative():
    t = PrefillLoadTracker()
    t.release(t.acquire("a", 500_000, affinity_key="caller"), prefill_confirmed=True)
    assert t.uncached_estimate("a", 1_000, "caller") == 0


@pytest.mark.unit
def test_warm_continuation_not_barred_by_elephant_limit():
    """A warm continuation must still reach the endpoint holding its prefix."""
    t = PrefillLoadTracker(elephant_tokens=100_000, elephant_limit=1)
    t.release(t.acquire("warm", 490_000, affinity_key="caller"), prefill_confirmed=True)
    # Someone else's cold mega-prefill saturates 'warm'.
    t.acquire("warm", 400_000, affinity_key="other")
    assert t.elephants("warm") == 1
    # The continuation is only 10k un-cached here, so it is not an elephant
    # on 'warm' and the saturation restriction does not exclude it.
    assert t.uncached_estimate("warm", 500_000, "caller") == 10_000
    assert t.select_index(["warm"], [1.0], 500_000, _fixed_rand(0.0), "caller") == 0


# ---------------------------------------------------------------------------
# Affinity ceiling
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_affinity_kept_when_endpoint_idle():
    t = PrefillLoadTracker()
    assert t.should_keep_affinity("e1", ceiling=1000) is True


@pytest.mark.unit
def test_affinity_dropped_when_endpoint_backlogged():
    t = PrefillLoadTracker()
    t.acquire("e1", 5000)
    assert t.should_keep_affinity("e1", ceiling=1000) is False


@pytest.mark.unit
def test_affinity_ceiling_ignored_when_disabled(monkeypatch):
    monkeypatch.setattr(prefill_load, "PREFILL_AWARE_ENABLED", False)
    t = PrefillLoadTracker()
    t.acquire("e1", 5000)
    assert t.should_keep_affinity("e1", ceiling=1000) is True


@pytest.mark.unit
def test_caller_does_not_evict_itself_from_its_own_endpoint():
    """A client issuing parallel turns must not break its own pin."""
    t = PrefillLoadTracker()
    t.acquire("e1", 500_000, affinity_key="caller")
    assert t.backlog("e1") == 500_000
    # All of that load is the caller's own, so the pin stands.
    assert t.should_keep_affinity("e1", affinity_key="caller", ceiling=1000) is True


@pytest.mark.unit
def test_foreign_load_still_breaks_affinity():
    """The ceiling must still protect a caller from someone else's mega-prefill."""
    t = PrefillLoadTracker()
    t.acquire("e1", 500_000, affinity_key="stranger")
    assert t.should_keep_affinity("e1", affinity_key="caller", ceiling=1000) is False


@pytest.mark.unit
def test_own_load_discounted_but_foreign_load_counted():
    t = PrefillLoadTracker()
    t.acquire("e1", 500_000, affinity_key="caller")
    t.acquire("e1", 5_000, affinity_key="stranger")
    # Only the stranger's 5k counts against the ceiling.
    assert t.should_keep_affinity("e1", affinity_key="caller", ceiling=10_000) is True
    assert t.should_keep_affinity("e1", affinity_key="caller", ceiling=1_000) is False


@pytest.mark.unit
def test_caller_attribution_released_with_lease():
    t = PrefillLoadTracker()
    lease = t.acquire("e1", 500_000, affinity_key="caller")
    t.release(lease)
    assert t.should_keep_affinity("e1", affinity_key="caller", ceiling=1000) is True
    assert t.backlog("e1") == 0


# ---------------------------------------------------------------------------
# Router integration
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_router_breaks_affinity_when_pinned_endpoint_backlogged():
    """The whale case: a pinned key must not queue behind a mega-prefill."""
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    b = _EchoAdapter(_cfg("m", provider="B", base_url="http://B"))
    r.register_route("m", [(a, 0.5), (b, 0.5)])
    req_ctx.set({"affinity_key": "whale"})

    r._affinity[("whale", "m")] = _Affinity(endpoint_id="A", expires_at=time.monotonic() + 300)
    # Idle pin is honored.
    assert r._select_adapter("m") is a

    # Once A is saturated the pin yields and selection re-runs onto B.
    # prefill_tokens is the whale this test is named for: passing 0 here left
    # the elephant filter dormant, which is exactly the gap that let the
    # avoid + mega-prefill IndexError reach production through this call path.
    r.prefill_load.acquire("A", 10_000_000)
    assert r._select_adapter("m", prefill_tokens=500_000) is b
    # For this request only: the pin stays on A, so the caller goes back to its
    # warm prefix once A's queue drains.
    assert r._affinity[("whale", "m")].endpoint_id == "A"


@pytest.mark.unit
def test_router_survives_a_crash_inside_prefill_aware_selection(monkeypatch, caplog):
    """Selection is an optimization; its internal errors must not fail requests.

    ``_select_adapter`` is called outside the try/except that owns adapter
    fallback, so before this guard any exception raised inside ``select_index``
    was terminal -- no fallback adapter, no circuit-breaker record, and a row
    logged under the ``"router"`` sentinel with no upstream attribution. That is
    how one IndexError failed ~700 requests a day for 18 days.
    """
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    b = _EchoAdapter(_cfg("m", provider="B", base_url="http://B"))
    r.register_route("m", [(a, 0.5), (b, 0.5)])

    def _boom(*_args, **_kwargs):
        raise IndexError("list index out of range")

    monkeypatch.setattr(r.prefill_load, "select_index", _boom)

    with caplog.at_level(logging.ERROR):
        assert r._select_adapter("m", prefill_tokens=500_000) in (a, b)
    # Degrading silently would have made this incident invisible rather than
    # merely under-alerted, so the traceback must reach the log.
    assert "Prefill-aware selection failed" in caplog.text
    assert "IndexError" in caplog.text


@pytest.mark.unit
def test_router_fallback_still_avoids_the_dropped_pin(monkeypatch):
    """Even on the error path, don't hand the caller back the endpoint it left."""
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    b = _EchoAdapter(_cfg("m", provider="B", base_url="http://B"))
    r.register_route("m", [(a, 0.5), (b, 0.5)])
    req_ctx.set({"affinity_key": "whale"})
    r._affinity[("whale", "m")] = _Affinity(endpoint_id="A", expires_at=time.monotonic() + 300)
    r.prefill_load.acquire("A", 10_000_000)  # pin is dropped for backlog

    def _boom(*_args, **_kwargs):
        raise IndexError("list index out of range")

    monkeypatch.setattr(r.prefill_load, "select_index", _boom)

    # Deterministic across draws: 'A' is excluded from the fallback pool.
    for _ in range(20):
        assert r._select_adapter("m", prefill_tokens=500_000) is b


@pytest.mark.unit
@pytest.mark.asyncio
async def test_router_warm_session_keeps_its_endpoint_under_parallel_turns():
    """End-to-end guard for the regression: parallel turns of one warm
    conversation must not evict themselves onto a cold replica."""
    r = FixedRouter()
    window = 1_048_576
    a = _KeepAliveAdapter(_cfg("m", provider="A", base_url="http://A", context_length=window))
    b = _KeepAliveAdapter(_cfg("m", provider="B", base_url="http://B", context_length=window))
    r.register_route("m", [(a, 0.5), (b, 0.5)])
    req_ctx.set({"affinity_key": "whale"})

    # Establish a warm, pinned session on A with a large prompt.
    r._affinity[("whale", "m")] = _Affinity(endpoint_id="A", expires_at=time.monotonic() + 300)
    big = [{"role": "user", "content": "x" * 2_000_000}]  # ~500k tokens
    gen = r.stream_chat_completion("m", big)
    await gen.__anext__()
    await gen.__anext__()  # keep-alive: this turn is still prefilling on A
    assert r.prefill_load.dispatched_backlog("A") == 500_000

    # A second turn arrives while the first is in flight. Its own load must not
    # push it off A.
    assert r._select_adapter("m", prefill_tokens=500_000) is a
    await gen.aclose()
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    b = _EchoAdapter(_cfg("m", provider="B", base_url="http://B"))
    r.register_route("m", [(a, 0.5), (b, 0.5)])
    req_ctx.set({"affinity_key": "u1"})
    r._affinity[("u1", "m")] = _Affinity(endpoint_id="A", expires_at=time.monotonic() + 300)
    for _ in range(20):
        assert r._select_adapter("m") is a


@pytest.mark.unit
def test_router_drops_affinity_when_pinned_endpoint_gone():
    """Pre-existing contract: a pin to an endpoint no longer allowed is discarded."""
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])
    req_ctx.set({"affinity_key": "u1"})
    r._affinity[("u1", "m")] = _Affinity(endpoint_id="GONE", expires_at=time.monotonic() + 300)
    assert r._select_adapter("m") is a
    assert r._affinity[("u1", "m")].endpoint_id == "A"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_releases_lease_on_first_token():
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])
    messages = [{"role": "user", "content": "x" * 4000}]
    async for _chunk in r.stream_chat_completion("m", messages):
        pass
    assert r.prefill_load.backlog("A") == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_holds_lease_until_first_token():
    """Guards the disconnect test below from passing vacuously."""
    r = FixedRouter()
    a = _KeepAliveAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])
    messages = [{"role": "user", "content": "x" * 4000}]

    gen = r.stream_chat_completion("m", messages)
    await gen.__anext__()  # routing chunk
    await gen.__anext__()  # keep-alive: prefill still in flight
    assert r.prefill_load.backlog("A") == 1000
    await gen.aclose()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_releases_lease_on_client_disconnect():
    """An abandoned generator must not strand the lease and mark the endpoint busy."""
    r = FixedRouter()
    a = _KeepAliveAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])
    messages = [{"role": "user", "content": "x" * 4000}]

    gen = r.stream_chat_completion("m", messages)
    await gen.__anext__()  # routing chunk
    await gen.__anext__()  # keep-alive, lease held
    await gen.aclose()  # simulates the client hanging up mid-prefill

    assert r.prefill_load.backlog("A") == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_releases_lease_when_upstream_fails():
    r = FixedRouter()
    a = _FailAdapter(_cfg("m", provider="A", base_url="http://A"))
    r.register_route("m", [(a, 1.0)])
    messages = [{"role": "user", "content": "x" * 4000}]

    with pytest.raises(RuntimeError, match="fail"):
        async for _chunk in r.stream_chat_completion("m", messages):
            pass
    assert r.prefill_load.backlog("A") == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_non_streaming_releases_lease_on_success_and_failure():
    r = FixedRouter()
    ok = _EchoAdapter(_cfg("m", provider="OK", base_url="http://OK"))
    r.register_route("m", [(ok, 1.0)])
    messages = [{"role": "user", "content": "x" * 4000}]
    await r.chat_completion("m", messages)
    assert r.prefill_load.backlog("OK") == 0

    r2 = FixedRouter()
    bad = _FailAdapter(_cfg("m", provider="BAD", base_url="http://BAD"))
    r2.register_route("m", [(bad, 1.0)])
    with pytest.raises(RuntimeError, match="fail"):
        await r2.chat_completion("m", messages)
    assert r2.prefill_load.backlog("BAD") == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_fallback_releases_both_leases():
    r = FixedRouter()
    bad = _FailAdapter(_cfg("m", provider="BAD", base_url="http://BAD"))
    good = _EchoAdapter(_cfg("m", provider="GOOD", base_url="http://GOOD"))
    r.register_route("m", [(bad, 1.0), (good, 1.0)])
    messages = [{"role": "user", "content": "x" * 4000}]

    # Pin the primary to BAD. Left to a weighted draw this test would pick GOOD
    # first half the time and silently never exercise the fallback path at all.
    req_ctx.set({"affinity_key": "u1"})
    r._affinity[("u1", "m")] = _Affinity(endpoint_id="BAD", expires_at=time.monotonic() + 300)

    chunks = [chunk async for chunk in r.stream_chat_completion("m", messages)]

    # A fallback actually happened: BAD was tried, then GOOD served the stream.
    assert any("BAD" in str(c) for c in chunks)
    assert any("GOOD" in str(c) for c in chunks)
    assert r.prefill_load.backlog("BAD") == 0
    assert r.prefill_load.backlog("GOOD") == 0


@pytest.mark.unit
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.asyncio
async def test_fixed_fallback_lease_is_acquired_inside_routing_transaction(stream: bool):
    tracker = _TransactionRecordingPrefillLoad()
    router = FixedRouter()
    router._prefill_load = tracker
    primary = _FailAdapter(_cfg("m", provider="BAD", base_url="http://BAD"))
    fallback = _TransactionCheckingEchoAdapter(
        _cfg("m", provider="GOOD", base_url="http://GOOD"), tracker
    )
    router.register_route("m", [(primary, 1.0), (fallback, 1.0)])
    router._select_adapter = lambda *args, **kwargs: primary
    messages = [{"role": "user", "content": "x" * 4000}]

    if stream:
        chunks = [chunk async for chunk in router.stream_chat_completion("m", messages)]
        assert any("GOOD" in str(chunk) for chunk in chunks)
    else:
        response = await router.chat_completion("m", messages)
        assert response["choices"][0]["message"]["content"] == "ok"

    # The first reservation is the primary; the second is its fallback. Both
    # serialize with selection, while upstream I/O remains outside the lock.
    assert tracker.acquire_depths == [1, 1]
    assert fallback.dispatch_depths == [0]
    assert tracker.backlog("BAD") == 0
    assert tracker.backlog("GOOD") == 0


# ---------------------------------------------------------------------------
# priority_for_prefill
# ---------------------------------------------------------------------------


class _PriorityCapturingAdapter(BaseAdapter):
    """Records the priority visible in req_ctx at the moment of dispatch.

    An adapter is the only place that observation is meaningful: ``req_ctx.push``
    unwinds when the router leaves the block, so reading it afterwards proves
    nothing about what the upstream request would have carried.

    It stands for a route that runs priority scheduling, the only kind the
    router computes and publishes a priority for.
    """

    def __init__(self, config: ModelConfig, *, priority_scheduling: bool = True) -> None:
        config.priority_scheduling = priority_scheduling
        super().__init__(config)
        self.seen: list[Any] = []

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        self.seen.append(req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY))
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        self.seen.append(req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY))
        yield self.format_stream_chunk(model=self.config.id, content="ok")


@pytest.mark.unit
def test_priority_tiers_follow_the_selection_thresholds():
    # One prompt must not be an elephant for routing and an ordinary request for
    # scheduling, so the tiers are cut at the same thresholds selection uses.
    assert prefill_load.priority_for_prefill(0) == prefill_load.PRIORITY_INTERACTIVE
    assert (
        prefill_load.priority_for_prefill(prefill_load.INTERVENE_TOKENS - 1)
        == prefill_load.PRIORITY_INTERACTIVE
    )
    assert (
        prefill_load.priority_for_prefill(prefill_load.INTERVENE_TOKENS)
        == prefill_load.PRIORITY_LARGE
    )
    assert (
        prefill_load.priority_for_prefill(prefill_load.ELEPHANT_TOKENS - 1)
        == prefill_load.PRIORITY_LARGE
    )
    assert (
        prefill_load.priority_for_prefill(prefill_load.ELEPHANT_TOKENS)
        == prefill_load.PRIORITY_ELEPHANT
    )
    assert (
        prefill_load.priority_for_prefill(10 * prefill_load.ELEPHANT_TOKENS)
        == prefill_load.PRIORITY_ELEPHANT
    )


@pytest.mark.unit
def test_priority_spacing_preempts_only_elephants():
    """The gaps between tiers are the policy; sglang's threshold reads them.

    An arriving request retracts a running one only when it outranks it by at
    least ``--priority-scheduling-preemption-threshold`` (sglang default 10).
    Interactive must clear that bar against an elephant and stay under it
    against everything else, or normal traffic starts retracting itself.
    """
    default_threshold = 10
    interactive = prefill_load.PRIORITY_INTERACTIVE

    assert interactive - prefill_load.PRIORITY_ELEPHANT >= default_threshold
    assert interactive - prefill_load.PRIORITY_LARGE < default_threshold
    assert interactive - interactive < default_threshold


@pytest.mark.unit
@pytest.mark.asyncio
async def test_router_publishes_priority_for_the_dispatched_request():
    r = FixedRouter()
    adapter = _PriorityCapturingAdapter(_cfg("m", provider="OK", base_url="http://OK"))
    r.register_route("m", [(adapter, 1.0)])

    small = [{"role": "user", "content": "x" * 400}]
    huge = [{"role": "user", "content": "x" * (4 * prefill_load.ELEPHANT_TOKENS)}]

    await r.chat_completion("m", small)
    await r.chat_completion("m", huge)
    async for _ in r.stream_chat_completion("m", huge):
        pass

    assert adapter.seen == [
        prefill_load.PRIORITY_INTERACTIVE,
        prefill_load.PRIORITY_ELEPHANT,
        prefill_load.PRIORITY_ELEPHANT,
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fallback_endpoint_gets_its_own_priority_publication():
    # The push unwinds with the failed attempt, so the fallback dispatch has to
    # republish rather than inherit -- otherwise the second endpoint would send
    # whatever the process last left in the context, or nothing at all.
    r = FixedRouter()
    bad = _FailAdapter(_cfg("m", provider="BAD", base_url="http://BAD"))
    good = _PriorityCapturingAdapter(_cfg("m", provider="GOOD", base_url="http://GOOD"))
    r.register_route("m", [(bad, 1.0), (good, 1.0)])

    req_ctx.set({"affinity_key": "u1"})
    r._affinity[("u1", "m")] = _Affinity(endpoint_id="BAD", expires_at=time.monotonic() + 300)

    await r.chat_completion("m", [{"role": "user", "content": "x" * 400}])

    assert good.seen == [prefill_load.PRIORITY_INTERACTIVE]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_priority_does_not_outlive_the_dispatch():
    # Published with push(), not update(): a value that survived the request
    # would rank the *next* one, which reaches a different endpoint at a
    # different size.
    r = FixedRouter()
    adapter = _PriorityCapturingAdapter(_cfg("m", provider="OK", base_url="http://OK"))
    r.register_route("m", [(adapter, 1.0)])

    await r.chat_completion("m", [{"role": "user", "content": "x" * 400}])

    assert req_ctx.get().get(req_ctx.UPSTREAM_PRIORITY) is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_warm_continuation_keeps_interactive_priority():
    """A cached prefix is not prefill, so it must not rank the request as one.

    The fleet runs above 90% prefix-cache hit. Ranking on total prompt size
    would stamp the common agentic case -- a 500k-token conversation whose next
    turn adds a tool result -- as an elephant, and the upstream would then
    schedule it last and preempt it for the very traffic it *is*.
    """
    r = FixedRouter()
    adapter = _PriorityCapturingAdapter(_cfg("m", provider="OK", base_url="http://OK"))
    r.register_route("m", [(adapter, 1.0)])
    req_ctx.set({"affinity_key": "u1"})

    # Turn 1: a cold 300k-token prompt really is an elephant on this endpoint.
    huge = "x" * (4 * 300_000)
    await r.chat_completion("m", [{"role": "user", "content": huge}])
    # Turn 2: same conversation plus a small tool result. Almost all of it is
    # resident in the endpoint's radix cache now.
    await r.chat_completion("m", [{"role": "user", "content": huge + "x" * 400}])

    assert adapter.seen == [
        prefill_load.PRIORITY_ELEPHANT,
        prefill_load.PRIORITY_INTERACTIVE,
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_priority_is_recomputed_per_endpoint_on_fallback():
    # The discount is per endpoint: a prefix resident on the replica the caller
    # has been talking to is not resident on a fallback that has never seen the
    # conversation, and that fallback faces the full cold prefill.
    r = FixedRouter()
    warm = _PriorityCapturingAdapter(_cfg("m", provider="WARM", base_url="http://WARM"))
    cold = _PriorityCapturingAdapter(_cfg("m", provider="COLD", base_url="http://COLD"))
    r.register_route("m", [(warm, 1.0), (cold, 1.0)])
    req_ctx.set({"affinity_key": "u1"})
    r._affinity[("u1", "m")] = _Affinity(endpoint_id="WARM", expires_at=time.monotonic() + 300)

    huge = "x" * (4 * 300_000)
    await r.chat_completion("m", [{"role": "user", "content": huge}])
    # WARM now remembers the prompt; the same conversation continues on it, then
    # is dispatched to COLD, which has no history for this caller.
    await r.chat_completion("m", [{"role": "user", "content": huge + "x" * 400}])
    r._affinity[("u1", "m")] = _Affinity(endpoint_id="COLD", expires_at=time.monotonic() + 300)
    await r.chat_completion("m", [{"role": "user", "content": huge + "x" * 400}])

    assert warm.seen == [prefill_load.PRIORITY_ELEPHANT, prefill_load.PRIORITY_INTERACTIVE]
    assert cold.seen == [prefill_load.PRIORITY_ELEPHANT]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unrelated_conversation_does_not_inherit_the_warm_discount():
    """A caller is not a conversation, and priority must not confuse the two.

    The hint keys on the caller (API key, grant, or NAT'd IP), so without a
    conversation identity a caller who follows one 300k-token prompt with a
    *different* 300k-token prompt would have the second discounted to nothing
    and stamped interactive -- a genuinely cold mega-prefill handed the tier
    that lets it retract a real elephant.
    """
    r = FixedRouter()
    adapter = _PriorityCapturingAdapter(_cfg("m", provider="OK", base_url="http://OK"))
    r.register_route("m", [(adapter, 1.0)])
    req_ctx.set({"affinity_key": "u1"})

    first = "conversation one. " + "x" * (4 * 300_000)
    second = "conversation two. " + "y" * (4 * 300_000)
    await r.chat_completion("m", [{"role": "user", "content": first}])
    await r.chat_completion("m", [{"role": "user", "content": second}])
    # ...while the real continuation of the *second* one still gets the discount.
    await r.chat_completion("m", [{"role": "user", "content": second + "z" * 400}])

    assert adapter.seen == [
        prefill_load.PRIORITY_ELEPHANT,
        prefill_load.PRIORITY_ELEPHANT,
        prefill_load.PRIORITY_INTERACTIVE,
    ]


@pytest.mark.unit
def test_fingerprint_separates_conversations_sharing_a_system_prompt():
    # Agentic clients send the same system prompt for every conversation, so
    # identity has to come from what follows it. Divergence inside the head
    # slice is what makes the discount safe to grant.
    system = [{"role": "system", "content": "You are a helpful assistant. " * 100}]
    one = [*system, {"role": "user", "content": "find the bug in foo.py"}]
    other = [*system, {"role": "user", "content": "write a poem about hedgehogs"}]

    assert prefill_load.conversation_fingerprint(one) != prefill_load.conversation_fingerprint(
        other
    )
    assert prefill_load.conversation_fingerprint([]) is None
    assert prefill_load.conversation_fingerprint(None) is None


@pytest.mark.unit
def test_fingerprint_ignores_binary_blocks():
    # A base64 image would dominate the head slice, so two unrelated prompts
    # carrying the same attachment would fingerprint identically.
    payload = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 5000}}
    one = [{"role": "user", "content": [payload, {"type": "text", "text": "what is this?"}]}]
    two = [{"role": "user", "content": [payload, {"type": "text", "text": "translate this"}]}]

    assert prefill_load.conversation_fingerprint(one) != prefill_load.conversation_fingerprint(two)


@pytest.mark.unit
def test_routing_discount_is_unchanged_by_the_fingerprint_gate():
    """Selection keeps the caller-scoped discount #1267 shipped.

    The gate is opt-in per caller of ``uncached_estimate`` because the two
    consumers differ in what a wrong discount costs: a mis-estimated *load*
    skews one routing draw and self-corrects, while a mis-assigned *priority*
    preempts work that was already running. Only the stricter consumer pays for
    the strictness.
    """
    tracker = PrefillLoadTracker()
    tracker.release(
        tracker.acquire("ep", 300_000, affinity_key="u1", fingerprint="conv-a"),
        prefill_confirmed=True,
    )

    # No fingerprint supplied (routing): discounted, as before.
    assert tracker.uncached_estimate("ep", 300_000, "u1") == 0
    # A different conversation, asking for the match (priority): not discounted.
    assert tracker.uncached_estimate("ep", 300_000, "u1", fingerprint="conv-b") == 300_000
    # The same conversation: discounted.
    assert tracker.uncached_estimate("ep", 300_000, "u1", fingerprint="conv-a") == 0


@pytest.mark.unit
def test_elephant_gate_is_not_fooled_by_a_sibling_conversation():
    """One API key spans every conversation it sends; the gate must not.

    ``affinity_key`` is the API-key hash and ``_prefix_hints`` keeps a single
    hint per (affinity_key, endpoint_id), so conversation B inherited whatever
    prefix conversation A left behind. Charged on the loose discount, B read as
    ~0 un-cached tokens and never incremented ``_elephants`` -- defeating the
    ELEPHANT_LIMIT isolation for exactly the traffic shape it exists to spread.
    """
    t = PrefillLoadTracker()
    t.release(
        t.acquire("ep", 490_000, affinity_key="key1", fingerprint="conv-a"),
        prefill_confirmed=True,
    )
    # An unrelated conversation from the same key is a cold prefill.
    other = t.acquire("ep", 500_000, affinity_key="key1", fingerprint="conv-b")
    assert other.elephant is True
    assert t.elephants("ep") == 1


def _sibling_conversation_setup(tracker: PrefillLoadTracker) -> None:
    """Key K's conversation A left a warm prefix on A; a stranger's elephant fills A."""
    tracker.release(
        tracker.acquire("A", 300_000, affinity_key="K", fingerprint="conv-a"),
        prefill_confirmed=True,
    )
    tracker.acquire("A", 400_000, affinity_key="stranger", fingerprint="x")
    assert tracker.elephants("A") == 1  # A is at ELEPHANT_LIMIT


@pytest.mark.unit
def test_selection_keeps_a_sibling_conversations_elephant_off_a_saturated_endpoint():
    """Selection must judge an elephant the way ``acquire`` then counts it.

    Read on the loose caller-scoped discount, K's unrelated conversation B
    looked warm on A and kept A eligible at its elephant limit; ``acquire``
    then counted it as an elephant there, stacking two mega-prefills on A.
    """
    t = PrefillLoadTracker()
    _sibling_conversation_setup(t)
    rng = random.Random(1)

    picks = {
        t.select_index(["A", "B"], [0.5, 0.5], 300_000, rng.random, "K", fingerprint="conv-b")
        for _ in range(500)
    }

    assert picks == {1}


@pytest.mark.unit
def test_router_selection_passes_the_conversation_fingerprint(monkeypatch):
    r = FixedRouter()
    a = _EchoAdapter(_cfg("m", provider="A", base_url="http://A"))
    b = _EchoAdapter(_cfg("m", provider="B", base_url="http://B"))
    r.register_route("m", [(a, 0.5), (b, 0.5)])
    req_ctx.set({"affinity_key": "K"})
    _sibling_conversation_setup(r.prefill_load)
    # Both of the two draws land on A unless A is filtered out.
    monkeypatch.setattr("routing.routers.random.random", lambda: 0.0)

    chosen, claim = r._select_and_claim_adapter("m", prefill_tokens=300_000, fingerprint="conv-b")

    assert chosen is b
    if claim is not None:
        r._health_registry.end_dispatch(claim)


@pytest.mark.unit
def test_elephant_gate_still_clears_a_real_continuation():
    """The same conversation continuing is not an elephant -- #1271's whole point."""
    t = PrefillLoadTracker()
    t.release(
        t.acquire("ep", 490_000, affinity_key="key1", fingerprint="conv-a"),
        prefill_confirmed=True,
    )
    warm = t.acquire("ep", 500_000, affinity_key="key1", fingerprint="conv-a")
    assert warm.elephant is False
    assert t.elephants("ep") == 0


@pytest.mark.unit
def test_routing_load_estimate_keeps_the_loose_discount():
    """Only admission pays for the strictness; the backlog charge is unchanged.

    A mis-estimated load skews one routing draw and self-corrects, so the
    caller-scoped discount #1267 shipped stays in place for it.
    """
    t = PrefillLoadTracker()
    t.release(
        t.acquire("ep", 490_000, affinity_key="key1", fingerprint="conv-a"),
        prefill_confirmed=True,
    )
    before = t.backlog("ep")
    t.acquire("ep", 500_000, affinity_key="key1", fingerprint="conv-b")
    # Charged the discounted 10_000, not the full 500_000, despite being an
    # elephant for admission purposes.
    assert t.backlog("ep") - before == 10_000


@pytest.mark.unit
def test_unfingerprintable_prompt_never_claims_a_match():
    # A prompt with no text (a pure-image turn) cannot be identified, so the
    # priority path must charge it in full rather than treat None as a match.
    tracker = PrefillLoadTracker()
    tracker.release(
        tracker.acquire("ep", 300_000, affinity_key="u1", fingerprint=None),
        prefill_confirmed=True,
    )

    assert tracker.uncached_estimate("ep", 300_000, "u1", fingerprint="conv-a") == 300_000
    assert tracker.uncached_estimate("ep", 300_000, "u1") == 0


@pytest.mark.unit
def test_in_flight_prefix_is_not_treated_as_cached():
    """A prefix nobody has finished building must not discount anything.

    Two large turns of one conversation can overlap -- a client retry, a
    stop-and-resend, parallel agent branches. Writing the hint at dispatch
    would let the second turn discount against a prefix the first is still
    prefilling, and as a *priority* that is self-defeating: the second is
    stamped interactive and can retract the very request that would have made
    the prefix resident.
    """
    t = PrefillLoadTracker()
    in_flight = t.acquire("a", 490_000, affinity_key="caller", fingerprint="conv")

    # Still prefilling: the next turn is charged in full, either way it is read.
    assert t.uncached_estimate("a", 500_000, "caller") == 500_000
    assert t.uncached_estimate("a", 500_000, "caller", fingerprint="conv") == 500_000

    t.release(in_flight, prefill_confirmed=True)

    assert t.uncached_estimate("a", 500_000, "caller", fingerprint="conv") == 10_000


@pytest.mark.unit
def test_failed_dispatch_leaves_no_hint():
    # An attempt that errored or was abandoned cached nothing. Its lease still
    # unwinds through release() from a finally, which must not record a prefix.
    t = PrefillLoadTracker()
    failed = t.acquire("a", 490_000, affinity_key="caller", fingerprint="conv")
    t.release(failed)

    assert t.uncached_estimate("a", 500_000, "caller", fingerprint="conv") == 500_000
    assert t.backlog("a") == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_overlapping_turns_do_not_preempt_the_request_warming_the_cache():
    """End to end: the second of two overlapping turns must not read interactive.

    ``_KeepAliveAdapter`` holds the lease open past the first (empty) chunk, so
    the second dispatch is decided while the first is genuinely still prefilling.
    """
    r = FixedRouter()
    adapter = _PriorityCapturingAdapter(_cfg("m", provider="OK", base_url="http://OK"))
    r.register_route("m", [(adapter, 1.0)])
    req_ctx.set({"affinity_key": "u1"})
    huge = "x" * (4 * 300_000)

    # First turn is still in flight: acquire without releasing.
    first_turn = [{"role": "user", "content": huge}]
    in_flight = r.prefill_load.acquire(
        "OK",
        prefill_load.estimate_prefill_tokens(first_turn),
        affinity_key="u1",
        fingerprint=prefill_load.conversation_fingerprint(first_turn),
        anchor=prefill_load.prompt_anchor(first_turn),
    )
    await r.chat_completion("m", [{"role": "user", "content": huge + "x" * 400}])
    assert adapter.seen == [prefill_load.PRIORITY_ELEPHANT]

    # Once it completes, the continuation is the interactive delta it really is.
    r.prefill_load.release(in_flight, prefill_confirmed=True)
    await r.chat_completion("m", [{"role": "user", "content": huge + "x" * 800}])
    assert adapter.seen[-1] == prefill_load.PRIORITY_INTERACTIVE


@pytest.mark.unit
@pytest.mark.asyncio
async def test_streaming_confirms_the_prefix_at_first_token():
    # The streaming path releases on first content and again in a finally; the
    # first of those is the completion signal, so a streamed turn must leave a
    # usable hint behind exactly as a non-streamed one does.
    r = FixedRouter()
    adapter = _PriorityCapturingAdapter(_cfg("m", provider="OK", base_url="http://OK"))
    r.register_route("m", [(adapter, 1.0)])
    req_ctx.set({"affinity_key": "u1"})
    huge = "x" * (4 * 300_000)

    async for _ in r.stream_chat_completion("m", [{"role": "user", "content": huge}]):
        pass
    await r.chat_completion("m", [{"role": "user", "content": huge + "x" * 400}])

    assert adapter.seen == [prefill_load.PRIORITY_ELEPHANT, prefill_load.PRIORITY_INTERACTIVE]


@pytest.mark.unit
def test_fingerprint_survives_a_system_prompt_larger_than_the_budget():
    """A coding agent's system prompt must not swallow the whole identity.

    This is the population that matters here: agentic clients send tens of KB of
    system prompt, identical across every conversation they open. A single
    budget spread over the prompt head is consumed by it entirely, so every
    conversation from that agent fingerprints the same -- and one completed
    500k-token conversation would then make an unrelated cold 500k-token request
    look warm and hand it interactive priority.
    """
    system = {"role": "system", "content": "You are a coding agent. " * 2_000}
    one = [system, {"role": "user", "content": "find the bug in foo.py"}]
    other = [system, {"role": "user", "content": "write a poem about hedgehogs"}]

    assert len(system["content"]) > prefill_load._FINGERPRINT_CHARS_PER_MESSAGE
    assert prefill_load.conversation_fingerprint(one) != prefill_load.conversation_fingerprint(
        other
    )


@pytest.mark.unit
def test_fingerprint_is_stable_from_the_second_turn():
    # Identity is the opening (leading system messages plus the first user
    # turn), which an append-only client never rewrites -- so a continuation
    # matches without waiting for any budget to saturate.
    system = {"role": "system", "content": "You are a coding agent. " * 2_000}
    turn1 = [system, {"role": "user", "content": "find the bug in foo.py"}]
    turn2 = [*turn1, {"role": "assistant", "content": "looking"}, {"role": "user", "content": "?"}]
    turn3 = [
        *turn2,
        {"role": "assistant", "content": "found it"},
        {"role": "user", "content": "fix"},
    ]

    assert (
        prefill_load.conversation_fingerprint(turn1)
        == prefill_load.conversation_fingerprint(turn2)
        == prefill_load.conversation_fingerprint(turn3)
    )


@pytest.mark.unit
def test_unrelated_conversations_sharing_a_huge_system_prompt_stay_cold():
    # End to end: the collision above, priced. Both are cold mega-prefills and
    # both must read elephant.
    t = PrefillLoadTracker()
    system = {"role": "system", "content": "You are a coding agent. " * 2_000}
    first = [system, {"role": "user", "content": "a" * (4 * 300_000)}]
    second = [system, {"role": "user", "content": "b" * (4 * 300_000)}]

    t.release(
        t.acquire(
            "ep",
            prefill_load.estimate_prefill_tokens(first),
            affinity_key="u1",
            fingerprint=prefill_load.conversation_fingerprint(first),
        ),
        prefill_confirmed=True,
    )

    charged = t.uncached_estimate(
        "ep",
        prefill_load.estimate_prefill_tokens(second),
        "u1",
        fingerprint=prefill_load.conversation_fingerprint(second),
    )
    assert prefill_load.priority_for_prefill(charged) == prefill_load.PRIORITY_ELEPHANT


@pytest.mark.unit
def test_tool_catalog_and_schema_count_toward_prefill():
    """Tools are prompt-bearing: the adapter serializes them into the same body.

    An agent with a large MCP tool catalog imposes that prefill on every request,
    however short its visible turn. Sizing on messages alone would rank such a
    request interactive and let it preempt a genuine elephant.
    """
    messages = [{"role": "user", "content": "hi"}]
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"tool_{i}",
                "description": "d" * 4_000,
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for i in range(60)
    ]

    bare = prefill_load.estimate_prefill_tokens(messages)
    with_tools = prefill_load.estimate_prefill_tokens(messages, tools=tools)

    assert bare < prefill_load.INTERVENE_TOKENS
    assert with_tools > prefill_load.INTERVENE_TOKENS
    assert prefill_load.priority_for_prefill(with_tools) != prefill_load.PRIORITY_INTERACTIVE
    # A schema counts the same way, and unserializable input is skipped, not guessed.
    assert prefill_load.estimate_prefill_tokens(
        messages, response_format={"type": "json_schema", "schema": {"d": "x" * 40_000}}
    ) > prefill_load.estimate_prefill_tokens(messages)
    assert prefill_load.estimate_prefill_tokens(messages, tools=object()) == bare


@pytest.mark.unit
@pytest.mark.asyncio
async def test_router_prices_the_tool_catalog_it_forwards():
    # The router reads tools out of params, which is where the serving path puts
    # them, so what is priced is what the adapter will actually send.
    r = FixedRouter()
    adapter = _PriorityCapturingAdapter(_cfg("m", provider="OK", base_url="http://OK"))
    r.register_route("m", [(adapter, 1.0)])
    tools = [
        {"type": "function", "function": {"name": f"t{i}", "description": "d" * 20_000}}
        for i in range(60)
    ]

    await r.chat_completion("m", [{"role": "user", "content": "hi"}], tools=tools)

    assert adapter.seen == [prefill_load.PRIORITY_ELEPHANT]


@pytest.mark.unit
def test_fingerprint_covers_tools_and_schema():
    """Swapping the tool catalog breaks the prefix, so it must break the identity.

    The chat template renders tools ahead of the conversation, so a different
    catalog of the same size invalidates the cache from that point while leaving
    both the messages and the token total unchanged -- the discount would
    otherwise be granted against a prefix that is no longer there.
    """
    messages = [{"role": "user", "content": "hi"}]
    catalog_a = [{"type": "function", "function": {"name": "read", "description": "d" * 100}}]
    catalog_b = [{"type": "function", "function": {"name": "write", "description": "d" * 100}}]

    bare = prefill_load.conversation_fingerprint(messages)
    with_a = prefill_load.conversation_fingerprint(messages, tools=catalog_a)
    with_b = prefill_load.conversation_fingerprint(messages, tools=catalog_b)

    assert len({bare, with_a, with_b}) == 3
    # Same catalog, same identity -- a stable agent keeps its discount.
    assert with_a == prefill_load.conversation_fingerprint(messages, tools=catalog_a)
    # The schema participates the same way.
    assert (
        prefill_load.conversation_fingerprint(messages, response_format={"type": "json_object"})
        != bare
    )
    # Tools alone can identify a request whose content is unhashable (image-only).
    image_only = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]
    assert prefill_load.conversation_fingerprint(image_only) is None
    assert prefill_load.conversation_fingerprint(image_only, tools=catalog_a) is not None


@pytest.mark.unit
def test_swapped_tool_catalog_is_not_discounted_as_warm():
    # End to end on the tracker: same conversation, different catalog of the
    # same size, must be charged in full rather than read as a continuation.
    t = PrefillLoadTracker()
    messages = [{"role": "user", "content": "x" * (4 * 300_000)}]
    tools_a = [{"type": "function", "function": {"name": "read", "description": "d" * 100}}]
    tools_b = [{"type": "function", "function": {"name": "write", "description": "d" * 100}}]
    size = prefill_load.estimate_prefill_tokens(messages, tools=tools_a)

    t.release(
        t.acquire(
            "ep",
            size,
            affinity_key="u1",
            fingerprint=prefill_load.conversation_fingerprint(messages, tools=tools_a),
        ),
        prefill_confirmed=True,
    )

    swapped = t.uncached_estimate(
        "ep",
        prefill_load.estimate_prefill_tokens(messages, tools=tools_b),
        "u1",
        fingerprint=prefill_load.conversation_fingerprint(messages, tools=tools_b),
    )
    same = t.uncached_estimate(
        "ep",
        size,
        "u1",
        fingerprint=prefill_load.conversation_fingerprint(messages, tools=tools_a),
    )

    assert prefill_load.priority_for_prefill(swapped) == prefill_load.PRIORITY_ELEPHANT
    assert prefill_load.priority_for_prefill(same) == prefill_load.PRIORITY_INTERACTIVE


@pytest.mark.unit
def test_fork_sharing_only_the_opening_is_not_discounted():
    """Same opening, early divergence: a fork is not a continuation.

    The fingerprint identifies where a conversation *started*, so two branches
    of one conversation -- a retry, a re-roll, a parallel agent branch -- carry
    the same identity. The remembered hint holds the whole completed prompt, so
    without a containment check the second branch would subtract all of it,
    read interactive, and preempt a real elephant while prefilling a large cold
    suffix. The anchor is what distinguishes them.
    """
    t = PrefillLoadTracker()
    opening = [
        {"role": "system", "content": "S" * 5_000},
        {"role": "user", "content": "shared opening"},
    ]
    branch_a = [*opening, {"role": "assistant", "content": "A" * (4 * 300_000)}]
    branch_b = [*opening, {"role": "assistant", "content": "B" * (4 * 300_000)}]
    continuation = [*branch_a, {"role": "user", "content": "next"}]

    t.release(
        t.acquire(
            "ep",
            prefill_load.estimate_prefill_tokens(branch_a),
            affinity_key="u1",
            fingerprint=prefill_load.conversation_fingerprint(branch_a),
            anchor=prefill_load.prompt_anchor(branch_a),
        ),
        prefill_confirmed=True,
    )

    # Both branches share an identity...
    assert prefill_load.conversation_fingerprint(branch_a) == prefill_load.conversation_fingerprint(
        branch_b
    )

    def charged(msgs):
        return t.uncached_estimate(
            "ep",
            prefill_load.estimate_prefill_tokens(msgs),
            "u1",
            fingerprint=prefill_load.conversation_fingerprint(msgs),
            messages=msgs,
        )

    # ...but only the one that contains the measured prompt is discounted.
    assert prefill_load.priority_for_prefill(charged(branch_b)) == prefill_load.PRIORITY_ELEPHANT
    assert (
        prefill_load.priority_for_prefill(charged(continuation))
        == prefill_load.PRIORITY_INTERACTIVE
    )


@pytest.mark.unit
def test_anchorless_hint_is_never_discounted_by_a_strict_caller():
    # A hint that cannot vouch for containment is treated like a missing
    # fingerprint: charge in full rather than assume.
    t = PrefillLoadTracker()
    messages = [{"role": "user", "content": "x" * (4 * 300_000)}]
    t.release(
        t.acquire(
            "ep",
            prefill_load.estimate_prefill_tokens(messages),
            affinity_key="u1",
            fingerprint=prefill_load.conversation_fingerprint(messages),
        ),
        prefill_confirmed=True,
    )

    size = prefill_load.estimate_prefill_tokens(messages)
    fp = prefill_load.conversation_fingerprint(messages)

    assert t.uncached_estimate("ep", size, "u1", fingerprint=fp, messages=messages) == size
    # Routing, which passes no messages, keeps the looser behavior it was built with.
    assert t.uncached_estimate("ep", size, "u1") == 0


@pytest.mark.unit
def test_tool_call_history_counts_toward_prefill():
    """`content: None` does not mean "costs nothing".

    `_clean_message` forwards every non-None field, so an assistant turn whose
    payload is a large `tool_calls[].function.arguments` is prefilled in full
    while being invisible to a content-only estimate.
    """
    history = [
        {"role": "user", "content": "run the migration"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"call_{i}",
                    "type": "function",
                    "function": {"name": "apply", "arguments": '{"sql": "' + "x" * 20_000 + '"}'},
                }
                for i in range(20)
            ],
        },
    ]

    content_only = prefill_load.estimate_prefill_tokens(
        [{"role": m["role"], "content": m.get("content")} for m in history]
    )
    full = prefill_load.estimate_prefill_tokens(history)

    assert content_only < prefill_load.INTERVENE_TOKENS
    assert full > prefill_load.INTERVENE_TOKENS
    assert prefill_load.priority_for_prefill(full) != prefill_load.PRIORITY_INTERACTIVE


@pytest.mark.unit
def test_anchor_rejects_an_edited_middle_with_matching_length_and_tail():
    """A spot check can be satisfied; a prefix digest cannot.

    A retry that keeps the opening, the total length and the final characters
    while editing earlier history leaves the upstream cache valid only up to the
    edit. Accidentally hitting all three is implausible; constructing them is
    not, and a caller controls its own prompt.
    """
    base = [
        {"role": "system", "content": "S" * 3_000},
        {"role": "user", "content": "opening"},
        {"role": "assistant", "content": "A" * 100_000},
        {"role": "user", "content": "tail" * 600},
    ]
    edited = [
        base[0],
        base[1],
        {"role": "assistant", "content": "B" * 100_000},  # same length, different bytes
        base[3],
    ]
    anchor = prefill_load.prompt_anchor(base)

    assert prefill_load.prompt_anchor(edited)[0] == anchor[0]  # identical length
    assert not prefill_load._anchor_holds(edited, anchor)
    assert prefill_load._anchor_holds([*base, {"role": "user", "content": "next"}], anchor)


@pytest.mark.unit
def test_anchor_notices_a_replaced_attachment():
    # Text-only evidence would miss this: the conversation reads identically
    # while the image that invalidates the prefix has been swapped.
    def convo(url: str):
        return [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what changed in this screenshot?"},
                    {"type": "image_url", "image_url": {"url": url}},
                ],
            }
        ]

    original = convo("data:image/png;base64," + "A" * 5_000)
    replaced = convo("data:image/png;base64," + "B" * 5_000)
    anchor = prefill_load.prompt_anchor(original)

    assert not prefill_load._anchor_holds(replaced, anchor)
    # The same attachment resent unchanged still matches, and a later turn extends it.
    assert prefill_load._anchor_holds(original, anchor)
    assert prefill_load._anchor_holds(
        [*original, {"role": "assistant", "content": "the button moved"}], anchor
    )


@pytest.mark.unit
def test_anchor_holds_across_a_long_appending_conversation():
    # The property that has to survive all this strictness: a normal agentic
    # session keeps its discount turn after turn.
    messages = [
        {"role": "system", "content": "S" * 5_000},
        {"role": "user", "content": "start"},
    ]
    anchor = prefill_load.prompt_anchor(messages)

    for turn in range(8):
        messages = [
            *messages,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"c{turn}",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"p":"' + "x" * 5_000 + '"}'},
                    }
                ],
            },
            {"role": "user", "content": f"turn {turn} " + "y" * 5_000},
        ]
        assert prefill_load._anchor_holds(messages, anchor), turn
        anchor = prefill_load.prompt_anchor(messages)


@pytest.mark.unit
def test_evidence_distinguishes_a_re_split_content_list():
    """Re-splitting the same characters is a different prompt upstream.

    `_normalize_text_content` joins text blocks with a newline, so ["ab"] and
    ["a", "b"] serialize differently and cache differently. Concatenating them
    identically here would let the anchor vouch for a prefix that changed.
    """
    one_block = [{"role": "user", "content": [{"type": "text", "text": "ab"}]}]
    two_blocks = [
        {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}
    ]

    assert not prefill_load._anchor_holds(two_blocks, prefill_load.prompt_anchor(one_block))
    assert prefill_load.conversation_fingerprint(
        one_block
    ) != prefill_load.conversation_fingerprint(two_blocks)
    # ...and the same structure still matches itself.
    assert prefill_load._anchor_holds(one_block, prefill_load.prompt_anchor(one_block))


@pytest.mark.unit
def test_anthropic_tool_blocks_are_prompt_bearing():
    """Anthropic carries tool payloads as content blocks, not message fields.

    ``tool_use.input`` (the file going out) and ``tool_result.content`` (the
    command output coming back) have no ``text`` field, and on an agent surface
    they are most of the prompt. Counting only text blocks priced a whole Claude
    Code history at nearly nothing, which is interactive priority for a cold
    mega-prefill.
    """
    history = [
        {"role": "user", "content": [{"type": "text", "text": "fix the migration"}]},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "edit_file",
                    "input": {"path": "m.sql", "contents": "x" * (4 * 300_000)},
                }
            ],
        },
    ]

    tokens = prefill_load.estimate_prefill_tokens(history)

    assert tokens > prefill_load.ELEPHANT_TOKENS
    assert prefill_load.priority_for_prefill(tokens) == prefill_load.PRIORITY_ELEPHANT


@pytest.mark.unit
def test_edited_tool_history_does_not_validate_as_a_warm_prefix():
    # The same blocks in the evidence stream: rewriting what a tool returned
    # changes the prefix, so it must not pass the anchor.
    def history(payload: str):
        return [
            {"role": "user", "content": [{"type": "text", "text": "run it"}]},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": payload},
                ],
            },
        ]

    original = history("output " + "a" * 50_000)
    rewritten = history("output " + "b" * 50_000)
    anchor = prefill_load.prompt_anchor(original)

    assert not prefill_load._anchor_holds(rewritten, anchor)
    assert prefill_load._anchor_holds([*original, {"role": "assistant", "content": "done"}], anchor)


@pytest.mark.unit
def test_multibyte_text_is_not_underestimated_into_the_preempting_tier():
    """Four characters per token is an ASCII assumption, and this fleet serves CJK.

    A Chinese character is one token and three UTF-8 bytes, so a ~100k-token
    prompt is ~100k characters: at four characters per token it estimates to 25k
    and lands in the interactive tier -- the one tier allowed to retract a
    running elephant. Measuring bytes puts it near 75k instead. Still coarse,
    but no longer coarse in the direction that hands a mega-prefill the
    preempting tier.
    """
    cjk = [{"role": "user", "content": "汉字测试内容" * 17_000}]  # ~102k chars

    tokens = prefill_load.estimate_prefill_tokens(cjk)

    assert tokens > prefill_load.INTERVENE_TOKENS
    assert prefill_load.priority_for_prefill(tokens) != prefill_load.PRIORITY_INTERACTIVE


@pytest.mark.unit
def test_ascii_sizing_is_unchanged_and_costs_no_encode():
    # The common case must not regress, in value or in cost: isascii() is a
    # C-level scan with no allocation, and for ASCII the byte length is the
    # character length.
    ascii_only = [{"role": "user", "content": "x" * 4_000}]

    assert prefill_load.estimate_prefill_tokens(ascii_only) == 1_000
    assert prefill_load._text_size("x" * 4_000) == 4_000
    assert prefill_load._text_size("汉") == 3


@pytest.mark.unit
def test_emoji_and_mixed_scripts_count_above_their_character_length():
    # Emoji are four bytes each; a prompt of them is nowhere near as cheap as
    # its character count suggests.
    emoji = [{"role": "user", "content": "🔥" * 10_000}]
    mixed = [{"role": "user", "content": ("hello 世界 " * 5_000)}]

    assert prefill_load.estimate_prefill_tokens(emoji) == 10_000  # 40k bytes / 4
    assert prefill_load.estimate_prefill_tokens(mixed) > len(mixed[0]["content"]) // 4


@pytest.mark.unit
def test_attachment_identity_covers_the_whole_payload():
    """Edges-and-length was a spot check, and spot checks can be satisfied.

    Replacing bytes in the middle of an equally sized attachment left the
    identity unchanged while the upstream prefix was invalid from that
    attachment onward -- the same hole the anchor closed for text.
    """
    head, tail = "A" * 64, "Z" * 64

    def convo(middle: str):
        return [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": head + middle + tail}},
                    {"type": "text", "text": "what is this?"},
                ],
            }
        ]

    original = convo("M" * 5_000)
    tampered = convo("N" * 5_000)  # same length, same first/last 64 chars

    assert not prefill_load._anchor_holds(tampered, prefill_load.prompt_anchor(original))
    assert prefill_load._anchor_holds(original, prefill_load.prompt_anchor(original))


@pytest.mark.unit
def test_evidence_follows_the_client_key_order():
    """Two key orders are two request bodies, so they are two identities.

    ``_clean_message`` forwards a message with its keys in the order the client
    sent them, and the chat template renders tools the same way, so normalizing
    with ``sort_keys`` would give two different upstream prefixes one identity --
    vouching for a prefix that changed. Losing a discount when a client
    reshuffles its own JSON is the safe direction; granting one is not.
    """
    tools_a = [{"type": "function", "function": {"name": "read", "description": "d"}}]
    tools_b = [{"function": {"description": "d", "name": "read"}, "type": "function"}]
    messages = [{"role": "user", "content": "hi"}]

    assert prefill_load.conversation_fingerprint(
        messages, tools=tools_a
    ) != prefill_load.conversation_fingerprint(messages, tools=tools_b)

    call_a = [{"role": "assistant", "content": None, "tool_calls": [{"id": "c", "type": "f"}]}]
    call_b = [{"role": "assistant", "tool_calls": [{"type": "f", "id": "c"}], "content": None}]

    assert not prefill_load._anchor_holds(call_b, prefill_load.prompt_anchor(call_a))
    # The same order still matches itself, so a stable client keeps its discount.
    assert prefill_load._anchor_holds(call_a, prefill_load.prompt_anchor(call_a))


@pytest.mark.unit
def test_hint_ttl_is_shorter_than_a_backend_idle_stop():
    """The hint may not outlive the cache it describes.

    The local proxy stops an idle backend after 24 minutes, which empties the
    radix cache. A hint trusted for longer is evidence for a cache nobody holds,
    and it now selects a tier that preempts -- so the window has to sit inside
    the one where the backend that wrote it is still up.
    """
    idle_stop_seconds = 24 * 60

    assert idle_stop_seconds > prefill_load._PREFIX_HINT_TTL_SEC


@pytest.mark.unit
def test_endpoint_failure_forgets_its_hints():
    # A restart inside the TTL window empties the cache while leaving the hints
    # intact; a failure is the signal the gateway actually gets for it.
    t = PrefillLoadTracker()
    messages = [{"role": "user", "content": "x" * (4 * 300_000)}]
    size = prefill_load.estimate_prefill_tokens(messages)
    for endpoint in ("a", "b"):
        t.release(
            t.acquire(
                endpoint,
                size,
                affinity_key="u1",
                fingerprint=prefill_load.conversation_fingerprint(messages),
                anchor=prefill_load.prompt_anchor(messages),
            ),
            prefill_confirmed=True,
        )

    t.forget_endpoint("a")

    def charged(endpoint):
        return t.uncached_estimate(
            endpoint,
            size,
            "u1",
            fingerprint=prefill_load.conversation_fingerprint(messages),
            messages=messages,
        )

    assert prefill_load.priority_for_prefill(charged("a")) == prefill_load.PRIORITY_ELEPHANT
    # Only that endpoint: a sibling's cache is untouched by its neighbour's fault.
    assert prefill_load.priority_for_prefill(charged("b")) == prefill_load.PRIORITY_INTERACTIVE


@pytest.mark.unit
@pytest.mark.asyncio
async def test_router_forgets_hints_when_a_dispatch_fails():
    r = FixedRouter()
    bad = _FailAdapter(_cfg("m", provider="BAD", base_url="http://BAD"))
    r.register_route("m", [(bad, 1.0)])
    req_ctx.set({"affinity_key": "u1"})
    messages = [{"role": "user", "content": "x" * (4 * 300_000)}]
    r.prefill_load.release(
        r.prefill_load.acquire(
            "BAD",
            prefill_load.estimate_prefill_tokens(messages),
            affinity_key="u1",
            fingerprint=prefill_load.conversation_fingerprint(messages),
            anchor=prefill_load.prompt_anchor(messages),
        ),
        prefill_confirmed=True,
    )

    with pytest.raises(RuntimeError, match="fail"):
        await r.chat_completion("m", messages)

    assert (
        r.prefill_load.uncached_estimate(
            "BAD",
            prefill_load.estimate_prefill_tokens(messages),
            "u1",
            fingerprint=prefill_load.conversation_fingerprint(messages),
            messages=messages,
        )
        > prefill_load.ELEPHANT_TOKENS
    )


# ---------------------------------------------------------------------------
# The three locality findings
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_locality_stops_after_the_max_age():
    """A continuously active conversation cannot stay on one endpoint for ever.

    Each completed turn writes a fresh hint with a new expiry, so the hint's
    own age never lapses while a conversation is active. The locality age cap
    measures the time the conversation *first* landed on the endpoint, across
    those refreshes, so a reweight or a recovery can still reach it. Refreshes
    here stay well inside the hint TTL: an actual gap past the TTL is a
    different case, covered by ``test_expired_hint_resets_the_locality_age``.
    """
    now = [1000.0]
    t = PrefillLoadTracker(clock=lambda: now[0])
    _remember(t, "warm", 5_000, fingerprint="conv-a")

    # Still inside the cap: locality still prefers the warm endpoint.
    chosen = t.select_index(
        ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a"
    )
    assert chosen == 1

    # Keep the hint alive by turning every few minutes, but pass the cap.
    while now[0] <= 1000.0 + prefill_load.LOCALITY_MAX_AGE_SEC:
        now[0] += 60.0
        lease = t.acquire("warm", 5_000, affinity_key="caller", fingerprint="conv-a", anchor=None)
        t.release(lease, prefill_confirmed=True)
    assert t._prefix_hints[("caller", "warm")].expires_at > now[0]

    chosen = t.select_index(
        ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a"
    )
    assert chosen == 0


@pytest.mark.unit
def test_locality_does_not_reverse_the_load_tie_break():
    """The load judgement wins over the prefix when the two disagree.

    The warm endpoint carries a large backlog from other callers, so the
    draw's two samples are separated by load and the request is moved to the
    idle cold endpoint. Locality must not move it back into that queue.
    """
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    # Another caller's dispatched load on the warm endpoint: past the point
    # where the load comparison decides (INTERVENE_TOKENS), but below the
    # backlog ceiling, so the locality gate would otherwise move the request
    # back into that queue.
    other = t.acquire("warm", 60_000, affinity_key="other", fingerprint="other-conv")
    t.mark_dispatched(other, dispatched=True)

    # The first draw lands on the warm endpoint, the second on the cold one,
    # and the load comparison moves the request to the cold one.
    chosen = t.select_index(
        ["warm", "cold"],
        [0.5, 0.5],
        10_000,
        _fixed_rand(0.0, 0.99),
        "caller",
        fingerprint="conv-a",
    )
    assert chosen == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("draw", "expected"),
    [
        ((0.0, 0.99), "cold"),  # warm, cold: the old flag caught this order
        ((0.99, 0.0), "cold"),  # cold, warm: the old flag missed it
        ((0.99, 0.99), "cold"),  # cold, cold: also missed
        ((0.0, 0.0), "warm"),  # warm, warm: the draw itself chose the queue
    ],
)
def test_locality_ignores_a_busier_warm_endpoint_in_every_draw_order(draw, expected):
    """The backlog comparison must not depend on which draw came first.

    The warm endpoint holds 60k of *other callers'* dispatched prefill: above
    ``INTERVENE_TOKENS``, below the affinity ceiling. The old guard set its flag
    only when ``chosen != first``, so draws (cold, warm) and (cold, cold) still
    moved 75% of requests back into that queue.
    """
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    other = t.acquire("warm", 60_000, affinity_key="other", fingerprint="other-conv")
    t.mark_dispatched(other)

    chosen = t.select_index(
        ["warm", "cold"],
        [0.5, 0.5],
        10_000,
        _fixed_rand(*draw),
        "caller",
        fingerprint="conv-a",
    )
    assert ["warm", "cold"][chosen] == expected


@pytest.mark.unit
def test_locality_ignores_the_callers_own_in_flight_load():
    """The caller's own load must not count against its own locality.

    ``should_keep_affinity`` excludes the caller's own in-flight work for the
    same reason: breaking a caller's affinity because of the load the caller
    itself put there relocates that work to a cold endpoint and pays a full
    prefill for nothing.
    """
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    # The caller's own dispatched load on the warm endpoint. It is the
    # caller's, so it is not a reason to move the conversation off it -- but
    # counted as if it were foreign it would exceed the backlog ceiling, and
    # the warm endpoint would be refused.
    own = t.acquire("warm", 200_000, affinity_key="caller", fingerprint="conv-a")
    t.mark_dispatched(own, dispatched=True)

    chosen = t.select_index(
        ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a"
    )
    assert chosen == 1
    # The caller's own load is not a reason to move the conversation.
    assert t.should_keep_affinity("warm", affinity_key="caller") is True


@pytest.mark.unit
def test_locality_has_its_own_off_switch(monkeypatch):
    """Locality can be turned off without giving up all prefill-aware routing."""
    monkeypatch.setattr(prefill_load, "LOCALITY_ENABLED", False)
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a")

    chosen = t.select_index(
        ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a"
    )
    assert chosen == 0


@pytest.mark.unit
def test_locality_reads_the_anchor_on_a_non_priority_endpoint():
    """Locality needs the prompt anchor, not just the priority endpoints.

    The anchor is stored with the warm-prefix hint so a later turn can prove
    it still contains the remembered prompt. A route that schedules by
    priority computes it for the priority; a route under locality needs it
    for the locality, or the strict check refuses the discount and locality
    never moves anything.
    """
    t = PrefillLoadTracker()
    messages = [{"role": "user", "content": "hello"}]
    _remember(t, "warm", 5_000, fingerprint="conv-a", messages=messages)

    # The hint carries the anchor, so the strict estimate discounts the warm
    # endpoint for this same conversation.
    size = prefill_load.estimate_prefill_tokens(messages)
    assert (
        t.uncached_estimate("warm", size, "caller", fingerprint="conv-a", messages=messages) < size
    )


@pytest.mark.unit
def test_expired_hint_resets_the_locality_age():
    """An expired hint cannot donate its age to the next conversation.

    The old lifecycle carried ``first_seen_at`` from any previous hint on the
    slot, including one whose TTL had run out. A caller returning after the
    cache window was therefore refused locality on its very first turn back.
    """
    now = [1000.0]
    t = PrefillLoadTracker(clock=lambda: now[0])
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    assert t._prefix_hints[("caller", "warm")].first_seen_at == now[0]

    now[0] += prefill_load._PREFIX_HINT_TTL_SEC + 1
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    assert t._prefix_hints[("caller", "warm")].first_seen_at == now[0]

    # The new first landing governs the cap, even though the original landing
    # is now older than it. Keep the hint itself alive with short refreshes.
    original_landing = now[0] - prefill_load._PREFIX_HINT_TTL_SEC - 1
    while now[0] < original_landing + prefill_load.LOCALITY_MAX_AGE_SEC + 1:
        now[0] += 60.0
        _remember(t, "warm", 5_000, fingerprint="conv-a")
    assert t._prefix_hints[("caller", "warm")].expires_at > now[0]
    assert (
        t.select_index(
            ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a"
        )
        == 1
    )


@pytest.mark.unit
def test_another_conversation_on_the_same_key_resets_the_locality_age():
    """A sibling conversation cannot poison this conversation's age.

    ``affinity_key`` is an API-key hash and spans several conversations. One
    key that landed on an endpoint yesterday must not make a brand-new
    conversation ineligible for locality there today.
    """
    now = [1000.0]
    t = PrefillLoadTracker(clock=lambda: now[0])
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    now[0] += 60.0
    _remember(t, "warm", 5_000, fingerprint="conv-b")
    assert t._prefix_hints[("caller", "warm")].first_seen_at == now[0]

    conv_b_landing = now[0]
    while now[0] < 1000.0 + prefill_load.LOCALITY_MAX_AGE_SEC:
        now[0] += 60.0
        _remember(t, "warm", 5_000, fingerprint="conv-b")
    assert t._prefix_hints[("caller", "warm")].expires_at > now[0]
    assert now[0] - conv_b_landing < prefill_load.LOCALITY_MAX_AGE_SEC
    assert (
        t.select_index(
            ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-b"
        )
        == 1
    )


@pytest.mark.unit
@pytest.mark.parametrize("no_cap", [0, -1])
def test_locality_max_age_zero_removes_the_cap(monkeypatch, no_cap):
    """``0`` removes the cap, as the config registry documents."""
    now = [1000.0]
    monkeypatch.setattr(prefill_load, "LOCALITY_MAX_AGE_SEC", 1.0)
    t = PrefillLoadTracker(clock=lambda: now[0])
    _remember(t, "warm", 5_000, fingerprint="conv-a")
    now[0] += 10.0  # past the cap, still inside the hint TTL
    query = ["cold", "warm"], [0.5, 0.5], 10_000, _fixed_rand(0.0), "caller"
    assert t.select_index(*query, fingerprint="conv-a") == 0

    monkeypatch.setattr(prefill_load, "LOCALITY_MAX_AGE_SEC", no_cap)
    assert t.select_index(*query, fingerprint="conv-a") == 1


@pytest.mark.unit
def test_anchor_is_verified_once_for_the_best_candidate(monkeypatch):
    """Cheap gates first; walk the prompt only for the surviving candidate."""
    calls = []
    original = prefill_load._anchor_holds

    def counting(messages, anchor):
        calls.append(anchor)
        return original(messages, anchor)

    monkeypatch.setattr(prefill_load, "_anchor_holds", counting)
    messages = [{"role": "user", "content": "hello"}]
    t = PrefillLoadTracker()
    for endpoint in ("warm-a", "warm-b"):
        _remember(t, endpoint, 5_000, fingerprint="conv-a", messages=messages)
    chosen = t.select_index(
        ["cold", "warm-a", "warm-b"],
        [0.5, 0.5, 0.5],
        10_000,
        _fixed_rand(0.0),
        "caller",
        fingerprint="conv-a",
        messages=messages,
    )
    assert chosen != 0
    assert len(calls) == 1


@pytest.mark.unit
def test_anchor_walk_does_not_hold_the_accounting_lock(monkeypatch):
    """The strict estimate reads the hint under the lock, then hashes outside."""
    messages = [{"role": "user", "content": "hello"}]
    t = PrefillLoadTracker()
    _remember(t, "warm", 5_000, fingerprint="conv-a", messages=messages)
    original = prefill_load._anchor_holds

    def unlocked(messages, anchor):
        assert not t._lock._is_owned()
        return original(messages, anchor)

    monkeypatch.setattr(prefill_load, "_anchor_holds", unlocked)
    assert (
        t.uncached_estimate("warm", 10_000, "caller", fingerprint="conv-a", messages=messages)
        == 5_000
    )


@pytest.mark.unit
def test_single_candidate_never_walks_the_prompt(monkeypatch):
    """The one-endpoint short circuit stays free of prompt hashing."""
    calls = []
    monkeypatch.setattr(
        prefill_load,
        "_anchor_holds",
        lambda messages, anchor: calls.append(anchor) or True,
    )
    t = PrefillLoadTracker()
    assert (
        t.select_index(
            ["only"], [1.0], 10_000, _fixed_rand(0.0), "caller", fingerprint="conv-a", messages=[]
        )
        == 0
    )
    assert calls == []


@pytest.mark.unit
def test_locality_switch_tracks_a_runtime_config_notification(monkeypatch):
    """The router reads the live setting instead of an import-time copy."""
    from routing import routers as rr
    from serving.config import app_config

    monkeypatch.setattr(prefill_load, "LOCALITY_ENABLED", True)
    values = {"ROUTING_PREFILL_LOCALITY_ENABLED": "0"}
    original = prefill_load.config_value

    def patched(key, default=None):
        return values.get(key, original(key, default))

    monkeypatch.setattr(prefill_load, "config_value", patched)
    app_config._notify()  # Admin's actual rebinding mechanism
    assert prefill_load.LOCALITY_ENABLED is False
    assert rr._locality_enabled() is False


@pytest.mark.unit
def test_locality_works_with_sticky_affinity_disabled(monkeypatch):
    """``ROUTING_AFFINITY_ENABLED=0`` must not silently switch locality off."""
    from routing import routers as rr
    from routing.endpoints import endpoint_id_for_adapter

    monkeypatch.setattr(rr, "AFFINITY_ENABLED", False)
    r = FixedRouter()
    cold = _EchoAdapter(_cfg("cold", provider="cold", base_url="http://cold"))
    warm = _EchoAdapter(_cfg("warm", provider="warm", base_url="http://warm"))
    r.register_route("m", [(cold, 0.5), (warm, 0.5)])
    messages = [{"role": "user", "content": "remember me"}]
    key = "u1"
    fingerprint = prefill_load.conversation_fingerprint(messages)
    req_ctx.set({"affinity_key": key})
    lease = r._prefill_load.acquire(
        endpoint_id_for_adapter(warm),
        5_000,
        affinity_key=key,
        fingerprint=fingerprint,
        anchor=prefill_load.prompt_anchor(messages),
    )
    r._prefill_load.release(lease, prefill_confirmed=True)
    monkeypatch.setattr(rr.random, "random", lambda: 0.0)  # both draws pick cold

    selected = r._select_adapter(
        "m", prefill_tokens=10_000, fingerprint=fingerprint, messages=messages
    )
    assert selected is warm
    # Sticky routing is still off: locality may use the key as evidence without
    # creating a pin.
    assert r._affinity == {}
