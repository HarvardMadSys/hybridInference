"""Database documents, neutral startup and portable configuration backups."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from routing.routers import FixedRouter
from serving.config import app_config
from serving.config.distribution import get_active_distribution_config
from serving.config.documents import (
    WITHHELD_COOKIE,
    DocumentError,
    encode,
    get,
    inline_cookies,
    parse,
    resolve_credentials,
    separate_secrets,
    validate,
    withhold_inline_cookies,
)
from serving.model_effort_capabilities import model_effort_domain
from serving.servers.registry import register_from_models_document
from serving.servers.routers import site_config
from tests.fixtures.app_config_store import FakeAppConfigStore


@pytest.fixture
def configuration(monkeypatch):
    for key in (
        "MODEL_CATALOG",
        "ROUTING_POLICY",
        "ALERT_RULES",
        "SITE_CONFIGURATION",
        "SITE_BRANDING",
    ):
        monkeypatch.delenv(key, raising=False)
    app_config.reset_state()
    yield
    app_config.reset_state()


async def load(rows=()):
    store = FakeAppConfigStore(list(rows))
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    return store


async def test_document_validation_refuses_inline_secrets_without_writing(configuration):
    store = await load()
    text = json.dumps({"models": [{"id": "one", "api_key": "never-publish"}]})
    with pytest.raises(app_config.ConfigUpdateError):
        await app_config.update({"MODEL_CATALOG": text}, updated_by="admin")
    assert "MODEL_CATALOG" not in store.rows
    assert "never-publish" not in str(app_config.describe())


async def test_catalog_and_referenced_credentials_round_trip_through_backup(configuration):
    document, secrets = separate_secrets(
        {
            "models": [
                {
                    "id": "one",
                    "name": "One",
                    "provider": "vllm",
                    "base_url": "http://localhost:9/v1",
                    "api_key": "private-provider-key",
                    "route": [{"kind": "vllm"}],
                }
            ]
        },
        "models",
    )
    await load()
    await app_config.update(
        {"MODEL_CATALOG": json.dumps(document), **secrets},
        dict.fromkeys(secrets, True),
        updated_by="admin",
    )
    public = await app_config.export_rows()
    assert "private-provider-key" not in json.dumps(public, default=str)
    assert any(item["key"] == "MODEL_CATALOG" and item["value"] for item in public)
    complete = await app_config.export_rows(include_secret_values=True)
    assert "private-provider-key" in json.dumps(complete, default=str)
    destination = FakeAppConfigStore()
    await app_config.load(destination, bootstrap=False)
    app_config.attach(destination)
    await app_config.restore_rows(complete, updated_by="restore-test")
    assert destination.rows["MODEL_CATALOG"].value == json.dumps(document)
    assert destination.rows[next(iter(secrets))].value == "private-provider-key"


async def test_site_policy_updates_invalidate_public_snapshot(configuration):
    await load()
    assert get_active_distribution_config() is None
    value = {
        "schema_version": 1,
        "distribution": {"id": "configured"},
        "features": {"public_signup": False},
    }
    await app_config.update({"SITE_CONFIGURATION": json.dumps(value)}, updated_by="admin")
    assert get_active_distribution_config().features.public_signup is False
    value["distribution"]["id"] = "changed"
    await app_config.update({"SITE_CONFIGURATION": json.dumps(value)}, updated_by="admin")
    assert get_active_distribution_config().distribution.id == "changed"


async def test_branding_can_be_configured_without_a_site_document(configuration):
    await load()
    root = Path(__file__).resolve().parents[4]
    await app_config.update(
        {"SITE_BRANDING": (root / "config/examples/branding.example.json").read_text()},
        updated_by="admin",
    )
    response = await site_config.get_site_config()
    assert response["distribution"]["id"] == "neutral"
    assert response["branding"]["organization"]["name"] == "Example Organization"


@pytest.mark.parametrize(
    "key,text,reason",
    [
        ("MODEL_CATALOG", "models: []", "valid JSON object"),
        ("MODEL_CATALOG", '[{"models": []}]', "must be a JSON object"),
        ("MODEL_CATALOG", '{"models": [{"id": "no-adapter"}]}', "kind is required"),
        (
            "MODEL_CATALOG",
            '{"models": [{"id": "one", "route": [{"kind": "vllm", "weight": -1}]}]}',
            r"weight must be a number, 0 or more \(model 'one', route 1\)",
        ),
        (
            "SITE_CONFIGURATION",
            '{"schema_version":1,"distribution":{"id":"x"},"paths":{"models":"models.yaml"}}',
            "file paths are retired",
        ),
        ("SITE_BRANDING", '{"unexpected_secret": "secret"}', "Field required"),
    ],
)
def test_invalid_documents_are_refused(key, text, reason):
    with pytest.raises(DocumentError, match=reason):
        validate(key, text)


def test_import_secret_names_never_depend_on_credential_values():
    first, first_secrets = separate_secrets(
        {"headers": {"Authorization": "Bearer first"}}, "models"
    )
    second, second_secrets = separate_secrets(
        {"headers": {"Authorization": "Bearer second"}}, "models"
    )
    assert first == second
    assert list(first_secrets) == list(second_secrets)


def test_a_saved_catalog_lists_a_routes_effort_levels_in_the_order_it_declares():
    """A saved catalog keeps its key order, so a route's effort levels are listed as declared.

    The command-line import and Admin's model and provider removals save the
    whole catalog through ``encode``. Sorting its keys listed every route's
    levels alphabetically, ``none`` between ``medium`` and ``xhigh``.
    """
    effort_map = {"none": "none", "low": "low", "medium": "high", "high": "high", "xhigh": "max"}
    route = {"kind": "vllm", "base_url": "http://127.0.0.1:1", "reasoning_effort_map": effort_map}
    document = {"models": [{"id": "reasoner", "name": "reasoner", "route": [route]}]}

    router = FixedRouter()
    register_from_models_document(router, parse(encode(document)))

    adapters = [adapter for adapter, _weight in router.routes["reasoner"].adapters]
    assert model_effort_domain(adapters) == list(effort_map)


@pytest.mark.parametrize(
    "key,filename",
    [
        ("SITE_CONFIGURATION", "distribution.example.json"),
        ("SITE_BRANDING", "branding.example.json"),
        ("MODEL_CATALOG", "models.openrouter.json"),
        ("MODEL_CATALOG", "models.routewise.json"),
        ("MODEL_CATALOG", "models.routewise.quota.json"),
        ("ROUTING_POLICY", "routing.minimal.json"),
    ],
)
def test_application_examples_can_be_saved_in_admin(key, filename):
    root = Path(__file__).resolve().parents[4]
    validate(key, (root / "config/examples" / filename).read_text())


def test_site_configuration_refuses_an_unsupported_schema_version():
    with pytest.raises(DocumentError):
        validate("SITE_CONFIGURATION", '{"schema_version": 2, "distribution": {"id": "x"}}')


def test_token_limits_are_numbers_rather_than_credentials():
    value = {
        "models": [
            {
                "id": "limits",
                "provider": "vllm",
                "router": "routewise",
                "router_params": {"output_default_tokens": 512},
                "extra_body": {"max_tokens": 1024},
            }
        ]
    }
    document, secrets = separate_secrets(value, "models")
    assert document == value and not secrets
    validate("MODEL_CATALOG", json.dumps(document))


async def test_per_token_rate_router_params_are_not_treated_as_credentials(
    configuration, monkeypatch
):
    """A nimbus model's cloud latency line carries ``per_input_token_ms``."""
    value = {
        "models": [
            {
                "id": "nimbus-model",
                "provider": "sglang",
                "router": "nimbus",
                "router_params": {
                    "cloud_ttft": {"fixed_ms": 784.3, "per_input_token_ms": 0.036542}
                },
                "route": [
                    {
                        "kind": "sglang",
                        "base_url": "http://127.0.0.1:8001/v1",
                        "deployment_type": "self_hosted",
                        "admission": "nimbus",
                    },
                    {
                        "kind": "openai_compat",
                        "base_url": "https://provider.example/v1",
                        "deployment_type": "provider_api",
                    },
                ],
            },
        ]
    }
    document, secrets = separate_secrets(value, "models")
    assert document == value and not secrets
    serialized = json.dumps(document)
    validate("MODEL_CATALOG", serialized)

    monkeypatch.setenv("MODEL_CATALOG", serialized)
    await load()
    app_config.require_valid_environment()
    assert get("models") == document

    monkeypatch.delenv("MODEL_CATALOG")
    store = await load()
    await app_config.update({"MODEL_CATALOG": serialized}, updated_by="admin")
    assert get("models", configured=True) == document
    await app_config.load(store, bootstrap=False)
    assert get("models") == document


@pytest.mark.parametrize("field_name", ["per_token_ms", "per_input_token_ms"])
def test_a_per_token_rate_is_not_a_credential(field_name):
    document = {
        "models": [
            {
                "id": "one",
                "route": [{"kind": "vllm", "base_url": "http://127.0.0.1:30000/v1"}],
                "extra_body": {field_name: 0.086145},
            }
        ]
    }
    validate("MODEL_CATALOG", json.dumps(document))


@pytest.mark.parametrize(
    "field_name",
    ["api_token", "secret_per_token_ms", "auth_token_per_token_ms"],
)
def test_credential_keys_sharing_rate_suffix_are_still_refused(field_name):
    document = {
        "models": [
            {
                "id": "one",
                "route": [{"kind": "vllm", "base_url": "http://127.0.0.1:30000/v1"}],
                "extra_body": {field_name: "inline-secret"},
            }
        ]
    }
    with pytest.raises(DocumentError, match=r"must reference a separate secret setting"):
        validate("MODEL_CATALOG", json.dumps(document))


def _catalog_holding(field: str, value) -> str:
    """A valid catalog whose one route, or whose top level, holds *value* under *field*."""
    route = {"kind": "vllm", "base_url": "http://127.0.0.1:30000/v1"}
    return json.dumps(
        {
            "models": [{"id": "one", "route": [route], "extra_body": {field: value}}],
            "session_cookies": {"chat": value} if field == "session_cookies" else {},
        }
    )


@pytest.mark.parametrize(
    "field_name",
    ["cookie", "cookies", "Cookie", "session_cookie", "session_cookies", "X-Session-Cookie"],
)
@pytest.mark.parametrize("value", ["sid=inline-session", ["sid=one", "sid=two"]])
def test_a_cookie_typed_inline_is_refused_like_any_credential(field_name, value):
    with pytest.raises(
        DocumentError, match=r"must reference a separate secret setting as \$\{NAME\}"
    ):
        validate("MODEL_CATALOG", _catalog_holding(field_name, value))


@pytest.mark.parametrize("field_name", ["session_cookie", "session_cookies", "cookies"])
def test_a_cookie_referenced_as_a_secret_setting_is_accepted(field_name):
    validate("MODEL_CATALOG", _catalog_holding(field_name, "${CHAT_SESSION_COOKIE}"))
    validate("MODEL_CATALOG", _catalog_holding(field_name, ["${ONE_COOKIE}", "${TWO_COOKIE}"]))


@pytest.mark.parametrize("field_name", ["session_cookie_url", "cookie_name", "cookie_domain"])
def test_a_key_that_only_mentions_cookies_is_no_credential(field_name):
    validate("MODEL_CATALOG", _catalog_holding(field_name, "https://example.test/cookies"))


def test_a_document_in_force_keeps_a_cookie_it_holds_inline_and_nothing_else():
    """Saved before cookies counted: the gateway serves it, and it alone."""
    holding = _catalog_holding("session_cookies", "sid=inline-session")
    validate("MODEL_CATALOG", holding, in_force=True)
    # Any other credential typed inline is refused in force too, a cookie
    # under a credential's key (a header) included.
    for field_name, value in (("api_key", "sk-inline"), ("headers", {"Cookie": "sid=inline"})):
        with pytest.raises(DocumentError, match="must reference a separate secret setting"):
            validate("MODEL_CATALOG", _catalog_holding(field_name, value), in_force=True)


def test_where_a_document_holds_a_cookie_inline_is_named_and_withheld():
    text = json.dumps(
        {
            "models": [],
            "session_cookies": {
                "chat": "sid=inline-session",
                "pool": ["sid=pool-one", "${POOL_COOKIE}", ""],
                "kept": "${KEPT_COOKIE}",
            },
            "session_cookie_url": {"chat": "https://chat.example.test/account"},
        }
    )
    assert inline_cookies("MODEL_CATALOG", text) == (
        "/session_cookies/chat",
        "/session_cookies/pool/0",
    )
    shown = withhold_inline_cookies("MODEL_CATALOG", text)
    assert "sid=" not in shown
    assert json.loads(shown) == {
        "models": [],
        "session_cookies": {
            "chat": WITHHELD_COOKIE,
            "pool": [WITHHELD_COOKIE, "${POOL_COOKIE}", ""],
            "kept": "${KEPT_COOKIE}",
        },
        "session_cookie_url": {"chat": "https://chat.example.test/account"},
    }
    # What is shown cannot be saved back: the placeholder is no reference.
    with pytest.raises(DocumentError, match="/session_cookies/chat must reference"):
        validate("MODEL_CATALOG", shown)
    # A document holding none, and any other setting, is left as it is.
    clean = _catalog_holding("session_cookies", "${CHAT_SESSION_COOKIE}")
    assert inline_cookies("MODEL_CATALOG", clean) == ()
    assert withhold_inline_cookies("MODEL_CATALOG", clean) == clean
    assert inline_cookies("SITE_NAME", '{"session_cookie": "sid=x"}') == ()


def test_a_cookie_reference_is_expanded_for_the_adapter():
    route = {"kind": "vllm", "cookie": "${ROUTE_COOKIE}", "cookie_name": "${LITERAL}"}
    resolved = resolve_credentials(route, {"ROUTE_COOKIE": "sid=from-setting"}.__getitem__)
    assert resolved == {"kind": "vllm", "cookie": "sid=from-setting", "cookie_name": "${LITERAL}"}


async def test_alert_documents_keep_setting_reference_expansion(configuration):
    from serving.observability.alert_config import alert_config_from_data

    store = await load()
    await app_config.update({"FAILED_REQUEST_ALERT_THRESHOLD": 123}, updated_by="admin")
    await app_config.load(store, bootstrap=False)
    value = {
        "rules": {"client_error_burst": {"threshold_count": "${FAILED_REQUEST_ALERT_THRESHOLD}"}}
    }
    validate("ALERT_RULES", json.dumps(value))
    assert alert_config_from_data(value).rules.client_error_burst.threshold_count == 123


async def test_migrated_nested_credentials_reach_the_adapter_without_changing_metadata(
    configuration,
):
    from serving.servers.registry import register_from_models_document

    document, secrets = separate_secrets(
        {
            "models": [
                {
                    "id": "nested",
                    "name": "Nested",
                    "provider": "vllm",
                    "base_url": "http://localhost:9/v1",
                    "extra_body": {"custom_token": "legacy-private-token", "literal": "${LITERAL}"},
                }
            ]
        },
        "models",
    )
    store = await load()
    await app_config.update(
        {"MODEL_CATALOG": json.dumps(document), **secrets},
        dict.fromkeys(secrets, True),
        updated_by="admin",
    )
    await app_config.load(store, bootstrap=False)
    router = FixedRouter()
    register_from_models_document(router, document)
    body = router.routes["nested"].adapters[0][0].config.extra_body
    assert body == {"custom_token": "legacy-private-token", "literal": "${LITERAL}"}
