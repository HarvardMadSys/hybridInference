"""Unit contracts for the composed endpoint health registry."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from routing.endpoint_health import EndpointHealthRegistry, _CircuitState
from routing.routers import FixedRouter
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.adapters.key_pool import KeyPoolEmpty, KeyPoolExhausted
from serving.exceptions import UpstreamRequestTimedOut


async def test_circuit_state_is_a_pure_read(monkeypatch):
    """Asking about a route no request used registers nothing and moves nothing."""
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "1")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "0")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.0")
    endpoint_id = "openai:api.example.com:443"
    registry = EndpointHealthRegistry()

    assert registry.circuit_state(endpoint_id) is None
    assert registry.snapshot() == {}

    registry.ensure(endpoint_id)
    assert registry.circuit_state(endpoint_id) == _CircuitState.CLOSED

    with patch("serving.observability.alerts.alert_slack", new=AsyncMock()):
        registry.record_failure(endpoint_id, reason="upstream_502")
        # The cooldown is over, yet reading leaves the move to half-open to the
        # next dispatch.
        assert registry.circuit_state(endpoint_id) == _CircuitState.OPEN
        assert registry.circuit_state(endpoint_id) == _CircuitState.OPEN
        assert registry.begin_dispatch(endpoint_id) is not None
        assert registry.circuit_state(endpoint_id) == _CircuitState.HALF_OPEN
        await asyncio.sleep(0)


def test_router_registry_defaults_are_isolated_and_explicit_injection_is_honored():
    fixed = FixedRouter()
    routewise = RouteWiseRouter(config=RouteWiseConfig())

    fixed._on_success("openai:api.example.com:443")

    assert fixed._health_registry is not routewise._health_registry
    assert routewise.get_provider_status() == {}

    injected = EndpointHealthRegistry()
    assert FixedRouter(health_registry=injected)._health_registry is injected
    assert (
        RouteWiseRouter(config=RouteWiseConfig(), health_registry=injected)._health_registry
        is injected
    )


async def test_registry_instances_are_isolated(monkeypatch):
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "1")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.0")
    endpoint_id = "openai:api.example.com:443"
    first = EndpointHealthRegistry()
    second = EndpointHealthRegistry()

    second.record_success(endpoint_id)
    with patch("serving.observability.alerts.alert_slack", new=AsyncMock()):
        first.record_failure(endpoint_id, reason="upstream_502")
        await asyncio.sleep(0)

    assert first.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.OPEN
    assert first.allow_request(endpoint_id) is False
    assert second.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.CLOSED
    assert second.allow_request(endpoint_id) is True


class _StatusError(Exception):
    """Adapter exception carrying an upstream HTTP status (aiohttp uses .status)."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


async def test_key_pool_exhaustion_does_not_trip_the_breaker(monkeypatch, caplog):
    # Issue #1440: "no usable API key" is raised by KeyPool.acquire before
    # anything is sent, so it is a local precondition refusal, not evidence
    # against the endpoint. Counting it let one muted key pool open the circuit
    # on every route sharing the provider's keys (AllCircuitsOpenError mid-stream).
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "0")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.0")
    endpoint_id = "glm-5.3-flash:zai-api"
    registry = EndpointHealthRegistry()
    registry.ensure(endpoint_id)

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        for _ in range(3):
            registry.record_failure(
                endpoint_id,
                reason="stream_exception",
                detail="No usable API key for provider zai (role=pro, 2 configured)",
                exc=KeyPoolExhausted("No usable API key for provider zai"),
            )

    snapshot = registry.snapshot()[endpoint_id]
    assert snapshot["circuit_state"] == _CircuitState.CLOSED
    assert snapshot["availability"] == 1.0
    assert registry.allow_request(endpoint_id) is True
    assert [r for r in caplog.records if r.getMessage() == "key_pool_exhausted_skip_breaker"]


async def test_a_pool_with_no_key_left_keeps_the_circuit_closed_under_its_own_label(
    monkeypatch, caplog
):
    # A route whose provider has no key left refuses before anything is sent:
    # no evidence about the endpoint. Charged, it would open the circuit and
    # hold the route out for a cooldown after a key is added. Its own label
    # (with the operator text in ``detail``) tells a missing key from muted ones.
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.0")
    endpoint_id = "glm-4.6:zai-api"
    registry = EndpointHealthRegistry()
    registry.ensure(endpoint_id)

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        for _ in range(3):
            registry.record_failure(
                endpoint_id, reason="chat_exception", exc=KeyPoolEmpty.for_provider("zai")
            )

    snapshot = registry.snapshot()[endpoint_id]
    assert snapshot["circuit_state"] == _CircuitState.CLOSED
    assert snapshot["availability"] == 1.0
    assert registry.allow_request(endpoint_id) is True
    labelled = [r for r in caplog.records if r.getMessage() == "key_pool_empty_skip_breaker"]
    assert len(labelled) == 3
    assert labelled[0].endpoint_id == endpoint_id
    assert "No API key is left for this route (provider 'zai')" in labelled[0].detail
    assert not [r for r in caplog.records if r.getMessage() == "key_pool_exhausted_skip_breaker"]


async def test_key_pool_exhaustion_does_not_mask_a_real_outage(monkeypatch):
    # The exemption must not swallow a genuine upstream fault: real failures
    # (here 429s, which are counted) still trip the breaker even when the
    # exhaustion echo interleaves with them.
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.0")
    endpoint_id = "glm-4.6:zai-api"
    registry = EndpointHealthRegistry()
    registry.ensure(endpoint_id)

    with patch("serving.observability.alerts.alert_slack", new=AsyncMock()):
        registry.record_failure(endpoint_id, reason="upstream_429", exc=_StatusError(429))
        registry.record_failure(
            endpoint_id,
            reason="stream_exception",
            exc=KeyPoolExhausted("No usable API key for provider zai"),
        )
        assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.CLOSED

        registry.record_failure(endpoint_id, reason="upstream_429", exc=_StatusError(429))
        await asyncio.sleep(0)

    assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.OPEN
    assert registry.allow_request(endpoint_id) is False


# ``ClientResponseError.__str__`` reads ``request_info.real_url``.
_REQUEST_INFO = SimpleNamespace(real_url="http://upstream/v1/chat/completions")


async def test_a_proxy_upstream_timeout_does_not_trip_the_breaker(monkeypatch, caplog):
    # The on-demand proxy answers 504 ``upstream_timeout`` when one request
    # outruns its per-request timeout while the backend keeps serving the rest.
    # Counting those let one caller's long generations open the circuit for
    # every caller of the model.
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.6")
    endpoint_id = "llama-3.1-8b:local-8010"
    registry = EndpointHealthRegistry()
    registry.ensure(endpoint_id)

    with caplog.at_level(logging.INFO, logger="routing.routers"):
        for _ in range(3):
            registry.record_failure(
                endpoint_id,
                reason="chat_exception",
                exc=UpstreamRequestTimedOut(
                    request_info=_REQUEST_INFO, history=(), status=504, message="timeout"
                ),
            )

    snapshot = registry.snapshot()[endpoint_id]
    assert snapshot["circuit_state"] == _CircuitState.CLOSED
    assert snapshot["availability"] == 1.0
    assert registry.allow_request(endpoint_id) is True
    assert [r for r in caplog.records if r.getMessage() == "upstream_timeout_skip_breaker"]


def test_applied_health_settings_skip_invalid_env_only_for_overridden_fields(monkeypatch):
    """Applied DB overrides take precedence per field without parsing shadowed invalid env vars."""
    from routing.endpoint_health import EndpointHealthSettings, apply_endpoint_health_settings

    monkeypatch.setenv("ROUTER_HEALTH_EWMA_ALPHA", "bad-float")
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "bad-int")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "18.5")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "bad-float")
    monkeypatch.setenv("CIRCUIT_CALLER_WINDOW_SECONDS", "bad-float")

    try:
        apply_endpoint_health_settings(
            EndpointHealthSettings(
                ewma_alpha=0.3,
                failure_threshold=7,
                cooldown_seconds=None,
                min_availability=0.8,
                caller_window_seconds=45.0,
            )
        )
        registry = EndpointHealthRegistry()
        registry.ensure("ep")
        assert registry._health["ep"].alpha == 0.3
        breaker = registry._circuits["ep"]
        assert breaker.failure_threshold == 7
        assert breaker.cooldown_seconds == 18.5
        assert breaker.min_availability == 0.8
        assert breaker.caller_window_seconds == 45.0
    finally:
        apply_endpoint_health_settings(None)
