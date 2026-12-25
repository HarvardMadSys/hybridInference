"""Test that circuit-breaker CLOSED→OPEN transition fires a Slack alert."""

import asyncio
import gc
import logging
from unittest.mock import AsyncMock, patch

import pytest

from routing.endpoint_health import (
    _MAX_TRACKED_CALLERS,
    EndpointHealthRegistry,
    _caller_str,
    _CircuitBreaker,
    _CircuitState,
)
from serving.observability.alerts import AlertSeverity, _format_message, reset_transition_state
from tests.fixtures.routing_observability import RecordingHealthAlertSink


@pytest.fixture(autouse=True)
def _clean_transition_state():
    """The breach tracker is shared, so an open circuit would leak between tests."""
    reset_transition_state()
    yield
    reset_transition_state()


async def test_default_settings_keep_circuit_closed_until_third_failure(monkeypatch):
    monkeypatch.delenv("CIRCUIT_FAILURE_THRESHOLD", raising=False)
    monkeypatch.delenv("CIRCUIT_COOLDOWN_SECONDS", raising=False)
    monkeypatch.delenv("CIRCUIT_MIN_AVAILABILITY", raising=False)
    monkeypatch.delenv("ROUTER_HEALTH_EWMA_ALPHA", raising=False)

    registry = EndpointHealthRegistry()
    endpoint_id = "openai"

    with patch("serving.observability.alerts.alert_slack", new=AsyncMock()):
        registry.record_failure(endpoint_id, reason="upstream_500")
        registry.record_failure(endpoint_id, reason="upstream_500")
        assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.CLOSED

        registry.record_failure(endpoint_id, reason="upstream_500")
        assert registry.snapshot()[endpoint_id]["circuit_state"] == _CircuitState.OPEN
        await asyncio.sleep(0)


async def test_circuit_open_logs_once_per_transition(monkeypatch, caplog):
    """A circuit that is already OPEN does not re-emit the log on each failure."""
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.7")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cb = _CircuitBreaker(provider="openai")

    with (
        patch("serving.observability.alerts.alert_slack", new=AsyncMock()),
        caplog.at_level(logging.WARNING, logger="routing.routers"),
    ):
        cb.on_failure(reason="upstream_500")
        cb.on_failure(reason="upstream_500")  # CLOSED → OPEN
        cb.on_failure(reason="upstream_500")  # OPEN → OPEN (no new log)

    opens = [r for r in caplog.records if r.getMessage() == "circuit_open"]
    assert len(opens) == 1


async def test_circuit_open_alert_survives_breaker_gc(monkeypatch):
    """The alert task must complete even if the breaker is GC'd immediately.

    Regression guard for the previous ``self._alert_task = ...`` pattern,
    which only kept the task alive for the breaker's lifetime; if the breaker
    was dropped before the task was scheduled, asyncio's weak-ref bookkeeping
    could let the GC cancel the alert mid-flight. The new implementation adds
    the task to a module-level ``_ALERT_TASKS`` set with ``add_done_callback``
    so it stays alive independently.
    """
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.7")

    sink = RecordingHealthAlertSink()
    cb = _CircuitBreaker(provider="openai", alert_sink=sink)
    cb.on_failure(reason="upstream_500")
    cb.on_failure(reason="upstream_500")
    assert cb.state == _CircuitState.OPEN
    # Drop all local references to the breaker and force collection.
    del cb
    gc.collect()
    # Yield to the loop so the scheduled alert task runs to completion.
    await asyncio.sleep(0.1)
    assert len(sink.firing_transitions()) == 1


# ---------------------------------------------------------------------------
# Affected-caller reporting
# ---------------------------------------------------------------------------


def test_caller_str_prefers_name_and_pins_id():
    """``req_ctx.caller_label`` formats identity and ``_caller_str`` normalizes labels."""
    from serving.utils import context as req_ctx

    with req_ctx.push(user_id="01ABC", user_name="alice"):
        assert req_ctx.caller_label() == "alice (01ABC)"
        assert _caller_str(req_ctx.caller_label()) == "alice (01ABC)"
    with req_ctx.push(user_id="01ABC"):
        assert req_ctx.caller_label() == "01ABC"
        assert _caller_str(req_ctx.caller_label()) == "01ABC"
    with req_ctx.push(user_name="alice"):
        assert req_ctx.caller_label() == "alice"
        assert _caller_str(req_ctx.caller_label()) == "alice"
    # No identity in context (e.g. background task) → nobody to name.
    assert req_ctx.caller_label() is None
    assert _caller_str(None) is None


def test_caller_str_collapses_whitespace_in_display_name():
    """A newline-laden display name can't forge extra alert lines."""
    from serving.utils import context as req_ctx

    with req_ctx.push(user_id="01ABC", user_name="ev il\nname\t!"):
        rendered = req_ctx.caller_label()
    assert rendered == "ev il name ! (01ABC)"
    assert "\n" not in rendered
    assert _caller_str("ev il\nname\t! (01ABC)") == "ev il name ! (01ABC)"


def test_affected_callers_are_escaped_in_the_rendered_alert():
    """A display name with Slack mrkdwn control chars is escaped, not injected.

    Asserted on the rendered message rather than on
    ``_format_affected_callers``, because that is where the escaping now
    happens: ``alerts._format_message`` escapes every context value it renders,
    so no rule can forget to. Escaping here as well would double-encode the
    ``&`` that escaping produces.
    """
    from serving.observability.alerts import AlertSeverity, _format_message

    cb = _CircuitBreaker(
        provider="openai", failure_threshold=999, cooldown_seconds=30, min_availability=0.0
    )
    cb.on_failure(reason="err", caller="<!channel> (01)")
    rendered = cb._format_affected_callers()
    assert rendered == "<!channel> (01) x1"

    message = _format_message(
        AlertSeverity.ERROR, "Provider circuit opened", {"affected_callers": rendered}
    )
    assert "&lt;!channel&gt; (01) x1" in message
    assert "<!channel>" not in message


def test_affected_user_tracking_caps_distinct_users():
    """The distinct-user set is bounded, but the rest overflow into '+N more'."""
    cb = _CircuitBreaker(
        provider="openai",
        failure_threshold=100_000,
        cooldown_seconds=30,
        min_availability=0.0,
    )
    for i in range(_MAX_TRACKED_CALLERS + 25):
        cb.on_failure(reason="err", caller=f"user-{i}")
    # Never tracks more than the cap distinct users.
    assert len(cb._affected_callers) == _MAX_TRACKED_CALLERS
    rendered = cb._format_affected_callers()
    assert "+" in rendered and "more" in rendered


async def test_upstream_fault_trip_does_not_label_its_victims_as_offenders(monkeypatch):
    """An endpoint dropping SSE streams must not page with its users as culprits.

    The production page this pins: a staging endpoint dropped streams mid-response,
    the breaker tripped on ``stream_exception``, and the card named eleven users
    under "Offending Users" — every one of them a casualty of a broken endpoint.
    The Slack label is the context key title-cased (``alerts._format_message``
    builds it as ``k.replace("_", " ").title()``; there is no label table), so the
    key *is* the label and this asserts on the rendered card, not just the dict.
    """
    monkeypatch.setenv("CIRCUIT_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("CIRCUIT_MIN_AVAILABILITY", "0.7")

    sink = RecordingHealthAlertSink()
    cb = _CircuitBreaker(provider="staging:api.staging.internal:443", alert_sink=sink)

    # A dropped stream carries no usage marker, so nothing here is
    # attributable to what either caller sent.
    cb.on_failure(reason="stream_exception", detail="peer closed connection", caller="alice")
    cb.on_failure(reason="stream_exception", detail="peer closed connection", caller="bob")
    assert cb.state == _CircuitState.OPEN
    await asyncio.sleep(0)
    assert len(sink.firing_transitions()) == 1
    context = sink.firing_transitions()[0]["context"]

    # The blast radius is still reported — who was hit, and how often, is what
    # sizes the incident and is never dropped.
    assert context["affected_callers"] == "alice x1, bob x1"

    rendered = _format_message(AlertSeverity.ERROR, "Provider circuit opened", context)
    assert "• *Affected Callers:* alice x1, bob x1" in rendered
    assert "offending" not in rendered.lower()
