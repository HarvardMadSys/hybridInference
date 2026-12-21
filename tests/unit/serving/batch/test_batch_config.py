"""Batch inference settings: defaults, live overrides, and the role gate."""

from __future__ import annotations

import pytest

from serving.batch import config as batch_config_module
from serving.batch.config import BatchConfig, batch_config, may_use_batch


@pytest.fixture
def stored(monkeypatch):
    """Values the configuration resolver answers with, keyed like config_value()."""
    values: dict[str, str] = {}

    def fake_config_value(key: str, default: str | None = None) -> str | None:
        return values.get(key, default)

    monkeypatch.setattr(batch_config_module, "config_value", fake_config_value)
    return values


def test_defaults_restrict_batches_to_internal_users(stored):
    config = batch_config()

    assert config == BatchConfig()
    assert config.enabled is True
    assert config.min_role == "internal"
    assert config.default_model_concurrency == 64
    assert config.role_concurrency == {"free": 8, "pro": 16, "internal": 64, "admin": 64}
    assert config.max_body_bytes == 32 * 1024 * 1024
    assert config.completion_window_seconds == 24 * 3600
    assert config.file_window_seconds == 24 * 3600
    assert config.unlimited_window is False


@pytest.mark.parametrize(
    ("key", "raw", "field", "expected"),
    [
        ("BATCH_MIN_ROLE", "superuser", "min_role", "internal"),
        ("BATCH_MODEL_CONCURRENCY", "-1", "default_model_concurrency", 64),
        ("BATCH_MAX_REQUESTS", "lots", "max_requests", 50_000),
        ("BATCH_MAX_REQUESTS", "0", "max_requests", 50_000),
        ("BATCH_COMPLETION_WINDOW_HOURS", "169", "completion_window_hours", 24),
        ("BATCH_COMPLETION_WINDOW_HOURS", "-1", "completion_window_hours", 24),
        ("BATCH_ENABLED", "", "enabled", True),
    ],
)
def test_unusable_values_fall_back_to_the_default(stored, key, raw, field, expected):
    stored[key] = raw

    assert getattr(batch_config(), field) == expected


def test_min_role_is_configurable():
    assert may_use_batch("pro", BatchConfig(min_role="pro")) is True
    assert may_use_batch("internal", BatchConfig(min_role="admin")) is False


def test_may_use_batch_reads_the_live_config_by_default(stored):
    stored["BATCH_MIN_ROLE"] = "free"

    assert may_use_batch("free") is True


def test_an_unusable_role_quota_falls_back_to_that_roles_default(stored):
    stored["BATCH_ROLE_CONCURRENCY_PRO"] = "-3"
    stored["BATCH_ROLE_CONCURRENCY_FREE"] = "many"

    assert batch_config().role_concurrency == {"free": 8, "pro": 16, "internal": 64, "admin": 64}
