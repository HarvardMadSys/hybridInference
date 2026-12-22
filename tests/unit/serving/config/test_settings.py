"""Unit tests for configuration management.

These tests validate Settings behavior across different configuration sources:
- class defaults
- environment variables
- dotenv files
- caching behavior
"""

import os
from collections.abc import Callable

import pytest

import serving.config.settings as settings_module
from serving.config.settings import Settings, get_settings, get_signup_notify_emails, has_role

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture(autouse=True)
def clear_settings_cache() -> None:
    """Ensure settings cache is cleared before and after each test.

    This avoids interference between tests that rely on different env setups.
    """
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def make_settings(monkeypatch) -> Callable[[dict[str, str] | None, str | None], Settings]:
    """Factory to build Settings with controlled environment and dotenv.

    Args:
      monkeypatch: Pytest monkeypatch fixture.

    Returns:
      Callable that constructs a Settings object with given env and dotenv file.
    """

    def _build(env: dict[str, str] | None = None, env_file: str | None = None) -> Settings:
        # Clear relevant env keys to avoid leakage from previous tests or shell.
        for key in list(os.environ.keys()):
            if key.startswith(
                (
                    "JWT_",
                    "DB_",
                    "SIGNUP_",
                    "COOKIE_",
                    "REFRESH_",
                    "SMTP_",
                    "CORS_",
                    "BASE_URL",
                    "KUBERNETES_PROXY_",
                    "TRUST_",
                )
            ):
                monkeypatch.delenv(key, raising=False)
        # Apply provided env overrides for this test.
        if env:
            for k, v in env.items():
                monkeypatch.setenv(k, v)
        # Build Settings with explicit dotenv selection.
        return Settings(_env_file=env_file)

    return _build


# =============================================================================
# Tests: Defaults and overrides
# =============================================================================


def test_defaults_without_env_file(make_settings) -> None:
    """Defaults should be used when no env and no .env file is provided."""
    settings = make_settings(env=None, env_file=None)
    assert settings.jwt_algorithm == "HS256"
    assert settings.jwt_access_token_expire_minutes == 15
    assert settings.jwt_refresh_token_expire_days == 30
    assert settings.signup_enabled is True
    # In production we default to secure cookies; override via env for local HTTP dev if needed.
    assert settings.cookie_secure is True
    assert settings.cookie_samesite == "lax"
    assert settings.refresh_token_cookie_name == "refresh_token"
    assert settings.db_host == "localhost"
    assert settings.db_port == 5432


def test_case_insensitive_and_type_conversion(make_settings) -> None:
    """Settings should be case-insensitive and perform type conversions."""
    env = {
        "jwt_secret_key": "test-secret-key",  # lowercase key
        "SIGNUP_ENABLED": "0",  # string bool
        "DB_PORT": "5433",  # string int
        "FAILED_REQUEST_ALERT_RATE": "0.25",  # string float
    }
    settings = make_settings(env=env, env_file=None)
    assert settings.jwt_secret_key == "test-secret-key"
    assert settings.signup_enabled is False
    assert settings.db_port == 5433
    assert settings.failed_request_alert_rate == 0.25


def _kubernetes_proxy_env() -> dict[str, str]:
    return {
        "TRUST_KUBERNETES_PROXY_DISCOVERY": "true",
        "TRUST_PROXY_HEADERS": "true",
        "KUBERNETES_PROXY_NAMESPACE": "test-namespace",
        "KUBERNETES_PROXY_SERVICE_NAME": "frontend",
        "KUBERNETES_PROXY_SERVICE_UID": "service-uid-123",
        "KUBERNETES_PROXY_WORKLOAD_UID": "workload-uid-456",
    }


def test_kubernetes_proxy_discovery_accepts_explicit_identity_and_master_kill_switch(
    make_settings,
) -> None:
    env = _kubernetes_proxy_env()
    settings = make_settings(env)
    assert settings.trust_kubernetes_proxy_discovery is True
    assert settings.kubernetes_proxy_service_uid == "service-uid-123"
    env["TRUST_PROXY_HEADERS"] = "false"
    settings = make_settings(env)
    assert settings.trust_proxy_headers is False
    assert settings.broken_rules() == {}


@pytest.mark.parametrize(
    "key",
    [
        "KUBERNETES_PROXY_NAMESPACE",
        "KUBERNETES_PROXY_SERVICE_NAME",
        "KUBERNETES_PROXY_SERVICE_UID",
        "KUBERNETES_PROXY_WORKLOAD_UID",
        "KUBERNETES_PROXY_CA_FILE",
        "KUBERNETES_PROXY_TOKEN_FILE",
    ],
)
def test_kubernetes_proxy_discovery_requires_complete_identity(make_settings, key) -> None:
    env = _kubernetes_proxy_env()
    env[key] = ""
    with pytest.raises(ValueError, match=key):
        make_settings(env)


@pytest.mark.parametrize(
    "value",
    [
        "http://kubernetes.default.svc",
        "https://user:password@kubernetes.default.svc",
        "https://kubernetes.default.svc/api",
        "https://kubernetes.default.svc?token=value",
        "https://kubernetes.default.svc?",
        "https://kubernetes.default.svc#",
        "https://kubernetes.default.svc:0",
        "https://kubernetes.default.svc:65536",
        "https://kubernetes.default.svc\\other",
        "https://kubernetes.default.svc\n",
        "https:///",
    ],
)
def test_kubernetes_proxy_api_requires_https_origin(make_settings, value) -> None:
    with pytest.raises(ValueError, match="kubernetes_proxy_api_url"):
        make_settings({"KUBERNETES_PROXY_API_URL": value})


@pytest.mark.parametrize("value", ["https://kubernetes.default.svc/", "https://[fd00::1]:6443"])
def test_kubernetes_proxy_api_accepts_tls_origin(make_settings, value) -> None:
    settings = make_settings({"KUBERNETES_PROXY_API_URL": value})
    assert settings.kubernetes_proxy_api_url == value.rstrip("/")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("KUBERNETES_PROXY_NAMESPACE", "../other"),
        ("KUBERNETES_PROXY_NAMESPACE", "UPPER"),
        ("KUBERNETES_PROXY_SERVICE_NAME", "front.end"),
        ("KUBERNETES_PROXY_SERVICE_NAME", "-frontend"),
        ("KUBERNETES_PROXY_SERVICE_NAME", "a" * 64),
        ("KUBERNETES_PROXY_SERVICE_UID", "uid with spaces"),
        ("KUBERNETES_PROXY_WORKLOAD_UID", "uid/other"),
        ("KUBERNETES_PROXY_WORKLOAD_UID", "a" * 129),
    ],
)
def test_kubernetes_proxy_identity_rejects_malformed_names(make_settings, key, value) -> None:
    env = _kubernetes_proxy_env()
    env[key] = value
    with pytest.raises(ValueError, match=key.lower()):
        make_settings(env)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TRUST_KUBERNETES_PROXY_DISCOVERY", "maybe"),
        ("KUBERNETES_PROXY_API_URL", "http://kubernetes.default.svc"),
        ("KUBERNETES_PROXY_MAX_AGE_SECONDS", "60"),
        ("KUBERNETES_PROXY_SERVICE_UID", "contains spaces"),
    ],
)
def test_kubernetes_proxy_invalid_environment_is_never_defaulted(monkeypatch, key, value) -> None:
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key.lower()):
        get_settings()


def test_cors_allowed_origins_accepts_comma_separated_env(make_settings) -> None:
    """CORS origins should support simple comma-separated env overrides."""
    settings = make_settings(
        env={"CORS_ALLOWED_ORIGINS": "http://localhost:3002, https://staging.example.com"},
        env_file=None,
    )
    assert settings.cors_allowed_origins == [
        "http://localhost:3002",
        "https://staging.example.com",
    ]


#: Entries that admit every site: '*' and the opaque origin any page can send.
EVERY_SITE = ["*", " * ", "https://console.example,*", "null", "NULL", " Null "]


@pytest.mark.parametrize("value", EVERY_SITE)
def test_cors_allowed_origins_refuses_an_entry_that_admits_every_site(make_settings, value) -> None:
    """The API allows credentials, so such an entry would let any site read its answers."""
    with pytest.raises(ValueError, match="admits every site") as from_environment:
        make_settings(env={"CORS_ALLOWED_ORIGINS": value}, env_file=None)
    with pytest.raises(ValueError, match="list each origin instead") as as_a_list:
        Settings(_env_file=None, cors_allowed_origins=value.split(","))

    # An error of the field itself, which get_settings sets aside and a write refuses.
    for refused in (from_environment.value, as_a_list.value):
        assert [error["loc"] for error in refused.errors()] == [("cors_allowed_origins",)]


@pytest.mark.parametrize(
    "value", ["", "https://null.example", "http://localhost:3000, https://star.example:8443"]
)
def test_cors_allowed_origins_takes_any_list_of_origins(make_settings, value) -> None:
    settings = make_settings(env={"CORS_ALLOWED_ORIGINS": value}, env_file=None)

    assert settings.cors_allowed_origins == [
        origin.strip() for origin in value.split(",") if origin.strip()
    ]


def test_cors_origins_that_admit_every_site_are_set_aside_from_the_environment(
    monkeypatch,
) -> None:
    """The default list stands in; startup refuses unless the database holds a list."""
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://console.example,*")

    assert get_settings().cors_allowed_origins == (
        Settings.model_fields["cors_allowed_origins"].get_default()
    )
    assert "admits every site" in settings_module.invalid_environment()["cors_allowed_origins"]


# =============================================================================
# Tests: Caching and singleton behavior
# =============================================================================


def test_has_role_fails_closed_for_unknown_required_role() -> None:
    """Unknown required roles should never be treated as allowed."""
    assert has_role("admin", "super_admin") is False


def test_signup_notify_emails_falls_back_to_admin_emails(monkeypatch) -> None:
    """With no notify list set, recipients come from admin_emails.

    Casing is preserved for delivery: email local-parts may be case-sensitive.
    """
    monkeypatch.setattr(settings_module.settings, "admin_emails", "a@x.com, OpsMailbox@x.com")
    monkeypatch.setattr(settings_module.settings, "signup_notify_emails", "")
    assert get_signup_notify_emails() == ["a@x.com", "OpsMailbox@x.com"]


def test_signup_notify_emails_overrides_admin_emails(monkeypatch) -> None:
    """A configured notify list narrows recipients without touching admins."""
    monkeypatch.setattr(
        settings_module.settings, "admin_emails", "murphy@x.com,haoran@x.com,peter@x.com"
    )
    monkeypatch.setattr(settings_module.settings, "signup_notify_emails", "Peter@x.com")
    # Casing preserved for SMTP delivery; only the notify recipient is returned.
    assert get_signup_notify_emails() == ["Peter@x.com"]


def test_has_role_treats_unknown_user_role_as_lowest() -> None:
    """Unknown user roles should receive the lowest rank (free)."""
    assert has_role("typo-role", "free") is True
    assert has_role("typo-role", "pro") is False
    assert has_role("typo-role", "internal") is False


# =============================================================================
# Importing never validates; the recovery tools read the database settings alone
# =============================================================================


def test_importing_the_module_does_not_validate_the_environment() -> None:
    """The recovery CLIs import it, and must run while an unrelated value is invalid."""
    import subprocess
    import sys

    script = (
        "import serving.config.settings as m\n"
        "for read in (lambda: m.settings, m.DatabaseSettings):\n"
        "    try:\n"
        "        read()\n"
        "        print('read')\n"
        "    except Exception as exc:\n"
        "        print(type(exc).__name__)\n"
    )
    # A database connection setting is never set aside: reading it raises, as
    # it always has, though importing the module does not.
    env = {**os.environ, "DB_PORT": "not-a-port"}
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["ValidationError", "ValidationError"]


def _cookie_environment(monkeypatch, environment: dict[str, str]) -> None:
    """Set the cookie settings to *environment* over their defaults, whatever ran before."""
    for name in ("REFRESH_TOKEN_COOKIE_NAME", "COOKIE_SECURE", "COOKIE_DOMAIN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)


_NEEDS_SECURE = "A __Host- or __Secure- REFRESH_TOKEN_COOKIE_NAME requires COOKIE_SECURE"
_NEEDS_NO_DOMAIN = "A __Host- REFRESH_TOKEN_COOKIE_NAME requires an empty COOKIE_DOMAIN"


@pytest.mark.parametrize(
    "environment,rule,fields",
    [
        (
            {"REFRESH_TOKEN_COOKIE_NAME": "__Host-refresh_token", "COOKIE_SECURE": "false"},
            _NEEDS_SECURE,
            ("refresh_token_cookie_name", "cookie_secure"),
        ),
        (
            {"REFRESH_TOKEN_COOKIE_NAME": "__secure-refresh_token", "COOKIE_SECURE": "false"},
            _NEEDS_SECURE,
            ("refresh_token_cookie_name", "cookie_secure"),
        ),
        (
            {"REFRESH_TOKEN_COOKIE_NAME": "__host-refresh_token", "COOKIE_DOMAIN": "example.org"},
            _NEEDS_NO_DOMAIN,
            ("refresh_token_cookie_name", "cookie_domain"),
        ),
    ],
)
def test_a_prefixed_session_cookie_needs_what_its_prefix_does(
    monkeypatch, environment, rule, fields
) -> None:
    """A browser drops such a cookie, so startup refuses the configuration."""
    _cookie_environment(monkeypatch, environment)

    assert get_settings().broken_rules() == {rule: fields}
    with pytest.raises(ValueError, match=rule):
        Settings()


@pytest.mark.parametrize(
    "environment",
    [
        {"REFRESH_TOKEN_COOKIE_NAME": "__Host-refresh_token"},
        {"REFRESH_TOKEN_COOKIE_NAME": "__Secure-refresh_token", "COOKIE_DOMAIN": "example.org"},
        {"COOKIE_SECURE": "false", "COOKIE_DOMAIN": "example.org"},
    ],
)
def test_a_session_cookie_name_its_settings_allow(monkeypatch, environment) -> None:
    _cookie_environment(monkeypatch, environment)

    assert get_settings().broken_rules() == {}


@pytest.mark.parametrize(
    "environment,set_aside",
    [
        (
            {
                "TRUST_PROXY_HEADERS": "true",
                "TRUST_CLOUDFLARE_HEADERS": "true",
                "TRUSTED_CLOUDFLARE_NETWORKS": "not-a-cidr",
            },
            "trusted_cloudflare_networks",
        ),
        ({"TRUST_PROXY_HEADERS": "maybe", "TRUST_X_REAL_IP": "true"}, "trust_proxy_headers"),
    ],
)
def test_a_rule_on_a_set_aside_setting_waits_for_the_database(
    monkeypatch, environment, set_aside
) -> None:
    """The default standing in for it breaks a rule, which waits like any other."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    settings = get_settings()

    assert set(settings_module.invalid_environment()) == {set_aside}
    assert len(settings.broken_rules()) == 1
    # Nothing is trusted on the strength of the stand-in.
    assert settings.trusted_cloudflare_parsed == ()
    # The rule applies as before to every build outside get_settings().
    with pytest.raises(ValueError, match="requires"):
        Settings(
            **{
                settings_module.settings_init_name(set_aside): Settings.model_fields[
                    set_aside
                ].get_default()
            }
        )


def test_the_module_global_is_created_once() -> None:
    """One object for the process, as when it was created at import."""
    shared = settings_module.settings
    get_settings.cache_clear()

    assert settings_module.settings is shared
    from serving.config.settings import settings

    assert settings is shared
    with pytest.raises(AttributeError):
        settings_module.no_such_attribute  # noqa: B018


@pytest.mark.parametrize("settings_type", [Settings, settings_module.DatabaseSettings])
def test_docker_password_file_is_shared_by_runtime_and_migrations(
    settings_type, tmp_path, monkeypatch
):
    path = tmp_path / "password"
    monkeypatch.setenv("DB_PASSWORD_FILE", str(path))
    monkeypatch.setenv("DB_PASSWORD", "")
    with pytest.raises(FileNotFoundError):
        settings_type(_env_file=None)
    path.write_text("")
    with pytest.raises(ValueError, match="Empty DB_PASSWORD_FILE"):
        settings_type(_env_file=None)
    path.write_text("test-only\n")
    assert settings_type(_env_file=None).db_password == "test-only"
    monkeypatch.setenv("DB_PASSWORD", "explicit-login")
    assert settings_type(_env_file=None).db_password == "explicit-login"
