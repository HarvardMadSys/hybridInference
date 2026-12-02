"""``research_consent_required``: which terms ``/site-config`` tells the console to show."""

from __future__ import annotations

from typing import Any

import pytest

from serving.auth import signup_policy
from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY
from serving.config.settings import get_settings

KEY = "signup_research_consent"


class _Runtime:
    """The runtime cache, and a store read the resolver must never make."""

    def __init__(self, cached: tuple[bool, Any] = (False, None)) -> None:
        self._cached = cached

    def get_cached(self, key: str) -> tuple[bool, Any]:
        assert key == KEY
        return self._cached

    async def get_bool(self, key: str) -> bool:  # pragma: no cover - must not run
        raise AssertionError("/site-config must not read the store for this setting")


@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    monkeypatch.delenv("SIGNUP_RESEARCH_CONSENT", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _use(monkeypatch, runtime: _Runtime | None) -> None:
    def instance() -> _Runtime:
        if runtime is None:
            raise RuntimeError("not initialized")
        return runtime

    monkeypatch.setattr(signup_policy, "get_runtime_settings_instance", instance)


def _environment_says(monkeypatch, value: str) -> None:
    monkeypatch.setenv("SIGNUP_RESEARCH_CONSENT", value)
    get_settings.cache_clear()


def test_the_setting_is_off_unless_a_deployment_turns_it_on():
    entry = RUNTIME_SETTINGS_REGISTRY[KEY]
    assert entry["type"] == "bool"
    assert entry["default"] is False
    # What new users consent to: a stolen session must not change it alone.
    assert entry["security_relevant"] is True
    assert get_settings().signup_research_consent is False


@pytest.mark.parametrize(("environment", "expected"), [(None, False), ("1", True), ("true", True)])
def test_without_a_database_the_environment_decides(monkeypatch, environment, expected):
    if environment is not None:
        _environment_says(monkeypatch, environment)
    _use(monkeypatch, None)
    assert signup_policy.research_consent_required() is expected


@pytest.mark.parametrize("stored", [True, False])
def test_the_loaded_value_wins_over_the_environment(monkeypatch, stored):
    # An administrator's choice in Admin outranks the seed.
    _environment_says(monkeypatch, "0" if stored else "1")
    _use(monkeypatch, _Runtime(cached=(True, stored)))
    assert signup_policy.research_consent_required() is stored


def test_before_the_first_load_the_environment_decides_without_a_read(monkeypatch):
    _environment_says(monkeypatch, "1")
    _use(monkeypatch, _Runtime(cached=(False, None)))
    assert signup_policy.research_consent_required() is True
