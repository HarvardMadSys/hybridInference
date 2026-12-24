"""``serving.auth.research_consent``: what sign-up records, and who is asked at sign-in."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from serving.auth import research_consent
from serving.config.runtime_settings import init_runtime_settings
from serving.config.settings import get_settings

CONSENTED = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _environment(monkeypatch, consent_policy):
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


def test_registration_cannot_replace_an_existing_policy(consent_policy):
    with pytest.raises(ValueError, match="already registered"):
        research_consent.register_consent_policy(
            terms=consent_policy, refusal="No", signup=bool, pending=AsyncMock(), eligible=bool
        )


@pytest.mark.parametrize("bad_id", ["age", "terms", ""])
def test_invalid_confirmation_ids_abort_startup(consent_policy, monkeypatch, bad_id):
    monkeypatch.setattr(research_consent, "_policy", None)
    consent_policy["en"]["items"][0]["id"] = bad_id
    with pytest.raises(ValueError):
        research_consent.register_consent_policy(
            terms=consent_policy, refusal="No", signup=bool, pending=AsyncMock(), eligible=bool
        )


@pytest.mark.parametrize(
    ("screen", "order"),
    [
        ("signup", ["terms", "extra"]),
        ("signup", ["age", "extra"]),
        ("sign_in", ["age", "terms"]),
        ("sign_in", ["terms", "extra", "extra"]),
        ("sign_in", ["terms", "extra", "unknown"]),
    ],
)
def test_screen_cannot_silently_drop_a_confirmation_or_introduce_one(
    screen, order, consent_policy, monkeypatch
):
    monkeypatch.setattr(research_consent, "_policy", None)
    consent_policy["en"][screen]["confirmations"] = order
    with pytest.raises(ValueError, match="screen confirmations"):
        research_consent.register_consent_policy(
            terms=consent_policy, refusal="No", signup=bool, pending=AsyncMock(), eligible=bool
        )


def test_changing_locale_cannot_change_the_flow(consent_policy, monkeypatch):
    monkeypatch.setattr(research_consent, "_policy", None)
    consent_policy["zh-CN"] = deepcopy(consent_policy["en"])
    consent_policy["zh-CN"]["sign_in"]["confirmations"].reverse()
    with pytest.raises(ValueError, match="translations"):
        research_consent.register_consent_policy(
            terms=consent_policy, refusal="No", signup=bool, pending=AsyncMock(), eligible=bool
        )


def test_empty_bullet_lists_are_rejected_before_publication(consent_policy, monkeypatch):
    monkeypatch.setattr(research_consent, "_policy", None)
    consent_policy["en"]["items"][0]["body"] = [[]]
    with pytest.raises(ValueError):
        research_consent.register_consent_policy(
            terms=consent_policy, refusal="No", signup=bool, pending=AsyncMock(), eligible=bool
        )


def test_missing_or_uncertain_evidence_does_not_authorize_data_use(monkeypatch):
    from dataclasses import replace

    assert not research_consent.eligible(None, CONSENTED)
    assert not research_consent.eligible("yesterday", CONSENTED)
    assert not research_consent.eligible(CONSENTED.replace(tzinfo=None), CONSENTED)
    assert research_consent.eligible(CONSENTED, CONSENTED)

    def unavailable(*args):
        raise RuntimeError("policy unavailable")

    for decision in (unavailable, lambda *_: 1, lambda *_: None):
        monkeypatch.setattr(
            research_consent, "_policy", replace(research_consent._policy, eligible=decision)
        )
        assert not research_consent.eligible(CONSENTED, CONSENTED)
    monkeypatch.setattr(research_consent, "_policy", None)
    assert not research_consent.eligible(CONSENTED, CONSENTED)
