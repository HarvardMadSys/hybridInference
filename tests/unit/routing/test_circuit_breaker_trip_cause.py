"""The circuit-open page must say which threshold opened the circuit.

The breaker trips on either a failure streak or the availability floor, and the
floor fires independently of the streak. A page from a floor trip therefore read
"Consecutive Failures: 1" beside an availability figure, which looks like a
breaker that opens on a single error -- the opposite of what happened, and it
sends the operator after one request instead of an endpoint that has been
failing a third of its traffic.
"""

from __future__ import annotations

import asyncio

import pytest

from routing.endpoint_health import _CircuitBreaker, _CircuitState
from tests.fixtures.routing_observability import RecordingHealthAlertSink


@pytest.fixture(autouse=True)
def _thresholds(monkeypatch):
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "3")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.7")


async def _context_of_one_page(failures) -> dict:
    """Drive ``failures`` into a fresh breaker and return the page's context."""
    sink = RecordingHealthAlertSink()
    breaker = _CircuitBreaker(provider="glm-5.2:staging-api", alert_sink=sink)
    for kwargs in failures:
        breaker.on_failure(**kwargs)
    assert breaker.state == _CircuitState.OPEN
    await asyncio.sleep(0)
    assert len(sink.firing_transitions()) == 1
    return sink.firing_transitions()[0]["context"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_both_conditions_are_reported_together():
    """When the streak completes on the same failure that crosses the floor.

    Availability holds up while the streak builds -- otherwise the floor would
    have tripped on the first failure -- and sags on the third.
    """
    context = await _context_of_one_page(
        [
            {"reason": "upstream_500", "availability": 0.95},
            {"reason": "upstream_500", "availability": 0.85},
            {"reason": "upstream_500", "availability": 0.62},
        ]
    )

    assert context["trip_cause"] == "consecutive_failures 3 >= 3 and availability 0.62 < 0.70"


@pytest.mark.unit
def test_healthy_availability_does_not_trip_before_the_streak():
    breaker = _CircuitBreaker(provider="glm-5.2:staging-api")

    breaker.on_failure(reason="stream_exception", availability=0.95)
    breaker.on_failure(reason="stream_exception", availability=0.95)

    assert breaker.state == _CircuitState.CLOSED
