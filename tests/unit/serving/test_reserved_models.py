"""A model reserved for an application is reached with that application's keys only.

``API_KEY_AUTHORIZATION_RESERVED_MODELS`` names ``<application>=<model>``
pairs. The reservation is one more reason in the access check every surface
applies, so these tests pin the setting's reading, which callers it lets
through, and that it only ever narrows.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from serving.model_access import (
    GRANT_ALLOWED_MODELS_KEY,
    KEY_ALLOWED_MODELS_KEY,
    ModelAccessDenial,
    model_access_denial,
)
from serving.model_catalog import agent_visible_models
from serving.reserved_models import (
    ENV_RESERVED_MODELS,
    KEY_APPLICATION_COLUMN,
    KEY_APPLICATION_KEY,
    is_model_reserved_from,
    key_application_of,
    reserved_models,
    validate_reserved_models_setting,
)
from serving.utils.key_authorization import key_metadata, parse_callback

AGENT = "agent.example.org"
RESERVED = "reserved-model"
OPEN = "open-model"


@pytest.fixture(autouse=True)
def _reserved(monkeypatch):
    monkeypatch.setenv(ENV_RESERVED_MODELS, f"{AGENT}={RESERVED}")


def _route(canonical: str = RESERVED, *, required_role: str = "free"):
    adapter = SimpleNamespace(config=SimpleNamespace(id=canonical, model_type="chat"))
    return SimpleNamespace(
        adapters=[(adapter, 1.0)], published=True, required_role=required_role, admin_only=False
    )


def _key_from(application: str | None, **extra) -> dict:
    ctx = {"user_id": "owner-1", "role": "free", "authenticated": True, "api_key_id": 21, **extra}
    if application is not None:
        ctx[KEY_APPLICATION_KEY] = application
    return ctx


# --- the setting -------------------------------------------------------------


def test_no_setting_reserves_nothing(monkeypatch):
    monkeypatch.delenv(ENV_RESERVED_MODELS)

    assert reserved_models() == {}
    assert is_model_reserved_from(RESERVED, None) is False


def test_a_model_can_be_reserved_for_several_applications(monkeypatch):
    monkeypatch.setenv(
        ENV_RESERVED_MODELS,
        f" {AGENT}={RESERVED} , ,localhost:3000={RESERVED},{AGENT}=vendor/model=v2 ",
    )

    assert reserved_models() == {
        RESERVED: frozenset({AGENT, "localhost:3000"}),
        # The application ends at the first "=": a model id may hold one.
        "vendor/model=v2": frozenset({AGENT}),
    }


def test_a_change_to_the_setting_applies_at_once(monkeypatch):
    assert is_model_reserved_from(RESERVED, None) is True

    monkeypatch.setenv(ENV_RESERVED_MODELS, f"{AGENT}={OPEN}")

    assert is_model_reserved_from(RESERVED, None) is False
    assert is_model_reserved_from(OPEN, None) is True


@pytest.mark.parametrize("raw", [RESERVED, f"={RESERVED}", f" = {RESERVED}"])
def test_an_entry_without_an_application_hides_its_model_from_everyone(monkeypatch, raw):
    """An environment value is not validated. A typo must not publish the model."""
    monkeypatch.setenv(ENV_RESERVED_MODELS, raw)

    assert reserved_models() == {RESERVED: frozenset()}
    assert is_model_reserved_from(RESERVED, _key_from(AGENT)) is True


def test_an_entry_without_a_model_reserves_nothing(monkeypatch):
    monkeypatch.setenv(ENV_RESERVED_MODELS, f"{AGENT}=")

    assert reserved_models() == {}


def test_admin_accepts_pairs_of_a_callback_host_and_a_model():
    validate_reserved_models_setting("")
    validate_reserved_models_setting(f"{AGENT}={RESERVED}, localhost:3000=vendor/model=v2")
    # A host is read without regard to case, as a browser reads it.
    validate_reserved_models_setting(f"Agent.Example.org={RESERVED}")


@pytest.mark.parametrize(
    "bad",
    [
        RESERVED,
        f"={RESERVED}",
        f"{AGENT}=",
        f"https://{AGENT}/callback={RESERVED}",
        f"{AGENT}/callback={RESERVED}",
        f"{AGENT}:443={RESERVED}",
        f"agent example={RESERVED}",
    ],
)
def test_admin_refuses_an_entry_that_could_never_match(bad):
    with pytest.raises(ValueError, match=r"^entry 2 "):
        validate_reserved_models_setting(f"{AGENT}={OPEN}, {bad}")


def test_the_application_is_named_as_its_keys_are():
    """The setting, the consent page and the key's metadata share one spelling."""
    callback = parse_callback("https://Agent.Example.org:8443/connected?state=1")

    validate_reserved_models_setting(f"{callback.host}={RESERVED}")
    assert key_metadata(callback)["callback_host"] == callback.host == "agent.example.org:8443"


# --- which callers reach a reserved model -------------------------------------


async def test_the_applications_key_reaches_the_model():
    assert await model_access_denial(_route(), RESERVED, _key_from(AGENT)) is None


@pytest.mark.parametrize(
    "user_ctx",
    [
        pytest.param(None, id="anonymous"),
        pytest.param({"user_id": "owner-1", "role": "admin"}, id="console-session-of-an-admin"),
        pytest.param(_key_from(None), id="another-key-of-the-account"),
        pytest.param(_key_from("other.example.org"), id="another-applications-key"),
        pytest.param(_key_from(None, **{KEY_ALLOWED_MODELS_KEY: [RESERVED]}), id="allowlisted-key"),
        pytest.param(
            {"user_id": "owner-1", "role": "free", GRANT_ALLOWED_MODELS_KEY: [RESERVED]},
            id="inference-grant",
        ),
    ],
)
async def test_no_other_caller_reaches_the_model(user_ctx):
    for grant_scope in (True, False):
        assert (
            await model_access_denial(_route(), RESERVED, user_ctx, grant_scope=grant_scope)
            is ModelAccessDenial.RESERVED
        )


async def test_an_unreserved_model_is_untouched():
    for user_ctx in (None, _key_from(None), _key_from(AGENT)):
        assert await model_access_denial(_route(OPEN), OPEN, user_ctx) is None


async def test_a_reservation_never_opens_a_model():
    """Every other rule still holds for the application's key."""
    key = _key_from(AGENT)

    assert (
        await model_access_denial(_route(required_role="pro"), RESERVED, key)
        is ModelAccessDenial.ROLE
    )
    assert (
        await model_access_denial(_route(), RESERVED, {**key, "disabled_models": [RESERVED]})
        is ModelAccessDenial.DISABLED
    )
    assert (
        await model_access_denial(_route(), RESERVED, {**key, KEY_ALLOWED_MODELS_KEY: [OPEN]})
        is ModelAccessDenial.OUTSIDE_KEY
    )


async def test_an_alias_is_held_to_its_models_reservation():
    assert await model_access_denial(_route(), "an-alias", None) is ModelAccessDenial.RESERVED
    assert await model_access_denial(_route(), "an-alias", _key_from(AGENT)) is None


async def test_the_application_is_matched_whatever_its_case():
    assert await model_access_denial(_route(), RESERVED, _key_from("Agent.Example.org")) is None


async def test_the_agent_catalog_leaves_a_reserved_model_out():
    """A grant is not the application's key, so the catalog must not offer the model."""
    router_exec = SimpleNamespace(
        routes={RESERVED: _route(), OPEN: _route(OPEN)}, embedding_routes={}
    )

    assert await agent_visible_models(router_exec, user_ctx={"role": "admin"}) == [OPEN]


# --- the lookup row -------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (None, None),
        ({}, None),
        ({KEY_APPLICATION_COLUMN: None}, None),
        ({KEY_APPLICATION_COLUMN: ""}, None),
        ({KEY_APPLICATION_COLUMN: 7}, None),
        ({KEY_APPLICATION_COLUMN: AGENT}, AGENT),
    ],
)
def test_the_application_of_a_lookup_row(row, expected):
    assert key_application_of(row) == expected
