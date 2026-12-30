"""Tests for the alert config model and its validation of a parsed document."""

from pathlib import Path

import pytest
import yaml

from serving.observability.alert_config import AlertConfig, alert_config_from_data


def load_alert_config(path: Path) -> AlertConfig:
    """Validate the alerts document written to *path*; the defaults when there is none."""
    if not path.exists():
        return AlertConfig()
    return alert_config_from_data(yaml.safe_load(path.read_text()) or {})


@pytest.mark.parametrize(
    ("circuit_open", "pages"),
    [
        pytest.param({"enabled": True, "cooldown_sec": 300}, True, id="defaults-to-paging"),
        pytest.param(
            {"enabled": True, "cooldown_sec": 300, "page_on_usage_limit": False},
            False,
            id="can-be-turned-off",
        ),
    ],
)
def test_circuit_open_page_on_usage_limit(circuit_open: dict, pages: bool):
    cfg = alert_config_from_data({"state_changes": {"circuit_open": circuit_open}})
    assert cfg.state_changes.circuit_open.page_on_usage_limit is pages


def test_auth_failure_spike_off_with_no_alerts_file(tmp_path: Path):
    assert load_alert_config(tmp_path / "missing.yaml").rules.auth_failure_spike.enabled is False


@pytest.mark.parametrize(
    ("rule", "block", "enabled"),
    [
        # Pydantic builds the nested model from whatever mapping the document
        # supplies, so a field-level ``default_factory`` never runs here: the
        # model's own ``enabled`` default is what keeps this page off.
        pytest.param(
            "auth_failure_spike",
            {"window_sec": 120, "threshold_count": 100},
            False,
            id="auth-failure-spike-stays-off-when-only-tuned",
        ),
        pytest.param(
            "auth_failure_spike",
            {"enabled": True, "threshold_count": 100},
            True,
            id="auth-failure-spike-can-be-turned-back-on",
        ),
        pytest.param(
            "auth_ip_blocked",
            {"window_sec": 600, "threshold_count": 3},
            True,
            id="auth-ip-blocked-stays-on-when-only-tuned",
        ),
        pytest.param(
            "auth_ip_blocked", {"enabled": False}, False, id="auth-ip-blocked-can-be-turned-off"
        ),
        pytest.param(
            "client_error_burst",
            {"threshold_count": 30},
            True,
            id="client-error-burst-stays-on-when-only-tuned",
        ),
        pytest.param(
            "stream_failure_rate",
            {"window_sec": 120},
            True,
            id="stream-failure-rate-stays-on-when-only-tuned",
        ),
        pytest.param(
            "request_log_queue_saturation",
            {"enabled": False, "window_sec": 120, "threshold_count": 3, "cooldown_sec": 60},
            False,
            id="request-log-queue-saturation-is-tunable-and-can-be-turned-off",
        ),
    ],
)
def test_a_rule_block_keeps_the_default_page_unless_it_sets_enabled(
    rule: str, block: dict, enabled: bool
):
    """A partial rule block must neither resurrect a page nor silently turn one off."""
    config = getattr(alert_config_from_data({"rules": {rule: block}}).rules, rule)
    assert config.enabled is enabled
    # The tuning still lands, whatever happens to the paging.
    for field, value in block.items():
        assert getattr(config, field) == value
