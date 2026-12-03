"""``serving.auth.research_consent``: what sign-up records, and who is asked at sign-in."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from serving.auth import research_consent
from serving.config.runtime_settings import init_runtime_settings
from serving.config.settings import get_settings

CONSENTED = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    monkeypatch.delenv("SIGNUP_RESEARCH_CONSENT", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def store():
    return AsyncMock()


def _deployment_asks(store, asks: bool) -> None:
    """Load the setting as an administrator's write in this process would."""
    init_runtime_settings(store).set_cached("signup_research_consent", asks)


@pytest.mark.parametrize("given", [True, False])
def test_a_deployment_that_does_not_ask_records_the_terms(store, given):
    # Consent sent anyway (a console that still showed the research terms) is
    # not recorded: the terms in force are the neutral ones.
    _deployment_asks(store, False)
    assert research_consent.signup_consent(research_consent=given) == "terms"


def test_a_deployment_that_asks_records_research_consent(store):
    _deployment_asks(store, True)
    assert research_consent.signup_consent(research_consent=True) == "research"


def test_a_deployment_that_asks_refuses_a_sign_up_without_it(store):
    _deployment_asks(store, True)
    assert research_consent.signup_consent(research_consent=False) is None


def test_before_the_settings_load_the_environment_decides(monkeypatch):
    monkeypatch.setenv("SIGNUP_RESEARCH_CONSENT", "1")
    get_settings.cache_clear()
    assert research_consent.signup_consent(research_consent=False) is None


async def test_no_account_is_asked_while_the_deployment_does_not_ask(store):
    _deployment_asks(store, False)

    assert await research_consent.consent_pending(store, {"id": "u-1"}) is False
    store.get_research_consent_at.assert_not_awaited()


async def test_an_account_that_consented_is_not_asked_and_costs_no_read(store):
    _deployment_asks(store, True)

    row = {"id": "u-1", "research_consent_at": CONSENTED}
    assert await research_consent.consent_pending(store, row) is False
    store.get_research_consent_at.assert_not_awaited()


async def test_an_account_without_consent_is_asked(store):
    _deployment_asks(store, True)
    store.get_research_consent_at.return_value = None

    row = {"id": "u-1", "research_consent_at": None}
    assert await research_consent.consent_pending(store, row) is True
    store.get_research_consent_at.assert_awaited_once_with("u-1")


async def test_a_cached_row_older_than_the_consent_does_not_ask_again(store):
    """Another process recorded the consent; this one's cached row predates it."""
    _deployment_asks(store, True)
    store.get_research_consent_at.return_value = CONSENTED

    row = {"id": "u-1", "research_consent_at": None}
    assert await research_consent.consent_pending(store, row) is False
