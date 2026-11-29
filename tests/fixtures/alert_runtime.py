"""The ``alerts.runtime`` group as the gateway boots it: a configuration environment of its
own (``config_env``), two fake Slack webhooks, and ``boot``, ``settle``, ``publish`` and
``entry`` to drive and read it.

They lived in ``tests/unit/serving/observability/test_alert_runtime.py``, which other
test modules imported. Imported from a test module, the helpers loaded a second copy of
it; from here there is one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from serving.config import app_config, live
from serving.config.app_config_registry import static_entries
from serving.config.settings import get_settings
from serving.observability import alert_runtime, alerts
from serving.observability.alert_runtime import AlertRuntimeConfig, AlertRuntimeTarget

if TYPE_CHECKING:
    from tests.fixtures.app_config_store import FakeAppConfigStore

SLACK_A = "https://hooks.slack.test/services/T0/B0/fake-slack-a"


SLACK_B = "https://hooks.slack.test/services/T0/B0/fake-slack-b"


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    for entry in static_entries():
        monkeypatch.delenv(entry.key, raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    models = tmp_path / "models.yaml"
    models.write_text("models: []\n")
    get_settings.cache_clear()
    alerts.reset_dedupe_state()
    alerts.reset_transition_state()
    yield tmp_path
    alerts.reset_dedupe_state()
    alerts.reset_transition_state()
    alert_runtime.set_detector_state("unavailable")


async def boot(store: FakeAppConfigStore) -> None:
    """Boot as the gateway does: load, attach, publish the baseline."""
    await app_config.load(store)
    app_config.attach(store)
    live.COORDINATOR.install_baselines()


async def settle() -> None:
    """Run the group's applier on whatever ``app_config`` last handed it."""
    await alert_runtime.GROUP.run_once()


def entry(key: str) -> dict:
    return next(item for item in app_config.describe()["entries"] if item["key"] == key)


def publish(config: AlertRuntimeConfig) -> None:
    alert_runtime.GROUP.publish(config, AlertRuntimeTarget(config), None)
