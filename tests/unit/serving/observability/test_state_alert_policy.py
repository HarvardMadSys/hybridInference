"""The ``state_changes`` block of alerts.yaml reaches the two state alert sites.

Before ``state_alert_policy`` existed, both sites passed a literal
``cooldown_sec=300`` and never looked at ``enabled``, so a deployment could set
either knob and be paged exactly as if it had not. These tests pin the wiring:
a policy applied at startup is what the breaker and the health route use.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from routing.endpoint_health import _ALERT_TASKS, _CircuitBreaker, _CircuitState
from serving.observability.alert_config import (
    CircuitOpenStateChange,
    StateChange,
    StateChanges,
)
from serving.observability.state_alert_policy import (
    apply_state_change_policy,
    circuit_open_policy,
    db_disconnect_policy,
    reset_state_change_policy,
)


@pytest.fixture(autouse=True)
def _restore_policy():
    """Leave the module-level policy as found; it outlives any one test."""
    yield
    reset_state_change_policy()


def _trip_env(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.7")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()


async def _drain_alert_tasks():
    tasks = list(_ALERT_TASKS)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def test_defaults_match_the_config_models():
    reset_state_change_policy()
    assert circuit_open_policy() == CircuitOpenStateChange()
    assert db_disconnect_policy() == StateChange()


async def test_circuit_disabled_never_pages(monkeypatch):
    _trip_env(monkeypatch)
    apply_state_change_policy(StateChanges(circuit_open=CircuitOpenStateChange(enabled=False)))
    cb = _CircuitBreaker(provider="zai:api.z.ai:443")

    with patch("routing.endpoint_health.alert_on_transition", new=AsyncMock()) as mock_alert:
        cb.on_failure(reason="chat_exception", detail="boom")
        cb.on_failure(reason="chat_exception", detail="boom")
        assert cb.state == _CircuitState.OPEN
        await _drain_alert_tasks()
        fired = [call for call in mock_alert.await_args_list if call.kwargs.get("breached") is True]
        assert fired == []
