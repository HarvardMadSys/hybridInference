"""Unit tests for pure routing feedback construction and delivery."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import pytest

from routing.feedback import (
    FailedAttemptOutcome,
    RoutingExecutionOutcome,
    build_routing_observations,
    extract_failed_attempt_outcomes,
    merge_strategy_metadata,
    outcome_from_routing_metadata,
    record_routing_feedback,
)
from routing.routewise.config import RouteWiseConfig
from tests.fixtures.routewise import _make_router_with_two_api

if TYPE_CHECKING:
    from routing.routers import RoutingObservation


class _ObservationRecorder:
    def __init__(self) -> None:
        self.observations: list[RoutingObservation] = []

    def record_observation(self, obs: RoutingObservation) -> None:
        self.observations.append(obs)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("endpoint_id", "base_url", "provider", "expected"),
    [
        ("m:api-a", "https://api-a.example/v1", "openai", "m:api-a"),
        (None, "https://api-a.example/v1", "openai", "https://api-a.example/v1"),
        ("", "https://api-a.example/v1", "openai", "https://api-a.example/v1"),
        (None, None, "openai", "openai"),
        ("", "", "openai", "openai"),
        (None, None, None, "unknown"),
        ("", "", "", "unknown"),
    ],
)
def test_endpoint_resolution_precedence_applies_to_terminal_and_failed_attempts(
    endpoint_id: str | None,
    base_url: str | None,
    provider: str | None,
    expected: str,
) -> None:
    outcome = RoutingExecutionOutcome(
        model_id="m",
        request_id="req-1",
        endpoint_id="m:winner",
        ttft_ms=25.0,
        total_latency_ms=80.0,
        prompt_tokens=12,
        completion_tokens=8,
        success=True,
        failed_attempts=(
            FailedAttemptOutcome(
                endpoint_id=endpoint_id,
                base_url=base_url,
                provider=provider,
                error_type="TimeoutError",
                error="timed out",
            ),
        ),
    )
    failed_obs, terminal_obs = build_routing_observations(outcome)
    assert failed_obs.endpoint_id == expected
    assert terminal_obs.endpoint_id == "m:winner"

    terminal_only = RoutingExecutionOutcome(
        model_id="m",
        request_id="req-2",
        endpoint_id=endpoint_id,
        base_url=base_url,
        provider=provider,
        ttft_ms=None,
        total_latency_ms=0.0,
        prompt_tokens=10,
        completion_tokens=0,
        success=False,
        status_code=None,
        uncharged=False,
    )
    (single_obs,) = build_routing_observations(terminal_only)
    assert single_obs.endpoint_id == expected


@pytest.mark.unit
def test_fallback_success_emits_non_terminal_failures_with_zero_quota_before_winner() -> None:
    routing = {
        "provider": "openrouter",
        "endpoint_id": "m:backup",
        "routewise": {
            "quota_committed": 1.0,
            "attempt_ttft_ms": 110.0,
        },
        "failed_attempts": [
            {
                "provider": "zai",
                "endpoint_id": "m:primary",
                "error_type": "TimeoutError",
                "error": "read timeout",
                "status_code": 504,
            }
        ],
    }
    recorder = _ObservationRecorder()
    outcome = outcome_from_routing_metadata(
        model_id="m",
        routing=routing,
        request_id="req-fallback",
        ttft_ms=110.0,
        total_latency_ms=320.0,
        prompt_tokens=100,
        completion_tokens=40,
        success=True,
        cached_tokens=64,
    )

    emitted = record_routing_feedback(recorder, outcome)
    assert recorder.observations == list(emitted)
    assert len(emitted) == 2

    failed_obs, winner_obs = emitted
    assert failed_obs.endpoint_id == "m:primary"
    assert failed_obs.success is False
    assert failed_obs.terminal is False
    assert failed_obs.ttft_ms is None
    assert failed_obs.total_latency_ms == 0.0
    assert failed_obs.token_count == 100
    assert failed_obs.prompt_tokens == 100
    assert failed_obs.completion_tokens == 0
    assert failed_obs.cached_tokens is None
    assert failed_obs.status_code == 504
    assert failed_obs.uncharged is False
    assert failed_obs.strategy_metadata == {"routewise": {"quota_committed": 0.0}}

    assert winner_obs.endpoint_id == "m:backup"
    assert winner_obs.success is True
    assert winner_obs.terminal is True
    assert winner_obs.ttft_ms == 110.0
    assert winner_obs.total_latency_ms == 320.0
    assert winner_obs.token_count == 140
    assert winner_obs.prompt_tokens == 100
    assert winner_obs.completion_tokens == 40
    assert winner_obs.cached_tokens == 64
    assert winner_obs.status_code is None
    assert winner_obs.uncharged is False
    assert winner_obs.strategy_metadata == {
        "routewise": {
            "quota_committed": 1.0,
            "attempt_ttft_ms": 110.0,
        }
    }


@pytest.mark.unit
def test_hedge_metadata_merges_nested_routewise_fields_and_keeps_losing_leg_failure() -> None:
    merged = merge_strategy_metadata(
        {"experiment": "exp-1", "routewise": {"hedged": True, "quota_committed": 1.0}},
        {"routewise": {"winner_leg": "backup", "attempt_ttft_ms": 95.0}},
    )
    assert merged == {
        "experiment": "exp-1",
        "routewise": {
            "hedged": True,
            "quota_committed": 1.0,
            "winner_leg": "backup",
            "attempt_ttft_ms": 95.0,
        },
    }

    routing: dict[str, Any] = {
        "provider": "openai",
        "endpoint_id": "m:hedge-backup",
        "strategy_metadata": {
            "experiment": "exp-1",
            "routewise": {"hedged": True, "quota_committed": 0.0},
        },
        "routewise": {
            "winner_leg": "backup",
            "quota_committed": 1.0,
            "attempt_ttft_ms": 95.0,
        },
        "failed_attempts": [
            {
                "provider": "openai",
                "endpoint_id": "m:hedge-primary",
                "error_type": "APIStatusError",
                "error": "503 overloaded",
                "status_code": 503,
            }
        ],
    }
    outcome = outcome_from_routing_metadata(
        model_id="m",
        routing=routing,
        request_id="req-hedge",
        ttft_ms=95.0,
        total_latency_ms=210.0,
        prompt_tokens=50,
        completion_tokens=30,
        success=True,
    )
    primary_fail, backup_win = build_routing_observations(outcome)
    assert (primary_fail.endpoint_id, primary_fail.terminal, primary_fail.status_code) == (
        "m:hedge-primary",
        False,
        503,
    )
    assert backup_win.endpoint_id == "m:hedge-backup"
    assert backup_win.terminal is True
    assert backup_win.strategy_metadata == {
        "experiment": "exp-1",
        "routewise": {
            "hedged": True,
            "winner_leg": "backup",
            "quota_committed": 1.0,
            "attempt_ttft_ms": 95.0,
        },
    }


@pytest.mark.unit
def test_terminal_failure_drops_matching_trailing_failed_attempt_only_when_failed() -> None:
    exc_routing = {
        "provider": "zai",
        "endpoint_id": "m:b",
        "failed_attempts": [
            {"provider": "zai", "endpoint_id": "m:a", "error_type": "TimeoutError", "error": "t"},
            {"provider": "zai", "endpoint_id": "m:b", "error_type": "HTTPError", "error": "502"},
        ],
    }
    failed_outcome = outcome_from_routing_metadata(
        model_id="m",
        routing=exc_routing,
        request_id="req-term-fail",
        ttft_ms=None,
        total_latency_ms=45.0,
        prompt_tokens=20,
        completion_tokens=0,
        success=False,
        status_code=502,
        uncharged=False,
    )
    observed = [
        (obs.endpoint_id, obs.success, obs.terminal, obs.status_code)
        for obs in build_routing_observations(failed_outcome)
    ]
    assert observed == [
        ("m:a", False, False, None),
        ("m:b", False, True, 502),
    ]

    # When the request ultimately succeeded on m:b after an earlier failed attempt
    # on m:b (for instance, a key rotation or retry), both observations are kept.
    recovered_outcome = outcome_from_routing_metadata(
        model_id="m",
        routing=exc_routing,
        request_id="req-recovered",
        ttft_ms=40.0,
        total_latency_ms=90.0,
        prompt_tokens=20,
        completion_tokens=10,
        success=True,
    )
    recovered_observed = [
        (obs.endpoint_id, obs.success, obs.terminal)
        for obs in build_routing_observations(recovered_outcome)
    ]
    assert recovered_observed == [
        ("m:a", False, False),
        ("m:b", False, False),
        ("m:b", True, True),
    ]


@pytest.mark.unit
def test_terminal_failure_keeps_trailing_failed_attempt_when_endpoint_differs() -> None:
    outcome = outcome_from_routing_metadata(
        model_id="m",
        routing={
            "endpoint_id": "m:c",
            "failed_attempts": [
                {"endpoint_id": "m:a", "error_type": "TimeoutError", "error": "t1"},
                {
                    "endpoint_id": "m:b",
                    "error_type": "HTTPError",
                    "error": "502",
                    "status_code": 502,
                },
            ],
        },
        request_id="req-diff",
        ttft_ms=None,
        total_latency_ms=50.0,
        prompt_tokens=15,
        completion_tokens=0,
        success=False,
        status_code=503,
        uncharged=False,
    )
    observed = [
        (obs.endpoint_id, obs.terminal, obs.status_code)
        for obs in build_routing_observations(outcome)
    ]
    assert observed == [
        ("m:a", False, None),
        ("m:b", False, 502),
        ("m:c", True, 503),
    ]


@pytest.mark.unit
def test_duplicate_failed_attempts_deduplicate_in_first_seen_order() -> None:
    raw_attempts: list[Any] = [
        "not-a-mapping",
        {"endpoint_id": "m:a", "error_type": "TimeoutError", "error": "t1", "status_code": 504},
        {"endpoint_id": "m:a", "error_type": "TimeoutError", "error": "t1", "status_code": 502},
        {"endpoint_id": "m:a", "error_type": "TimeoutError", "error": "t2", "status_code": 504},
        {"endpoint_id": "m:b", "error_type": "HTTPError", "error": "500", "status_code": 500},
        {"endpoint_id": "m:a", "error_type": "TimeoutError", "error": "t1"},
    ]
    assert extract_failed_attempt_outcomes("invalid") == ()
    outcome = outcome_from_routing_metadata(
        model_id="m",
        routing={"endpoint_id": "m:winner", "failed_attempts": raw_attempts},
        request_id="req-dedupe",
        ttft_ms=30.0,
        total_latency_ms=70.0,
        prompt_tokens=25,
        completion_tokens=5,
        success=True,
    )
    observations = build_routing_observations(outcome)
    non_terminal = [(obs.endpoint_id, obs.status_code) for obs in observations if not obs.terminal]
    assert non_terminal == [
        ("m:a", 504),
        ("m:a", 504),
        ("m:b", 500),
    ]


@pytest.mark.unit
@pytest.mark.parametrize("bad_status", ["500", True, False, 99, 600, -1])
def test_uncharged_and_status_code_validation_across_attempts_and_terminal_outcomes(
    bad_status: Any,
) -> None:
    failed_outcome = outcome_from_routing_metadata(
        model_id="m",
        routing={
            "endpoint_id": "m:b",
            "failed_attempts": [
                {
                    "endpoint_id": "m:a",
                    "error_type": "KeyPoolExhausted",
                    "error": "all keys muted",
                    "status_code": bad_status,
                    "uncharged": True,
                },
                {
                    "endpoint_id": "m:c",
                    "error_type": "UpstreamError",
                    "error": "truthy non-bool uncharged",
                    "status_code": 429,
                    "uncharged": "yes",
                },
            ],
        },
        request_id="req-uncharged",
        ttft_ms=None,
        total_latency_ms=5.0,
        prompt_tokens=30,
        completion_tokens=0,
        success=False,
        status_code=bad_status,
        uncharged=True,
    )
    first, second, terminal = build_routing_observations(failed_outcome)
    assert (first.endpoint_id, first.status_code, first.uncharged) == ("m:a", None, True)
    assert (second.endpoint_id, second.status_code, second.uncharged) == ("m:c", 429, False)
    assert (terminal.endpoint_id, terminal.status_code, terminal.uncharged) == ("m:b", None, True)

    # A successful terminal observation clears both status_code and uncharged.
    success_outcome = RoutingExecutionOutcome(
        model_id="m",
        request_id="req-ok",
        endpoint_id="m:b",
        ttft_ms=10.0,
        total_latency_ms=25.0,
        prompt_tokens=10,
        completion_tokens=5,
        success=True,
        status_code=429,
        uncharged=True,
    )
    (ok_obs,) = build_routing_observations(success_outcome)
    assert ok_obs.status_code is None
    assert ok_obs.uncharged is False


@pytest.mark.unit
@pytest.mark.parametrize("cached_tokens", [None, 0, 128])
def test_three_state_cached_tokens_preserved_distinctly_on_terminal_observation(
    cached_tokens: int | None,
) -> None:
    outcome = RoutingExecutionOutcome(
        model_id="m",
        request_id="req-cache",
        endpoint_id="m:a",
        ttft_ms=12.0,
        total_latency_ms=40.0,
        prompt_tokens=200,
        completion_tokens=50,
        success=True,
        cached_tokens=cached_tokens,
    )
    (obs,) = build_routing_observations(outcome)
    if cached_tokens is None:
        assert obs.cached_tokens is None
    else:
        assert obs.cached_tokens == cached_tokens
        assert type(obs.cached_tokens) is int


@pytest.mark.unit
def test_headless_feedback_drives_routewise_learning_without_double_penalty() -> None:
    router, _a, _b = _make_router_with_two_api(RouteWiseConfig(random_seed=7))
    endpoint_a = "test-model:api-a"
    endpoint_b = "test-model:api-b"
    now = time.time()

    assert router._latency_profiles[endpoint_a].total_count(now) == 0
    assert router._latency_profiles[endpoint_b].total_count(now) == 0

    # 1. Terminal failure after fallback: endpoint_a failed (503), then endpoint_b
    # failed terminally (502) and appears both in failed_attempts[-1] and endpoint_id.
    # Each endpoint must receive exactly one failure sample, while uncharged and
    # client-error (400) attempts add zero error samples.
    record_routing_feedback(
        router,
        outcome_from_routing_metadata(
            model_id="test-model",
            routing={
                "endpoint_id": endpoint_b,
                "failed_attempts": [
                    {
                        "endpoint_id": endpoint_a,
                        "error_type": "KeyPoolExhausted",
                        "error": "muted",
                        "status_code": 429,
                        "uncharged": True,
                    },
                    {
                        "endpoint_id": endpoint_a,
                        "error_type": "BadRequestError",
                        "error": "bad input",
                        "status_code": 400,
                    },
                    {
                        "endpoint_id": endpoint_a,
                        "error_type": "ServiceUnavailableError",
                        "error": "503",
                        "status_code": 503,
                    },
                    {
                        "endpoint_id": endpoint_b,
                        "error_type": "BadGatewayError",
                        "error": "502",
                        "status_code": 502,
                    },
                ],
            },
            request_id="req-headless-1",
            ttft_ms=None,
            total_latency_ms=120.0,
            prompt_tokens=100,
            completion_tokens=0,
            success=False,
            status_code=502,
            uncharged=False,
        ),
    )

    later = time.time()
    profile_a = router._latency_profiles[endpoint_a]
    profile_b = router._latency_profiles[endpoint_b]
    assert (profile_a.total_count(later), profile_a.sample_count(later)) == (1, 0)
    assert (profile_b.total_count(later), profile_b.sample_count(later)) == (1, 0)


@pytest.mark.unit
def test_failed_outcome_requires_explicit_terminal_attribution_without_inheriting_attempts() -> (
    None
):
    routing = {
        "endpoint_id": "m:a",
        "failed_attempts": [
            {
                "endpoint_id": "m:a",
                "error_type": "BadRequestError",
                "error": "invalid schema",
                "status_code": 400,
                "uncharged": True,
            }
        ],
    }

    with pytest.raises(ValueError, match="status_code, uncharged"):
        outcome_from_routing_metadata(
            model_id="m",
            routing=routing,
            request_id="req-missing-both",
            ttft_ms=None,
            total_latency_ms=10.0,
            prompt_tokens=20,
            completion_tokens=0,
            success=False,
        )

    with pytest.raises(ValueError, match="uncharged"):
        outcome_from_routing_metadata(
            model_id="m",
            routing=routing,
            request_id="req-missing-uncharged",
            ttft_ms=None,
            total_latency_ms=10.0,
            prompt_tokens=20,
            completion_tokens=0,
            success=False,
            status_code=400,
        )

    with pytest.raises(ValueError, match="status_code"):
        RoutingExecutionOutcome(
            model_id="m",
            request_id="req-missing-status",
            endpoint_id="m:a",
            ttft_ms=None,
            total_latency_ms=10.0,
            prompt_tokens=20,
            completion_tokens=0,
            success=False,
            uncharged=False,
        )

    with pytest.raises(TypeError, match="bool"):
        RoutingExecutionOutcome(
            model_id="m",
            request_id="req-bad-uncharged",
            endpoint_id="m:a",
            ttft_ms=None,
            total_latency_ms=10.0,
            prompt_tokens=20,
            completion_tokens=0,
            success=False,
            status_code=400,
            uncharged=1,  # type: ignore[arg-type]
        )

    # Explicit terminal attribution wins; matching endpoint_id does not silently
    # inherit status_code or uncharged from failed_attempts[-1].
    explicit = outcome_from_routing_metadata(
        model_id="m",
        routing=routing,
        request_id="req-explicit",
        ttft_ms=None,
        total_latency_ms=10.0,
        prompt_tokens=20,
        completion_tokens=0,
        success=False,
        status_code=503,
        uncharged=False,
    )
    (obs,) = build_routing_observations(explicit)
    assert (obs.endpoint_id, obs.terminal, obs.status_code, obs.uncharged) == (
        "m:a",
        True,
        503,
        False,
    )


@pytest.mark.unit
def test_replay_terminal_key_pool_exhausted_requires_explicit_uncharged_and_skips_penalty() -> None:
    router, _a, _b = _make_router_with_two_api(RouteWiseConfig(random_seed=11))
    endpoint_a = "test-model:api-a"
    exc_routing = {
        "provider": "openai",
        "endpoint_id": endpoint_a,
        "failed_attempts": [
            {
                "provider": "openai",
                "endpoint_id": endpoint_a,
                "error_type": "KeyPoolExhausted",
                "error": "every key muted",
                "status_code": 429,
                "uncharged": True,
            }
        ],
    }

    with pytest.raises(ValueError, match="status_code, uncharged"):
        outcome_from_routing_metadata(
            model_id="test-model",
            routing=exc_routing,
            request_id="req-keypool-missing",
            ttft_ms=None,
            total_latency_ms=2.0,
            prompt_tokens=50,
            completion_tokens=0,
            success=False,
        )

    emitted = record_routing_feedback(
        router,
        outcome_from_routing_metadata(
            model_id="test-model",
            routing=exc_routing,
            request_id="req-keypool-ok",
            ttft_ms=None,
            total_latency_ms=2.0,
            prompt_tokens=50,
            completion_tokens=0,
            success=False,
            status_code=429,
            uncharged=True,
        ),
    )
    assert len(emitted) == 1
    assert (emitted[0].terminal, emitted[0].status_code, emitted[0].uncharged) == (True, 429, True)
    assert router._latency_profiles[endpoint_a].total_count(time.time()) == 0


@pytest.mark.unit
def test_replay_terminal_http_400_requires_explicit_status_and_skips_penalty() -> None:
    router, _a, _b = _make_router_with_two_api(RouteWiseConfig(random_seed=13))
    endpoint_a = "test-model:api-a"
    exc_routing = {
        "provider": "openai",
        "endpoint_id": endpoint_a,
        "failed_attempts": [
            {
                "provider": "openai",
                "endpoint_id": endpoint_a,
                "error_type": "BadRequestError",
                "error": "unsupported parameter",
                "status_code": 400,
            }
        ],
    }

    with pytest.raises(ValueError, match="status_code, uncharged"):
        outcome_from_routing_metadata(
            model_id="test-model",
            routing=exc_routing,
            request_id="req-400-missing",
            ttft_ms=None,
            total_latency_ms=15.0,
            prompt_tokens=50,
            completion_tokens=0,
            success=False,
        )

    emitted = record_routing_feedback(
        router,
        outcome_from_routing_metadata(
            model_id="test-model",
            routing=exc_routing,
            request_id="req-400-ok",
            ttft_ms=None,
            total_latency_ms=15.0,
            prompt_tokens=50,
            completion_tokens=0,
            success=False,
            status_code=400,
            uncharged=False,
        ),
    )
    assert len(emitted) == 1
    assert (emitted[0].terminal, emitted[0].status_code, emitted[0].uncharged) == (True, 400, False)
    assert router._latency_profiles[endpoint_a].total_count(time.time()) == 0
