"""Concurrency, credential and client-error alerts are held for the daily report, not paged.

Classification by key and upstream error, the policy switch, and the hold on the
real alert path: a held firing posts nothing, is recorded in alert history with
its category, and its incident closes without a "Recovered" card. Every webhook
post is replaced by a synthetic sender; the errors are shaped like the ones
upstreams answer with.
"""

from __future__ import annotations

import datetime as dt

import pytest
from pydantic import ValidationError

from serving.config.settings import get_settings
from serving.observability import alerts
from serving.observability.alert_config import alert_config_from_data
from serving.observability.alert_history import hooks
from serving.observability.alert_history.capture import BackendCapture, BackendIdentity
from serving.observability.alerts import (
    AlertSeverity,
    alert_on_transition,
    reset_dedupe_state,
    reset_transition_state,
)
from serving.observability.report_only import (
    apply_report_only_policy,
    category_of,
    held_category,
    needs_context,
)

SLACK = "https://hooks.slack.com/services/TSYN/BSYN/synthetic-webhook-secret"

CONCURRENCY_ERROR = (
    '{"error":{"code":"concurrency_limit_exceeded","message":"Too many concurrent requests '
    'still sending their bodies (limit: 4)","limit":4,"role":"admin"}}'
)
BALANCE_ERROR = (
    '{"error":{"code":"1113","message":"Insufficient balance or no resource package. '
    'Please recharge."}}'
)
EXPIRED_KEY_ERROR = '{"error":{"type":"unknown","message":"Invalid or expired API key","code":401}}'
BAD_GATEWAY_ERROR = "<!DOCTYPE html> <html> <head> <title> | 502: Bad gateway</title>"


def _circuit(error: str | None) -> dict[str, str]:
    context = {
        "provider": "glm-5.3-flash:zai-api",
        "consecutive_failures": "9",
        "trip_cause": "consecutive_failures 9 >= 8",
        "reason": "stream_exception",
    }
    if error is not None:
        context["upstream_error"] = error
    return context


# -- classification -------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "context", "expected"),
    [
        ("upstream_auth:qwen3.6-35b:staging-api", None, "credential"),
        ("key_pool_exhaustion_burst:glm-4.6:zai-api", None, "credential"),
        ("client_error_burst", None, "client_error"),
        ("client_error_burst", {"top_status_codes": "400 x12"}, "client_error"),
        ("circuit_open:standard:staging-api", _circuit(CONCURRENCY_ERROR), "concurrency"),
        ("circuit_open:glm-5.3-flash:zai-api", _circuit(BALANCE_ERROR), "credential"),
        ("circuit_open:qwen3.6-35b:staging-api", _circuit(EXPIRED_KEY_ERROR), "credential"),
        (
            "circuit_open:deepseek-v4-flash:local-8003",
            _circuit("Missing or invalid API key"),
            "credential",
        ),
        (
            "circuit_open:openai:api",
            _circuit('{"error":{"code":"insufficient_quota"}}'),
            "credential",
        ),
        ("circuit_open:standard:staging-api", _circuit(BAD_GATEWAY_ERROR), None),
        ("circuit_open:standard:staging-api", _circuit(None), None),
        ("circuit_open:standard:staging-api", None, None),
        ("fivexx_rate", {"upstream_error": CONCURRENCY_ERROR}, None),
        ("failed_request_rate_db", {"status_codes": "401, 503"}, None),
    ],
)
def test_category_of(key, context, expected) -> None:
    assert category_of(key, context) == expected


def test_a_rate_limit_or_a_plan_window_is_not_a_credential_or_concurrency_alert() -> None:
    for error in (
        '{"error":{"message":"Rate limit reached for requests per minute"}}',
        "You have reached your 5-hour usage limit; it resets at 14:00 UTC",
        "consecutive failures",
    ):
        assert category_of("circuit_open:x:api", _circuit(error)) is None


def test_nothing_is_held_until_the_policy_is_applied() -> None:
    assert held_category("upstream_auth:x:api") is None
    assert not needs_context("circuit_open:x:api")


def test_only_the_configured_categories_are_held() -> None:
    apply_report_only_policy(enabled=True, categories=["concurrency"])
    assert held_category("circuit_open:x:api", _circuit(CONCURRENCY_ERROR)) == "concurrency"
    assert held_category("upstream_auth:x:api") is None
    assert needs_context("circuit_open:x:api")
    assert not needs_context("upstream_auth:x:api")


def test_a_report_that_is_off_holds_nothing() -> None:
    apply_report_only_policy(enabled=False, categories=["concurrency", "credential"])
    assert held_category("upstream_auth:x:api") is None


def test_the_daily_report_section_defaults_and_validation() -> None:
    section = alert_config_from_data({}).daily_report
    assert section.enabled is True
    assert section.hour_utc == 13
    assert section.report_only == ["client_error", "concurrency", "credential"]
    custom = alert_config_from_data({"daily_report": {"hour_utc": 0, "report_only": []}})
    assert custom.daily_report.report_only == []
    with pytest.raises(ValidationError):
        alert_config_from_data({"daily_report": {"report_only": ["latency"]}})
    with pytest.raises(ValidationError):
        alert_config_from_data({"daily_report": {"hour_utc": 24}})


# -- the hold on the alert path -----------------------------------------------------


class _Posts:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def __call__(self, url: str, message: str, *, dedupe_key: str = "") -> bool:
        self.messages.append(message)
        return True


@pytest.fixture
def channel(monkeypatch):
    for name in ("SLACK_ALERTS_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "WECOM_ALERTS_WEBHOOK_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", SLACK)
    get_settings.cache_clear()
    reset_dedupe_state()
    reset_transition_state()
    records: list = []
    identity = BackendIdentity(
        source_namespace="test-deployment",
        deployment_id="test-deployment",
        target_environment="test",
        source_instance_id="be_test_instance",
        process_id="test-host:1",
        started_at=dt.datetime(2026, 11, 29, tzinfo=dt.UTC),
    )
    capture = BackendCapture(identity, lambda r: records.append(r) or True, fence_secret="f" * 32)
    posts = _Posts()
    monkeypatch.setattr(alerts, "_post_to_slack", posts)
    hooks.install(capture)
    apply_report_only_policy(enabled=True, categories=["client_error", "concurrency", "credential"])
    try:
        yield capture, records, posts
    finally:
        hooks.install(None)
        reset_dedupe_state()
        reset_transition_state()
        get_settings.cache_clear()


def _skip_cooldown(key: str) -> None:
    """Let the next firing on ``key`` past its cooldown, as a trip after it would be."""
    alerts._LAST_FIRED.pop(key, None)


async def _circuit_page(key: str, context: dict[str, str] | None, *, breached: bool = True):
    return await alert_on_transition(
        key=key,
        breached=breached,
        severity=AlertSeverity.ERROR,
        title="Provider circuit opened",
        context=lambda: dict(context or {}),
        cooldown_sec=300,
        kind="state",
    )


def _decisions(records, reason: str) -> list:
    return [
        r
        for r in records
        if r.kind in ("notification_decision", "suppression_summary")
        and r.decision_reason == reason
    ]


async def test_a_balance_trip_is_recorded_not_posted_and_closes_silently(channel) -> None:
    capture, records, posts = channel
    key = "circuit_open:glm-5.3-flash:zai-api"
    assert await _circuit_page(key, _circuit(BALANCE_ERROR)) is False
    assert await _circuit_page(key, _circuit(BALANCE_ERROR)) is False
    assert posts.messages == []
    capture.flush_buckets(force=True)
    held = _decisions(records, "report_only_credential")
    assert sum(r.count or 1 for r in held) == 2
    assert {r.alert_type for r in held} == {"circuit_open"}
    assert {r.endpoint_id for r in held} == {"glm-5.3-flash:zai-api"}
    await _circuit_page(key, None, breached=False)
    assert posts.messages == []


async def test_a_concurrency_trip_is_held_under_its_own_category(channel) -> None:
    _capture, records, posts = channel
    await _circuit_page("circuit_open:standard:staging-api", _circuit(CONCURRENCY_ERROR))
    assert posts.messages == []
    assert len(_decisions(records, "report_only_concurrency")) == 1


async def test_an_upstream_auth_page_is_held(channel) -> None:
    _, records, posts = channel
    sent = await alert_on_transition(
        key="upstream_auth:qwen3.6-35b:staging-api",
        breached=True,
        severity=AlertSeverity.ERROR,
        title="Upstream rejected gateway credential",
        context=lambda: {"endpoint_id": "qwen3.6-35b:staging-api", "status": 401},
        cooldown_sec=300,
        kind="state",
    )
    assert sent is False
    assert posts.messages == []
    assert len(_decisions(records, "report_only_credential")) == 1


async def _client_error_burst(*, breached: bool = True):
    return await alert_on_transition(
        key="client_error_burst",
        breached=breached,
        severity=AlertSeverity.WARN,
        title="Client-error burst relayed from upstream",
        context=lambda: {"count": 21, "window_sec": 60, "top_status_codes": "400 x21"},
        cooldown_sec=300,
    )


async def test_a_client_error_burst_is_held_and_closes_silently(channel) -> None:
    _, records, posts = channel
    assert await _client_error_burst() is False
    await _client_error_burst(breached=False)
    assert posts.messages == []
    assert len(_decisions(records, "report_only_client_error")) == 1


async def test_a_client_error_burst_pages_when_left_out_of_the_policy(channel) -> None:
    _, _, posts = channel
    apply_report_only_policy(enabled=True, categories=["concurrency", "credential"])
    assert await _client_error_burst() is True
    assert len(posts.messages) == 1


async def test_any_other_trip_still_pages_and_recovers(channel) -> None:
    _, _, posts = channel
    key = "circuit_open:standard:staging-api"
    assert await _circuit_page(key, _circuit(BAD_GATEWAY_ERROR)) is True
    await _circuit_page(key, None, breached=False)
    assert len(posts.messages) == 2
    assert "Recovered" in posts.messages[1]


async def test_an_incident_paged_before_it_was_held_still_gets_its_recovery(channel) -> None:
    _, _, posts = channel
    key = "circuit_open:glm-5.3-flash:zai-api"
    assert await _circuit_page(key, _circuit(BAD_GATEWAY_ERROR)) is True
    _skip_cooldown(key)
    assert await _circuit_page(key, _circuit(BALANCE_ERROR)) is False
    await _circuit_page(key, None, breached=False)
    assert len(posts.messages) == 2
    assert "Recovered" in posts.messages[1]


async def test_without_alert_history_nothing_is_held(channel) -> None:
    _, _, posts = channel
    hooks.install(None)
    assert await _circuit_page("circuit_open:x:zai-api", _circuit(BALANCE_ERROR)) is True
    assert len(posts.messages) == 1


async def test_a_category_left_out_of_the_policy_pages(channel) -> None:
    _, _, posts = channel
    apply_report_only_policy(enabled=True, categories=["concurrency"])
    assert await _circuit_page("circuit_open:x:zai-api", _circuit(BALANCE_ERROR)) is True
    assert len(posts.messages) == 1
