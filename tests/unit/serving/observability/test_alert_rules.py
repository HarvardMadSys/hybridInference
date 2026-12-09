"""Tests for AlertEngine and individual rule classes."""

import asyncio
import json
import logging
import time
from unittest.mock import AsyncMock, patch

import pytest

import serving.observability.alerts as alerts_module
from serving.observability.alert_config import AlertConfig
from serving.observability.alert_rules import AlertEngine, AuthIpBlockedRule
from serving.observability.alerts import reset_transition_state, sweep_stale_breaches
from serving.observability.log_handler import AlertingLogHandler


@pytest.fixture(autouse=True)
def _clean_transition_state():
    """Rules share one breach tracker, so an open breach would leak between tests.

    Without this a test that fires a key leaves it firing, and the next test
    using the same key sees a sustained breach rather than a new one and sends
    nothing — which is correct behaviour in production and a false failure here.
    """
    reset_transition_state()
    yield
    reset_transition_state()


def _drain_running() -> bool:
    return any(task.get_name() == "AlertEngine.drain" for task in asyncio.all_tasks())


async def test_engine_starts_and_stops_cleanly():
    handler = AlertingLogHandler(maxsize=10)
    cfg = AlertConfig()
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    await engine.start()
    assert _drain_running()
    await engine.stop()
    assert not _drain_running()


def _fake_record(
    status_code: int,
    provider: str | None = "openai",
    model: str = "gpt-4",
    duration_ms: int = 100,
    path: str | None = None,
    client_error_kind: str | None = None,
) -> logging.LogRecord:
    rec = logging.LogRecord(
        name="serving.servers.middleware.request_log",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="http_request",
        args=None,
        exc_info=None,
    )
    rec.status_code = status_code
    rec.provider = provider
    rec.model = model
    rec.duration_ms = duration_ms
    rec.path = path
    rec.client_error_kind = client_error_kind
    return rec


def _fake_event(event: str, **fields) -> logging.LogRecord:
    rec = logging.LogRecord(
        name="serving.servers.event",
        level=logging.WARNING,
        pathname="",
        lineno=0,
        msg=event,
        args=None,
        exc_info=None,
    )
    rec.event = event
    for k, v in fields.items():
        setattr(rec, k, v)
    return rec


async def _drain_until(_handler: AlertingLogHandler, mock_alert, timeout_iters: int = 100):
    for _ in range(timeout_iters):
        if mock_alert.await_count > 0:
            break
        await asyncio.sleep(0.01)


async def test_failed_request_rate_fires_on_threshold(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.failed_request_rate.window_sec = 60
    cfg.rules.failed_request_rate.threshold_pct = 5.0
    cfg.rules.failed_request_rate.min_samples = 10
    cfg.rules.failed_request_rate.cooldown_sec = 1
    # Disable other rules to keep the test focused
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            for _ in range(10):
                handler.queue.put_nowait(_fake_record(200, path="/v1/messages"))
            for _ in range(2):
                handler.queue.put_nowait(
                    _fake_record(500, provider="anthropic", path="/v1/messages")
                )
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1
            ctx = mock_alert.await_args.args[2]
            assert ctx["top_status_codes"] == "500 (2)"
            assert ctx["top_paths"] == "/v1/messages (2)"
            assert ctx["top_providers"] == "anthropic (2)"
        finally:
            await engine.stop()


async def test_failed_request_rate_ignores_gateway_401(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.failed_request_rate.window_sec = 60
    cfg.rules.failed_request_rate.threshold_pct = 5.0
    cfg.rules.failed_request_rate.min_samples = 10
    cfg.rules.failed_request_rate.cooldown_sec = 1
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # 19 OK + 3 401s = 13.6% would fire on the old >=400 predicate.
            # A gateway-issued auth challenge (SPA token refresh, admin probe)
            # carries no upstream attribution, so it stays ignored.
            for _ in range(19):
                handler.queue.put_nowait(_fake_record(200, path="/v1/messages"))
            for _ in range(3):
                handler.queue.put_nowait(
                    _fake_record(401, provider=None, path="/admin/recent-requests")
                )
            for _ in range(20):
                await asyncio.sleep(0.01)
            assert mock_alert.await_count == 0
        finally:
            await engine.stop()


async def test_failed_request_rate_ignores_model_not_found_404(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.failed_request_rate.window_sec = 60
    cfg.rules.failed_request_rate.threshold_pct = 5.0
    cfg.rules.failed_request_rate.min_samples = 10
    cfg.rules.failed_request_rate.cooldown_sec = 1
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # 19 OK + 3 gateway model-not-found 404s = 13.6% would fire on the
            # old >=400 predicate; tagged model-not-found 404s are ignored
            # (user asked for an unknown model), so no alert.
            for _ in range(19):
                handler.queue.put_nowait(_fake_record(200, path="/v1/chat/completions"))
            for _ in range(3):
                handler.queue.put_nowait(
                    _fake_record(
                        404,
                        path="/v1/chat/completions",
                        client_error_kind="model_not_found",
                    )
                )
            for _ in range(20):
                await asyncio.sleep(0.01)
            assert mock_alert.await_count == 0
        finally:
            await engine.stop()


async def test_failed_request_rate_counts_upstream_404(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.failed_request_rate.window_sec = 60
    cfg.rules.failed_request_rate.threshold_pct = 5.0
    cfg.rules.failed_request_rate.min_samples = 10
    cfg.rules.failed_request_rate.cooldown_sec = 1
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # Untagged 404s are upstream provider 404s (bad provider model id /
            # endpoint) — a genuine provider/config regression that must alert.
            # 19 OK + 3 untagged 404s = 13.6% > 5% threshold.
            for _ in range(19):
                handler.queue.put_nowait(_fake_record(200, path="/v1/chat/completions"))
            for _ in range(3):
                handler.queue.put_nowait(
                    _fake_record(404, provider="openai", path="/v1/chat/completions")
                )
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1
            ctx = mock_alert.await_args.args[2]
            assert "404" in ctx["top_status_codes"]
        finally:
            await engine.stop()


async def test_failed_request_rate_counts_upstream_401(monkeypatch):
    """A provider-attributed 401 is a credential outage, not token-refresh churn.

    Regression for the hour-long outage where a local inference proxy rejected
    the gateway's configured key on 100% of requests: 401 was blanket-excluded
    here, so the failure-rate rule never saw the only signal that reached it.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.failed_request_rate.window_sec = 60
    cfg.rules.failed_request_rate.threshold_pct = 5.0
    cfg.rules.failed_request_rate.min_samples = 10
    cfg.rules.failed_request_rate.cooldown_sec = 1
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # 19 OK + 3 provider-attributed 401s = 13.6% > 5% threshold.
            for _ in range(19):
                handler.queue.put_nowait(_fake_record(200, path="/v1/chat/completions"))
            for _ in range(3):
                handler.queue.put_nowait(
                    _fake_record(401, provider="diffusiongemma", path="/v1/chat/completions")
                )
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1
            ctx = mock_alert.await_args.args[2]
            assert "401" in ctx["top_status_codes"]
            assert "diffusiongemma" in ctx["top_providers"]
        finally:
            await engine.stop()


async def test_fivexx_rate_fires_on_threshold(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.fivexx_rate.window_sec = 60
    cfg.rules.fivexx_rate.threshold_pct = 2.0
    cfg.rules.fivexx_rate.min_samples = 10
    cfg.rules.fivexx_rate.cooldown_sec = 1
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # 50 records, 2 of them 5xx => 4% > 2% threshold
            for _ in range(48):
                handler.queue.put_nowait(_fake_record(200))
            for _ in range(2):
                handler.queue.put_nowait(_fake_record(503))
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1
            args, _kwargs = mock_alert.call_args
            # title should mention 5xx
            assert "5xx" in args[1]
        finally:
            await engine.stop()


async def test_p95_latency_per_provider_fires(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.p95_latency_per_provider.window_sec = 60
    cfg.rules.p95_latency_per_provider.threshold_ms = 25000
    cfg.rules.p95_latency_per_provider.min_samples = 30
    cfg.rules.p95_latency_per_provider.cooldown_sec = 1
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # 30 records ranging 1000..30000 ms; p95 should exceed 25000
            for ms in range(1000, 31000, 1000):
                handler.queue.put_nowait(_fake_record(200, provider="openai", duration_ms=ms))
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1
            args, _ = mock_alert.call_args
            # title contains the provider name
            assert "openai" in args[1]
        finally:
            await engine.stop()


async def test_p95_latency_skips_records_without_provider(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.p95_latency_per_provider.window_sec = 60
    cfg.rules.p95_latency_per_provider.threshold_ms = 25000
    cfg.rules.p95_latency_per_provider.min_samples = 30
    cfg.rules.p95_latency_per_provider.cooldown_sec = 1
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            for ms in range(1000, 32000, 1000):
                handler.queue.put_nowait(_fake_record(200, provider=None, duration_ms=ms))
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count == 0
        finally:
            await engine.stop()


async def test_p95_latency_per_provider_override(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.p95_latency_per_provider.window_sec = 60
    cfg.rules.p95_latency_per_provider.threshold_ms = 25000
    cfg.rules.p95_latency_per_provider.min_samples = 30
    cfg.rules.p95_latency_per_provider.cooldown_sec = 1
    cfg.rules.p95_latency_per_provider.overrides = {"slow_one": {"threshold_ms": 60000}}
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.auth_failure_spike.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # 30 records up to 30000ms with override threshold 60000 → no alert
            for ms in range(1000, 31000, 1000):
                handler.queue.put_nowait(_fake_record(200, provider="slow_one", duration_ms=ms))
            # Allow draining time
            for _ in range(20):
                await asyncio.sleep(0.01)
            assert mock_alert.await_count == 0
        finally:
            await engine.stop()


async def test_auth_failure_spike_fires(monkeypatch):
    """The rule still works — for a deployment that opts back in.

    It is off by default (see ``test_auth_failure_spike_disabled_by_default``),
    so this test enables it explicitly.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.auth_failure_spike.enabled = True
    cfg.rules.auth_failure_spike.window_sec = 60
    cfg.rules.auth_failure_spike.threshold_count = 50
    cfg.rules.auth_failure_spike.cooldown_sec = 1
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            for _ in range(60):
                handler.queue.put_nowait(
                    _fake_event(
                        "auth_failure",
                        remote_ip="1.2.3.4",
                        key_prefix="abc123",
                    )
                )
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1
        finally:
            await engine.stop()


async def test_auth_failure_spike_disabled_by_default(monkeypatch):
    """A flood of auth failures must not page under the built-in config.

    Bad keys are internet background noise; the per-IP blocklist handles a
    repeat offender. The ``auth_failure`` records still flow through the
    handler — only the Slack page is gone.

    Synchronization is by *tracer*, not by sleeping. ``queue.empty()`` turns
    true the moment the drain loop dequeues the last record, before it has run
    the rules over it, so emptiness alone would let the assertion land early.
    Instead the flood is followed by records that trip the failed-request-rate
    rule, and the test waits for that alert: the drain loop is strictly FIFO
    and awaits every rule per record, so its arrival proves all 120 auth
    records were fully processed. It also proves the engine was alive — a
    bare "nothing fired" assertion would pass just as well on a dead one.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    assert cfg.rules.auth_failure_spike.enabled is False
    # The tracer rule, left on deliberately; the rest muted to keep the alert
    # stream unambiguous.
    cfg.rules.failed_request_rate.window_sec = 60
    cfg.rules.failed_request_rate.threshold_pct = 5.0
    cfg.rules.failed_request_rate.min_samples = 10
    cfg.rules.failed_request_rate.cooldown_sec = 1
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False

    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # Well past the default threshold of 50 in a 60-second window.
            for _ in range(120):
                handler.queue.put_nowait(
                    _fake_event(
                        "auth_failure",
                        remote_ip="1.2.3.4",
                        key_prefix="abc123",
                    )
                )
            # The tracer, queued behind the flood.
            for _ in range(10):
                handler.queue.put_nowait(_fake_record(200, path="/v1/messages"))
            for _ in range(2):
                handler.queue.put_nowait(
                    _fake_record(500, provider="anthropic", path="/v1/messages")
                )
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1, "tracer never fired; engine not draining"
            titles = [call.args[1] for call in mock_alert.await_args_list]
            assert "Auth failure spike" not in titles, titles
        finally:
            await engine.stop()


async def test_auth_ip_blocked_fires_on_a_single_block(monkeypatch):
    """One block pages under the built-in config -- the companion rule is on.

    ``auth_failure_spike`` treats bad keys as background noise and stays off.
    The blocklist actually refusing a source is the opposite: a discrete
    decision at a high threshold, naming an address, and reached by the
    deployment's own callers when a credential goes stale. Its default
    ``threshold_count`` of 1 has to make a single record a breach.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    assert cfg.rules.auth_ip_blocked.enabled is True
    assert cfg.rules.auth_ip_blocked.threshold_count == 1
    cfg.rules.auth_ip_blocked.cooldown_sec = 1
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False

    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            handler.queue.put_nowait(
                _fake_event(
                    "auth_ip_blocked",
                    ip_bucket="203.0.113.7",
                    threshold=200,
                    window_sec=86400,
                    block_seconds=86400,
                )
            )
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1
            titles = [call.args[1] for call in mock_alert.await_args_list]
            assert "Auth-failure blocklist refusing a source" in titles, titles
            # The blocked bucket and the remedy travel with the alert: the fix
            # is not deducible from the title, since a corrected key does not
            # lift the block.
            ctx = mock_alert.await_args_list[0].args[2]
            assert ctx["ip_bucket"] == "203.0.113.7", ctx
            assert "/admin/auth-blocks" in json.dumps(ctx)
        finally:
            await engine.stop()


async def test_auth_ip_blocked_wave_delivers_one_named_message(monkeypatch):
    """A wave posts exactly one Slack message, and it names a real bucket.

    Patched at ``_post_to_slack``, not at ``alert_slack`` — the whole point is
    to run the real dedupe and cooldown. An earlier version of this test mocked
    ``alert_slack`` and asserted on the accumulated context of the *last* sink
    call, which is not the call that becomes a message: ``alert_on_transition``
    reports every breached evaluation, and ``alert_slack`` then drops the
    repeats inside ``cooldown_sec``. So it was asserting on a payload no
    operator would ever receive, and would have passed no matter what the
    delivered message said (Codex's finding).
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.auth_ip_blocked.cooldown_sec = 3600
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False

    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    posted: list[dict] = []

    async def _capture(_url, message, **_kwargs):
        posted.append(message)
        return True

    with patch("serving.observability.alerts._post_to_slack", new=_capture):
        await engine.start()
        try:
            for i in range(12):
                handler.queue.put_nowait(
                    _fake_event(
                        "auth_ip_blocked",
                        ip_bucket=f"198.51.100.{i}",
                        block_seconds=86400,
                    )
                )
            for _ in range(200):
                if posted:
                    break
                await asyncio.sleep(0.01)

            # One message for the wave, not twelve.
            assert len(posted) == 1, posted
            body = json.dumps(posted[0])
            assert "Auth-failure blocklist refusing a source" in body
            # It names the block that opened the incident -- the first one --
            # rather than an aggregate the cooldown would never have delivered.
            assert "198.51.100.0" in body, body
            # And it says where the live full list is, which is what makes one
            # named block a sufficient message.
            assert "/admin/auth-blocks" in body, body
        finally:
            await engine.stop()


async def test_auth_ip_blocked_closes_without_announcing_a_recovery(monkeypatch):
    """The block outlasts the records, so no close this rule reaches is news.

    ``utils/auth_failure_blocklist.py`` emits one record per blocking
    *transition* and then returns early for an already-blocked bucket, while the
    block stands for ``auth_failure_block_duration_sec`` (a day by default) --
    orders of magnitude longer than this rule's staleness bound. The silence
    that follows a block is therefore guaranteed rather than informative, and a
    "Recovered (no recent samples)" card would read as though the source had
    been let back in while it is still being refused.

    Driven through the real rule and the real ``alert_slack``, not a mocked
    transition: the card this suppresses is emitted by the sweep, which is
    handed a bare key, so the opt-out only works if it survives the trip from
    the rule into the tracker.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig().rules.auth_ip_blocked
    rule = AuthIpBlockedRule(cfg)

    posted: list[str] = []

    async def _capture(_url, message, **_kwargs):
        posted.append(message)
        return True

    clock = [1_000.0]
    monkeypatch.setattr("serving.observability.alerts.time.time", lambda: clock[0])

    with patch("serving.observability.alerts._post_to_slack", new=_capture):
        await rule.on_record(
            _fake_event("auth_ip_blocked", ip_bucket="203.0.113.7", block_seconds=86400)
        )
        # The breach card is untouched -- it is the whole point of the rule.
        assert len(posted) == 1, posted
        assert alerts_module._EMOJI[alerts_module.AlertSeverity.WARN] in posted[0]
        assert "Auth-failure blocklist refusing a source" in posted[0]

        # No further blocking transitions: the records stop long before the
        # block does, which is exactly what the sweep would call a recovery.
        clock[0] += cfg.window_sec * 2 + 1
        await sweep_stale_breaches()

    assert len(posted) == 1, posted
    # Silently, though -- the incident is closed, not left firing forever with a
    # staleness bound and a silence registration behind it.
    assert not alerts_module._TRANSITIONS.is_firing("auth_ip_blocked")
    assert "auth_ip_blocked" not in alerts_module._TRANSITIONS._bounds
    assert "auth_ip_blocked" not in alerts_module._SILENT_RESOLUTIONS


async def test_auth_ip_blocked_can_be_turned_off(monkeypatch):
    """``enabled: false`` leaves the log record as the only trace.

    Synchronized by tracer, not by sleeping, for the reason spelled out in
    ``test_auth_failure_spike_disabled_by_default``.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.rules.auth_ip_blocked.enabled = False
    # The tracer rule, left on deliberately.
    cfg.rules.failed_request_rate.window_sec = 60
    cfg.rules.failed_request_rate.threshold_pct = 5.0
    cfg.rules.failed_request_rate.min_samples = 10
    cfg.rules.failed_request_rate.cooldown_sec = 1
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False

    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            for i in range(5):
                handler.queue.put_nowait(
                    _fake_event("auth_ip_blocked", ip_bucket=f"198.51.100.{i}")
                )
            for _ in range(10):
                handler.queue.put_nowait(_fake_record(200, path="/v1/messages"))
            for _ in range(2):
                handler.queue.put_nowait(
                    _fake_record(500, provider="anthropic", path="/v1/messages")
                )
            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1, "tracer never fired; engine not draining"
            titles = [call.args[1] for call in mock_alert.await_args_list]
            assert "Auth-failure blocklist refusing a source" not in titles, titles
        finally:
            await engine.stop()


async def test_auth_ip_blocked_wiring_from_the_real_blocklist(monkeypatch):
    """The real blocking transition reaches the engine and pages.

    The other tests in this group inject synthetic ``auth_ip_blocked`` records,
    so they would keep passing if the blocklist's own log record never arrived
    -- it is emitted by ``serving.utils.auth_failure_blocklist``, which reaches
    the engine only by propagating to the root logger that ``bootstrap.py``
    attaches the handler to. This drives ``record_auth_failure`` for real and
    asserts the alert names the bucket it actually blocked.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.config.settings import settings
    from serving.observability.alerts import reset_dedupe_state
    from serving.utils.auth_failure_blocklist import (
        record_auth_failure,
        reset_auth_failure_block_state,
    )

    reset_dedupe_state()
    reset_auth_failure_block_state()

    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    monkeypatch.setattr(settings, "auth_failure_block_threshold", 2)
    monkeypatch.setattr(settings, "auth_failure_block_window_sec", 100)
    monkeypatch.setattr(settings, "auth_failure_block_duration_sec", 1000)
    monkeypatch.setattr(settings, "auth_failure_block_exempt_ips", "")

    cfg = AlertConfig()
    cfg.rules.auth_ip_blocked.cooldown_sec = 1
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False

    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    # Where bootstrap.py puts it, which is the whole point of this test.
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with patch(
            "serving.observability.alerts.alert_slack",
            new=AsyncMock(),
        ) as mock_alert:
            await engine.start()
            try:
                assert await record_auth_failure("203.0.113.99") is False
                assert await record_auth_failure("203.0.113.99") is True  # the transition

                await _drain_until(handler, mock_alert)
                blocked = [
                    call
                    for call in mock_alert.await_args_list
                    if call.args[1] == "Auth-failure blocklist refusing a source"
                ]
                assert blocked, mock_alert.await_args_list
                ctx = blocked[-1].args[2]
                assert ctx["ip_bucket"] == "203.0.113.99", ctx
                assert ctx["block_seconds"] == 1000, ctx
            finally:
                await engine.stop()
    finally:
        root.removeHandler(handler)
        reset_auth_failure_block_state()


async def test_unresolved_auth_block_transition_reaches_alert(monkeypatch):
    """The coarse unresolved block is visible to the existing block alert."""
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.config.settings import settings
    from serving.observability.alerts import reset_dedupe_state
    from serving.utils.auth_failure_blocklist import (
        record_auth_failure,
        reset_auth_failure_block_state,
    )
    from serving.utils.request_ip import ClientIpInfo

    reset_dedupe_state()
    reset_auth_failure_block_state()

    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_threshold", 2)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_window_sec", 100)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_duration_sec", 1000)

    cfg = AlertConfig()
    cfg.rules.auth_ip_blocked.cooldown_sec = 1
    cfg.rules.failed_request_rate.enabled = False
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False

    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )
    unresolved = ClientIpInfo(
        client_ip="unknown",
        peer_ip="10.0.0.2",
        source="unknown",
        trusted_proxy_headers=False,
        resolved=False,
    )

    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with patch(
            "serving.observability.alerts.alert_slack",
            new=AsyncMock(),
        ) as mock_alert:
            await engine.start()
            try:
                assert await record_auth_failure(unresolved) is False
                assert await record_auth_failure(unresolved) is True

                await _drain_until(handler, mock_alert)
                blocked = [
                    call
                    for call in mock_alert.await_args_list
                    if call.args[1] == "Auth-failure blocklist refusing a source"
                ]
                assert blocked, mock_alert.await_args_list
                context = blocked[-1].args[2]
                assert context["ip_bucket"] == "unresolved-global"
                assert "trusted-proxy" in context["remedy"]
                assert "not listed" in context["all_active_blocks"]
            finally:
                await engine.stop()
    finally:
        root.removeHandler(handler)
        reset_auth_failure_block_state()


async def test_concurrency_rejected_never_alerts(monkeypatch):
    """A user exhausting its quota/concurrency must never page Slack.

    Even a large spike of ``concurrency_rejected`` events (which would have
    tripped the removed ``concurrency_exhausted`` rule) must produce zero
    Slack alerts: per-user 429 rate limiting is expected, not a service fault.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()

    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            for i in range(110):
                handler.queue.put_nowait(
                    _fake_event(
                        "concurrency_rejected",
                        user_id=f"user{i % 5}",
                        role="free",
                    )
                )
            # Wait for the engine to drain every queued record, then assert the
            # queue really is empty so a still-backlogged queue can't make the
            # "no alerts" check pass spuriously.
            for _ in range(100):
                if handler.queue.empty():
                    break
                await asyncio.sleep(0.01)
            assert handler.queue.empty(), "Queue was not fully drained"
            await asyncio.sleep(0.05)
            assert mock_alert.await_count == 0
        finally:
            await engine.stop()


class _FakeOpStore:
    """Stands in for the operational store; ``rows`` may be swapped per sweep.

    ``quota_context`` is what ``get_quota_context_for_user`` returns — the
    lookup the job uses to tell a user who *recovered* (cap raised) from one who
    became *unobservable* (suspended, key revoked). Non-empty by default: the
    account still resolves a cap.
    """

    def __init__(self, rows, quota_context=None):
        self.rows = rows
        self.calls = 0
        self.context_calls: list[str] = []
        self.quota_context = (
            [{"id": "k1", "user_id": "u1", "quota_daily_cost_usd": 20.0, "role": "free"}]
            if quota_context is None
            else quota_context
        )

    async def query_users_at_daily_quota(self, *, limit: int = 500):
        self.calls += 1
        return self.rows

    async def get_quota_context_for_user(self, user_id: str):
        self.context_calls.append(user_id)
        if isinstance(self.quota_context, Exception):
            raise self.quota_context
        return self.quota_context


async def test_user_cost_overrun_job_fires(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alert_rules import UserCostOverrunJob
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.cost.user_overrun.cooldown_sec = 1
    # (user_id, role, spend, their own key's cap) — 19.991 against a 20.00 cap
    # is what the gate refusing a request actually looks like, since it
    # pre-charges the estimate. Exactly 19.99 is not refused: 19.99 + 0.01
    # equals the cap.
    op_store = _FakeOpStore([("u1", "free", 19.991, 20.0)])

    job = UserCostOverrunJob(cfg.cost.user_overrun, op_store)

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await job.run()
        assert mock_alert.await_count == 1
        args, _ = mock_alert.call_args
        # The card has to name the user and the cap that was enforced on them,
        # not a role threshold: two "free" users can have different caps.
        assert "u1" in args[1]
        context = args[2]
        assert context["user_id"] == "u1"
        assert context["role"] == "free"
        assert context["spend"] == "$19.99"
        assert context["quota"] == "$20.00"
        assert "note" not in context


async def test_user_cost_overrun_job_alerts_once_per_user_per_day(monkeypatch):
    """Repeated sweeps over the same user send one message, not one per sweep.

    Exercises the real dedupe (``alert_slack`` is not patched here), which is
    what the per-day guarantee actually rests on: the key embeds the UTC day
    and the cooldown is 24h.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alert_rules import UserCostOverrunJob
    from serving.observability.alerts import reset_dedupe_state, reset_transition_state

    reset_dedupe_state()
    reset_transition_state()

    cfg = AlertConfig()
    assert cfg.cost.user_overrun.cooldown_sec == 86400
    op_store = _FakeOpStore([("u1", "free", 20.05, 20.0)])
    job = UserCostOverrunJob(cfg.cost.user_overrun, op_store)

    with patch(
        "serving.observability.alerts._post_to_slack",
        new=AsyncMock(return_value=True),
    ) as mock_post:
        for _ in range(3):
            await job.run()

    assert mock_post.await_count == 1
    assert op_store.calls == 3


async def test_user_cost_overrun_job_holds_alert_open_when_key_revoked(monkeypatch):
    """A user who becomes *unobservable* mid-day is still reported as breached.

    The query only sees active users holding active keys. Suspending the user
    or revoking the key removes the row, and with nothing observing the
    incident the stale sweep would post a "Recovered" card for an account that
    is still capped out. The job confirms the account no longer resolves —
    ``get_quota_context_for_user`` comes back empty, exactly as it does for the
    enforcer — and only then re-asserts, flagged as stale.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alert_rules import UserCostOverrunJob
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.cost.user_overrun.cooldown_sec = 0  # every sweep reaches the sink
    op_store = _FakeOpStore([("u1", "pro", 80.05, 80.0)])
    job = UserCostOverrunJob(cfg.cost.user_overrun, op_store)

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await job.run()
        # The key is revoked between sweeps: the user vanishes from the query,
        # and now resolves no cap anywhere.
        op_store.rows = []
        op_store.quota_context = []
        await job.run()

        assert mock_alert.await_count == 2
        # Both are breach cards for the same incident — no "Recovered".
        first_call, second_call = mock_alert.call_args_list
        assert first_call.args[1] == second_call.args[1]
        assert "Recovered" not in second_call.args[1]
        # The second carries the last known figures, and says they are stale.
        held = second_call.args[2]
        assert held["spend"] == "$80.05"
        assert held["quota"] == "$80.00"
        assert held["over_by"] == "$0.05"
        assert "no longer active" in held["note"]
    assert op_store.context_calls == ["u1"]


async def test_user_cost_overrun_job_stops_asserting_when_the_cap_is_raised(monkeypatch):
    """Raising the cap ends the incident; it must not produce repeat cards.

    This is the regression the latch originally caused. An operator raising the
    quota is the routine response to this very alert, and it is by far the most
    likely reason a user leaves the result set — far likelier than suspension.
    Re-asserting without asking why produced repeat breach cards quoting the
    *old* cap, annotated "user or key is no longer active", which for an account
    that is plainly active is a false statement; and it held the incident open
    until the UTC day rolled instead of closing it shortly after the fix.

    The user still resolves through ``get_quota_context_for_user``, so the job
    drops the latch and asserts nothing further. The stale sweep then closes the
    incident, exactly where it closed before this job latched at all.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alert_rules import UserCostOverrunJob
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.cost.user_overrun.cooldown_sec = 0  # every sweep would reach the sink
    op_store = _FakeOpStore([("u1", "pro", 80.05, 80.0)])
    job = UserCostOverrunJob(cfg.cost.user_overrun, op_store)

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await job.run()
        # The operator raises the cap 80 -> 200. The user drops out of the
        # query, but their account still resolves a cap through the key.
        op_store.rows = []
        op_store.quota_context = [{"id": "k1", "quota_daily_cost_usd": 200.0}]
        await job.run()
        await job.run()

    # One card, from the sweep that actually observed the breach.
    assert mock_alert.await_count == 1
    assert "note" not in mock_alert.call_args.args[2]
    # Re-checked once on the sweep they left, then forgotten entirely.
    assert op_store.context_calls == ["u1"]
    assert job._latched == {}


async def test_user_cost_overrun_job_never_claims_inactive_when_the_recheck_fails(monkeypatch):
    """A failed re-check holds the incident but must not assert a status.

    Holding is the safe side — a false "Recovered" on a capped-out account is
    the worse card — but the card cannot say "no longer active", because that is
    precisely what the sweep failed to establish.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alert_rules import UserCostOverrunJob
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.cost.user_overrun.cooldown_sec = 0
    op_store = _FakeOpStore([("u1", "pro", 80.05, 80.0)])
    job = UserCostOverrunJob(cfg.cost.user_overrun, op_store)

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await job.run()
        op_store.rows = []
        op_store.quota_context = RuntimeError("pool exhausted")
        await job.run()

    assert mock_alert.await_count == 2
    held = mock_alert.call_args_list[1].args[2]
    assert "no longer active" not in held["note"]
    assert "could not be re-checked" in held["note"]
    # Still latched, so the next healthy sweep gets to decide properly.
    assert "u1" in job._latched


async def test_user_cost_overrun_boundary_card_is_not_self_contradictory(monkeypatch):
    """$19.991 against a $20.00 cap is a refusal, and must not read as "-$0.01".

    The predicate that selects these users includes the gate's optimistic
    pre-charge, so the boundary row is genuinely *under* the cap in raw spend.
    Signing ``spend - quota`` renders that as a negative overage on a card
    titled "Daily cost quota consumed", which an operator reads as a bug.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alert_rules import UserCostOverrunJob
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    op_store = _FakeOpStore([("u1", "free", 19.991, 20.0)])
    job = UserCostOverrunJob(cfg.cost.user_overrun, op_store)

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await job.run()

    card = mock_alert.call_args.args[2]
    assert card["spend"] == "$19.99"
    assert card["quota"] == "$20.00"
    assert card["over_by"] == "$0.00 (at cap)"
    assert "-" not in card["over_by"]


async def test_user_cost_overrun_job_forgets_latched_users_on_day_rollover(monkeypatch):
    """Yesterday's held-open users are dropped so the sweep can close them."""
    from serving.observability.alert_rules import UserCostOverrunJob

    cfg = AlertConfig()
    op_store = _FakeOpStore([("u1", "pro", 80.05, 80.0)])
    job = UserCostOverrunJob(cfg.cost.user_overrun, op_store)

    with patch("serving.observability.alerts.alert_slack", new=AsyncMock()):
        await job.run()
        assert "u1" in job._latched
        # Pretend the UTC day rolled over while the user stayed at their cap.
        job._latched_day = "1999-01-01"
        op_store.rows = []
        await job.run()

    # Nothing re-asserted: the incident key changed with the day, and the
    # stale sweep is what retires yesterday's. The rollover clears the latch
    # before anything is re-checked, so it costs no store round-trip either.
    assert job._latched == {}
    assert op_store.context_calls == []


class _FakeLogStore:
    def __init__(self, spends):
        self._spends = spends

    async def query_provider_hourly_spend(self, hour_iso):
        return self._spends


async def test_provider_hourly_spend_job_fires(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alert_rules import ProviderHourlySpendJob
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()

    cfg = AlertConfig()
    cfg.cost.provider_hourly_spend.budgets = {"openai": 100.0}
    cfg.cost.provider_hourly_spend.cooldown_sec = 1
    log_store = _FakeLogStore({"openai": 150.0, "anthropic": 25.0})

    job = ProviderHourlySpendJob(cfg.cost.provider_hourly_spend, log_store)

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await job.run()
        # only openai exceeded budget
        assert mock_alert.await_count == 1
        args, _ = mock_alert.call_args
        assert "openai" in args[1]


# ---------------------------------------------------------------------------
# PendingPrefixCacheLeakRule
# ---------------------------------------------------------------------------


def _make_eviction_record(
    request_id: str = "r",
    age_sec: int = 400,
    *,
    reason: str = "ttl",
) -> logging.LogRecord:
    """Build a synthetic prefix-cache eviction log record for rule tests."""
    rec = logging.LogRecord(
        name="routing.routewise.prefix_cache_pending",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="routewise_prefix_cache_entry_evicted",
        args=None,
        exc_info=None,
    )
    rec.event = "routewise_prefix_cache_entry_evicted"
    rec.request_id = request_id
    rec.age_sec = age_sec
    rec.idle_sec = 301
    rec.reason = reason
    rec.pending_count = 42
    rec.capacity = 10_000
    return rec


def test_pending_prefix_cache_leak_config_parses() -> None:
    """The Pydantic config accepts the documented fields with documented defaults."""
    from serving.observability.alert_config import PendingPrefixCacheLeakConfig

    cfg = PendingPrefixCacheLeakConfig()
    assert cfg.enabled is True
    assert cfg.window_sec == 600
    assert cfg.threshold_count == 20
    assert cfg.cooldown_sec == 3600

    explicit = PendingPrefixCacheLeakConfig(
        enabled=False,
        window_sec=120,
        threshold_count=5,
        cooldown_sec=60,
    )
    assert explicit.enabled is False
    assert explicit.window_sec == 120
    assert explicit.threshold_count == 5
    assert explicit.cooldown_sec == 60


async def test_pending_prefix_cache_leak_rule_fires_above_threshold() -> None:
    """The rule fires once the in-window count exceeds threshold_count."""
    from serving.observability.alert_config import PendingPrefixCacheLeakConfig
    from serving.observability.alert_rules import PendingPrefixCacheLeakRule

    cfg = PendingPrefixCacheLeakConfig(
        enabled=True,
        window_sec=600,
        threshold_count=20,
        cooldown_sec=0,
    )
    rule = PendingPrefixCacheLeakRule(cfg)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for i in range(20):
            await rule.on_record(_make_eviction_record(request_id=f"r{i}"))
        await rule.on_record(_make_eviction_record(request_id="cap", reason="size_cap"))

    assert mock_alert.await_count >= 1
    payload = mock_alert.call_args_list[0].args[2]
    assert payload["evicted_count"] == 21
    assert payload["window_sec"] == 600
    assert payload["ttl_count"] == 20
    assert payload["size_cap_count"] == 1
    assert payload["max_age_sec"] == 400
    assert payload["max_idle_sec"] == 301
    assert payload["max_pending_count"] == 42
    assert payload["capacity"] == 10_000


def test_pending_prefix_cache_eviction_fields_survive_log_formatters() -> None:
    """Operators retain eviction cause and pressure in JSON and plain logs."""
    from serving.utils.logging import JsonFormatter, PlainFormatter

    record = _make_eviction_record(reason="size_cap")
    payload = json.loads(JsonFormatter().format(record))
    plain = PlainFormatter("%(message)s").format(record)

    assert payload["reason"] == "size_cap"
    assert payload["age_sec"] == 400
    assert payload["idle_sec"] == 301
    assert payload["pending_count"] == 42
    assert payload["capacity"] == 10_000
    assert 'reason="size_cap"' in plain
    assert "pending_count=42" in plain
    assert "capacity=10000" in plain


async def test_pending_prefix_cache_leak_rule_does_not_fire_at_threshold() -> None:
    """At exactly threshold_count events the rule stays silent (strict >)."""
    from serving.observability.alert_config import PendingPrefixCacheLeakConfig
    from serving.observability.alert_rules import PendingPrefixCacheLeakRule

    cfg = PendingPrefixCacheLeakConfig(
        enabled=True,
        window_sec=600,
        threshold_count=20,
        cooldown_sec=0,
    )
    rule = PendingPrefixCacheLeakRule(cfg)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for i in range(20):
            await rule.on_record(_make_eviction_record(request_id=f"r{i}"))

    assert mock_alert.await_count == 0


async def test_pending_prefix_cache_leak_rule_ignores_retired_event() -> None:
    """The retired pending-decision event must not advance the window."""
    from serving.observability.alert_config import PendingPrefixCacheLeakConfig
    from serving.observability.alert_rules import PendingPrefixCacheLeakRule

    cfg = PendingPrefixCacheLeakConfig(
        enabled=True,
        window_sec=600,
        threshold_count=1,
        cooldown_sec=0,
    )
    rule = PendingPrefixCacheLeakRule(cfg)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        rec = _make_eviction_record()
        rec.event = "routewise_decision_evicted"
        await rule.on_record(rec)
        await rule.on_record(rec)

    assert mock_alert.await_count == 0


async def test_pending_prefix_cache_leak_rule_disabled_does_not_fire() -> None:
    """When disabled the rule never invokes alert_slack."""
    from serving.observability.alert_config import PendingPrefixCacheLeakConfig
    from serving.observability.alert_rules import PendingPrefixCacheLeakRule

    cfg = PendingPrefixCacheLeakConfig(
        enabled=False,
        window_sec=600,
        threshold_count=0,
        cooldown_sec=0,
    )
    rule = PendingPrefixCacheLeakRule(cfg)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for i in range(10):
            await rule.on_record(_make_eviction_record(request_id=f"r{i}"))

    assert mock_alert.await_count == 0


# ----------------------------------------------------------------------
# TrackedTaskFailureRateRule
# ----------------------------------------------------------------------


def _make_tracked_record(task_name: str, success: bool) -> logging.LogRecord:
    """Build a synthetic tracked_task_completed log record."""
    record = logging.LogRecord(
        name="serving.observability.tracked_tasks",
        level=logging.INFO if success else logging.WARNING,
        pathname=__file__,
        lineno=0,
        msg="tracked_task_completed",
        args=(),
        exc_info=None,
    )
    record.event = "tracked_task_completed"
    record.task_name = task_name
    record.success = success
    return record


def test_tracked_task_failure_rate_config_parses_yaml_defaults() -> None:
    """The Pydantic model accepts the spec's default values."""
    from serving.observability.alert_config import TrackedTaskFailureRateConfig

    cfg = TrackedTaskFailureRateConfig(
        enabled=True,
        window_sec=300,
        threshold_pct=5.0,
        min_samples=50,
        cooldown_sec=1800,
    )
    assert cfg.enabled is True
    assert cfg.window_sec == 300
    assert cfg.threshold_pct == 5.0
    assert cfg.min_samples == 50
    assert cfg.cooldown_sec == 1800


async def test_failure_rate_rule_fires_per_task_name() -> None:
    """A failing task_name fires; an unrelated task_name with low failures does not."""
    from serving.observability.alert_config import TrackedTaskFailureRateConfig
    from serving.observability.alert_rules import TrackedTaskFailureRateRule

    cfg = TrackedTaskFailureRateConfig(
        enabled=True,
        window_sec=600,
        threshold_pct=5.0,
        min_samples=50,
        cooldown_sec=0,
    )
    rule = TrackedTaskFailureRateRule(cfg)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        # 100 records for request_log: 10 fail (10% > 5% threshold).
        for i in range(100):
            await rule.on_record(_make_tracked_record("request_log", success=(i >= 10)))
        # 100 records for cost_increment: 1 fails (1% < 5% threshold).
        for i in range(100):
            await rule.on_record(_make_tracked_record("cost_increment", success=(i != 0)))

    triggered_names = [call.args[2]["task_name"] for call in mock_alert.call_args_list]
    assert "request_log" in triggered_names
    assert "cost_increment" not in triggered_names


async def test_failure_rate_rule_skips_when_disabled() -> None:
    """A disabled rule never fires."""
    from serving.observability.alert_config import TrackedTaskFailureRateConfig
    from serving.observability.alert_rules import TrackedTaskFailureRateRule

    cfg = TrackedTaskFailureRateConfig(
        enabled=False,
        window_sec=300,
        threshold_pct=5.0,
        min_samples=1,
        cooldown_sec=0,
    )
    rule = TrackedTaskFailureRateRule(cfg)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        for _ in range(10):
            await rule.on_record(_make_tracked_record("anything", success=False))
    assert mock_alert.await_count == 0


async def test_failure_rate_rule_skips_below_min_samples() -> None:
    """Below min_samples completions, the rule never fires."""
    from serving.observability.alert_config import TrackedTaskFailureRateConfig
    from serving.observability.alert_rules import TrackedTaskFailureRateRule

    cfg = TrackedTaskFailureRateConfig(
        enabled=True,
        window_sec=300,
        threshold_pct=5.0,
        min_samples=50,
        cooldown_sec=0,
    )
    rule = TrackedTaskFailureRateRule(cfg)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        # 49 failures (below min_samples=50): no alert.
        for _ in range(49):
            await rule.on_record(_make_tracked_record("request_log", success=False))
    assert mock_alert.await_count == 0


@pytest.mark.asyncio
async def test_rate_rule_reports_recovery_once_the_breach_clears(monkeypatch):
    """The point of the wiring: a breach that ends must close its incident.

    Before this, the rule returned silently the moment the rate dropped back —
    the recovery was observable and discarded, which is why every gateway alert
    was fire-only and why feeding them to the control plane would have left
    incidents open forever.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    # Production waits out a settling period before closing so a metric sitting
    # on its threshold cannot flap; here it would just make the test sleep.
    monkeypatch.setattr(alerts_module._TRANSITIONS, "clear_after_sec", 0.0)

    cfg = AlertConfig()
    cfg.rules.failed_request_rate.enabled = True
    cfg.rules.failed_request_rate.min_samples = 4
    cfg.rules.failed_request_rate.threshold_pct = 40.0
    cfg.rules.failed_request_rate.cooldown_sec = 0
    cfg.rules.fivexx_rate.enabled = False
    cfg.rules.p95_latency_per_provider.enabled = False
    cfg.rules.auth_failure_spike.enabled = False

    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(
        handler=handler,
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )
    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine.start()
        try:
            # Breach: 3 of 4 failed.
            handler.queue.put_nowait(_fake_record(200))
            for _ in range(3):
                handler.queue.put_nowait(_fake_record(500, provider="anthropic"))
            await _drain_until(handler, mock_alert)
            first_sends = mock_alert.await_count
            assert first_sends >= 1
            assert mock_alert.await_args.kwargs.get("status", "firing") == "firing"

            # Healthy traffic pushes the window back under the threshold.
            for _ in range(20):
                handler.queue.put_nowait(_fake_record(200))

            def resolutions() -> list[object]:
                return [
                    c for c in mock_alert.await_args_list if c.kwargs.get("status") == "resolved"
                ]

            for _ in range(100):
                if resolutions():
                    break
                await asyncio.sleep(0.02)

            # Exactly one close, however many times the breach repeated: repeats
            # advance the incident's occurrence count, the close ends it.
            assert len(resolutions()) == 1
            assert mock_alert.await_args.kwargs["status"] == "resolved"
            # Same dedupe key, or the control plane would open a second
            # incident instead of closing the first.
            assert mock_alert.await_args.kwargs["dedupe_key"] == "failed_request_rate"
        finally:
            await engine.stop()


@pytest.mark.asyncio
async def test_sweep_closes_breaches_nothing_evaluates_any_more(monkeypatch):
    """Two breach classes never re-evaluate themselves and would stay open forever.

    A record-driven rule whose traffic stops entirely, and the budget jobs whose
    incident key embeds the day or hour so the previous period is never observed
    again. The scheduled sweep is what closes both.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    monkeypatch.setattr(alerts_module._TRANSITIONS, "stale_after_sec", 1.0)

    engine = AlertEngine(
        handler=AlertingLogHandler(maxsize=10),
        config=AlertConfig(),
        scheduler=None,
        op_store=None,
        log_store=None,
    )
    alerts_module._TRANSITIONS.observe(
        "cost_overrun:4711:2026-07-27", breached=True, now=time.time() - 10
    )

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(),
    ) as mock_alert:
        await engine._sweep_stale_breaches()

    assert mock_alert.await_count == 1
    assert mock_alert.await_args.kwargs["status"] == "resolved"
    assert mock_alert.await_args.kwargs["dedupe_key"] == "cost_overrun:4711:2026-07-27"
    assert not alerts_module._TRANSITIONS.is_firing("cost_overrun:4711:2026-07-27")


@pytest.mark.asyncio
async def test_sweep_keeps_closing_after_one_resolution_fails(monkeypatch):
    """One stuck resolution must not strand every other open incident."""
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    monkeypatch.setattr(alerts_module._TRANSITIONS, "stale_after_sec", 1.0)
    engine = AlertEngine(
        handler=AlertingLogHandler(maxsize=10),
        config=AlertConfig(),
        scheduler=None,
        op_store=None,
        log_store=None,
    )
    for key in ("a", "b"):
        alerts_module._TRANSITIONS.observe(key, breached=True, now=time.time() - 10)

    with patch(
        "serving.observability.alerts.alert_slack",
        new=AsyncMock(side_effect=[RuntimeError("slack down"), True]),
    ) as mock_alert:
        await engine._sweep_stale_breaches()

    assert mock_alert.await_count == 2


class TestAuthFailureSpikeNamesWhoAndWhere:
    """A spike alert has to answer "where from" and "whose", not just "how many".

    An operator who opens the card wants an address to block and an account to
    repair. A count and a window name neither, which is what left the page
    unactionable.
    """

    @staticmethod
    def _rule(**overrides):
        from serving.observability.alert_rules import AuthFailureSpikeRule

        cfg = AlertConfig().rules.auth_failure_spike
        cfg.enabled = True
        cfg.window_sec = 60
        cfg.threshold_count = 3
        for key, value in overrides.items():
            setattr(cfg, key, value)
        return AuthFailureSpikeRule(cfg)

    @staticmethod
    async def _feed(rule, records):
        """Drive the rule and return the mocked transition calls."""
        with patch(
            "serving.observability.alert_rules.alert_on_transition",
            new=AsyncMock(),
        ) as mock_transition:
            for record in records:
                await rule.on_record(record)
            return mock_transition

    @staticmethod
    def _failure(**fields):
        fields.setdefault("reason", "invalid_api_key")
        fields.setdefault("ip_source", "socket")
        return _fake_event("auth_failure", **fields)

    async def test_breach_card_names_addresses_keys_accounts_and_paths(self):
        rule = self._rule()
        records = [
            self._failure(
                remote_ip="203.0.113.9",
                peer_ip="203.0.113.9",
                key_prefix="hyi-ab",
                path="/v1/chat/completions",
            )
            for _ in range(4)
        ]
        # One failure from a key this deployment did issue, whose owner is the
        # actionable half of the alert: a live account with a dead credential.
        records.append(
            self._failure(
                remote_ip="198.51.100.4",
                peer_ip="198.51.100.4",
                key_prefix="hyi-zz",
                path="/v1/models",
                user_id="01MONITOR",
                credential_state="revoked",
            )
        )

        mock_transition = await self._feed(rule, records)
        context = mock_transition.await_args.kwargs["context"]()

        assert context["count"] == 5
        assert context["distinct_ips"] == 2
        assert "203.0.113.9 (4)" in context["top_ips"]
        assert "hyi-ab (4)" in context["top_key_prefixes"]
        assert "invalid_api_key (5)" in context["failure_reasons"]
        assert "01MONITOR (revoked) (1)" in context["known_accounts"]
        assert "/v1/chat/completions (4)" in context["top_paths"]

    async def test_an_anonymous_wave_carries_no_empty_account_row(self):
        """A row reading "n/a" is worse than no row: it invites a second look."""
        rule = self._rule()
        mock_transition = await self._feed(
            rule,
            [self._failure(remote_ip="203.0.113.9", key_prefix="hyi-ab") for _ in range(4)],
        )
        context = mock_transition.await_args.kwargs["context"]()

        assert "known_accounts" not in context
        assert "top_paths" not in context

    async def test_forwarded_addresses_are_shown_against_the_sockets_they_came_on(self):
        """A spoofed ``X-Forwarded-For`` is how a source spreads across buckets.

        The reported addresses are only as trustworthy as the proxy that set
        them, so naming the socket they actually arrived on is what makes a
        forged hop visible.
        """
        rule = self._rule()
        mock_transition = await self._feed(
            rule,
            [
                self._failure(
                    remote_ip=f"203.0.113.{n}",
                    peer_ip="198.51.100.7",
                    ip_source="x-forwarded-for",
                    key_prefix="hyi-ab",
                )
                for n in range(5)
            ],
        )
        context = mock_transition.await_args.kwargs["context"]()

        assert context["distinct_ips"] == 5
        assert "198.51.100.7 (5)" in context["arrived_via_peers"]

    async def test_one_forwarded_failure_among_direct_ones_still_names_its_socket(self):
        """Forwarding is a property of a record, not of the window.

        A window holding a direct failure from A and a forwarded one from B
        through peer A has every peer address also appearing as somebody's
        reported address. Comparing the two sets over the window therefore finds
        nothing and drops the line — hiding the one forged hop it exists for.
        """
        rule = self._rule()
        records = [
            self._failure(remote_ip="203.0.113.9", peer_ip="203.0.113.9", ip_source="socket")
            for _ in range(4)
        ]
        records.append(
            self._failure(
                remote_ip="198.51.100.4",
                peer_ip="203.0.113.9",
                ip_source="x-forwarded-for",
            )
        )

        mock_transition = await self._feed(rule, records)
        context = mock_transition.await_args.kwargs["context"]()

        # The socket the forged hop arrived on, counted once — not five times,
        # which would name the four direct failures as forwarded too.
        assert context["arrived_via_peers"] == "203.0.113.9 (1)"

    async def test_a_wholly_direct_window_names_no_peers(self):
        """Nothing was forwarded, so there is no second address to distrust."""
        rule = self._rule()
        mock_transition = await self._feed(
            rule,
            [
                self._failure(remote_ip="203.0.113.9", peer_ip="203.0.113.9", ip_source="socket")
                for _ in range(5)
            ],
        )

        assert "arrived_via_peers" not in mock_transition.await_args.kwargs["context"]()

    async def test_forwarding_is_inferred_when_a_record_omits_ip_source(self):
        """An older record still says the same thing, just less directly."""
        rule = self._rule()
        mock_transition = await self._feed(
            rule,
            [
                _fake_event(
                    "auth_failure",
                    reason="invalid_api_key",
                    remote_ip="198.51.100.4",
                    peer_ip="203.0.113.9",
                )
                for _ in range(5)
            ],
        )

        assert mock_transition.await_args.kwargs["context"]()["arrived_via_peers"] == (
            "203.0.113.9 (5)"
        )

    async def test_a_long_path_cannot_crowd_out_the_rest_of_the_card(self):
        rule = self._rule()
        mock_transition = await self._feed(
            rule,
            [self._failure(remote_ip="203.0.113.9", path="/v1/" + "a" * 4000) for _ in range(4)],
        )
        context = mock_transition.await_args.kwargs["context"]()

        assert "…" in context["top_paths"]
        assert len(context["top_paths"]) < 120

    async def test_recovery_card_describes_the_incident_not_the_empty_window(self):
        """By the time a spike resolves, the window it breached on is empty.

        Which is exactly why the recovery card used to name only the rule. The
        tally runs across the incident instead.
        """
        rule = self._rule()
        mock_transition = await self._feed(
            rule,
            [
                self._failure(
                    remote_ip="203.0.113.9",
                    key_prefix="hyi-ab",
                    user_id="01MONITOR",
                    credential_state="expired",
                )
                for _ in range(6)
            ],
        )
        summary = mock_transition.await_args.kwargs["resolution_context"]()

        # All six: the four that breached (threshold 3) plus the two that
        # arrived while the incident was open. A total smaller than the peak it
        # sits next to would just read as a bug.
        assert summary["failures_in_incident"] == "6"
        assert summary["peak_in_window"] == "6 per 60s"
        assert summary["distinct_ips"] == 1
        assert "203.0.113.9 (6)" in summary["top_ips"]
        assert "01MONITOR (expired) (6)" in summary["known_accounts"]
        assert summary["incident_duration_sec"] >= 0

    async def test_the_tally_is_handed_over_once_and_reset(self):
        """The next incident must not inherit this one's addresses."""
        rule = self._rule()
        mock_transition = await self._feed(
            rule, [self._failure(remote_ip="203.0.113.9") for _ in range(5)]
        )
        resolution_context = mock_transition.await_args.kwargs["resolution_context"]

        assert resolution_context()["distinct_ips"] == 1
        # Empty rather than a repeat: the alerts layer snapshots the first
        # answer for its retry path, so a second call has nothing left to say.
        assert resolution_context() == {}

    async def test_a_resolution_the_rule_never_saw_open_adds_nothing(self):
        """A restart mid-incident leaves no tally; zeroes would read as measured."""
        rule = self._rule()
        mock_transition = await self._feed(
            rule, [self._failure(remote_ip="203.0.113.9") for _ in range(2)]
        )

        assert mock_transition.await_args.kwargs["breached"] is False
        assert mock_transition.await_args.kwargs["resolution_context"]() == {}

    async def test_a_source_rotating_addresses_cannot_grow_the_tally(self):
        """An incident lasts as long as the spike; its tally must not."""
        from serving.observability.alert_rules import _MAX_TRACKED_OFFENDERS

        rule = self._rule()
        mock_transition = await self._feed(
            rule,
            [self._failure(remote_ip=f"203.0.113.{n}") for n in range(_MAX_TRACKED_OFFENDERS * 4)],
        )
        summary = mock_transition.await_args.kwargs["resolution_context"]()

        assert summary["distinct_ips"] == _MAX_TRACKED_OFFENDERS
        # The count is a floor, and the card says so rather than implying a
        # total the reader could size the incident from.
        assert "(capped)" in summary["failures_in_incident"]
        assert "(capped)" in summary["top_ips"]


# ----------------------------------------------------------------------
# ClientErrorBurstRule / StreamFailureRateRule
#
# Both exist because of a production RCA: 306 user-visible failures on one
# model over 14 days, on 14 of 14 days, and not one alert. A relayed upstream
# 400 is invisible to ``fivexx_rate``, too small a share of traffic for
# ``failed_request_rate``, and routed past the breaker on purpose so
# ``circuit_open`` can never see it either.
# ----------------------------------------------------------------------


#: Stand-in for the kind of text a relayed provider error carries: the caller's
#: own tool-call arguments, echoed back. It must never reach an alert payload.
_POISONED_DETAIL = (
    "Assistant tool call function.arguments must be valid JSON: "
    '{"credential": "swordfish-42", "query": "quarterly revenue"}'
)


def _make_client_error_record(
    endpoint_id: str = "sglang:10.0.0.7:30000",
    status: int = 400,
    detail: str = _POISONED_DETAIL,
) -> logging.LogRecord:
    """Build a record shaped like ``endpoint_health``'s client_error_skip_breaker."""
    rec = logging.LogRecord(
        name="routing.routers",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="client_error_skip_breaker",
        args=None,
        exc_info=None,
    )
    rec.event = "client_error_skip_breaker"
    rec.endpoint_id = endpoint_id
    rec.status = status
    rec.detail = detail
    return rec


#: Two routes sharing one provider's keys: the shape issue #1440 was about.
_KEY_POOL_ENDPOINT_A = "glm-4.6:zai-api"
_KEY_POOL_ENDPOINT_B = "glm-5.3-flash:zai-api"

_NO_ENDPOINT = object()


def _make_key_pool_exhaustion_record(
    endpoint_id: object = _KEY_POOL_ENDPOINT_A,
) -> logging.LogRecord:
    """Build a record shaped like endpoint_health's exhaustion skip event.

    Pass ``_NO_ENDPOINT`` to leave the attribute off entirely.
    """
    rec = logging.LogRecord(
        # The registry logs on the router's logger, not its own module's.
        name="routing.routers",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="key_pool_exhausted_skip_breaker",
        args=None,
        exc_info=None,
    )
    rec.event = "key_pool_exhausted_skip_breaker"
    if endpoint_id is not _NO_ENDPOINT:
        rec.endpoint_id = endpoint_id
    return rec


def _key_pool_rule(**overrides):
    """The rule on its shipped defaults (12 per 600s, 3600s cooldown) unless overridden."""
    from serving.observability.alert_config import KeyPoolExhaustionBurstConfig
    from serving.observability.alert_rules import KeyPoolExhaustionBurstRule

    return KeyPoolExhaustionBurstRule(KeyPoolExhaustionBurstConfig(**overrides))


@pytest.fixture
def key_pool_delivery(monkeypatch):
    """Run the real ``alert_slack`` dedupe and cooldown; capture only the transport.

    Patched at ``_post_to_slack`` for the reason given in
    ``test_auth_ip_blocked_wave_delivers_one_named_message``: the cooldown lives
    inside ``alert_slack``, so mocking that would assert on evaluations no
    operator ever receives. The webhook URL is synthetic and nothing is sent.

    Yields ``(posted, clock)``: the ``(dedupe_key, message)`` pairs that would
    have been posted, and a one-element list holding the time both the rule's
    window and the sink's cooldown read.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.example.invalid/key-pool")
    alerts_module.reset_dedupe_state()
    clock = [1_000_000.0]
    monkeypatch.setattr("serving.observability.alert_rules.time.time", lambda: clock[0])
    monkeypatch.setattr(alerts_module, "_monotonic", lambda: clock[0])

    posted: list[tuple[str, str]] = []

    async def _capture(_url, message, *, dedupe_key="", **_kwargs):
        posted.append((dedupe_key, message))
        return True

    with patch("serving.observability.alerts._post_to_slack", new=_capture):
        yield posted, clock
    alerts_module.reset_dedupe_state()


async def _feed_key_pool(rule, endpoint_id: object, count: int) -> None:
    for _ in range(count):
        await rule.on_record(_make_key_pool_exhaustion_record(endpoint_id))


def _make_stream_failed_record(
    model: str = "deepseek-v4-flash",
    error_type: str = "HTTPStatusError",
) -> logging.LogRecord:
    """Build a record shaped like completions_stream's stream_failed event."""
    rec = logging.LogRecord(
        name="serving.servers.routers.completions_stream",
        level=logging.ERROR,
        pathname="",
        lineno=0,
        msg=f"Stream failed for model={model} request_id=rid-1",
        args=None,
        exc_info=None,
    )
    rec.event = "stream_failed"
    rec.model = model
    rec.error_type = error_type
    return rec


def _client_error_rule(**overrides):
    from serving.observability.alert_config import ClientErrorBurstConfig
    from serving.observability.alert_rules import ClientErrorBurstRule

    defaults = {"enabled": True, "window_sec": 600, "threshold_count": 12, "cooldown_sec": 0}
    return ClientErrorBurstRule(ClientErrorBurstConfig(**{**defaults, **overrides}))


def _stream_failure_rule(**overrides):
    from serving.observability.alert_config import StreamFailureRateConfig
    from serving.observability.alert_rules import StreamFailureRateRule

    defaults = {"enabled": True, "window_sec": 600, "threshold_count": 8, "cooldown_sec": 0}
    return StreamFailureRateRule(StreamFailureRateConfig(**{**defaults, **overrides}))


def test_client_error_burst_config_parses() -> None:
    """The overlay's documented fields and defaults."""
    from serving.observability.alert_config import ClientErrorBurstConfig

    cfg = ClientErrorBurstConfig()
    assert cfg.enabled is True
    assert cfg.window_sec == 600
    assert cfg.threshold_count == 12
    assert cfg.cooldown_sec == 3600


async def test_client_error_burst_stays_silent_at_threshold() -> None:
    """Exactly ``threshold_count`` in-window is tolerated (strict ``>``)."""
    rule = _client_error_rule()

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(12):
            await rule.on_record(_make_client_error_record())

    assert mock_alert.await_count == 0


async def test_client_error_burst_fires_past_threshold_naming_the_endpoint() -> None:
    """The card carries what an operator acts on: endpoint, status, count."""
    rule = _client_error_rule()

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(12):
            await rule.on_record(_make_client_error_record())
        await rule.on_record(_make_client_error_record(status=422))

    assert mock_alert.await_count >= 1
    payload = mock_alert.call_args_list[0].args[2]
    assert payload["count"] == 13
    assert payload["window_sec"] == 600
    assert "sglang:10.0.0.7:30000 (13)" in payload["top_endpoints"]
    assert "400 (12)" in payload["top_status_codes"]
    assert "422 (1)" in payload["top_status_codes"]


async def test_client_error_burst_payload_carries_no_user_content() -> None:
    """``detail`` quotes the caller's request back; it must not reach Slack.

    ``endpoint_health._detail_str`` only truncates and normalizes whitespace —
    it does not redact — so the field is deliberately never read by the rule.
    """
    rule = _client_error_rule()

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(13):
            await rule.on_record(_make_client_error_record())

    body = json.dumps(mock_alert.call_args_list[0].args[2])
    assert "swordfish-42" not in body
    assert "quarterly revenue" not in body
    assert _POISONED_DETAIL not in body
    assert "detail" not in mock_alert.call_args_list[0].args[2]


async def test_client_error_burst_cooldown_suppresses_the_repeat(monkeypatch) -> None:
    """A wave posts one message, not one per breaching evaluation.

    Patched at ``_post_to_slack`` rather than ``alert_slack`` so the real
    dedupe and cooldown run — mocking the sink would assert on payloads no
    operator ever receives.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()
    rule = _client_error_rule(cooldown_sec=3600)
    posted: list[dict] = []

    async def _capture(_url, message, **_kwargs):
        posted.append(message)
        return True

    with patch("serving.observability.alerts._post_to_slack", new=_capture):
        for _ in range(40):
            await rule.on_record(_make_client_error_record())

    assert len(posted) == 1, posted
    assert "Client-error burst relayed from upstream" in json.dumps(posted[0])


async def test_client_error_burst_ignores_records_without_the_event() -> None:
    """The rule selects on the structured attribute, never on the message text.

    The alert handler is installed on the root logger, so the alerting path's
    own records are fed straight back in. None of them carries an ``event``
    attribute — which is what makes the feedback loop impossible rather than
    merely unlikely. A record whose *message* is the formatted event line, as
    the alerting path would re-log it, must count for nothing.
    """
    rule = _client_error_rule(threshold_count=1)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(20):
            echoed = logging.LogRecord(
                name="serving.observability.alerts",
                level=logging.ERROR,
                pathname="",
                lineno=0,
                msg=(
                    'client_error_skip_breaker event="client_error_skip_breaker" '
                    'endpoint_id="sglang:10.0.0.7:30000" status=400'
                ),
                args=None,
                exc_info=None,
            )
            await rule.on_record(echoed)
        # A different structured event must not count either.
        await rule.on_record(_make_stream_failed_record())

    assert mock_alert.await_count == 0


async def test_key_pool_exhaustion_burst_pages_each_endpoint_independently(
    key_pool_delivery,
) -> None:
    """A second endpoint's burst pages even while the first one's cooldown runs.

    The regression: with one window and one dedupe key for the whole
    deployment, endpoint B going dry five minutes after A joined A's open
    incident, and the sink dropped it as a repeat inside A's 3600s cooldown --
    B was not reported for up to an hour. The circuit-open page this rule
    replaces never had that blind spot, because it was keyed per endpoint.
    """
    posted, clock = key_pool_delivery
    rule = _key_pool_rule()

    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 13)
    assert [key for key, _ in posted] == [f"key_pool_exhaustion_burst:{_KEY_POOL_ENDPOINT_A}"]
    message_a = posted[0][1]
    assert f"Key-pool exhaustion burst on {_KEY_POOL_ENDPOINT_A}" in message_a
    assert f"• *Endpoint Id:* {_KEY_POOL_ENDPOINT_A}" in message_a
    assert "• *Count:* 13" in message_a
    assert "without a circuit-open alert" in message_a
    assert _KEY_POOL_ENDPOINT_B not in message_a

    clock[0] += 300
    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_B, 13)
    assert [key for key, _ in posted] == [
        f"key_pool_exhaustion_burst:{_KEY_POOL_ENDPOINT_A}",
        f"key_pool_exhaustion_burst:{_KEY_POOL_ENDPOINT_B}",
    ]
    message_b = posted[1][1]
    assert f"Key-pool exhaustion burst on {_KEY_POOL_ENDPOINT_B}" in message_b
    # B's card counts B alone, not the 26 refusals the two endpoints add up to.
    assert f"• *Endpoint Id:* {_KEY_POOL_ENDPOINT_B}" in message_b
    assert "• *Count:* 13" in message_b
    assert _KEY_POOL_ENDPOINT_A not in message_b

    # A is still breaching, and still inside its own cooldown: B's page did not
    # spend it, and A's repeat is dropped as one.
    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 1)
    assert len(posted) == 2, posted


async def test_key_pool_exhaustion_burst_does_not_add_endpoints_together(
    key_pool_delivery,
) -> None:
    """Two endpoints each at the threshold are two quiet endpoints, not one breach."""
    posted, _clock = key_pool_delivery
    rule = _key_pool_rule()

    for _ in range(12):
        await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 1)
        await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_B, 1)

    assert posted == []
    # Neither incident was opened, so neither will later post a recovery.
    assert not alerts_module._TRANSITIONS.is_firing(
        f"key_pool_exhaustion_burst:{_KEY_POOL_ENDPOINT_A}"
    )
    assert not alerts_module._TRANSITIONS.is_firing(
        f"key_pool_exhaustion_burst:{_KEY_POOL_ENDPOINT_B}"
    )


async def test_key_pool_exhaustion_burst_stays_silent_at_threshold(key_pool_delivery) -> None:
    posted, _clock = key_pool_delivery
    rule = _key_pool_rule()

    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 12)

    assert posted == []


async def test_key_pool_exhaustion_burst_cooldown_is_per_endpoint(key_pool_delivery) -> None:
    """A sustained burst on one endpoint repeats once per cooldown, not per refusal."""
    posted, clock = key_pool_delivery
    rule = _key_pool_rule()
    start = clock[0]

    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 13)
    assert len(posted) == 1

    # One refusal every 30s keeps 20 in the 600s window: breached throughout.
    while clock[0] + 30 < start + 3600:
        clock[0] += 30
        await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 1)
    assert len(posted) == 1, posted

    clock[0] = start + 3600
    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 1)
    assert [key for key, _ in posted] == [f"key_pool_exhaustion_burst:{_KEY_POOL_ENDPOINT_A}"] * 2


async def test_key_pool_exhaustion_burst_disabled_does_not_fire(key_pool_delivery) -> None:
    """``enabled: false`` leaves the log record as the only trace."""
    posted, _clock = key_pool_delivery
    rule = _key_pool_rule(enabled=False, threshold_count=0)

    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 13)

    assert posted == []
    assert rule._windows == {}


async def test_key_pool_exhaustion_burst_without_an_endpoint_id_stays_apart(
    key_pool_delivery,
) -> None:
    """A record missing its endpoint neither raises nor counts toward a real endpoint."""
    posted, _clock = key_pool_delivery
    rule = _key_pool_rule()

    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 12)
    await _feed_key_pool(rule, _NO_ENDPOINT, 7)
    await _feed_key_pool(rule, None, 6)
    # Thirteen endpoint-less refusals breach their own bucket; A, at twelve, does not.
    assert [key for key, _ in posted] == ["key_pool_exhaustion_burst:unknown"]


async def test_key_pool_exhaustion_burst_forgets_idle_endpoints(key_pool_delivery) -> None:
    """Per-endpoint state is dropped once its window empties, so it cannot only grow."""
    _posted, clock = key_pool_delivery
    rule = _key_pool_rule()

    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 3)
    assert set(rule._windows) == {_KEY_POOL_ENDPOINT_A}

    clock[0] += 601
    await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_B, 1)
    assert set(rule._windows) == {_KEY_POOL_ENDPOINT_B}


class _MuteStore:
    """In-memory ``site_settings`` with the calls ``alert_mutes`` makes."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    async def list_settings(self):
        return [{"key": key, **row} for key, row in sorted(self.rows.items())]

    async def set_setting(self, key, value, value_type, updated_by):
        self.rows[key] = {"value": value, "value_type": value_type, "updated_by": updated_by}

    async def delete_setting(self, key):
        return self.rows.pop(key, None) is not None


async def test_key_pool_exhaustion_burst_mute_covers_every_endpoint_key(
    key_pool_delivery,
) -> None:
    """The dashboard's one ``key_pool_exhaustion_burst`` mute silences every endpoint.

    The keys are now dynamic (``key_pool_exhaustion_burst:<endpoint>``), and the
    endpoint id itself contains a colon; the mute must still resolve to the one
    catalogued type rather than to nothing, and a mute on another type must not
    touch it.
    """
    from serving.observability import alert_mutes
    from serving.observability.alert_types import alert_type_of, get_alert_type

    key_a = f"key_pool_exhaustion_burst:{_KEY_POOL_ENDPOINT_A}"
    assert alert_type_of(key_a) == "key_pool_exhaustion_burst"
    alert_type = get_alert_type("key_pool_exhaustion_burst")
    assert alert_type is not None
    assert alert_type.key_pattern == "key_pool_exhaustion_burst:<endpoint>"

    posted, clock = key_pool_delivery
    alert_mutes.init_alert_mutes(_MuteStore())
    try:
        await alert_mutes.mute_alert_type("client_error_burst", None, "admin@example.com")
        rule = _key_pool_rule()
        await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_A, 13)
        assert [key for key, _ in posted] == [key_a]

        await alert_mutes.mute_alert_type("key_pool_exhaustion_burst", None, "admin@example.com")
        clock[0] += 300
        await _feed_key_pool(rule, _KEY_POOL_ENDPOINT_B, 13)
        assert len(posted) == 1, posted
    finally:
        alert_mutes.init_alert_mutes(None)


async def test_client_error_burst_disabled_does_not_fire() -> None:
    """``enabled: false`` leaves the log record as the only trace."""
    rule = _client_error_rule(enabled=False, threshold_count=0)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(10):
            await rule.on_record(_make_client_error_record())

    assert mock_alert.await_count == 0


def test_stream_failure_rate_config_parses() -> None:
    """A **count**, not a percentage: the log line carries no denominator."""
    from serving.observability.alert_config import StreamFailureRateConfig

    cfg = StreamFailureRateConfig()
    assert cfg.enabled is True
    assert cfg.window_sec == 600
    assert cfg.threshold_count == 8
    assert cfg.cooldown_sec == 3600
    # The ``_rate`` suffix is historical naming, not a percentage: nothing in
    # the emitting codepath counts the streams that finished, so a
    # ``threshold_pct`` would be measured against a denominator the rule cannot
    # see. Asserted so a future "consistency" refactor has to argue with a test.
    assert not hasattr(cfg, "threshold_pct")
    assert not hasattr(cfg, "min_samples")


async def test_stream_failure_rate_stays_silent_at_threshold() -> None:
    """Exactly ``threshold_count`` in-window is tolerated (strict ``>``)."""
    rule = _stream_failure_rule()

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(8):
            await rule.on_record(_make_stream_failed_record())

    assert mock_alert.await_count == 0


async def test_stream_failure_rate_fires_past_threshold_naming_the_model() -> None:
    """The card carries the model, the count, and the exception classes."""
    rule = _stream_failure_rule()

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(8):
            await rule.on_record(_make_stream_failed_record())
        await rule.on_record(_make_stream_failed_record(error_type="IndexError"))

    assert mock_alert.await_count >= 1
    payload = mock_alert.call_args_list[0].args[2]
    assert payload["model"] == "deepseek-v4-flash"
    assert payload["count"] == 9
    assert payload["window_sec"] == 600
    assert "HTTPStatusError (8)" in payload["top_error_types"]
    assert "IndexError (1)" in payload["top_error_types"]
    assert "deepseek-v4-flash" in mock_alert.call_args_list[0].args[1]


async def test_stream_failure_rate_is_scoped_per_model() -> None:
    """One model's failures must not push another over its own threshold."""
    rule = _stream_failure_rule()

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(8):
            await rule.on_record(_make_stream_failed_record(model="model-a"))
        for _ in range(8):
            await rule.on_record(_make_stream_failed_record(model="model-b"))
        # 16 failures deployment-wide, neither model past its own threshold.
        assert mock_alert.await_count == 0

        await rule.on_record(_make_stream_failed_record(model="model-a"))

    assert mock_alert.await_count >= 1
    payload = mock_alert.call_args_list[0].args[2]
    assert payload["model"] == "model-a"
    # Its own window only — model-b's eight are not in this count.
    assert payload["count"] == 9


async def test_stream_failure_rate_cooldowns_are_per_model(monkeypatch) -> None:
    """Two sick models are two incidents; one model's wave is one message."""
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()
    rule = _stream_failure_rule(cooldown_sec=3600)
    posted: list[dict] = []

    async def _capture(_url, message, **_kwargs):
        posted.append(message)
        return True

    with patch("serving.observability.alerts._post_to_slack", new=_capture):
        for _ in range(30):
            await rule.on_record(_make_stream_failed_record(model="model-a"))
        assert len(posted) == 1, posted
        for _ in range(30):
            await rule.on_record(_make_stream_failed_record(model="model-b"))

    # One per model, not one per breaching evaluation.
    assert len(posted) == 2, posted
    bodies = json.dumps(posted)
    assert "model-a" in bodies
    assert "model-b" in bodies


async def test_stream_failure_rate_payload_carries_no_user_content() -> None:
    """Only the exception class name, never a message that could quote a request."""
    rule = _stream_failure_rule()
    leaky = "BadRequestError: invalid tool arguments {'credential': 'swordfish-42'}"

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(9):
            rec = _make_stream_failed_record()
            # A record carrying the full text anyway must not widen the payload.
            rec.detail = leaky
            rec.error = leaky
            await rule.on_record(rec)

    payload = mock_alert.call_args_list[0].args[2]
    assert set(payload) == {"model", "count", "window_sec", "top_error_types"}
    assert "swordfish-42" not in json.dumps(payload)


async def test_stream_failure_rate_ignores_records_without_the_event() -> None:
    """As for the client-error burst: structured attribute, not message text."""
    rule = _stream_failure_rule(threshold_count=1)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(20):
            echoed = logging.LogRecord(
                name="serving.observability.alert_rules",
                level=logging.ERROR,
                pathname="",
                lineno=0,
                msg="Stream failed for model=deepseek-v4-flash request_id=rid-1",
                args=None,
                exc_info=None,
            )
            await rule.on_record(echoed)
        await rule.on_record(_make_client_error_record())

    assert mock_alert.await_count == 0


async def test_stream_failure_rate_disabled_does_not_fire() -> None:
    """``enabled: false`` leaves the log record as the only trace."""
    rule = _stream_failure_rule(enabled=False, threshold_count=0)

    with patch(
        "serving.observability.alerts.alert_slack",
        new_callable=AsyncMock,
    ) as mock_alert:
        for _ in range(10):
            await rule.on_record(_make_stream_failed_record())

    assert mock_alert.await_count == 0


def test_overlay_yaml_keys_reach_the_rules(tmp_path) -> None:
    """The exact block from the overlay's alerts.yaml lands on the rule objects.

    This is the contract the config PR (HarvardMadSys/freeInference#153) shipped
    against. ``AlertConfig`` ignores unknown keys silently, so a mismatched
    field name here is not a boot failure — it is a rule running on defaults
    nobody chose, with nothing to say so. Hence an end-to-end assertion from
    YAML text through ``_build_rules`` rather than a model-only check.
    """
    import yaml

    from serving.observability.alert_config import alert_config_from_data
    from serving.observability.alert_rules import ClientErrorBurstRule, StreamFailureRateRule

    p = tmp_path / "alerts.yaml"
    p.write_text(
        """
rules:
  client_error_burst:
    enabled: true
    window_sec: 600
    threshold_count: 12
    cooldown_sec: 3600
  stream_failure_rate:
    enabled: true
    window_sec: 600
    threshold_count: 8
    cooldown_sec: 3600
"""
    )
    cfg = alert_config_from_data(yaml.safe_load(p.read_text()))

    engine = AlertEngine(
        handler=AlertingLogHandler(maxsize=10),
        config=cfg,
        scheduler=None,
        op_store=None,
        log_store=None,
    )
    engine._build_rules()
    by_name = {rule.name: rule for rule in engine._rules}

    burst = by_name["client_error_burst"]
    assert isinstance(burst, ClientErrorBurstRule)
    assert burst._cfg.enabled is True
    assert burst._cfg.window_sec == 600
    assert burst._cfg.threshold_count == 12
    assert burst._cfg.cooldown_sec == 3600

    streams = by_name["stream_failure_rate"]
    assert isinstance(streams, StreamFailureRateRule)
    assert streams._cfg.enabled is True
    assert streams._cfg.window_sec == 600
    assert streams._cfg.threshold_count == 8
    assert streams._cfg.cooldown_sec == 3600


def test_stream_failed_fields_survive_log_formatters() -> None:
    """The extras the rule selects on must survive JSON and plain formatting."""
    from serving.utils.logging import JsonFormatter, PlainFormatter

    record = _make_stream_failed_record()
    payload = json.loads(JsonFormatter().format(record))
    plain = PlainFormatter("%(message)s").format(record)

    assert payload["event"] == "stream_failed"
    assert payload["model"] == "deepseek-v4-flash"
    assert payload["error_type"] == "HTTPStatusError"
    assert 'model="deepseek-v4-flash"' in plain
    assert 'error_type="HTTPStatusError"' in plain


@pytest.mark.asyncio
async def test_request_log_queue_loss_reaches_the_alert_engine(monkeypatch):
    """A real drop from ``CompletionsLogger`` opens a saturation incident.

    This is the integration that matters: the warning is produced by the
    queue's own drop path, travels through ``AlertingLogHandler``, and is
    evaluated by the rule the engine builds. The rule context is asserted too,
    so a future event rename cannot leave a text-only warning that pages
    nobody.
    """
    from unittest.mock import MagicMock

    from serving.observability.alerts import reset_dedupe_state
    from serving.servers.routers import completions_logging as cl_module
    from serving.servers.routers.completions_logging import CompletionsLogger

    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    reset_dedupe_state()
    # Use the real producer and its warning; shrink only the bound so the test
    # reaches saturation with two payloads instead of 1025 rows.
    monkeypatch.setattr(cl_module, "_LOG_QUEUE_MAXSIZE", 1)

    handler = AlertingLogHandler(maxsize=100)
    producer_logger = logging.getLogger(cl_module.__name__)
    producer_logger.addHandler(handler)
    engine = AlertEngine(
        handler=handler,
        config=AlertConfig(),
        scheduler=None,
        op_store=None,
        log_store=None,
    )

    hang = asyncio.Event()
    store = MagicMock()

    async def _slow(**kwargs: object) -> None:
        await hang.wait()

    store.log_request = AsyncMock(side_effect=_slow)
    cl = CompletionsLogger(log_store=store)
    try:
        with patch(
            "serving.observability.alerts.alert_slack",
            new=AsyncMock(),
        ) as mock_alert:
            await engine.start()
            # The first payload fills the one-slot queue. The second finds it
            # full before a worker can run, so the producer drops the oldest
            # and emits request_log_queue_saturated with dropped_total=1.
            cl.schedule_log("req-1", {"request_id": "req-1"})
            cl.schedule_log("req-2", {"request_id": "req-2"})

            await _drain_until(handler, mock_alert)
            assert mock_alert.await_count >= 1
            context = mock_alert.await_args_list[0].args[2]
            assert context["events_in_window"] == 1
            assert context["dropped_total"] == 1
            assert context["queue_maxsize"] == 1
            assert context["window_sec"] == 600
            assert "api_logs" in context["note"]
            assert "task/grant" in context["note"]

            # A quiet period followed by a small second burst (lifetime drops
            # #2 and #3) must still reach the rule; the time-based producer
            # refresh is what makes that possible.
            cl._last_drop_warn_at = -1e9
            cl.schedule_log("req-3", {"request_id": "req-3"})
            cl.schedule_log("req-4", {"request_id": "req-4"})
            for _ in range(100):
                if mock_alert.await_count >= 2:
                    break
                await asyncio.sleep(0.01)
            assert mock_alert.await_count >= 2
            second_context = mock_alert.await_args_list[-1].args[2]
            assert second_context["events_in_window"] == 2
            assert second_context["dropped_total"] == 2
    finally:
        hang.set()
        await cl.stop()
        producer_logger.removeHandler(handler)
        await engine.stop()


def _make_request_log_saturation_record(
    *, dropped_total: int = 1, queue_maxsize: int = 1024
) -> logging.LogRecord:
    record = logging.LogRecord(
        name="serving.servers.routers.completions_logging",
        level=logging.WARNING,
        pathname="",
        lineno=0,
        msg="Request-log queue saturated",
        args=None,
        exc_info=None,
    )
    record.event = "request_log_queue_saturated"
    record.dropped_total = dropped_total
    record.queue_maxsize = queue_maxsize
    return record


def _request_log_saturation_rule(**overrides: object):
    from serving.observability.alert_config import RequestLogQueueSaturationConfig
    from serving.observability.alert_rules import RequestLogQueueSaturationRule

    defaults = {
        "enabled": True,
        "window_sec": 600,
        "threshold_count": 1,
        "cooldown_sec": 0,
    }
    return RequestLogQueueSaturationRule(
        RequestLogQueueSaturationConfig(**{**defaults, **overrides})
    )


async def test_request_log_queue_saturation_cooldown_suppresses_a_storm(monkeypatch) -> None:
    """A sustained loss episode posts one page, not one per warning.

    The producer refreshes its warning while drops continue; this is the other
    half of the bound, enforced by the real alert cooldown.
    """
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://x")
    from serving.observability.alerts import reset_dedupe_state

    reset_dedupe_state()
    rule = _request_log_saturation_rule(cooldown_sec=3600)
    posted: list[dict] = []

    async def _capture(_url, message, **_kwargs):
        posted.append(message)
        return True

    with patch("serving.observability.alerts._post_to_slack", new=_capture):
        for dropped_total in range(1, 41):
            await rule.on_record(_make_request_log_saturation_record(dropped_total=dropped_total))

    assert len(posted) == 1, posted
    assert "Request-log queue saturated" in json.dumps(posted[0])


# ----------------------------------------------------------------------
# OutboundDeliveryRule
# ----------------------------------------------------------------------

_EMAIL_KEY = "outbound_delivery:email:cloudflare"


def _delivery_record(
    sent: bool,
    failure: str | None = None,
    *,
    channel: str = "email",
    provider: str = "cloudflare",
    reason: str | None = None,
) -> logging.LogRecord:
    """The record ``serving.utils.delivery.report_delivery`` logs for one send."""
    record = logging.LogRecord(
        name="serving.utils.delivery",
        level=logging.INFO if sent else logging.WARNING,
        pathname=__file__,
        lineno=0,
        msg="delivery",
        args=(),
        exc_info=None,
    )
    record.event = "outbound_delivery"
    record.delivery_channel = channel
    record.delivery_provider = provider
    record.delivery_sent = sent
    record.delivery_failure = None if sent else (failure or "transport")
    record.delivery_reason = reason
    return record


def _delivery_rule(**overrides):
    from serving.observability.alert_config import OutboundDeliveryConfig
    from serving.observability.alert_rules import OutboundDeliveryRule

    return OutboundDeliveryRule(
        OutboundDeliveryConfig(**{"cooldown_sec": 0, "settle_sec": 0, **overrides})
    )


def _sent(mock_alert, status: str = "firing") -> list:
    return [c for c in mock_alert.await_args_list if c.kwargs.get("status", "firing") == status]


def test_outbound_delivery_is_on_by_default() -> None:
    cfg = AlertConfig()

    assert cfg.rules.outbound_delivery.enabled is True
    assert cfg.rules.outbound_delivery.consecutive_failures == 3


async def test_outbound_delivery_opens_at_once_when_the_provider_refuses_the_settings() -> None:
    """The outage this rule exists for: every send refused for a revoked token."""
    rule = _delivery_rule()
    reason = "Cloudflare did not accept the API token. (Cloudflare answered HTTP 401: 10000.)"

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        await rule.on_record(_delivery_record(False, "settings", reason=reason))

    [page] = _sent(mock_alert)
    assert page.kwargs["dedupe_key"] == _EMAIL_KEY
    card = page.args[2]
    assert card["reason"] == reason
    assert card["failed_in_a_row"] == 1
    assert "verification" in card["impact"]


async def test_outbound_delivery_waits_for_consecutive_transport_failures() -> None:
    rule = _delivery_rule(consecutive_failures=3)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        await rule.on_record(_delivery_record(False, "transport"))
        await rule.on_record(_delivery_record(False, "transport"))
        assert _sent(mock_alert) == []
        await rule.on_record(_delivery_record(False, "transport"))

    [page] = _sent(mock_alert)
    assert page.args[2]["failed_in_a_row"] == 3


async def test_outbound_delivery_a_delivered_message_resets_the_count() -> None:
    rule = _delivery_rule(consecutive_failures=3)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        for sent in (False, False, True, False, False):
            await rule.on_record(_delivery_record(sent, "transport"))

    assert mock_alert.await_count == 0


async def test_outbound_delivery_ignores_failures_of_one_recipient() -> None:
    """A bounce or a suppressed address shows the provider took the request."""
    rule = _delivery_rule(consecutive_failures=2)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        for _ in range(5):
            await rule.on_record(_delivery_record(False, "recipient"))

    assert mock_alert.await_count == 0


async def test_outbound_delivery_closes_once_a_message_goes_out() -> None:
    rule = _delivery_rule()

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        await rule.on_record(_delivery_record(False, "settings"))
        await rule.on_record(_delivery_record(False, "settings"))
        await rule.on_record(_delivery_record(True))

    assert [c.kwargs["dedupe_key"] for c in _sent(mock_alert, "resolved")] == [_EMAIL_KEY]


async def test_outbound_delivery_a_bounce_also_closes_an_open_alert() -> None:
    rule = _delivery_rule()

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        await rule.on_record(_delivery_record(False, "settings"))
        await rule.on_record(_delivery_record(False, "recipient"))

    assert len(_sent(mock_alert, "resolved")) == 1


async def test_outbound_delivery_silence_does_not_close_the_alert() -> None:
    """A gateway that stops trying to send has not recovered."""
    rule = _delivery_rule()

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        await rule.on_record(_delivery_record(False, "settings"))
        await sweep_stale_breaches()

    assert _sent(mock_alert, "resolved") == []


async def test_outbound_delivery_a_held_back_failure_interrupts_a_settling_close() -> None:
    """After one success, a failure below the threshold is no recovery either."""
    rule = _delivery_rule(settle_sec=60)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock):
        await rule.on_record(_delivery_record(False, "settings"))
        await rule.on_record(_delivery_record(True))
        assert _EMAIL_KEY in alerts_module._SETTLE_TIMERS
        await rule.on_record(_delivery_record(False, "transport"))

    assert _EMAIL_KEY not in alerts_module._SETTLE_TIMERS


async def test_outbound_delivery_tracks_each_channel_and_transport_apart() -> None:
    rule = _delivery_rule(consecutive_failures=2)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        await rule.on_record(_delivery_record(False, channel="sms", provider="tencent"))
        await rule.on_record(_delivery_record(False, channel="email", provider="cloudflare"))
        await rule.on_record(_delivery_record(False, channel="sms", provider="tencent"))

    [page] = _sent(mock_alert)
    assert page.kwargs["dedupe_key"] == "outbound_delivery:sms:tencent"
    assert "phone" in page.args[2]["impact"]


async def test_outbound_delivery_skips_when_disabled() -> None:
    rule = _delivery_rule(enabled=False)

    with patch("serving.observability.alerts.alert_slack", new_callable=AsyncMock) as mock_alert:
        await rule.on_record(_delivery_record(False, "settings"))

    assert mock_alert.await_count == 0


async def test_outbound_delivery_wiring_from_a_refused_cloudflare_send(monkeypatch, caplog):
    """A real refused send reaches the engine through the root logger and pages.

    The tests above inject synthetic records, so they would keep passing if
    ``deliver_email`` stopped reporting. This drives the gateway's own
    Cloudflare transport into the refusal that went unnoticed for days -- HTTP
    401, code 10000, for a revoked token -- and then a delivered message.
    """
    from unittest.mock import Mock

    from serving.config.settings import settings
    from serving.observability.alerts import reset_dedupe_state
    from serving.utils import cloudflare_email, email

    reset_dedupe_state()
    caplog.set_level(logging.INFO, logger="serving.utils.delivery")
    monkeypatch.setattr(settings, "email_provider", "cloudflare")
    monkeypatch.setattr(settings, "cloudflare_account_id", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(settings, "cloudflare_email_api_token", "revoked-token")
    refused = Mock(status_code=401)
    refused.json.return_value = {
        "success": False,
        "errors": [{"code": 10000, "message": "Authentication error"}],
    }
    delivered = Mock(status_code=200)
    delivered.json.return_value = {"success": True, "result": {"delivered": ["user@example.org"]}}
    post = Mock(return_value=refused)
    monkeypatch.setattr(cloudflare_email.httpx, "post", post)

    cfg = AlertConfig()
    cfg.rules.outbound_delivery.settle_sec = 0
    handler = AlertingLogHandler(maxsize=1000)
    engine = AlertEngine(handler=handler, config=cfg, scheduler=None, op_store=None, log_store=None)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with patch("serving.observability.alerts.alert_slack", new=AsyncMock()) as mock_alert:
            await engine.start()
            try:
                assert email.send_email("user@example.org", "Verify", "<p>link</p>") is False
                await _drain_until(handler, mock_alert)
                [page] = _sent(mock_alert)
                assert page.kwargs["dedupe_key"] == _EMAIL_KEY
                assert "did not accept the API token" in page.args[2]["reason"]

                post.return_value = delivered
                assert email.send_email("user@example.org", "Verify", "<p>link</p>") is True
                for _ in range(100):
                    if _sent(mock_alert, "resolved"):
                        break
                    await asyncio.sleep(0.01)
                assert len(_sent(mock_alert, "resolved")) == 1
            finally:
                await engine.stop()
    finally:
        root.removeHandler(handler)
