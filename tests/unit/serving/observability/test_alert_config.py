"""Tests for the alert config model and its validation of a parsed document."""

import textwrap
from pathlib import Path

import pytest
import yaml

from serving.observability.alert_config import AlertConfig, alert_config_from_data


def load_alert_config(path: Path) -> AlertConfig:
    """Validate the alerts document written to *path*; the defaults when there is none."""
    if not path.exists():
        return AlertConfig()
    return alert_config_from_data(yaml.safe_load(path.read_text()) or {})


def test_load_alert_config_minimal(tmp_path: Path):
    p = tmp_path / "alerts.yaml"
    p.write_text(
        textwrap.dedent(
            """
            rules:
              failed_request_rate:
                enabled: true
                window_sec: 300
                threshold_pct: 5.0
                min_samples: 50
                cooldown_sec: 900
            state_changes:
              circuit_open:
                enabled: true
                cooldown_sec: 300
            cost:
              user_overrun:
                enabled: false
                check_interval_sec: 300
                cooldown_sec: 86400
                thresholds_per_role: {free: 5.0}
            """
        )
    )
    cfg = load_alert_config(p)
    assert isinstance(cfg, AlertConfig)
    assert cfg.rules.failed_request_rate.threshold_pct == 5.0
    assert cfg.state_changes.circuit_open.enabled is True
    assert cfg.cost.user_overrun.thresholds_per_role["free"] == 5.0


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
            "client_error_burst",
            {"enabled": False},
            False,
            id="client-error-burst-can-be-turned-off",
        ),
        pytest.param(
            "stream_failure_rate",
            {"window_sec": 120},
            True,
            id="stream-failure-rate-stays-on-when-only-tuned",
        ),
        pytest.param(
            "stream_failure_rate",
            {"enabled": False},
            False,
            id="stream-failure-rate-can-be-turned-off",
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


def test_client_error_burst_on_with_no_alerts_file(tmp_path: Path):
    """Deliberate default: a relayed-4xx storm pages out of the box.

    Unlike ``auth_failure_spike`` — anonymous scanner noise with nothing to act
    on — every event this counts is an authenticated, routed request that failed
    in front of a user, and the card names the endpoint and status. The alerting
    framework as a whole is still off unless a deployment sets ``ALERTS_ENABLED``
    / ``SLACK_ALERTS_WEBHOOK_URL``, so "on" here only affects a deployment that
    has already asked to be paged.
    """
    cfg = load_alert_config(tmp_path / "missing.yaml")
    assert cfg.rules.client_error_burst.enabled is True
    assert cfg.rules.client_error_burst.window_sec == 600
    assert cfg.rules.client_error_burst.threshold_count == 12
    assert cfg.rules.client_error_burst.cooldown_sec == 3600
    assert cfg.rules.key_pool_exhaustion_burst.enabled is True
    assert cfg.rules.key_pool_exhaustion_burst.window_sec == 600
    assert cfg.rules.key_pool_exhaustion_burst.threshold_count == 12
    assert cfg.rules.key_pool_exhaustion_burst.cooldown_sec == 3600


def test_request_log_queue_saturation_on_with_no_alerts_file(tmp_path: Path):
    """A legacy alerts.yaml without this key gets a safe, documented default.

    Existing deployments keep every key they already configured; the only
    change is that the new loss warning is paged when the alert framework is
    otherwise enabled.
    """
    cfg = load_alert_config(tmp_path / "missing.yaml")
    assert cfg.rules.request_log_queue_saturation.enabled is True
    assert cfg.rules.request_log_queue_saturation.window_sec == 600
    assert cfg.rules.request_log_queue_saturation.threshold_count == 1
    assert cfg.rules.request_log_queue_saturation.cooldown_sec == 1800


def test_stream_failure_rate_on_with_no_alerts_file(tmp_path: Path):
    """Same deliberate default, and a **count** despite the ``_rate`` suffix.

    The ``Stream failed for model=`` log line carries no denominator — nothing
    counts the streams that finished — so a percentage would be measured against
    a number the rule cannot see.
    """
    cfg = load_alert_config(tmp_path / "missing.yaml")
    assert cfg.rules.stream_failure_rate.enabled is True
    assert cfg.rules.stream_failure_rate.window_sec == 600
    assert cfg.rules.stream_failure_rate.threshold_count == 8
    assert cfg.rules.stream_failure_rate.cooldown_sec == 3600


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


def test_a_registered_setting_falls_back_to_its_registered_default(tmp_path: Path, monkeypatch):
    """Row, environment, inline ``:-default``, registered default, then ``""``.

    ``${FAILED_REQUEST_ALERT_THRESHOLD}`` unset used to expand to "", which no
    count accepts, so the whole file failed to load.
    """
    from serving.observability.alert_config import _expand_env

    monkeypatch.delenv("FAILED_REQUEST_ALERT_THRESHOLD", raising=False)
    monkeypatch.delenv("NOT_A_REGISTERED_NAME", raising=False)
    p = tmp_path / "alerts.yaml"
    p.write_text(
        "rules:\n"
        "  client_error_burst:\n"
        "    threshold_count: ${FAILED_REQUEST_ALERT_THRESHOLD}\n"
        "  stream_failure_rate:\n"
        "    threshold_count: ${FAILED_REQUEST_ALERT_THRESHOLD:-9}\n"
    )

    cfg = load_alert_config(p)

    assert cfg.rules.client_error_burst.threshold_count == 200
    assert cfg.rules.stream_failure_rate.threshold_count == 9  # the inline default wins
    assert _expand_env("${FAILED_REQUEST_ALERT_THRESHOLD:-}") == ""
    assert _expand_env("${NOT_A_REGISTERED_NAME}") == ""
    monkeypatch.setenv("FAILED_REQUEST_ALERT_THRESHOLD", "40")
    assert load_alert_config(p).rules.client_error_burst.threshold_count == 40
