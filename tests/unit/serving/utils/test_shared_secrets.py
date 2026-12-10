"""The length rule for the gateway's shared tokens, and where it applies.

``ADMIN_TOKEN``, ``GATEWAY_GRANT_DISPATCH_TOKEN`` and ``OPENINFRA_INGEST_TOKEN``
are each one string with no account behind it (``serving.utils.shared_secrets``).
A short one is refused where it would be stored, passed over when a stored value
wins, and stops the gateway from starting when it comes from the environment
alone. ``OPENINFRA_HISTORY_PASSWORD`` is shared the same way but may be any
length: a short one applies wherever it comes from.
"""

from __future__ import annotations

import pytest

from serving.config import app_config
from serving.config.app_config_registry import static_entries, static_entry
from serving.config.settings import get_settings
from serving.openinfra import config as openinfra_config
from serving.utils.shared_secrets import (
    MIN_SHARED_SECRET_LENGTH,
    shared_secret_problem,
    validate_shared_secret,
)
from tests.fixtures.app_config_store import FakeAppConfigStore, row

SHARED_TOKENS = (
    "ADMIN_TOKEN",
    "GATEWAY_GRANT_DISPATCH_TOKEN",
    "OPENINFRA_INGEST_TOKEN",
)
GOOD = "g0Od-shared-token-" + "x" * (MIN_SHARED_SECRET_LENGTH - 18)
SHORT = "short-shared-token"


@pytest.fixture
def clean_env(monkeypatch):
    """No registered setting set in the environment, and an empty model catalog."""
    for entry in static_entries():
        monkeypatch.delenv(entry.key, raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv("MODEL_CATALOG", "{}")
    get_settings.cache_clear()
    return monkeypatch


async def _boot(store: FakeAppConfigStore) -> None:
    await app_config.load(store)
    app_config.attach(store)


def _in_force(key: str) -> str | None:
    if key == "ADMIN_TOKEN":
        return get_settings().admin_token
    return app_config.config_value(key)


@pytest.mark.parametrize("raw", ["", "   ", "\n"])
def test_blank_turns_the_feature_off_and_passes(raw):
    validate_shared_secret(raw)


def test_a_value_of_the_minimum_length_passes_with_or_without_surrounding_space():
    assert len(GOOD) == MIN_SHARED_SECRET_LENGTH
    validate_shared_secret(GOOD)
    validate_shared_secret(f"  {GOOD}\n")


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        ("a" * (MIN_SHARED_SECRET_LENGTH - 1), "at least 32 characters"),
        (f"  {'a' * (MIN_SHARED_SECRET_LENGTH - 1)}  ", "at least 32 characters"),
        ("a" * 16 + " " + "a" * 16, "printable ASCII characters without spaces"),
        ("a" * 16 + "\t" + "a" * 16, "printable ASCII characters without spaces"),
        ("é" * MIN_SHARED_SECRET_LENGTH, "printable ASCII characters without spaces"),
    ],
    ids=["short", "short-padded", "space", "tab", "non-ascii"],
)
def test_a_short_or_unsendable_value_is_refused_without_quoting_it(raw, problem):
    with pytest.raises(ValueError, match=problem) as refused:
        validate_shared_secret(raw)

    assert raw.strip() not in str(refused.value)
    assert shared_secret_problem(raw.strip()) == str(refused.value)


@pytest.mark.parametrize("key", SHARED_TOKENS)
def test_each_shared_token_setting_carries_the_rule(key):
    entry = static_entry(key)

    assert entry is not None
    assert entry.secret
    assert entry.validator is not None
    assert "at least 32" in entry.description
    entry.validator("")
    entry.validator(GOOD)
    with pytest.raises(ValueError, match="at least 32 characters"):
        entry.validator(SHORT)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", SHARED_TOKENS)
async def test_a_short_token_from_the_environment_stops_the_gateway(clean_env, key):
    clean_env.setenv(key, SHORT)
    get_settings.cache_clear()
    await _boot(FakeAppConfigStore())

    with pytest.raises(app_config.ConfigBootstrapError) as refused:
        app_config.require_valid_environment()

    assert key in str(refused.value)
    assert "at least 32 characters" in str(refused.value)
    assert SHORT not in str(refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", SHARED_TOKENS)
async def test_a_token_of_the_minimum_length_from_the_environment_applies(clean_env, key):
    clean_env.setenv(key, GOOD)
    get_settings.cache_clear()
    await _boot(FakeAppConfigStore())

    app_config.require_valid_environment()

    assert _in_force(key) == GOOD


@pytest.mark.asyncio
@pytest.mark.parametrize("key", SHARED_TOKENS)
async def test_a_stored_token_wins_over_a_short_one_from_the_environment(clean_env, key):
    clean_env.setenv(key, SHORT)
    get_settings.cache_clear()
    await _boot(FakeAppConfigStore([row(key, GOOD, secret=True)]))

    app_config.require_valid_environment()

    assert _in_force(key) == GOOD


@pytest.mark.asyncio
@pytest.mark.parametrize("key", SHARED_TOKENS)
async def test_a_short_stored_token_does_not_apply(clean_env, key):
    await _boot(FakeAppConfigStore([row(key, SHORT, secret=True)]))

    assert not _in_force(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", SHARED_TOKENS)
async def test_admin_refuses_to_store_a_short_token(clean_env, key):
    store = FakeAppConfigStore()
    await _boot(store)

    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.update({key: SHORT}, updated_by="admin")

    assert "at least 32 characters" in str(refused.value.detail)
    assert SHORT not in str(refused.value.detail)
    assert key not in await store.fetch_all()

    await app_config.update({key: GOOD}, updated_by="admin")
    assert (await store.fetch_all())[key].value == GOOD


def test_the_history_password_carries_no_length_rule():
    entry = static_entry(openinfra_config.HISTORY_PASSWORD)

    assert entry is not None
    assert entry.secret
    assert entry.validator is None
    assert "at least 32" not in entry.description


@pytest.mark.asyncio
async def test_a_short_history_password_from_the_environment_applies(clean_env):
    clean_env.setenv(openinfra_config.HISTORY_PASSWORD, SHORT)
    get_settings.cache_clear()
    await _boot(FakeAppConfigStore())

    app_config.require_valid_environment()

    assert openinfra_config.history_password() == SHORT


@pytest.mark.asyncio
async def test_a_short_stored_history_password_applies(clean_env):
    await _boot(FakeAppConfigStore([row(openinfra_config.HISTORY_PASSWORD, SHORT, secret=True)]))

    assert openinfra_config.history_password() == SHORT


@pytest.mark.asyncio
async def test_admin_stores_a_short_history_password(clean_env):
    store = FakeAppConfigStore()
    await _boot(store)

    await app_config.update({openinfra_config.HISTORY_PASSWORD: SHORT}, updated_by="admin")

    assert (await store.fetch_all())[openinfra_config.HISTORY_PASSWORD].value == SHORT
    assert openinfra_config.history_password() == SHORT
