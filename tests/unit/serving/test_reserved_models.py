"""A model reserved for an application is reached by that application's requests only.

``API_KEY_AUTHORIZATION_RESERVED_MODELS`` names ``<application>=<model>``
pairs. A request comes from an application when it carries a key the
application created and the application's secret
(``API_KEY_AUTHORIZATION_APPLICATION_SECRETS``); the auth dependency then names
the application in the user context. The reservation is one more reason in the
access check every surface applies, so these tests pin the settings' reading,
which callers get through, and that a reservation only ever narrows.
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
    ENV_APPLICATION_SECRETS,
    ENV_RESERVED_MODELS,
    KEY_APPLICATION_COLUMN,
    KEY_APPLICATION_KEY,
    MIN_SECRET_LENGTH,
    SECRET_HEADER,
    application_has_secret,
    is_model_reserved_from,
    key_application_of,
    known_applications,
    requesting_application,
    reserved_for,
    reserved_models,
    validate_application_secrets_setting,
    validate_reserved_models_setting,
    with_reservation,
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


def _key_from(application: str | None, *, role: str = "free", **extra) -> dict:
    """A key's context; *application* is the one its request was proven to come from."""
    ctx = {"user_id": "owner-1", "role": role, "authenticated": True, "api_key_id": 21, **extra}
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


@pytest.mark.parametrize(
    "user_ctx",
    [
        pytest.param(None, id="anonymous"),
        pytest.param({"user_id": "owner-1", "role": "internal"}, id="console-session"),
        pytest.param(
            {"user_id": "anonymous", "role": "admin", "authenticated": False, "is_admin": True},
            id="anonymous-with-user-auth-off",
        ),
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


@pytest.mark.parametrize(
    "user_ctx",
    [
        pytest.param({"user_id": "owner-1", "role": "admin"}, id="console-session"),
        pytest.param(_key_from(None, role="admin"), id="own-key"),
        pytest.param(_key_from("other.example.org", role="admin"), id="another-applications-key"),
    ],
)
async def test_an_administrator_reaches_every_reserved_model(user_ctx, monkeypatch):
    route = _route(required_role="admin")
    assert await model_access_denial(route, RESERVED, user_ctx) is None
    # An entry that names no application keeps it from everyone else only.
    monkeypatch.setenv(ENV_RESERVED_MODELS, RESERVED)
    assert await model_access_denial(route, RESERVED, user_ctx) is None


async def test_an_administrators_key_still_keeps_to_its_own_models():
    """The reservation is lifted, not what the key was narrowed to."""
    key = _key_from(None, role="admin", **{KEY_ALLOWED_MODELS_KEY: [OPEN]})
    assert await model_access_denial(_route(), RESERVED, key) is ModelAccessDenial.OUTSIDE_KEY


async def test_an_unreserved_model_is_untouched():
    for user_ctx in (None, _key_from(None), _key_from(AGENT)):
        assert await model_access_denial(_route(OPEN), OPEN, user_ctx) is None


class _Resolver:
    """A runtime visibility override, as Admin sets one."""

    def __init__(self, role: str) -> None:
        self.role = role

    async def get_effective_required_role(self, model_id, default_role):
        return self.role


@pytest.mark.parametrize("required_role", ["pro", "admin"])
async def test_every_user_of_the_application_reaches_a_model_kept_for_a_higher_role(required_role):
    """The deployment offers it through the application to all its users."""
    for role in ("free", "pro"):
        key = _key_from(AGENT, role=role)
        assert await model_access_denial(_route(required_role=required_role), RESERVED, key) is None
        # A runtime override that keeps it internal does not hold them back either.
        assert (
            await model_access_denial(
                _route(), RESERVED, key, visibility_resolver=_Resolver(required_role)
            )
            is None
        )


async def test_everyone_else_is_still_held_to_the_role():
    """The role is lifted for the application's requests and for nobody else's."""
    internal = _route(required_role="internal")
    for user_ctx in (None, _key_from(None), _key_from("other.example.org")):
        assert await model_access_denial(internal, RESERVED, user_ctx) is ModelAccessDenial.RESERVED
    # An unreserved internal model stays internal, the application's key included.
    assert (
        await model_access_denial(_route(OPEN, required_role="internal"), OPEN, _key_from(AGENT))
        is ModelAccessDenial.ROLE
    )


async def test_removing_the_reservation_returns_the_model_to_its_role(monkeypatch):
    monkeypatch.delenv(ENV_RESERVED_MODELS)
    internal = _route(required_role="internal")

    for user_ctx in (_key_from(AGENT), _key_from(None)):
        assert await model_access_denial(internal, RESERVED, user_ctx) is ModelAccessDenial.ROLE
    assert await model_access_denial(internal, RESERVED, _key_from(None, role="internal")) is None


async def test_every_other_rule_still_holds_for_the_applications_key():
    """Only the role is lifted: what the account, its key and its tags allow still applies."""
    key = _key_from(AGENT)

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


async def test_the_agent_catalog_offers_a_reserved_model_to_administrators_only():
    """A grant is not the application's key, so only an administrator's may name the model."""
    router_exec = SimpleNamespace(
        routes={RESERVED: _route(), OPEN: _route(OPEN)}, embedding_routes={}
    )

    assert await agent_visible_models(router_exec, user_ctx={"role": "internal"}) == [OPEN]
    assert await agent_visible_models(router_exec, user_ctx={"role": "admin"}) == [RESERVED, OPEN]


# --- the lookup row -------------------------------------------------------------


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (None, None),
        ({KEY_APPLICATION_COLUMN: ""}, None),
        ({KEY_APPLICATION_COLUMN: 7}, None),
        ({KEY_APPLICATION_COLUMN: "Agent.Example.org"}, AGENT),
    ],
)
def test_the_application_of_a_lookup_row(row, expected):
    assert key_application_of(row) == expected


# --- the application's secret ---------------------------------------------------

SECRET = "s3cret-" + "a" * 32
NEXT_SECRET = "s3cret-" + "b" * 32
ROW = {KEY_APPLICATION_COLUMN: AGENT}


def _headers(secret: str | None) -> dict:
    """Request headers, as Starlette's case-insensitive mapping answers ``get``."""

    class _Headers(dict):
        def get(self, name, default=None):
            return super().get(name.lower(), default)

    return _Headers({} if secret is None else {SECRET_HEADER.lower(): secret})


@pytest.fixture
def secrets(monkeypatch):
    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{AGENT}={SECRET}")


@pytest.mark.parametrize(
    "presented",
    [None, "", SECRET[:-1], SECRET + "x", SECRET.upper(), "é" * 40],
    ids=["absent", "empty", "prefix", "longer", "other-case", "not-ascii"],
)
def test_the_key_alone_is_not_enough(secrets, presented):
    """The user can read the key; only the application's server holds the secret."""
    assert requesting_application(ROW, _headers(presented)) is None


def test_the_secret_without_the_applications_key_is_not_enough(secrets):
    for row in (None, {}, {KEY_APPLICATION_COLUMN: None}):
        assert requesting_application(row, _headers(SECRET)) is None


def test_one_applications_secret_does_not_speak_for_another(monkeypatch):
    monkeypatch.setenv(
        ENV_APPLICATION_SECRETS, f"{AGENT}={SECRET}, other.example.org={NEXT_SECRET}"
    )

    assert requesting_application(ROW, _headers(NEXT_SECRET)) is None
    assert (
        requesting_application({KEY_APPLICATION_COLUMN: "other.example.org"}, _headers(SECRET))
        is None
    )


def test_an_application_without_a_secret_reaches_nothing(monkeypatch):
    monkeypatch.delenv(ENV_APPLICATION_SECRETS, raising=False)

    assert requesting_application(ROW, _headers(SECRET)) is None
    assert requesting_application(ROW, _headers(None)) is None


def test_a_secret_can_be_replaced_without_an_outage(monkeypatch):
    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{AGENT}={SECRET},{AGENT}={NEXT_SECRET}")

    assert requesting_application(ROW, _headers(SECRET)) == AGENT
    assert requesting_application(ROW, _headers(NEXT_SECRET)) == AGENT

    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{AGENT}={NEXT_SECRET}")

    assert requesting_application(ROW, _headers(SECRET)) is None
    assert requesting_application(ROW, _headers(NEXT_SECRET)) == AGENT


def test_a_secret_too_short_to_be_one_is_never_accepted(monkeypatch):
    """An environment value is not validated. A weak secret must not work."""
    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{AGENT}=short")

    assert requesting_application(ROW, _headers("short")) is None


def test_a_request_without_headers_comes_from_no_application(secrets):
    assert requesting_application(ROW, None) is None


def test_admin_accepts_a_secret_long_enough_for_each_application():
    validate_application_secrets_setting("")
    validate_application_secrets_setting(f"{AGENT}={SECRET}, {AGENT}={NEXT_SECRET}")
    # The application ends at the first "=": a secret may hold one.
    validate_application_secrets_setting(f"localhost:3000={'=' * MIN_SECRET_LENGTH}")


@pytest.mark.parametrize(
    "bad",
    [
        SECRET,
        f"={SECRET}",
        f"{AGENT}=",
        f"{AGENT}={'a' * (MIN_SECRET_LENGTH - 1)}",
        f"https://{AGENT}/callback={SECRET}",
        f"{AGENT}={'a' * 20} {'a' * 20}",
    ],
    ids=["no-application", "empty-application", "no-secret", "short", "url", "space"],
)
def test_admin_refuses_a_secret_that_cannot_be_used(bad):
    with pytest.raises(ValueError, match=r"^entry 2 ") as refused:
        validate_application_secrets_setting(f"{AGENT}={SECRET}, {bad}")

    # Admin shows the message and logs keep it.
    assert SECRET not in str(refused.value)


# --- editing one model's reservation ----------------------------------------------


@pytest.mark.parametrize(
    ("raw", "applications", "expected"),
    [
        ("", ["agent.example.org"], "agent.example.org=m"),
        ("", [], ""),
        (
            "a.example.org=x,agent.example.org=m,b.example.org=y",
            [],
            "a.example.org=x,b.example.org=y",
        ),
        # Replaced where it stood, the others kept as written and in order.
        (
            "a.example.org=x,agent.example.org=m,b.example.org=y",
            ["agent.example.org", "other.example.org"],
            "a.example.org=x,agent.example.org=m,other.example.org=m,b.example.org=y",
        ),
        # An entry reserving it for nobody is replaced too; another model's is not.
        ("=m, =x", ["agent.example.org"], "agent.example.org=m,=x"),
        # A model id is matched whole.
        ("agent.example.org=m2", ["agent.example.org"], "agent.example.org=m2,agent.example.org=m"),
    ],
)
def test_one_models_reservation_is_rewritten_and_nothing_else(raw, applications, expected):
    assert with_reservation(raw, "m", applications) == expected


def test_the_result_reads_back_as_what_was_chosen(monkeypatch):
    raw = with_reservation(f"{AGENT}=other, ={RESERVED}", RESERVED, [AGENT, "b.example.org"])
    monkeypatch.setenv(ENV_RESERVED_MODELS, raw)

    assert reserved_for(RESERVED) == [AGENT, "b.example.org"]
    assert reserved_for("other") == [AGENT]
    assert reserved_for("unreserved") == []
    validate_reserved_models_setting(raw)


def test_the_applications_are_the_listed_callbacks_hosts(monkeypatch):
    monkeypatch.setenv(
        "API_KEY_AUTHORIZATION_CALLBACKS",
        "https://agent.example.org/connected, http://localhost:3000/cb, https://b.example.org:8443/x",
    )
    assert known_applications() == ["agent.example.org", "b.example.org:8443", "localhost:3000"]


def test_whether_an_application_has_a_secret(monkeypatch):
    monkeypatch.setenv(ENV_APPLICATION_SECRETS, f"{AGENT}={SECRET}, b.example.org=short")
    assert application_has_secret(AGENT)
    assert application_has_secret(AGENT.upper())
    # A secret too short to be accepted is no secret.
    assert not application_has_secret("b.example.org")
    assert not application_has_secret("c.example.org")
