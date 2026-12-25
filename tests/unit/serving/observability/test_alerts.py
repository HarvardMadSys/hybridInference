"""Tests for serving.observability.alerts.alert_slack."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from serving.observability.alerts import (
    _LAST_FIRED,
    _PENDING_RESOLUTION_MAX_AGE_SEC,
    _PENDING_RESOLUTION_MAX_ATTEMPTS,
    _PENDING_RESOLUTIONS,
    _REQUEST_ID_MAX_LEN,
    _RESOLUTION_CONTEXT,
    _RESOLUTION_DETAIL,
    _STATE_TRANSITIONS,
    _TRANSITIONS,
    AlertSeverity,
    WeComSink,
    _base_url,
    _detect_environment,
    _fit_wecom_card,
    _format_message,
    _post_to_slack,
    _post_to_wecom,
    _truncate_utf8,
    alert_on_transition,
    alert_slack,
    reset_dedupe_state,
    reset_transition_state,
    sweep_stale_breaches,
)
from serving.utils import context as req_ctx
from serving.utils.secret_urls import url_fingerprint, url_redaction


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    # Never inherit a webhook from the developer's shell: a Slack-only test
    # would otherwise fan out to a real WeCom endpoint.
    for variable in (
        "SLACK_ALERTS_WEBHOOK_URL",
        "SLACK_WEBHOOK_URL",
        "WECOM_ALERTS_WEBHOOK_URL",
    ):
        monkeypatch.delenv(variable, raising=False)
    reset_dedupe_state()
    yield
    reset_dedupe_state()


async def test_alert_slack_posts_when_webhook_set(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
    with patch(
        "serving.observability.alerts._post_to_slack",
        new=AsyncMock(return_value=True),
    ) as mock_post:
        await alert_slack(AlertSeverity.ERROR, "test title", {"foo": "bar"})
        mock_post.assert_awaited_once()
        args, _ = mock_post.call_args
        url, message = args
        assert url == "https://hooks.slack.com/x"
        assert "test title" in message
        assert "Foo" in message and "bar" in message


async def test_alert_slack_dedupes_within_cooldown(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
    with patch(
        "serving.observability.alerts._post_to_slack",
        new=AsyncMock(return_value=True),
    ) as mock_post:
        await alert_slack(AlertSeverity.WARN, "t", {}, dedupe_key="K", cooldown_sec=60)
        await alert_slack(AlertSeverity.WARN, "t", {}, dedupe_key="K", cooldown_sec=60)
    assert mock_post.await_count == 1


def test_unconfigured_default_base_url_is_not_rendered(monkeypatch):
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.delenv("base_url", raising=False)

    url, explicit = _base_url()
    assert (url, explicit) == ("", False)

    message = _format_message(AlertSeverity.ERROR, "Boom", {})
    assert "• *Base URL:* https://gateway.example.com" not in message


def test_explicit_base_url_is_rendered(monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://staging.example.com")

    url, explicit = _base_url()
    assert (url, explicit) == ("https://staging.example.com", True)

    message = _format_message(AlertSeverity.ERROR, "Boom", {})
    assert "• *Base URL:* https://staging.example.com" in message


@pytest.mark.parametrize(
    "env_overrides, base_url, explicit, expected",
    [
        # Explicit DEPLOYMENT_ENV/ENVIRONMENT overrides always win (and are stripped).
        ({"DEPLOYMENT_ENV": "qa"}, "https://gateway.example.com", True, "qa"),
        ({"ENVIRONMENT": "  canary\n"}, "https://staging.example.com", True, "canary"),
        # Host-based inference (urlparse, so path segments don't misclassify).
        ({}, "https://staging.example.com", True, "staging"),
        ({}, "https://gateway.example.com", True, "production"),
        ({}, "http://localhost:8000", True, "local"),
        ({}, "http://127.0.0.1:8080/staging", True, "local"),
        # No configured base URL => treat as local, not prod.
        ({}, "https://gateway.example.com", False, "local"),
        ({}, "", True, "local"),
        # Malformed URL (unclosed IPv6 literal) must not raise.
        ({}, "http://[::1", True, "unknown"),
    ],
)
def test_detect_environment(monkeypatch, env_overrides, base_url, explicit, expected):
    monkeypatch.delenv("DEPLOYMENT_ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)
    assert _detect_environment(base_url, explicit=explicit) == expected


class TestResolutionIsNeverSuppressed:
    """A dropped resolution leaves its control-plane incident open forever.

    Both suppressions in ``alert_slack`` exist to stop a breach from repeating.
    Applying them to a resolution instead holds principal quota until it is
    exhausted, at which point real outages start being suppressed — the exact
    failure the recovery work exists to prevent.
    """

    @pytest.mark.asyncio
    async def test_cooldown_does_not_swallow_the_resolution_it_follows(self, monkeypatch):
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        with patch("serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)):
            assert await alert_slack(
                AlertSeverity.ERROR, "5xx rate exceeded", {}, dedupe_key="k", cooldown_sec=300
            )
            # A repeat of the breach is correctly suppressed …
            assert not await alert_slack(
                AlertSeverity.ERROR, "5xx rate exceeded", {}, dedupe_key="k", cooldown_sec=300
            )
            # … but the resolution inside the same window must still go out.
            assert await alert_slack(
                AlertSeverity.INFO,
                "5xx rate recovered",
                {},
                dedupe_key="k",
                cooldown_sec=300,
                status="resolved",
            )

    @pytest.mark.asyncio
    async def test_snooze_silences_breaches_but_still_closes_incidents(self, monkeypatch):
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        with (
            patch(
                "serving.observability.alert_snooze.is_snoozed",
                new=AsyncMock(return_value=True),
            ),
            patch("serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)),
        ):
            assert not await alert_slack(
                AlertSeverity.ERROR, "5xx rate exceeded", {}, dedupe_key="k"
            )
            # Silencing alerts means "stop telling me it is broken", not
            # "leave the incident open once it is fixed".
            assert await alert_slack(
                AlertSeverity.INFO,
                "5xx rate recovered",
                {},
                dedupe_key="k",
                status="resolved",
            )


@pytest.mark.parametrize("alert_type", ["admin_new_address", "admin_dangerous_action"])
async def test_snooze_does_not_hold_the_administrator_activity_cards(monkeypatch, alert_type):
    """They report what administrator credentials do; any of those may snooze."""
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
    with (
        patch(
            "serving.observability.alert_snooze.is_snoozed",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
        ) as post,
    ):
        assert not await alert_slack(AlertSeverity.ERROR, "5xx rate exceeded", {}, dedupe_key="k")
        post.assert_not_awaited()
        assert await alert_slack(
            AlertSeverity.WARN,
            "Dangerous administrator actions",
            {"1": "ADMIN_TOKEN snoozed all alerts"},
            dedupe_key=f"{alert_type}:2026-11-02T11:06:00+00:00",
            cooldown_sec=0,
        )
    post.assert_awaited_once()
    assert "ADMIN_TOKEN snoozed all alerts" in post.await_args.args[1]


class TestStateAlertsResolveOnTheirOnlyEdge:
    """A circuit or store reports one healthy edge, so it must resolve on it."""

    async def test_a_state_alert_is_never_swept(self, monkeypatch):
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=True),
        ) as mock_post:
            await alert_on_transition(
                key="circuit_open:zhipu",
                breached=True,
                severity=AlertSeverity.ERROR,
                title="Provider circuit opened",
                context=dict,
                cooldown_sec=0,
                kind="state",
            )
            mock_post.reset_mock()
            await sweep_stale_breaches()

        # Silence is not recovery: sweeping would report the outage as over.
        mock_post.assert_not_awaited()


class TestResolutionWaitsForAnInFlightFiring:
    async def test_a_recovery_during_the_firing_send_is_not_dropped(self, monkeypatch):
        """A state alert has no later observation to retry with.

        Dropping the resolution here costs a repeat for a metric — another
        evaluation follows — but strands a circuit-breaker incident forever.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        reset_dedupe_state()
        started = asyncio.Event()
        release = asyncio.Event()
        posted: list[str] = []

        async def slow_post(_url, message, **_kwargs):
            if "Recovered" not in message:
                started.set()
                await release.wait()
            posted.append(message)
            return True

        with patch("serving.observability.alerts._post_to_slack", new=slow_post):
            firing = asyncio.ensure_future(
                alert_on_transition(
                    key="circuit_open:zhipu",
                    breached=True,
                    severity=AlertSeverity.ERROR,
                    title="Provider circuit opened",
                    context=dict,
                    cooldown_sec=0,
                    kind="state",
                )
            )
            await started.wait()
            recovery = asyncio.ensure_future(
                alert_on_transition(
                    key="circuit_open:zhipu",
                    breached=False,
                    severity=AlertSeverity.ERROR,
                    title="Provider circuit opened",
                    context=dict,
                    cooldown_sec=0,
                    kind="state",
                )
            )
            await asyncio.sleep(0)
            release.set()
            assert await firing is True
            assert await recovery is True

        # Both landed, and the outage was reported before the recovery.
        assert len(posted) == 2
        assert "Recovered" not in posted[0]
        assert "Recovered" in posted[1]

    async def test_a_recovery_cannot_overtake_a_firing_stalled_in_the_snooze_lookup(
        self, monkeypatch
    ):
        """The in-flight marker must be published before anything on this path awaits.

        The snooze lookup used to run *before* the marker was registered, and it is
        skipped entirely for a resolution. So a firing parked in that lookup had
        published nothing for the recovery to wait on: the recovery went out first
        and the firing landed after it, opening an incident whose only healthy edge
        was already spent. State alerts are never swept, so that page then stayed
        open for a provider that was working, holding principal quota.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        reset_dedupe_state()
        reached_lookup = asyncio.Event()
        release_lookup = asyncio.Event()
        posted: list[str] = []

        async def stalled_is_snoozed() -> bool:
            reached_lookup.set()
            await release_lookup.wait()
            return False

        async def record_post(_url, message, **_kwargs):
            posted.append(message)
            return True

        with (
            patch("serving.observability.alert_snooze.is_snoozed", new=stalled_is_snoozed),
            patch("serving.observability.alerts._post_to_slack", new=record_post),
        ):
            firing = asyncio.ensure_future(
                alert_on_transition(
                    key="circuit_open:zhipu",
                    breached=True,
                    severity=AlertSeverity.ERROR,
                    title="Provider circuit opened",
                    context=dict,
                    cooldown_sec=0,
                    kind="state",
                )
            )
            await reached_lookup.wait()
            assert not posted, "the firing must still be mid-delivery for this to be the race"
            recovery = asyncio.ensure_future(
                alert_on_transition(
                    key="circuit_open:zhipu",
                    breached=False,
                    severity=AlertSeverity.ERROR,
                    title="Provider circuit opened",
                    context=dict,
                    cooldown_sec=0,
                    kind="state",
                )
            )
            await asyncio.sleep(0)
            assert not posted, "the recovery was delivered before the page it closes"
            release_lookup.set()
            assert await firing is True
            assert await recovery is True

        assert [("Recovered" in message) for message in posted] == [False, True]
        assert _STATE_TRANSITIONS.is_firing("circuit_open:zhipu") is False


class TestTheResolutionWaitOutlivesASlowSend:
    async def test_a_timeout_does_not_end_the_wait_after_one_attempt(self, monkeypatch):
        """A firing send can occupy the webhook for longer than one wait window.

        Giving up after the first would drop exactly the resolution this wait
        exists to save.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        monkeypatch.setattr("serving.observability.alerts._RESOLUTION_WAIT_SEC", 0.01)
        reset_transition_state()
        reset_dedupe_state()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_post(_url, message, **_kwargs):
            if "Recovered" not in message:
                started.set()
                # Outlives one wait window but not the attempt bound.
                await asyncio.wait_for(release.wait(), timeout=1.0)
            return True

        with patch("serving.observability.alerts._post_to_slack", new=slow_post):
            firing = asyncio.ensure_future(
                alert_on_transition(
                    key="circuit_open:zhipu",
                    breached=True,
                    severity=AlertSeverity.ERROR,
                    title="Provider circuit opened",
                    context=dict,
                    cooldown_sec=0,
                    kind="state",
                )
            )
            await started.wait()
            recovery = asyncio.ensure_future(
                alert_on_transition(
                    key="circuit_open:zhipu",
                    breached=False,
                    severity=AlertSeverity.ERROR,
                    title="Provider circuit opened",
                    context=dict,
                    cooldown_sec=0,
                    kind="state",
                )
            )
            await asyncio.sleep(0.015)
            release.set()
            assert await firing is True
            assert await recovery is True


class TestPendingResolutionRetriesOffTheSweepTimer:
    """A failed resolution send is retried by the sweep timer, not by observations.

    The circuit breaker calls ``alert_on_transition`` only on a state *change*,
    so after its single healthy edge there is no later observation to carry a
    retry: re-arming alone would leave the incident announced-open forever.
    """

    async def test_a_confirmed_metric_close_clears_the_staleness_bound(self, monkeypatch):
        """Dynamic keys (per-user, per-period) must not leak a bound per incident."""
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        key = "provider_budget:zhipu:2026-07-30T10"
        t0 = 1_000.0
        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(side_effect=[True, True]),
        ):
            await alert_on_transition(
                key=key,
                breached=True,
                severity=AlertSeverity.WARN,
                title="Provider hourly spend exceeded budget",
                context=dict,
                cooldown_sec=0,
                stale_after=3_600.0,
                now=t0,
            )
            await alert_on_transition(
                key=key,
                breached=False,
                severity=AlertSeverity.WARN,
                title="Provider hourly spend exceeded budget",
                context=dict,
                cooldown_sec=0,
                stale_after=3_600.0,
                now=t0 + 1.0,
            )
            resolved = await alert_on_transition(
                key=key,
                breached=False,
                severity=AlertSeverity.WARN,
                title="Provider hourly spend exceeded budget",
                context=dict,
                cooldown_sec=0,
                stale_after=3_600.0,
                now=t0 + 200.0,
            )

        assert resolved is True
        assert not _TRANSITIONS._firing
        assert not _TRANSITIONS._bounds


class TestReBreachDuringAnInFlightRecoverySend:
    """The narrowest window: the condition re-breaks while a recovery send is
    on the wire.

    The breach path pops the pending entry and (for a state alert) re-creates
    firing state, but the send that is already in flight completes afterwards.
    Cleanup after that send must re-validate what it is cleaning: an
    unconditional ``forget`` would erase the live incident's state and, for a
    state alert, silently spend the only healthy edge its close will ever get.
    """

    @staticmethod
    async def _circuit(breached: bool) -> bool:
        return await alert_on_transition(
            key="circuit_open:zhipu",
            breached=breached,
            severity=AlertSeverity.ERROR,
            title="Provider circuit opened",
            context=dict,
            cooldown_sec=0,
            kind="state",
        )

    async def test_the_edge_close_does_not_forget_a_mid_send_re_breach(self, monkeypatch):
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        recoveries = []

        async def post(_url, message, **_kwargs):
            if "Recovered" in message:
                recoveries.append(message)
                if len(recoveries) == 1:
                    # Re-opens while the recovery is on the wire. Its firing
                    # send is dropped by the in-flight guard; only the tracker
                    # state records that the breach is live again.
                    await self._circuit(True)
            return True

        with patch("serving.observability.alerts._post_to_slack", new=post):
            await self._circuit(True)
            await self._circuit(False)
            # The re-breach must still be tracked after the stale close...
            assert _STATE_TRANSITIONS.is_firing("circuit_open:zhipu")
            # ...so the eventual real close still announces.
            closed = await self._circuit(False)

        assert closed is True
        assert len(recoveries) == 2
        assert not _STATE_TRANSITIONS._firing
        assert not _STATE_TRANSITIONS._bounds

    async def test_the_retry_does_not_forget_a_mid_send_re_breach(self, monkeypatch):
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        recoveries = []

        async def post(_url, message, **_kwargs):
            if "Recovered" not in message:
                return True
            recoveries.append(message)
            if len(recoveries) == 1:
                # The edge close fails, which is what queues the retry.
                return False
            if len(recoveries) == 2:
                # Re-opens while the sweep's retry send is on the wire.
                await self._circuit(True)
            return True

        with patch("serving.observability.alerts._post_to_slack", new=post):
            await self._circuit(True)
            failed_close = await self._circuit(False)
            assert failed_close is False
            assert "circuit_open:zhipu" in _PENDING_RESOLUTIONS
            await sweep_stale_breaches()

            # The re-breach cancelled the entry mid-send; the delivered text is
            # stale, but the incident must stay tracked for its real close.
            assert _STATE_TRANSITIONS.is_firing("circuit_open:zhipu")
            assert "circuit_open:zhipu" not in _PENDING_RESOLUTIONS
            closed = await self._circuit(False)

        assert closed is True
        assert not _STATE_TRANSITIONS._firing
        assert not _STATE_TRANSITIONS._bounds

    async def test_the_stale_sweep_does_not_forget_a_mid_send_re_breach(self, monkeypatch):
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        reset_dedupe_state()
        clock = [1_000.0]
        monkeypatch.setattr("serving.observability.alerts.time.time", lambda: clock[0])

        async def refire():
            await alert_on_transition(
                key="failed_request_rate",
                breached=True,
                severity=AlertSeverity.ERROR,
                title="Failed-request rate exceeded",
                context=dict,
                cooldown_sec=0,
                stale_after=3_600.0,
                now=clock[0],
            )

        async def post(_url, message, **_kwargs):
            if "no recent samples" in message:
                # Traffic returns and the metric re-breaches while the sweep's
                # close is on the wire.
                await refire()
            return True

        with patch("serving.observability.alerts._post_to_slack", new=post):
            await refire()
            clock[0] += 3_600.0
            await sweep_stale_breaches()

        # The fresh incident survives the sweep's cleanup, with its own bound.
        assert _TRANSITIONS.is_firing("failed_request_rate")
        assert "failed_request_rate" in _TRANSITIONS._bounds


def test_format_message_escapes_caller_controlled_context():
    """A value chosen by whoever triggered the alert renders literally.

    Alert context now routinely carries text the offending caller picked — a
    client IP read off a spoofable ``X-Forwarded-For`` hop, a request path, the
    leading characters of a presented key. Escaping is done here, once, rather
    than in each rule, so that a rule added later cannot hand a scanner a way to
    ping the alert channel.
    """
    message = _format_message(
        AlertSeverity.WARN,
        "Auth failure spike",
        {"top_ips": "<!channel> (40)", "top_paths": "/v1/chat & /v1/models"},
    )

    assert "&lt;!channel&gt; (40)" in message
    assert "<!channel>" not in message
    assert "/v1/chat &amp; /v1/models" in message


class TestAlertsNameTheTriggeringRequest:
    """A page should be joinable to a row in ``api_logs``.

    Without the request id an operator reading "Provider circuit opened" has
    only a timestamp to go on, and has to guess which of the requests in that
    minute is the one the alert is about.
    """

    async def test_a_resolution_does_not_gain_the_field(self, monkeypatch):
        """The request that observed the recovery is a *healthy* request.

        Naming it on the recovery card would point an investigation at a
        request that has nothing to do with the incident.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        with (
            patch(
                "serving.observability.alerts._post_to_slack",
                new=AsyncMock(return_value=True),
            ) as mock_post,
            req_ctx.push(request_id="recovering-request"),
        ):
            await alert_slack(
                AlertSeverity.INFO,
                "Provider circuit opened",
                {"alert": "circuit_open:zhipu"},
                status="resolved",
            )

        assert "Request Id" not in mock_post.await_args.args[1]
        assert "recovering-request" not in mock_post.await_args.args[1]

    async def test_a_hostile_request_id_is_escaped(self, monkeypatch):
        """``X-Request-ID`` is client-supplied and propagated verbatim.

        Without the escape, naming your own request ``<!channel>`` is enough to
        make the gateway ping the alert channel for you.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        with (
            patch(
                "serving.observability.alerts._post_to_slack",
                new=AsyncMock(return_value=True),
            ) as mock_post,
            req_ctx.push(request_id="<!channel>\nfake line"),
        ):
            await alert_slack(AlertSeverity.ERROR, "Provider circuit opened", {})

        message = mock_post.await_args.args[1]
        # Escaped once, by ``_format_message``: the newline is gone so the id
        # cannot forge a bullet, and the mention renders as literal text.
        assert "• *Request Id:* &lt;!channel&gt; fake line" in message
        assert "<!channel>" not in message

    async def test_an_overlong_request_id_is_bounded(self, monkeypatch):
        """An unbounded id could push the server block past Slack's limit."""
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        with (
            patch(
                "serving.observability.alerts._post_to_slack",
                new=AsyncMock(return_value=True),
            ) as mock_post,
            req_ctx.push(request_id="z" * 5000),
        ):
            await alert_slack(AlertSeverity.ERROR, "Provider circuit opened", {})

        message = mock_post.await_args.args[1]
        assert f"• *Request Id:* {'z' * _REQUEST_ID_MAX_LEN}\n" in message
        assert "z" * (_REQUEST_ID_MAX_LEN + 1) not in message
        # The fields an operator reads first still made it into the card.
        assert "*Server*" in message

    async def test_the_callers_context_dict_is_not_mutated(self, monkeypatch):
        """``alert_on_transition`` hands the same dict to every repeat."""
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        context = {"provider": "zhipu"}
        with (
            patch(
                "serving.observability.alerts._post_to_slack",
                new=AsyncMock(return_value=True),
            ),
            req_ctx.push(request_id="abc123def456"),
        ):
            await alert_slack(AlertSeverity.ERROR, "Provider circuit opened", context)

        assert context == {"provider": "zhipu"}


class TestResolutionCarriesIncidentDetail:
    """A recovery card may describe the incident, not just name the rule.

    The default stays as it was: breach numbers describe a healthy system by the
    time it recovers. But some incidents are about *who* rather than how much,
    and for those the identity is worth as much on the close as on the breach.
    """

    async def test_a_builder_that_raises_cannot_take_the_recovery_down(self, monkeypatch):
        """A resolution is the last word on an incident; nothing may drop it."""
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()

        def _boom() -> dict:
            raise RuntimeError("tally is gone")

        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=True),
        ) as mock_post:
            for breached in (True, False):
                sent = await alert_on_transition(
                    key="auth_failure_spike",
                    breached=breached,
                    severity=AlertSeverity.WARN,
                    title="Auth failure spike",
                    context=dict,
                    cooldown_sec=0,
                    kind="state",
                    resolution_context=_boom,
                )

        assert sent is True
        assert "Recovered:" in mock_post.await_args.args[1]

    async def test_a_closed_incident_leaves_no_builder_behind(self, monkeypatch):
        """One entry per open incident, dropped on a confirmed close."""
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=True),
        ):
            for breached in (True, False):
                await alert_on_transition(
                    key="auth_failure_spike",
                    breached=breached,
                    severity=AlertSeverity.WARN,
                    title="Auth failure spike",
                    context=dict,
                    cooldown_sec=0,
                    kind="state",
                    resolution_context=lambda: {"top_ips": "203.0.113.9 (412)"},
                )

        assert "auth_failure_spike" not in _RESOLUTION_CONTEXT
        assert "auth_failure_spike" not in _RESOLUTION_DETAIL

    async def test_a_swept_retry_does_not_rebuild_an_emptied_summary(self, monkeypatch):
        """The stale sweep re-arms rather than queueing, so it rebuilds.

        A spike whose traffic stops closes here, and a dropped send puts the key
        back for the next tick — which would call a builder that has already
        handed its tally over.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        summaries = iter([{"top_ips": "203.0.113.9 (412)"}, {}])

        with patch(
            "serving.observability.alerts._post_to_slack",
            # firing, first sweep (dropped), second sweep
            new=AsyncMock(side_effect=[True, False, True]),
        ) as mock_post:
            await alert_on_transition(
                key="auth_failure_spike",
                breached=True,
                severity=AlertSeverity.WARN,
                title="Auth failure spike",
                context=dict,
                cooldown_sec=0,
                stale_after=0.0,
                resolution_context=lambda: next(summaries),
            )
            await sweep_stale_breaches()
            await sweep_stale_breaches()

        assert "203.0.113.9 (412)" in mock_post.await_args.args[1]
        assert "auth_failure_spike" not in _RESOLUTION_DETAIL


class TestASilencedCloseSaysNothingButStillCloses:
    """``announce_resolution=False``: no card, and no incident left open either.

    For a rule that only ever observes a transition, going quiet is its normal
    state rather than a measurement, so every close it can produce would report
    a recovery nobody observed. Suppressing the card must not reintroduce the
    problem the tracker exists to solve — a key firing forever, and a ``_bounds``
    entry per dynamic key — so the close still has to happen, silently.
    """

    @staticmethod
    async def _blocked(breached: bool, *, announce: bool = False, **kwargs) -> bool:
        return await alert_on_transition(
            key="auth_ip_blocked",
            breached=breached,
            severity=AlertSeverity.WARN,
            title="Auth-failure blocklist refusing a source",
            context=dict,
            cooldown_sec=0,
            announce_resolution=announce,
            **kwargs,
        )

    async def test_a_swept_silent_key_does_not_come_back_next_tick(self, monkeypatch):
        """Nothing to retry, so nothing may be re-armed for the next sweep."""
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        reset_dedupe_state()
        clock = [1_000.0]
        monkeypatch.setattr("serving.observability.alerts.time.time", lambda: clock[0])
        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=True),
        ) as mock_post:
            await self._blocked(True, stale_after=600.0, now=clock[0])
            mock_post.reset_mock()
            clock[0] += 601.0
            await sweep_stale_breaches()
            clock[0] += 601.0
            await sweep_stale_breaches()

        mock_post.assert_not_awaited()
        assert not _TRANSITIONS._firing

    async def test_a_rule_that_does_not_opt_out_still_announces_both_closes(self, monkeypatch):
        """The generic default is untouched: both recovery cards still send."""
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        reset_dedupe_state()
        clock = [1_000.0]
        monkeypatch.setattr("serving.observability.alerts.time.time", lambda: clock[0])
        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=True),
        ) as mock_post:
            # The settling edge.
            await alert_on_transition(
                key="circuit_open:zhipu",
                breached=True,
                severity=AlertSeverity.ERROR,
                title="Provider circuit opened",
                context=dict,
                cooldown_sec=0,
                kind="state",
            )
            closed = await alert_on_transition(
                key="circuit_open:zhipu",
                breached=False,
                severity=AlertSeverity.ERROR,
                title="Provider circuit opened",
                context=dict,
                cooldown_sec=0,
                kind="state",
            )
            assert closed is True
            assert mock_post.await_args.args[1].startswith(
                "✅ *Recovered:* Provider circuit opened\n"
            )

            # And the no-samples close.
            await alert_on_transition(
                key="failed_request_rate",
                breached=True,
                severity=AlertSeverity.ERROR,
                title="Failed-request rate exceeded",
                context=dict,
                cooldown_sec=0,
                stale_after=600.0,
                now=clock[0],
            )
            clock[0] += 601.0
            await sweep_stale_breaches()

        assert mock_post.await_args.args[1].startswith(
            "✅ *Recovered:* failed_request_rate (no recent samples)\n"
        )

    async def test_a_rule_that_stops_opting_out_is_not_held_silent(self, monkeypatch):
        """The opt-out is rewritten on every breach, in both directions.

        Registering on the breach edge is what makes the sweep reachable, but it
        also means a stale registration could outlive the rule that asked for
        it — a key that flips back to announcing must announce.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=True),
        ) as mock_post:
            await self._blocked(True, kind="state")
            await self._blocked(True, announce=True, kind="state")
            mock_post.reset_mock()
            closed = await self._blocked(False, announce=True, kind="state")

        assert closed is True
        assert "Recovered:" in mock_post.await_args.args[1]


class _StubResponse:
    """Just the attribute ``_post_to_slack`` reads off an httpx response."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _StubClient:
    """Async-context httpx client that answers every post with one status."""

    def __init__(self, status_code: int) -> None:
        self._status_code = status_code

    async def __aenter__(self) -> "_StubClient":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def post(self, _url: str, json: dict | None = None) -> _StubResponse:
        return _StubResponse(self._status_code)


class _RaisingClient(_StubClient):
    """Transport error rather than an answer — the ``except`` branch's case."""

    def __init__(self) -> None:
        super().__init__(0)

    async def post(self, _url: str, json: dict | None = None) -> _StubResponse:
        raise RuntimeError("connection refused")


def _webhook_refusing_to_connect():
    """Patch target for ``httpx.AsyncClient`` whose posts raise."""
    return lambda *_args, **_kwargs: _RaisingClient()


def _webhook_answering(status_code: int):
    """Patch target for ``httpx.AsyncClient`` that always returns ``status_code``."""
    return lambda *_args, **_kwargs: _StubClient(status_code)


class TestARefusedDeliveryIsVisible:
    """A revoked webhook answers every post with 404 and raises nothing.

    Logging only from the ``except`` branch made that a silent black hole: 199
    consecutive posts were refused over a fortnight, every one of them answered
    rather than failed, and not a single line was written. The only trace was
    httpx's INFO line for the request, which nobody greps, so the alert channel
    stayed dead from the moment the webhook was rotated until someone noticed
    the silence.
    """

    #: Shaped like a real webhook so the leak assertion has something to find.
    WEBHOOK = "https://hooks.slack.com/services/T00000000/B00000000/sUpErSeCrEtToKeN"

    async def test_a_non_2xx_logs_once_with_the_status_and_the_alert(self, caplog):
        with (
            patch("serving.observability.alerts.httpx.AsyncClient", _webhook_answering(404)),
            caplog.at_level(logging.WARNING, logger="serving.observability.alerts"),
        ):
            sent = await _post_to_slack(self.WEBHOOK, "body", dedupe_key="circuit_open:zhipu")

        assert sent is False
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        # The status says *why* (404 revoked, 429 throttled) and the key says
        # which alert was lost — enough to act on without reading the payload.
        assert "404" in warnings[0].getMessage()
        assert "circuit_open:zhipu" in warnings[0].getMessage()

    async def test_the_webhook_url_is_never_logged(self, caplog):
        """The URL is a bearer credential: holding it is permission to post.

        This deployment already leaks it through httpx's own INFO logging, which
        is being dealt with separately. Adding a second copy — in a line whose
        whole purpose is to be read by whoever is on call — would make that
        worse rather than better.
        """
        with (
            patch("serving.observability.alerts.httpx.AsyncClient", _webhook_answering(404)),
            caplog.at_level(logging.DEBUG, logger="serving.observability.alerts"),
        ):
            await _post_to_slack(self.WEBHOOK, "body", dedupe_key="circuit_open:zhipu")

        # Assert the line exists before asserting what it omits: a version of
        # this module that logs nothing at all would otherwise pass here, and
        # silence is the defect the class above exists to catch.
        assert [r for r in caplog.records if r.levelno >= logging.WARNING]
        # ``caplog.text`` is the *formatted* output, so this covers the
        # traceback of the ``except`` branch as well as the message itself.
        assert self.WEBHOOK not in caplog.text
        assert "sUpErSeCrEtToKeN" not in caplog.text

    async def test_a_transport_error_still_names_the_alert_it_lost(self, caplog):
        """The ``except`` branch logged already; what it never said was *which*.

        A traceback with no key tells an operator the sink is unhappy but not
        which page went missing.
        """
        with (
            patch(
                "serving.observability.alerts.httpx.AsyncClient",
                _webhook_refusing_to_connect(),
            ),
            caplog.at_level(logging.DEBUG, logger="serving.observability.alerts"),
        ):
            sent = await _post_to_slack(self.WEBHOOK, "body", dedupe_key="circuit_open:zhipu")

        assert sent is False
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "circuit_open:zhipu" in errors[0].getMessage()
        # ``caplog.text`` carries the formatted traceback, so this covers the
        # frames as well as the message.
        assert self.WEBHOOK not in caplog.text
        assert "sUpErSeCrEtToKeN" not in caplog.text


class TestTheCooldownIsArmedOnTheAttempt:
    """A sink that never succeeds must not become an unbounded retry loop.

    Arming the cooldown on delivery meant the dedupe table stayed empty for as
    long as the webhook refused, so a live breach was re-posted at every single
    evaluation — the failure that produced the least visible alerting was also
    the one that generated the most traffic.
    """

    async def test_a_failed_resolution_does_not_arm_the_firing_cooldown(self, monkeypatch):
        """A close nobody read must not delay the page that follows it.

        The guard skips resolutions outright — a recovery may never be
        suppressed — so arming the cooldown on a failed close buys no
        suppression at all. It would only push the window for the *next* breach
        out by a full cooldown, measured from the moment the close failed, and
        the sweep's own caps are what bound the resolution retries instead.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_dedupe_state()
        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=False),
        ) as mock_post:
            # The resolution edge, then the retry the sweep would make.
            for _ in range(2):
                await alert_slack(
                    AlertSeverity.INFO,
                    "Provider failed",
                    {},
                    dedupe_key="K",
                    cooldown_sec=300,
                    status="resolved",
                )
            assert mock_post.await_count == 2
            assert "K" not in _LAST_FIRED

            sent = await alert_slack(
                AlertSeverity.ERROR,
                "Provider failed",
                {},
                dedupe_key="K",
                cooldown_sec=300,
            )

        assert sent is False  # the sink is still refusing
        assert mock_post.await_count == 3  # but the breach was attempted, not swallowed


class TestPendingResolutionsStopRetrying:
    """The retry queue must drain while the sink is down, not accumulate.

    A queued resolution can only be confirmed by the sink it cannot reach, so
    every entry was retried on every tick and none ever left: roughly 87% of the
    undelivered posts in the production window were this one loop, all of them
    landing in the same second of each minute.
    """

    @staticmethod
    async def _circuit(breached: bool) -> bool:
        return await alert_on_transition(
            key="circuit_open:zhipu",
            breached=breached,
            severity=AlertSeverity.ERROR,
            title="Provider circuit opened",
            context=dict,
            cooldown_sec=0,
            kind="state",
        )

    async def test_the_queue_gives_up_after_the_attempt_cap(self, monkeypatch):
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        reset_dedupe_state()
        clock = [1_000.0]
        monkeypatch.setattr("serving.observability.alerts.time.time", lambda: clock[0])

        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=False),
        ) as mock_post:
            await self._circuit(True)
            await self._circuit(False)
            assert "circuit_open:zhipu" in _PENDING_RESOLUTIONS
            # Well past the cap: a tick a minute, as the scheduler runs it.
            for _ in range(_PENDING_RESOLUTION_MAX_ATTEMPTS + 5):
                clock[0] += 60.0
                await sweep_stale_breaches()

        assert not _PENDING_RESOLUTIONS
        # Breach, failed close, then a bounded number of retries — not one per
        # tick for the life of the process.
        assert mock_post.await_count == 2 + _PENDING_RESOLUTION_MAX_ATTEMPTS

    async def test_an_entry_older_than_the_age_cap_is_dropped(self, monkeypatch):
        """The attempt cap assumes a tick a minute; a quiet process ticks rarely.

        A recovery announced this long after the fact tells an operator nothing
        they cannot see from the absence of breaches, so age bounds it too.
        """
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        reset_dedupe_state()
        clock = [1_000.0]
        monkeypatch.setattr("serving.observability.alerts.time.time", lambda: clock[0])

        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=False),
        ) as mock_post:
            await self._circuit(True)
            await self._circuit(False)
            clock[0] += _PENDING_RESOLUTION_MAX_AGE_SEC + 1.0
            await sweep_stale_breaches()
            assert not _PENDING_RESOLUTIONS
            await sweep_stale_breaches()

        # Breach, failed close, one last try — the second sweep has nothing left.
        assert mock_post.await_count == 3


class TestTheNoSamplesSweepStopsRetrying:
    """The sweep's own re-arm path is the same loop wearing a different hat.

    A failed no-samples close re-arms the key so the next tick retries it, which
    while the sink is down means every open incident is re-posted once a minute
    for as long as the process lives.
    """

    async def test_a_down_sink_does_not_re_arm_for_ever(self, monkeypatch):
        monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
        reset_transition_state()
        reset_dedupe_state()
        clock = [1_000.0]
        monkeypatch.setattr("serving.observability.alerts.time.time", lambda: clock[0])

        with patch(
            "serving.observability.alerts._post_to_slack",
            new=AsyncMock(return_value=False),
        ) as mock_post:
            await alert_on_transition(
                key="failed_request_rate",
                breached=True,
                severity=AlertSeverity.ERROR,
                title="Failed-request rate exceeded",
                context=dict,
                cooldown_sec=0,
                stale_after=3_600.0,
                now=clock[0],
            )
            clock[0] += 3_600.0
            for _ in range(_PENDING_RESOLUTION_MAX_ATTEMPTS + 5):
                await sweep_stale_breaches()
                clock[0] += 60.0

        assert mock_post.await_count == 1 + _PENDING_RESOLUTION_MAX_ATTEMPTS
        # Given up on, not left armed — a key the sweep keeps returning is a key
        # it keeps re-posting.
        assert not _TRANSITIONS._firing
        assert not _TRANSITIONS._bounds


#: Captured before any patching: ``patch`` on ``alerts.httpx.AsyncClient``
#: rebinds the attribute on the httpx module itself, so a factory that looked
#: the class up by name would call itself.
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _real_client_over(handler):
    """Patch target giving the *real* ``httpx.AsyncClient`` a mock transport.

    The stub client the classes above patch in never reaches httpx's own
    logging, which is exactly where the credential leak lives — so these tests
    drive the real client and let ``httpx`` write its request line.
    """

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    return factory


class TestTheRequestLineCannotCarryTheWebhook:
    """``httpx`` logs the full request URL at INFO for every call it makes.

    For a Slack incoming webhook that URL *is* the credential: the
    ``T…/B…/…`` path is the whole secret, with no separate token behind it. So
    the request line wrote the credential into the application log once per
    alert post — 221 lines in 24h of container logs on the deployment where
    this was measured — and anyone who could read logs could post to the
    channel. The fix redacts that URL for this sender only; these tests hold
    both halves of that: the secret never appears, and the line still does.
    """

    #: Obviously fake, and shaped like the real thing so the assertions below
    #: have something to find. ``.test`` is a reserved TLD; nothing resolves.
    WEBHOOK = "https://hooks.slack.test/services/T00000000/B00000000/nOtArEaLtOkEn"
    SECRET_PATH = "/services/T00000000/B00000000/nOtArEaLtOkEn"

    def _assert_no_secret(self, caplog):
        """Nothing in the formatted output may carry the URL, path or token."""
        assert self.WEBHOOK not in caplog.text
        assert self.SECRET_PATH not in caplog.text
        assert "nOtArEaLtOkEn" not in caplog.text

    async def test_a_delivered_post_writes_no_copy_of_the_url(self, caplog):
        """The steady-state case: 221 of those 221 lines were successful posts."""
        with (
            patch(
                "serving.observability.alerts.httpx.AsyncClient",
                _real_client_over(lambda _req: httpx.Response(200)),
            ),
            caplog.at_level(logging.DEBUG),
        ):
            sent = await _post_to_slack(self.WEBHOOK, "body", dedupe_key="circuit_open:zhipu")

        assert sent is True
        self._assert_no_secret(caplog)
        # Redacted, not silenced: httpx still logged the call, and the host plus
        # the fingerprint still answer "did we post, and to which sink".
        assert "HTTP Request" in caplog.text
        assert "hooks.slack.test" in caplog.text
        assert url_fingerprint(self.WEBHOOK) in caplog.text

    async def test_a_refusal_still_names_its_status_and_alert(self, caplog):
        """The WARNING is the primary delivery signal now that the URL is gone."""
        with (
            patch(
                "serving.observability.alerts.httpx.AsyncClient",
                _real_client_over(lambda _req: httpx.Response(404)),
            ),
            caplog.at_level(logging.DEBUG),
        ):
            sent = await _post_to_slack(self.WEBHOOK, "body", dedupe_key="circuit_open:zhipu")

        assert sent is False
        warnings = [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING and r.name == "serving.observability.alerts"
        ]
        assert len(warnings) == 1
        assert "404" in warnings[0].getMessage()
        assert "circuit_open:zhipu" in warnings[0].getMessage()
        assert url_fingerprint(self.WEBHOOK) in warnings[0].getMessage()
        self._assert_no_secret(caplog)

    async def test_a_transport_error_is_logged_without_the_url(self, caplog):
        """A real ``httpx`` transport failure, formatted traceback and all.

        Alone this one proves nothing: it passes against the unfixed sender too,
        because httpx's own error wording omits the URL and the request line is
        never reached when the post never completes. It is a regression guard —
        the case below is the one that fails without the fix.
        """

        def _refuse(request):
            raise httpx.ConnectError("connection refused", request=request)

        with (
            patch(
                "serving.observability.alerts.httpx.AsyncClient",
                _real_client_over(_refuse),
            ),
            caplog.at_level(logging.DEBUG),
        ):
            sent = await _post_to_slack(self.WEBHOOK, "body", dedupe_key="circuit_open:zhipu")

        assert sent is False
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "circuit_open:zhipu" in errors[0].getMessage()
        self._assert_no_secret(caplog)

    async def test_an_error_that_quotes_the_url_is_scrubbed_out_of_the_traceback(self, caplog):
        """The traceback is the leak path that survives a careful log call.

        An exception worded in terms of the request carries the URL into the
        formatted output even when every ``%s`` in the log call is safe, and
        nothing about httpx guarantees its wording stays URL-free across
        versions or proxies. So the rendered traceback is scrubbed, not trusted.
        """

        def _fail_loudly(_request):
            raise RuntimeError(f"could not reach {self.WEBHOOK}")

        with (
            patch(
                "serving.observability.alerts.httpx.AsyncClient",
                _real_client_over(_fail_loudly),
            ),
            caplog.at_level(logging.DEBUG),
        ):
            sent = await _post_to_slack(self.WEBHOOK, "body", dedupe_key="circuit_open:zhipu")

        assert sent is False
        self._assert_no_secret(caplog)
        # The failure is still reported, and still identifies the sink.
        assert "could not reach" in caplog.text
        assert url_fingerprint(self.WEBHOOK) in caplog.text

    async def test_httpx_is_not_muted_for_every_other_call_site(self, caplog):
        """Scoped to the alert path: the blunt fix would have cost the rest.

        ``logging.getLogger("httpx").setLevel(WARNING)`` at import time would
        have fixed this file and silently removed the request line from every
        adapter, probe and health check in the gateway.
        """
        with patch(
            "serving.observability.alerts.httpx.AsyncClient",
            _real_client_over(lambda _req: httpx.Response(200)),
        ):
            await _post_to_slack(self.WEBHOOK, "body", dedupe_key="k")

        # Same process, same logger, a call that is not an alert post.
        other = "https://example.test/v1/models?verbose=1"
        with caplog.at_level(logging.DEBUG):
            async with _REAL_ASYNC_CLIENT(
                transport=httpx.MockTransport(lambda _req: httpx.Response(200))
            ) as client:
                await client.get(other)

        assert other in caplog.text
        assert logging.getLogger("httpx").level == logging.NOTSET
        assert logging.getLogger("httpx").disabled is False


class TestTheRedactedFormNamesTheSinkOnly:
    """What replaces the URL has to be usable and has to not be the URL."""

    WEBHOOK = "https://hooks.slack.test/services/T00000000/B00000000/nOtArEaLtOkEn"

    def test_it_keeps_the_host_and_drops_everything_after_it(self):
        redacted = url_redaction(self.WEBHOOK).display
        assert redacted.startswith("https://hooks.slack.test/")
        assert "services" not in redacted
        assert "nOtArEaLtOkEn" not in redacted

    def test_two_webhooks_on_one_host_stay_distinguishable(self):
        """ "Which webhook did we post to" must survive the redaction."""
        other = self.WEBHOOK.replace("nOtArEaLtOkEn", "aLsOnOtReAl")
        assert url_redaction(self.WEBHOOK).display != url_redaction(other).display
        assert url_redaction(self.WEBHOOK).display == url_redaction(self.WEBHOOK).display

    def test_a_path_only_mention_is_scrubbed_too(self):
        """Some errors name the request target without the host in front."""
        scrubbed = url_redaction(self.WEBHOOK).scrub(
            "POST /services/T00000000/B00000000/nOtArEaLtOkEn failed"
        )
        assert "nOtArEaLtOkEn" not in scrubbed
        assert url_fingerprint(self.WEBHOOK) in scrubbed


# --- Slack and WeCom sink selection -----------------------------------------


def _clear_alert_webhooks(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    monkeypatch.setenv("WECOM_ALERTS_WEBHOOK_URL", "")


def _wecom_answers(status: int = 200, **content):
    return lambda _request: httpx.Response(status, **content)


def _wecom_times_out(request):
    raise httpx.ReadTimeout("timed out", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(
            _wecom_answers(json={"errcode": 40001, "errmsg": "invalid webhook url"}),
            id="errcode-40001",
        ),
        pytest.param(_wecom_answers(json={"errcode": "0"}), id="errcode-string-zero"),
        pytest.param(_wecom_answers(json={}), id="no-errcode"),
        pytest.param(_wecom_answers(502, json={"errcode": 0}), id="non-2xx"),
        pytest.param(_wecom_answers(text="not json"), id="non-json-response"),
        pytest.param(_wecom_times_out, id="timeout"),
    ],
)
async def test_wecom_counts_anything_but_a_2xx_integer_zero_errcode_as_a_failure(handler):
    url = "https://qyapi.weixin.test/cgi-bin/webhook/send?key=abc"
    with patch("serving.observability.alerts.httpx.AsyncClient", _real_client_over(handler)):
        sent = await _post_to_wecom(url, "body", dedupe_key="K")

    assert sent is False


def test_wecom_truncation_cuts_on_a_utf8_boundary():
    truncated = _truncate_utf8("中" * 2000)

    assert truncated.endswith("…")
    assert len(truncated.encode("utf-8")) <= 4096
    assert truncated == "中" * 1364 + "…"


async def test_wecom_payload_content_is_truncated():
    captured = {}

    def handler(request):
        captured["json"] = json.loads(request.content)
        return httpx.Response(200, json={"errcode": 0})

    url = "https://qyapi.weixin.test/cgi-bin/webhook/send?key=abc"
    with patch(
        "serving.observability.alerts.httpx.AsyncClient",
        _real_client_over(handler),
    ):
        sent = await _post_to_wecom(url, "a" * 5000, dedupe_key="K")

    content = captured["json"]["markdown"]["content"]
    assert sent is True
    assert content == "a" * 4093 + "…"
    assert len(content.encode("utf-8")) <= 4096


async def test_a_long_wecom_card_says_how_many_lines_it_cuts():
    posted = []

    def handler(request):
        posted.append(json.loads(request.content)["markdown"]["content"])
        return httpx.Response(200, json={"errcode": 0})

    sink = WeComSink("https://qyapi.weixin.test/cgi-bin/webhook/send?key=abc")
    details = {f"line_{n}": "中" * 60 for n in range(30)} | {"more": "6 more"}
    card = sink.render(AlertSeverity.WARN, "A long card", details)
    with patch("serving.observability.alerts.httpx.AsyncClient", _real_client_over(handler)):
        assert await sink.post(card, dedupe_key="K")

    [content] = posted
    assert len(content.encode("utf-8")) <= 4096
    whole, sent = card.split("\n"), content.split("\n")
    shown = [line for line in sent if line in whole]
    assert shown[0] == whole[0]
    assert f"• **Lines Cut To Fit:** {len(whole) - len(shown)}" in sent
    end = whole[whole.index("• **More:** 6 more") :]
    assert sent[-len(end) :] == end


@pytest.mark.parametrize("length", [1000, 3600, 5000])
def test_a_long_last_value_leaves_a_wecom_card_its_start(length):
    details = {"first": "中" * 1000, "last": "a" * length}
    card = WeComSink("https://wecom.test").render(AlertSeverity.WARN, "A card", details)

    content = _fit_wecom_card(card)

    assert len(content.encode("utf-8")) <= 4096
    assert content.startswith(card[: card.index("中") + 500])


async def test_alert_slack_refuses_to_send_when_both_channels_are_configured(monkeypatch, caplog):
    """Configuration validation rejects this, and the sender must not fan out."""
    _clear_alert_webhooks(monkeypatch)
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.test/x")
    monkeypatch.setenv(
        "WECOM_ALERTS_WEBHOOK_URL",
        "https://qyapi.weixin.test/cgi-bin/webhook/send?key=abc",
    )
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(200, json={"errcode": 0})

    with (
        patch(
            "serving.observability.alerts.httpx.AsyncClient",
            _real_client_over(handler),
        ),
        caplog.at_level(logging.ERROR, logger="serving.observability.alerts"),
    ):
        sent = await alert_slack(
            AlertSeverity.ERROR,
            "Provider circuit opened",
            {"provider": "zhipu"},
            dedupe_key="K",
        )

    assert sent is False
    assert hosts == []
    assert "mutually exclusive" in caplog.text


async def test_wecom_key_is_scrubbed_from_logs_and_exceptions(caplog):
    url = "https://qyapi.weixin.test/cgi-bin/webhook/send?key=sUpErSeCrEt"
    key = "sUpErSeCrEt"

    def handler(request):
        raise RuntimeError(f"could not reach {request.url}")

    with (
        patch(
            "serving.observability.alerts.httpx.AsyncClient",
            _real_client_over(handler),
        ),
        caplog.at_level(logging.DEBUG),
    ):
        sent = await _post_to_wecom(url, "body", dedupe_key="K")

    assert sent is False
    assert key not in caplog.text
    assert "key=" not in caplog.text
    assert url_fingerprint(url) in caplog.text


class TestTheQueryStringIsRedacted:
    """WeCom keeps its credential in the query, not the path."""

    WEBHOOK = "https://qyapi.weixin.test/cgi-bin/webhook/send?key=nOtArEaLtOkEn"

    @pytest.mark.parametrize("failure", [False, True])
    async def test_normalized_queries_are_scrubbed_from_real_httpx_logs(self, caplog, failure):
        url = self.WEBHOOK + "&source=中文"

        def handler(request):
            if failure:
                raise RuntimeError(f"could not reach {request.url}")
            return httpx.Response(200, json={"errcode": 0})

        with (
            patch("serving.observability.alerts.httpx.AsyncClient", _real_client_over(handler)),
            caplog.at_level(logging.INFO),
        ):
            sent = await _post_to_wecom(url, "test", dedupe_key="test")

        assert sent is not failure
        assert "nOtArEaLtOkEn" not in caplog.text
        assert "key=" not in caplog.text
        assert url_fingerprint(url) in caplog.text

    @pytest.mark.parametrize(
        ("webhook", "text"),
        [
            pytest.param(
                WEBHOOK,
                "POST /cgi-bin/webhook/send?key=nOtArEaLtOkEn failed",
                id="target-with-the-query",
            ),
            pytest.param(WEBHOOK, "key=nOtArEaLtOkEn was rejected", id="bare-query-mention"),
            # A Slack webhook keeps its credential in the path, with no query.
            pytest.param(
                "https://hooks.slack.test/services/T00000000/B00000000/nOtArEaLtOkEn",
                "POST /services/T00000000/B00000000/nOtArEaLtOkEn failed",
                id="slack-webhook-without-a-query",
            ),
        ],
    )
    def test_the_credential_is_scrubbed(self, webhook, text):
        scrubbed = url_redaction(webhook).scrub(text)

        assert "nOtArEaLtOkEn" not in scrubbed
        assert "key=" not in scrubbed
        assert url_fingerprint(webhook) in scrubbed
