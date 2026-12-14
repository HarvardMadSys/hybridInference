"""The ``alerts.runtime`` group: projection, activation, and every reader on its path."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from serving.config import app_config, live
from serving.config.app_config_registry import ALERTS_RUNTIME_GROUP
from serving.config.settings import get_settings
from serving.observability import alert_runtime, alerts
from serving.observability.alert_runtime import AlertRuntimeConfig
from tests.fixtures import alert_runtime as fixtures
from tests.fixtures.alert_runtime import (
    SLACK_A,
    SLACK_B,
    boot,
    entry,
    publish,
    settle,
)
from tests.fixtures.app_config_store import FakeAppConfigStore, row

# The shared fixtures, under the names pytest finds them by.
config_env = fixtures.config_env


WECOM = "https://qyapi.weixin.test/cgi-bin/webhook/send?key=fake-wecom"


# --- the configuration value ----------------------------------------------------


def test_the_webhooks_never_appear_in_a_repr() -> None:
    config = AlertRuntimeConfig(slack_webhook_url=SLACK_A, wecom_alerts_webhook_url="")
    assert SLACK_A not in repr(config)
    assert config.channel == "slack"


# --- dormant until activated -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_dormant_group_keeps_the_boot_value_pending_a_restart(config_env) -> None:
    store = FakeAppConfigStore([row("SLACK_WEBHOOK_URL", SLACK_A, secret=True)])
    await boot(store)
    await app_config.update({"SLACK_WEBHOOK_URL": SLACK_B}, updated_by="admin")
    await settle()
    assert alert_runtime.GROUP.status.state == "dormant"
    assert alert_runtime.current().slack_webhook_url == SLACK_A
    assert app_config.config_value("SLACK_WEBHOOK_URL") == SLACK_A
    assert app_config.configured_value("SLACK_WEBHOOK_URL") == SLACK_B
    described = entry("SLACK_WEBHOOK_URL")
    assert described["apply_mode"] == "restart"
    assert described["pending_restart"] is True
    # Names only, so activation can be previewed without revealing the secret.
    assert alert_runtime.GROUP.status.pending_keys == ("SLACK_WEBHOOK_URL",)


# --- the protocol's ordering -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_conflicting_pair_written_outside_the_api_is_refused_whole(config_env) -> None:
    store = FakeAppConfigStore([row("SLACK_ALERTS_WEBHOOK_URL", SLACK_A, secret=True)])
    store.set_contract(ALERTS_RUNTIME_GROUP, active=True)
    await boot(store)
    await app_config.refresh()
    await settle()
    # Plain SQL, which the API's own validation never saw.
    store.rows["WECOM_ALERTS_WEBHOOK_URL"] = row("WECOM_ALERTS_WEBHOOK_URL", WECOM, secret=True)
    store.revision += 1
    await app_config.refresh()
    await settle()
    status = alert_runtime.GROUP.status
    assert status.state == "invalid"
    assert status.error_code in {"rule_broken", "channels_conflict", "value_refused"}
    assert "WECOM_ALERTS_WEBHOOK_URL" in status.error_keys
    assert alert_runtime.current().channel == "slack"
    assert WECOM not in json.dumps(status.as_report())


@pytest.mark.asyncio
async def test_a_stored_channel_wins_over_a_conflicting_environment_one(
    config_env, monkeypatch
) -> None:
    # Stored first, then the environment gained the other channel: the stored
    # value wins and the environment's is set aside, as at boot.
    monkeypatch.setenv("WECOM_ALERTS_WEBHOOK_URL", WECOM)
    get_settings.cache_clear()
    store = FakeAppConfigStore([row("SLACK_ALERTS_WEBHOOK_URL", SLACK_A, secret=True)])
    store.set_contract(ALERTS_RUNTIME_GROUP, active=True)
    await boot(store)
    await app_config.refresh()
    await settle()
    assert alert_runtime.GROUP.status.state == "applied"
    config = alert_runtime.current()
    assert config.channel == "slack"
    assert config.wecom_alerts_webhook_url == ""


@pytest.mark.asyncio
async def test_nothing_reported_or_listed_carries_a_webhook(config_env) -> None:
    store = FakeAppConfigStore([row("SLACK_WEBHOOK_URL", SLACK_A, secret=True)])
    store.set_contract(ALERTS_RUNTIME_GROUP, active=True)
    await boot(store)
    await app_config.update({"SLACK_WEBHOOK_URL": SLACK_B}, updated_by="admin")
    await settle()
    shown = json.dumps(
        {
            "local": live.COORDINATOR.local_status(),
            "describe": app_config.describe(),
            "status": alert_runtime.GROUP.status.as_report(),
        },
        default=str,
    )
    for secret in (SLACK_A, SLACK_B, "fake-slack"):
        assert secret not in shown


# --- the delivery path -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_send_uses_the_channel_in_force_at_its_admission(config_env) -> None:
    publish(AlertRuntimeConfig(slack_alerts_webhook_url=SLACK_A))
    posted: list[str] = []

    async def post(url, message, *, dedupe_key=""):
        posted.append(url)
        return True

    # The mute check awaits before admission; the channel changes meanwhile.
    async def muted(_key):
        publish(AlertRuntimeConfig(slack_alerts_webhook_url=SLACK_B))
        return False

    with (
        patch.object(alerts, "_post_to_slack", new=post),
        patch.object(alerts, "_type_muted", new=muted),
    ):
        assert await alerts.alert_slack(alerts.AlertSeverity.ERROR, "t", {}, dedupe_key="k1")
        assert await alerts.alert_slack(alerts.AlertSeverity.ERROR, "t", {}, dedupe_key="k2")
    # The first send was admitted (and its channel read) before the change.
    assert posted == [SLACK_A, SLACK_B]


# --- the failed-request detector ---------------------------------------------------


def _pool(count: int = 500):
    pool = MagicMock()
    pool.fetchval = AsyncMock(return_value=count)
    pool.fetchrow = AsyncMock(return_value=None)
    return pool


def _detector_config(**overrides) -> AlertRuntimeConfig:
    values = {
        "slack_webhook_url": SLACK_A,
        "slack_alerts_webhook_url": SLACK_A,
        "failed_request_alert_threshold": 10,
        "failed_request_alert_rate": 0.0,
        "failed_request_alert_cooldown_minutes": 5,
    }
    values.update(overrides)
    return AlertRuntimeConfig(**values)


@pytest.mark.asyncio
async def test_a_check_overtaken_during_its_breakdown_sends_nothing(config_env) -> None:
    from serving.admin.failed_request_alerter import FailedRequestAlerter

    publish(_detector_config())
    pool = _pool()

    async def slow_breakdown(*_args):
        publish(_detector_config(slack_webhook_url=SLACK_B, slack_alerts_webhook_url=SLACK_B))
        return None

    pool.fetchrow = AsyncMock(side_effect=slow_breakdown)
    alerter = FailedRequestAlerter(pool)
    with patch.object(alerts, "_post_to_slack", new=AsyncMock(return_value=True)) as post:
        await alerter.run_check()
    post.assert_not_awaited()
    assert alerter._last_alert_at is None
    assert not alerts._TRANSITIONS.is_firing("failed_request_rate_db")


@pytest.mark.asyncio
async def test_registration_reports_the_detector_in_the_group_status(config_env) -> None:
    from serving.admin import failed_request_alerter

    publish(_detector_config())
    with patch.object(failed_request_alerter, "get_scheduler", return_value=MagicMock()):
        failed_request_alerter.register_alerter_job(_pool())
    assert alert_runtime.GROUP.status.detail["detector"] == "running"
    with patch.object(failed_request_alerter, "get_scheduler", return_value=None):
        failed_request_alerter.register_alerter_job(_pool())
    assert alert_runtime.GROUP.status.detail["detector"] == "unavailable"


@pytest.mark.asyncio
async def test_the_group_applies_through_its_own_task(config_env) -> None:
    store = FakeAppConfigStore([row("SLACK_WEBHOOK_URL", SLACK_A, secret=True)])
    store.set_contract(ALERTS_RUNTIME_GROUP, active=True)
    await boot(store)
    live.COORDINATOR.start(None)
    try:
        await app_config.update({"SLACK_WEBHOOK_URL": SLACK_B}, updated_by="admin")
        for _ in range(200):
            if alert_runtime.current().slack_webhook_url == SLACK_B:
                break
            await asyncio.sleep(0.01)
        assert alert_runtime.current().slack_webhook_url == SLACK_B
    finally:
        await live.COORDINATOR.stop(timeout=2)
