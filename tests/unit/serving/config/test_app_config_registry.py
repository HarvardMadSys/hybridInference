"""The registry of settings the database-backed configuration manages."""

from __future__ import annotations

import textwrap
import typing

import pytest
import yaml

from serving.config import app_config_registry as registry
from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY
from serving.config.settings import Settings


def _context(values: dict[str, str] | None = None, **overrides) -> registry.RequirementContext:
    values = values or {}
    options = {
        "database_enabled": True,
        "user_auth_enabled": True,
        "email_verification_needed": False,
        "value": lambda key: values.get(key, ""),
    }
    options.update(overrides)
    return registry.RequirementContext(**options)


# --- classification ----------------------------------------------------------


def test_a_field_is_classified_only_once() -> None:
    registered = {entry.field for entry in registry.static_entries() if entry.field}
    for name in Settings.model_fields:
        homes = [
            name in registered,
            registry.settings_env_name(name) in registry.ENVIRONMENT_ONLY,
            registry.settings_env_name(name) in registry.RETIRED_SETTINGS,
            name in RUNTIME_SETTINGS_REGISTRY,
            name in registry.UNREGISTERED_SETTINGS_FIELDS,
        ]
        assert sum(homes) <= 1, f"{name} is classified more than once"


def test_unregistered_fields_name_a_reason() -> None:
    for name, reason in registry.UNREGISTERED_SETTINGS_FIELDS.items():
        assert name in Settings.model_fields
        assert reason.strip()


def test_settings_entries_match_their_field_types() -> None:
    expected = {bool: "bool", int: "int", float: "float"}
    for entry in registry.static_entries():
        if entry.field is None:
            continue
        annotation = Settings.model_fields[entry.field].annotation
        args = typing.get_args(annotation)
        if type(None) in args:
            non_null = [arg for arg in args if arg is not type(None)]
            assert len(non_null) == 1, entry.key
            annotation = non_null[0]
        if annotation in expected:
            assert entry.type == expected[annotation], entry.key
        elif typing.get_origin(annotation) is list:
            assert entry.type == "list", entry.key
        else:
            assert entry.type in ("str", "list", "text"), entry.key


def test_flags_the_spec_names() -> None:
    by_key = {entry.key: entry for entry in registry.static_entries()}
    assert by_key["JWT_SECRET_KEY"].generated and by_key["JWT_SECRET_KEY"].secret
    assert by_key["API_KEY_SECRET"].generated and by_key["API_KEY_SECRET"].immutable
    assert by_key["ERASURE_FENCE_SECRET"].immutable
    assert by_key["ERASURE_FENCE_SECRET"].fallback_key == "API_KEY_SECRET"
    for key in (
        "ENABLE_ROUTEWISE",
        "ALERTS_ENABLED",
        "SLACK_ALERTS_WEBHOOK_URL",
        "SLACK_WEBHOOK_URL",
        "WECOM_ALERTS_WEBHOOK_URL",
        "FAILED_REQUEST_ALERT_THRESHOLD",
        "DB_STORE_FULL_CONTENT",
        "ERASURE_FENCE_SECRET",
        "UPSTREAM_CONCURRENCY_ENABLED",
        "CIRCUIT_FAILURE_THRESHOLD",
        "ROUTER_HEALTH_EWMA_ALPHA",
    ):
        assert by_key[key].restart_required, key
    for key in ("CORS_ALLOWED_ORIGINS", "TRUST_PROXY_HEADERS", "ROUTING_AFFINITY_ENABLED"):
        assert not by_key[key].restart_required, key
    # The routing switches are read as value != "0" and must be stored that way.
    assert by_key["ROUTING_AFFINITY_ENABLED"].flag
    assert by_key["ROUTING_PREFILL_AWARE_ENABLED"].flag


def test_provider_keys_and_registry_variables_are_not_one_time() -> None:
    """Keys are added and rotated while the gateway runs."""
    reference = registry.DiscoveredReference("CHAT_UPSTREAM_KEY", "providers", set())
    entries = registry.build_entries(
        {"CHAT_UPSTREAM_KEY": reference}, {"BOX_REGION": False}, {"MINIMAX_API_KEY2": "k2"}
    )
    # A model-registry reference, a numbered pool key and an administrator's variable.
    variables = ("CHAT_UPSTREAM_KEY", "MINIMAX_API_KEY2", "BOX_REGION")
    assert {entries[key].origin for key in variables} == {"discovered", "numbered", "custom"}
    assert [
        key
        for key, entry in entries.items()
        if entry.category == "providers" and registry.is_one_time(entry)
    ] == [
        "PROVIDER_ROUTE_TYPES",
        "CHUTES_BASE_URL",
        "FEATHERLESS_BASE_URL",
        "MINIMAX_BASE_URL",
        "LOCAL_API_KEY",
    ]


def test_auth_secrets_are_required_unless_database_free_and_auth_off() -> None:
    entry = registry.static_entry("JWT_SECRET_KEY")
    assert entry is not None
    assert entry.is_required(_context())
    assert entry.is_required(_context(database_enabled=False))
    assert not entry.is_required(_context(database_enabled=False, user_auth_enabled=False))


def test_smtp_credentials_are_required_while_signup_needs_verification() -> None:
    for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"):
        entry = registry.static_entry(key)
        assert entry is not None
        assert entry.is_required(_context(email_verification_needed=True))
        assert not entry.is_required(_context(email_verification_needed=False))


def test_wecom_alerts_webhook_is_a_secret_alert_setting() -> None:
    entry = registry.static_entry("WECOM_ALERTS_WEBHOOK_URL")

    assert entry is not None
    assert entry.field == "wecom_alerts_webhook_url"
    assert entry.category == "alerts"
    assert entry.type == "str"
    assert entry.secret is True
    # The DB failed-request detector is registered once at startup, so a live
    # change would look configured while no detector used it.
    assert entry.restart_required is True


# --- batch inference ---------------------------------------------------------


def _batch_entries() -> dict[str, registry.ConfigEntry]:
    return {entry.key: entry for entry in registry.static_entries() if entry.category == "batch"}


def test_the_batch_entries_accept_exactly_what_the_batch_config_reads(monkeypatch) -> None:
    """The registry's defaults and bounds are the ones serving.batch.config falls back to."""
    from serving.batch import config as batch
    from serving.config.app_config import _value_problem

    entries = _batch_entries()
    stored: dict[str, str] = {}
    monkeypatch.setattr(
        batch, "config_value", lambda key, default=None: stored.get(key, entries[key].default)
    )
    assert batch.batch_config() == batch.BatchConfig()

    for role in entries[batch.MIN_ROLE_KEY].choices:
        stored[batch.MIN_ROLE_KEY] = role
        assert batch.batch_config().min_role == role
    stored.clear()

    reads = {
        batch.MODEL_CONCURRENCY_KEY: lambda config: config.default_model_concurrency,
        batch.MAX_REQUESTS_KEY: lambda config: config.max_requests,
        batch.MAX_BODY_MB_KEY: lambda config: config.max_body_bytes // (1024 * 1024),
        batch.MAX_ACTIVE_KEY: lambda config: config.max_active_per_user,
        batch.WINDOW_HOURS_KEY: lambda config: config.completion_window_hours,
        batch.RETENTION_DAYS_KEY: lambda config: config.retention_days,
        **{
            key: (lambda config, role=role: config.role_concurrency[role])
            for role, key in batch.ROLE_CONCURRENCY_KEYS.items()
        },
    }
    for key, read in reads.items():
        entry = entries[key]
        default = read(batch.BatchConfig())
        edges = [(int(entry.minimum), int(entry.minimum) - 1)]
        if entry.maximum is not None:
            edges.append((int(entry.maximum), int(entry.maximum) + 1))
        for inside, outside in edges:
            stored[key] = str(inside)
            assert _value_problem(entry, stored[key]) is None, key
            assert read(batch.batch_config()) == inside, key
            stored[key] = str(outside)
            assert _value_problem(entry, stored[key]) is not None, key
            assert read(batch.batch_config()) == default, key
        del stored[key]


# --- numbered and custom -----------------------------------------------------


@pytest.mark.parametrize("key", ["MINIMAX_API_KEY21", "MINIMAX_API_KEY0", "MINIMAX_API_KEY02"])
def test_out_of_range_numbered_keys_are_not(key: str) -> None:
    assert registry.numbered_key_entry(key) is None


def test_build_entries_never_lists_environment_only_or_runtime_rows() -> None:
    entries = registry.build_entries({}, {"DB_HOST": False, "USER_AUTH_ENABLED": False}, {})
    assert "DB_HOST" not in entries
    assert "USER_AUTH_ENABLED" not in entries


# --- discovery ---------------------------------------------------------------


def _document(text: str):
    return yaml.safe_load(textwrap.dedent(text))


def test_model_registry_references_are_never_required() -> None:
    """Provider keys and URLs may be missing: none makes the deployment incomplete.

    The registry already skips a route (``optional: true``) or drops its model
    when one is unset; a required setting on top would mark the deployment
    incomplete for every provider it does not use.
    """
    models = _document(
        """
        models:
          - id: chat-a
            base_url: ${SHARED_BASE}
            api_key: ${MODEL_KEY}
          - id: chat-b
            route:
              - kind: openrouter
                base_url: ${POOL_BASE}
                api_keys:
                  - ${POOL_KEY}
                  - ${POOL_KEY2}
              - kind: openai_compat
                base_url: https://canary.example/v1
                api_key: ${CANARY_KEY}
                optional: true
        """,
    )
    entries = registry.build_entries(registry.discover_documents(models, None, None), {}, {})
    nothing_set = _context({})
    for key in ("SHARED_BASE", "MODEL_KEY", "POOL_BASE", "POOL_KEY", "POOL_KEY2", "CANARY_KEY"):
        assert not entries[key].is_required(nothing_set), key


def test_discovery_ignores_environment_only_references() -> None:
    routing = _document(
        """
        remote_deployment:
          - endpoint: http://${DB_HOST}:9000
            models: [m]
        """,
    )
    entries = registry.build_entries(registry.discover_documents(None, routing, None), {}, {})
    assert "DB_HOST" not in entries


def test_api_key_authorization_callbacks_are_an_integration_list_admin_checks() -> None:
    """Beside the identity redirects, off by default, and refused when unusable."""
    from serving.config.app_config import _value_problem, security_relevant

    entry = {e.key: e for e in registry.static_entries()}["API_KEY_AUTHORIZATION_CALLBACKS"]
    assert (entry.category, entry.type, entry.default, entry.secret) == (
        "integrations",
        "list",
        None,
        False,
    )
    assert security_relevant(entry.key)
    assert _value_problem(entry, "") is None
    assert (
        _value_problem(entry, "https://app.example.org/callback, http://localhost:3000/cb") is None
    )
    for bad in (
        "http://app.example.org/callback",
        "https://app.example.org/callback?state=fixed",
        "https://app.example.org/callback#top",
        "https://user@app.example.org/callback",
        "app.example.org/callback",
    ):
        problem = _value_problem(entry, f"https://ok.example.org/cb, {bad}")
        assert problem is not None and problem.startswith("callback 2 "), bad


def test_application_secrets_are_a_secret_setting_admin_checks() -> None:
    """Masked like any credential, and refused when too weak to be one."""
    from serving.config.app_config import _value_problem, security_relevant

    entry = {e.key: e for e in registry.static_entries()}[
        "API_KEY_AUTHORIZATION_APPLICATION_SECRETS"
    ]
    assert (entry.category, entry.default, entry.secret) == ("integrations", None, True)
    assert security_relevant(entry.key)
    secret = "s" * 32
    assert _value_problem(entry, "") is None
    assert _value_problem(entry, f"agent.example.org={secret}") is None
    for bad in (secret, f"agent.example.org={secret[:-1]}", f"https://agent.example.org/={secret}"):
        problem = _value_problem(entry, f"agent.example.org={secret}, {bad}")
        assert problem is not None and problem.startswith("entry 2 "), bad
        assert secret not in problem


def test_the_jwt_algorithms_offered_are_the_ones_a_shared_secret_can_sign() -> None:
    import jwt

    entry = registry.static_entry("JWT_ALGORITHM")
    assert entry is not None and entry.case_sensitive
    for algorithm in entry.choices:
        token = jwt.encode({"sub": "x"}, "s" * 64, algorithm=algorithm)
        assert jwt.decode(token, "s" * 64, algorithms=[algorithm]) == {"sub": "x"}


# --- secrecy -----------------------------------------------------------------


def test_the_secret_name_words() -> None:
    """The console's add-variable form mirrors this list."""
    assert registry.SECRET_NAME_WORDS == (
        "KEY",
        "TOKEN",
        "SECRET",
        "PASSWORD",
        "PASS",
        "PWD",
        "WEBHOOK",
        "PRIVATE",
        "AUTH",
        "CREDENTIAL",
        "BEARER",
        "CERT",
        "DSN",
        "SA_JSON",
        "COOKIE",
    )


@pytest.mark.parametrize(
    "name",
    [
        "MY_PROVIDER_API_KEY",
        "MINIMAX_SESSION_COOKIE",
        "session_cookies",
        "ACME_CREDENTIALS",
        "AZURE_OPENAI_CREDENTIAL",
        "GLM_PASS",
        "DB_PWD",
        "GLM_AUTH",
        "SENTRY_DSN",
        "UPSTREAM_BEARER",
        "CLIENT_CERT",
        "VERTEX_SA_JSON",
        "SLACK_WEBHOOK",
        "lower_case_token",
        # Field names, too.
        "api_key",
        "api_keys",
        "Authorization",
    ],
)
def test_names_that_look_like_a_credential(name: str) -> None:
    assert registry.is_secret_name(name)


@pytest.mark.parametrize("key", ["COOKIE_SECURE", "COOKIE_DOMAIN", "COOKIE_SAMESITE"])
def test_the_session_cookies_attributes_stay_public(key: str) -> None:
    """Built-in settings keep the registry's flag, whatever their name says."""
    entry = registry.static_entry(key)
    assert entry is not None
    assert not entry.secret


def test_a_variable_a_cookie_field_references_is_secret() -> None:
    models = {
        "models": [
            {
                "id": "chat",
                "base_url": "${CHAT_BASE}",
                "route": [{"kind": "openai_compat", "cookie": "${CHAT_SC}"}],
                "extra_body": {"session_cookies": ["${POOL_ONE}"]},
            }
        ]
    }
    found = registry.discover_documents(models, None, None)

    assert found["CHAT_SC"].credential and found["POOL_ONE"].credential
    assert not found["CHAT_BASE"].credential
    entries = registry.build_entries(found, {}, {})
    assert entries["CHAT_SC"].secret and entries["POOL_ONE"].secret
    assert not entries["CHAT_BASE"].secret


def test_discovery_marks_references_from_credential_fields() -> None:
    models = _document(
        """
        models:
          - id: chat-a
            base_url: ${ACME_BASE}
            api_key: ${ACME_ONE}
            provider_model_id: ${ACME_MODEL}
          - id: chat-b
            route:
              - kind: openrouter
                base_url: https://openrouter.ai/api/v1
                api_keys:
                  - ${ACME_TWO}
                  - ${ACME_THREE}
              - kind: openai_compat
                base_url: https://canary.example/v1
                api_key: ${ACME_FOUR}
                optional: true
              - kind: openai_compat
                base_url: https://other.example/v1
                headers:
                  Authorization: Bearer ${ACME_FIVE}
        """,
    )
    routing = _document(
        """
        remote_deployment:
          - endpoint: ${ACME_ENDPOINT}
            token: ${ACME_SIX}
            models: [chat-a]
        """,
    )
    found = registry.discover_documents(models, routing, None)

    for key in ("ACME_ONE", "ACME_TWO", "ACME_THREE", "ACME_FOUR", "ACME_FIVE", "ACME_SIX"):
        assert found[key].credential, key
    for key in ("ACME_BASE", "ACME_MODEL", "ACME_ENDPOINT"):
        assert not found[key].credential, key
    entries = registry.build_entries(found, {}, {})
    assert entries["ACME_ONE"].secret and entries["ACME_FIVE"].secret
    assert not entries["ACME_BASE"].secret


def test_a_static_entry_referenced_as_a_credential_is_secret() -> None:
    models = _document(
        """
        models:
          - id: chat
            base_url: ${SITE_PUBLIC_BASE_URL}
            api_key: ${SITE_NAME}
        """,
    )
    entries = registry.build_entries(registry.discover_documents(models, None, None), {}, {})

    assert entries["SITE_NAME"].secret
    assert entries["SITE_NAME"].origin == "static"
    assert not entries["SITE_PUBLIC_BASE_URL"].secret


def test_a_rows_secret_flag_is_kept_by_every_entry() -> None:
    models = _document(
        """
        models:
          - id: chat
            base_url: ${LOCAL_BOX_URL}
            api_key: literal-key
        """,
    )
    found = registry.discover_documents(models, None, None)

    entries = registry.build_entries(
        found,
        {"SITE_NAME": True, "MY_BOX_REGION": True, "MY_OTHER_REGION": False},
        {},
        {"LOCAL_BOX_URL": True, "FORGOTTEN_URL": True, "SITE_DOCS_URL": False},
    )

    assert entries["SITE_NAME"].secret  # static, flagged on its row
    assert entries["MY_BOX_REGION"].secret  # custom, flagged
    assert not entries["MY_OTHER_REGION"].secret
    assert entries["LOCAL_BOX_URL"].secret  # discovered, flagged on its reset row
    assert not entries["SITE_DOCS_URL"].secret
    # A reset row lists no entry of its own.
    assert "FORGOTTEN_URL" not in entries


# --- extension configuration -------------------------------------------------


def test_extension_registration_is_atomic_and_cannot_override_core(extension_registry) -> None:
    first = registry.ConfigEntry("SAMPLE_REGION", "phone", "Sample region.")
    duplicate = registry.ConfigEntry("SMTP_HOST", "email", "Replace built-in host.")
    with pytest.raises(ValueError, match="already registered"):
        registry.register_config_entries([first, duplicate])
    assert registry.static_entry("SAMPLE_REGION") is None


@pytest.mark.parametrize(
    "entry",
    [
        registry.ConfigEntry("DB_HOST", "general", "Reserved."),
        registry.ConfigEntry("USER_AUTH_ENABLED", "security", "Runtime setting."),
        registry.ConfigEntry("SAMPLE_REGION", "missing", "Unknown category."),
        registry.ConfigEntry("SAMPLE_REGION", "phone", "Backed field.", field="smtp_host"),
        registry.ConfigEntry("SAMPLE_REGION", "phone", "Custom origin.", origin="custom"),
    ],
)
def test_extension_registration_rejects_invalid_metadata(extension_registry, entry) -> None:
    with pytest.raises(ValueError):
        registry.register_config_entries([entry])
