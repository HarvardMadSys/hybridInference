"""A request refused for its own content is no evidence about an endpoint's latency.

RouteWise turns every failed observation into an error sample in the endpoint's
latency profile, and the LP and the hedge planner read each one as a TTFT of
``RATE_LIMIT_ERROR_PENALTY_MS`` (60 s). Before the failure's status travelled
with the observation, a client-caused 4xx counted the same as an outage, so any
caller could steer RouteWise away from an endpoint -- toward costlier routes and
more hedging -- by sending it malformed requests.

The rule under test mirrors the breaker's client-error exemption
(``is_client_error_status``): 4xx other than 408, 429 and the rejected-credential
statuses are left out; 408, 429, 5xx and failures without a status still count.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from routing.endpoint_health import is_client_error_status
from routing.feedback import outcome_from_routing_metadata, record_routing_feedback
from routing.routers import RoutingObservation
from tests.fixtures.routewise import _make_router_with_two_api

_ENDPOINT = "test-model:api-a"
_ENDPOINT_FAULTS = [
    None,
    401,
    407,
    408,
    429,
    500,
]


def _failure(status_code: int | None, *, terminal: bool = True) -> RoutingObservation:
    return RoutingObservation(
        model_id="test-model",
        endpoint_id=_ENDPOINT,
        ttft_ms=None,
        total_latency_ms=5000.0,
        token_count=0,
        prompt_tokens=100,
        completion_tokens=0,
        success=False,
        terminal=terminal,
        strategy_metadata={"routewise": {"quota_committed": 0.0}},
        status_code=status_code,
    )


def _outcomes(router: Any) -> int:
    return router._latency_profiles[_ENDPOINT].total_count(time.time())


# ---------------------------------------------------------------------------
# The classification
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("status", _ENDPOINT_FAULTS)
def test_other_statuses_do_not(status):
    assert not is_client_error_status(status)


# ---------------------------------------------------------------------------
# Live observations
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("status", [None, 401, 429])
def test_an_endpoint_fault_is_still_a_penalty_sample(status):
    router, _a, _b = _make_router_with_two_api()

    router.record_observation(_failure(status))

    assert _outcomes(router) == 1
    assert router._latency_profiles[_ENDPOINT].sample_count(time.time()) == 0


@pytest.mark.unit
def test_malformed_requests_cannot_raise_an_endpoints_latency_estimate():
    """The attack in one test: a burst of 400s leaves the LP's estimate where it was."""
    router, _a, _b = _make_router_with_two_api()
    now = time.time()
    router._latency_profiles[_ENDPOINT].record(now, 200.0)
    before = router._mean_ttft_sec(_ENDPOINT, now)

    for _ in range(50):
        router.record_observation(_failure(400))

    assert router._mean_ttft_sec(_ENDPOINT, time.time()) == pytest.approx(before)


@pytest.mark.unit
def test_an_observation_without_the_field_still_counts():
    """A caller predating ``status_code`` (or a duck-typed one) keeps the old reading."""
    router, _a, _b = _make_router_with_two_api()
    obs = SimpleNamespace(
        model_id="test-model",
        endpoint_id=_ENDPOINT,
        ttft_ms=None,
        total_latency_ms=5000.0,
        token_count=0,
        prompt_tokens=100,
        completion_tokens=0,
        success=False,
        terminal=True,
        request_id=None,
        cached_tokens=None,
        strategy_metadata={},
    )

    router.record_observation(obs)

    assert _outcomes(router) == 1


# ---------------------------------------------------------------------------
# Startup replay from api_logs
# ---------------------------------------------------------------------------


def _row(status_code: int, *, failed_attempts: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    return {
        "timestamp": time.time(),
        "model_id": "test-model",
        "provider": "p",
        "endpoint_id": _ENDPOINT,
        "ttft_ms": None,
        "latency_ms": 100.0,
        "status_code": status_code,
        "error": "upstream refused" if status_code >= 400 else None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "failed_attempts": failed_attempts,
    }


@pytest.mark.unit
def test_replay_leaves_out_what_the_live_path_leaves_out():
    router, _a, _b = _make_router_with_two_api()
    attempt = {"endpoint_id": _ENDPOINT, "error_type": "ClientResponseError", "error": "x"}

    router.bootstrap_from_log_rows(
        [
            _row(400),
            _row(422),
            _row(500, failed_attempts=({**attempt, "status_code": 400},)),
        ],
        include_envelope=False,
    )

    # Only the 500 itself: the two client rows and the refused attempt are dropped.
    assert _outcomes(router) == 1


@pytest.mark.unit
def test_replay_keeps_endpoint_faults_and_older_records():
    router, _a, _b = _make_router_with_two_api()
    attempt = {"endpoint_id": _ENDPOINT, "error_type": "TimeoutError", "error": "slow"}

    router.bootstrap_from_log_rows(
        [
            _row(429),
            _row(503, failed_attempts=({**attempt, "status_code": 429},)),
            # Recorded before attempts carried a status: still counted, as before.
            _row(502, failed_attempts=({**attempt, "error": "older"},)),
        ],
        include_envelope=False,
    )

    assert _outcomes(router) == 5


# ---------------------------------------------------------------------------
# The status travels: attempt records, then observations
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.observations: list[RoutingObservation] = []

    def record_observation(self, obs: RoutingObservation) -> None:
        self.observations.append(obs)


def _record(routing: dict[str, Any], **kwargs: Any) -> list[RoutingObservation]:
    recorder = _Recorder()
    record_routing_feedback(
        recorder,
        outcome_from_routing_metadata(
            model_id="test-model",
            routing=routing,
            request_id="req-1",
            ttft_ms=None,
            total_latency_ms=10.0,
            prompt_tokens=0,
            completion_tokens=0,
            **kwargs,
        ),
    )
    return recorder.observations


@pytest.mark.unit
def test_a_success_carries_no_status():
    (observation,) = _record({"endpoint_id": "m:a"}, success=True, status_code=400)

    assert observation.success is True
    assert observation.status_code is None


@pytest.mark.unit
@pytest.mark.parametrize("raw", ["400", True, 99, 600])
def test_a_malformed_recorded_status_reads_as_none(raw):
    routing = {
        "endpoint_id": "m:c",
        "failed_attempts": [{"endpoint_id": "m:a", "error_type": "E", "status_code": raw}],
    }

    first, _terminal = _record(routing, success=False, status_code=None, uncharged=False)

    assert first.status_code is None
