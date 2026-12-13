"""Tests for the alert config model and its validation of a parsed document."""

import textwrap
from pathlib import Path

import yaml

from serving.observability.alert_config import AlertConfig, alert_config_from_data


def load_alert_config(path: Path) -> AlertConfig:
    """Validate the alerts document written to *path*; the defaults when there is none."""
    if not path.exists():
        return AlertConfig()
    return alert_config_from_data(yaml.safe_load(path.read_text()) or {})


def test_auth_failure_spike_off_with_no_alerts_file(tmp_path: Path):
    assert load_alert_config(tmp_path / "missing.yaml").rules.auth_failure_spike.enabled is False


def test_auth_ip_blocked_on_with_no_alerts_file(tmp_path: Path):
    """A gateway blocking a source pages out of the box.

    The mirror of ``test_auth_failure_spike_off_with_no_alerts_file``: the
    failures are noise, the block they produce is a decision.
    """
    cfg = load_alert_config(tmp_path / "missing.yaml")
    assert cfg.rules.auth_ip_blocked.enabled is True
    # One block is a breach; see AuthIpBlockedConfig.
    assert cfg.rules.auth_ip_blocked.threshold_count == 1
    assert cfg.rules.auth_ip_blocked.window_sec == 300


def test_overlay_alerts_yaml_block_parses_exactly(tmp_path: Path):
    """The block the overlay's alerts.yaml ships, verbatim.

    ``AlertConfig`` ignores unknown keys silently, so a field renamed here is
    not a boot failure — it is the overlay's tuning being dropped and the rule
    running on defaults nobody chose, with nothing to say so.
    """
    p = tmp_path / "alerts.yaml"
    p.write_text(
        textwrap.dedent(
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
    )
    rules = load_alert_config(p).rules
    assert rules.client_error_burst.model_dump() == {
        "enabled": True,
        "window_sec": 600,
        "threshold_count": 12,
        "cooldown_sec": 3600,
        # Not in the block: one caller's burst pages, as it always has.
        "min_distinct_callers": 1,
    }
    assert rules.stream_failure_rate.model_dump() == {
        "enabled": True,
        "window_sec": 600,
        "threshold_count": 8,
        "cooldown_sec": 3600,
    }
