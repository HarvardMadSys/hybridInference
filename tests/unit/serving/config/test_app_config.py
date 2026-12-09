"""Database-backed configuration: resolution, overlay, boot import, health, writes."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import textwrap

import pytest
import yaml

from serving.batch.config import batch_config
from serving.config import app_config
from serving.config.app_config_registry import static_entries
from serving.config.settings import Settings, get_settings
from tests.fixtures.app_config_store import FakeAppConfigStore, row


@pytest.fixture
def config_env(tmp_path, monkeypatch):
    """A clean environment: no registered setting set, and config files under tmp_path."""
    for entry in static_entries():
        monkeypatch.delenv(entry.key, raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv("MODEL_CATALOG", "{}")
    models = tmp_path / "models.yaml"
    models.write_text("models: []\n")
    get_settings.cache_clear()
    yield tmp_path


def _write_models(path, text: str) -> None:
    os.environ["MODEL_CATALOG"] = json.dumps(yaml.safe_load(textwrap.dedent(text)) or {})


async def _boot(store: FakeAppConfigStore) -> None:
    await app_config.load(store)
    app_config.attach(store)


@pytest.mark.asyncio
async def test_extension_email_configuration_reports_missing_fields_and_redacts_secrets(
    config_env, monkeypatch, sample_delivery
):
    from serving.utils import email

    monkeypatch.setenv("SIGNUP_ENABLED", "true")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "true")
    get_settings.cache_clear()

    # Simulate process startup after the fixture clears the cached instance.
    monkeypatch.setattr(email, "settings", get_settings())
    store = FakeAppConfigStore([row("EMAIL_PROVIDER", "sample_email")])
    await _boot(store)
    missing = app_config.get_config_health().missing
    assert "SMTP_PASSWORD" not in missing
    assert "SAMPLE_DELIVERY_SECRET" in missing
    assert "SAMPLE_EMAIL_VERIFICATION" in missing
    assert "SAMPLE_EMAIL_PASSWORD_RESET" in missing
    assert not email.is_email_enabled()
    await app_config.update(
        {
            "SAMPLE_DELIVERY_ID": "synthetic-ses-id",
            "SAMPLE_DELIVERY_SECRET": "synthetic-ses-secret",
            "SAMPLE_DELIVERY_TOKEN": "synthetic-ses-session",
            "SAMPLE_EMAIL_FROM": "noreply@example.org",
            "SAMPLE_EMAIL_VERIFICATION": 101,
            "SAMPLE_EMAIL_PASSWORD_RESET": 102,
        },
        updated_by="admin",
    )
    assert email.is_email_enabled()
    assert not any(
        key.startswith(("SMTP_", "SAMPLE_")) for key in app_config.get_config_health().missing
    )
    description = str(app_config.describe())
    assert "synthetic-ses-secret" not in description
    assert "synthetic-ses-session" not in description
    await app_config.delete("SAMPLE_EMAIL_VERIFICATION", updated_by="admin")
    assert not email.is_email_enabled()
    assert "SAMPLE_EMAIL_VERIFICATION" in app_config.get_config_health().missing


# --- resolution --------------------------------------------------------------


def test_before_loading_the_resolver_is_the_environment(config_env, monkeypatch) -> None:
    monkeypatch.setenv("SITE_NAME", "From env")
    assert app_config.config_value("SITE_NAME") == "From env"
    assert app_config.config_value("SITE_DOCS_URL") is None
    assert app_config.config_value("SITE_DOCS_URL", "fallback") == "fallback"


def test_admin_preview_uses_environment_but_skips_invalid_values(config_env, monkeypatch) -> None:
    monkeypatch.setenv("WECOM_ALERTS_WEBHOOK_URL", "https://example.invalid/synthetic-secret")
    monkeypatch.setenv("STREAM_MAX_IDLE_S", "0")

    assert app_config.configured_value("WECOM_ALERTS_WEBHOOK_URL") == (
        "https://example.invalid/synthetic-secret"
    )
    assert app_config.configured_value("STREAM_MAX_IDLE_S", "240") == "240"


@pytest.mark.asyncio
async def test_admin_preview_tracks_replaced_and_cleared_pending_secrets(config_env) -> None:
    key = "WECOM_ALERTS_WEBHOOK_URL"
    store = FakeAppConfigStore([row(key, "https://example.invalid/old", secret=True)])
    await _boot(store)

    await app_config.update({key: "https://example.invalid/new"}, updated_by="admin")
    assert app_config.configured_value(key) == "https://example.invalid/new"
    assert app_config.config_value(key) == "https://example.invalid/old"

    await app_config.update({key: ""}, updated_by="admin")
    assert app_config.configured_value(key) == ""
    assert app_config.config_value(key) == "https://example.invalid/old"


@pytest.mark.asyncio
async def test_a_row_wins_over_the_environment_even_when_empty(config_env, monkeypatch) -> None:
    monkeypatch.setenv("SITE_NAME", "From env")
    monkeypatch.setenv("SITE_SUPPORT_EMAIL", "env@example.com")
    store = FakeAppConfigStore([row("SITE_NAME", "From db"), row("SITE_SUPPORT_EMAIL", "")])

    await _boot(store)

    assert app_config.config_value("SITE_NAME") == "From db"
    assert app_config.config_value("SITE_SUPPORT_EMAIL", "default") == ""
    assert app_config.config_value("SITE_DOCS_URL", "default") == "default"


@pytest.mark.asyncio
async def test_a_deleted_row_falls_back_to_the_environment(config_env, monkeypatch) -> None:
    monkeypatch.setenv("SITE_NAME", "From env")
    store = FakeAppConfigStore([row("SITE_NAME", "From db")])
    await _boot(store)

    await app_config.delete("SITE_NAME", updated_by="admin")

    assert app_config.config_value("SITE_NAME") == "From env"


async def _restart(store: FakeAppConfigStore) -> None:
    """Boot again on *store*, as a new process reading today's environment."""
    app_config.reset_state()
    get_settings.cache_clear()
    await _boot(store)


@pytest.mark.asyncio
async def test_a_reset_keeps_following_the_environment_across_restarts(
    config_env, monkeypatch
) -> None:
    monkeypatch.setenv("SITE_NAME", "First")
    monkeypatch.setenv("FRONTEND_URL", "https://first.example")
    store = FakeAppConfigStore()
    await _boot(store)
    assert store.rows["SITE_NAME"].source == "env_import"

    await app_config.delete("SITE_NAME", updated_by="admin")
    await app_config.delete("FRONTEND_URL", updated_by="admin")

    # The next boot must not import today's environment value as if it had been
    # set here: a later change to the environment still applies.
    monkeypatch.setenv("SITE_NAME", "Second")
    monkeypatch.setenv("FRONTEND_URL", "https://second.example")
    await _restart(store)

    assert app_config.config_value("SITE_NAME") == "Second"
    assert get_settings().frontend_url == "https://second.example"
    assert "SITE_NAME" not in await store.fetch_all()
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["SITE_NAME"]["source"] == "environment"
    assert entries["SITE_NAME"]["environment_ignored"] is False

    # And the change after that, which a re-imported row would have hidden.
    monkeypatch.setenv("SITE_NAME", "Third")
    await _restart(store)
    assert app_config.config_value("SITE_NAME") == "Third"

    # Set here again, the stored value wins as before, restarts included.
    await app_config.update({"SITE_NAME": "From admin"}, updated_by="admin")
    await _restart(store)
    assert app_config.config_value("SITE_NAME") == "From admin"


@pytest.mark.asyncio
async def test_a_reset_secret_is_generated_again_only_without_an_environment_value(
    config_env, monkeypatch
) -> None:
    from_env = "e" * 64
    monkeypatch.setenv("JWT_SECRET_KEY", from_env)
    store = FakeAppConfigStore()
    await _boot(store)
    await app_config.delete("JWT_SECRET_KEY", updated_by="admin")

    await _restart(store)
    assert store.rows["JWT_SECRET_KEY"].source == "reset"
    assert get_settings().jwt_secret_key == from_env

    # Nothing sets it any more: it is generated, in place of the reset row.
    monkeypatch.delenv("JWT_SECRET_KEY")
    await _restart(store)
    assert store.rows["JWT_SECRET_KEY"].source == "generated"
    assert get_settings().jwt_secret_key == store.rows["JWT_SECRET_KEY"].value != from_env


# --- boot: import and generation ---------------------------------------------


@pytest.mark.asyncio
async def test_boot_imports_environment_values_without_overwriting_rows(
    config_env, monkeypatch
) -> None:
    monkeypatch.setenv("SITE_NAME", "Imported")
    monkeypatch.setenv("SMTP_PASSWORD", "smtp-secret")
    monkeypatch.setenv("SITE_DOCS_URL", "   ")  # blank: not imported
    monkeypatch.setenv("FRONTEND_URL", "https://env.example")
    store = FakeAppConfigStore([row("FRONTEND_URL", "https://db.example")])

    await _boot(store)

    assert store.rows["SITE_NAME"].value == "Imported"
    assert store.rows["SITE_NAME"].source == "env_import"
    assert store.rows["SITE_NAME"].updated_by == "env-import"
    assert store.rows["SMTP_PASSWORD"].secret
    assert "SITE_DOCS_URL" not in store.rows
    assert store.rows["FRONTEND_URL"].value == "https://db.example"


@pytest.mark.asyncio
async def test_import_is_idempotent(config_env, monkeypatch) -> None:
    monkeypatch.setenv("SITE_NAME", "First")
    store = FakeAppConfigStore()
    await _boot(store)
    imported = dict(store.rows)

    monkeypatch.setenv("SITE_NAME", "Second")
    app_config.reset_state()
    await _boot(store)

    assert store.rows["SITE_NAME"] == imported["SITE_NAME"]
    assert app_config.config_value("SITE_NAME") == "First"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored,environment,imported",
    [
        # The rule holds because of the stored side, not the environment's.
        ([row("TRUST_PROXY_HEADERS", "true")], {"TRUST_X_REAL_IP": "true"}, "TRUST_X_REAL_IP"),
        (
            [row("TRUST_PROXY_HEADERS", "true")],
            {"TRUST_CLOUDFLARE_HEADERS": "true", "TRUSTED_CLOUDFLARE_NETWORKS": "10.1.0.0/16"},
            "TRUST_CLOUDFLARE_HEADERS",
        ),
        # A valid stored value stands in for the environment's invalid one.
        (
            [row("TRUSTED_CLOUDFLARE_NETWORKS", "10.1.0.0/16")],
            {
                "TRUST_PROXY_HEADERS": "true",
                "TRUST_CLOUDFLARE_HEADERS": "true",
                "TRUSTED_CLOUDFLARE_NETWORKS": "not-a-cidr",
            },
            "TRUST_CLOUDFLARE_HEADERS",
        ),
    ],
    ids=["x-real-ip", "cloudflare", "cloudflare-networks-stored"],
)
async def test_a_value_the_database_completes_is_imported_and_outlives_the_variable(
    config_env, monkeypatch, stored, environment, imported
) -> None:
    """The rule is judged on the configuration in force, not on the environment alone."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    store = FakeAppConfigStore(stored)

    await _boot(store)
    app_config.require_valid_environment()
    field = imported.lower()
    assert getattr(get_settings(), field) is True
    assert store.rows[imported].value == "true"

    # The upgrade notes say to delete the lines from .env once imported.
    for name in environment:
        monkeypatch.delenv(name)
    await _restart(store)
    app_config.require_valid_environment()

    assert getattr(get_settings(), field) is True


@pytest.mark.asyncio
async def test_boot_imports_numbered_and_discovered_variables(config_env, monkeypatch) -> None:
    _write_models(
        config_env,
        """
        models:
          - id: chat
            base_url: ${MY_BOX_URL}
        """,
    )
    monkeypatch.setenv("MY_BOX_URL", "http://box.internal:8000/v1")
    monkeypatch.setenv("MINIMAX_API_KEY2", "second-key")
    monkeypatch.setenv("UNRELATED_VARIABLE", "ignored")
    store = FakeAppConfigStore()

    await _boot(store)

    assert store.rows["MY_BOX_URL"].value == "http://box.internal:8000/v1"
    assert store.rows["MINIMAX_API_KEY2"].secret
    assert "UNRELATED_VARIABLE" not in store.rows


@pytest.mark.asyncio
async def test_boot_generates_missing_secrets(config_env) -> None:
    store = FakeAppConfigStore()

    await _boot(store)

    for key in ("JWT_SECRET_KEY", "API_KEY_SECRET"):
        stored = store.rows[key]
        assert stored.source == "generated"
        assert stored.secret
        assert len(stored.value) >= 64
    assert store.rows["JWT_SECRET_KEY"].value != store.rows["API_KEY_SECRET"].value
    assert get_settings().jwt_secret_key == store.rows["JWT_SECRET_KEY"].value
    assert get_settings().api_key_secret == store.rows["API_KEY_SECRET"].value
    # Nothing else is generated: the fence secret falls back to API_KEY_SECRET.
    assert "ERASURE_FENCE_SECRET" not in store.rows


@pytest.mark.asyncio
async def test_boot_keeps_secrets_from_the_environment(config_env, monkeypatch) -> None:
    monkeypatch.setenv("API_KEY_SECRET", "from-the-environment")
    store = FakeAppConfigStore(api_keys_exist=True)

    await _boot(store)

    assert store.rows["API_KEY_SECRET"].value == "from-the-environment"
    assert store.rows["API_KEY_SECRET"].source == "env_import"


@pytest.mark.asyncio
async def test_api_key_secret_is_not_generated_over_existing_api_keys(config_env) -> None:
    store = FakeAppConfigStore(api_keys_exist=True)

    with pytest.raises(app_config.ConfigBootstrapError, match="API_KEY_SECRET") as excinfo:
        await app_config.load(store)

    # Nothing half-done: not even the JWT secret was written.
    assert "JWT_SECRET_KEY" not in store.rows
    # The remedy passes the secret on standard input, not on the command line.
    assert (
        "`read -rs VALUE; printf '%s' \"$VALUE\" | python -m serving.config.manage set "
        "API_KEY_SECRET --value-file -`" in str(excinfo.value)
    )


# --- overlay -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_overlay_updates_the_live_settings_object_in_place(config_env) -> None:
    live = get_settings()
    store = FakeAppConfigStore(
        [
            row("SMTP_PORT", "2525"),
            row("ALERTS_ENABLED", "true"),  # declared with alias=
            row("TRUST_PROXY_HEADERS", "1"),  # declared with AliasChoices
            row("TRUSTED_PROXIES", "10.0.0.0/8, 192.168.1.1/32"),
            row("CORS_ALLOWED_ORIGINS", "https://console.example, https://other.example"),
            row("BASE_URL", "https://gateway.example"),
        ]
    )

    await _boot(store)

    assert get_settings() is live
    assert live.smtp_port == 2525
    assert live.alerts_enabled is True
    assert live.trust_proxy_headers is True
    # Derived by a model validator, so it must be recomputed, not just copied.
    assert [str(network) for network in live.trusted_proxies_parsed] == [
        "10.0.0.0/8",
        "192.168.1.1/32",
    ]
    assert live.cors_allowed_origins == ["https://console.example", "https://other.example"]
    assert live.base_url == "https://gateway.example"
    assert "base_url" in live.model_fields_set


@pytest.mark.asyncio
async def test_an_invalid_stored_value_is_skipped_and_reported(config_env, monkeypatch) -> None:
    monkeypatch.setenv("SMTP_PORT", "465")
    get_settings.cache_clear()
    store = FakeAppConfigStore(
        [
            row("SMTP_PORT", "not-a-port"),
            row("SMTP_HOST", "mail.example"),
            row("TRUSTED_PROXIES", "bogus"),
        ]
    )

    await _boot(store)

    settings = get_settings()
    assert settings.smtp_port == 465  # the environment's value, not the bad row
    assert settings.smtp_host == "mail.example"  # the rest still applies
    assert settings.trusted_proxies == ""
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert "integer" in entries["SMTP_PORT"]["invalid"]
    assert "CIDR" in entries["TRUSTED_PROXIES"]["invalid"]
    assert entries["SMTP_HOST"]["invalid"] is None


@pytest.mark.asyncio
async def test_a_cross_field_rule_rejects_only_the_value_that_breaks_it(config_env) -> None:
    store = FakeAppConfigStore(
        [
            row("TRUST_CLOUDFLARE_HEADERS", "true"),  # requires TRUST_PROXY_HEADERS
            row("TRUSTED_CLOUDFLARE_NETWORKS", "10.1.0.0/16"),
            row("SITE_NAME", "Still applied"),
        ]
    )

    await _boot(store)

    settings = get_settings()
    assert settings.trust_cloudflare_headers is False
    assert [str(network) for network in settings.trusted_cloudflare_parsed] == ["10.1.0.0/16"]
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert "requires TRUST_PROXY_HEADERS" in entries["TRUST_CLOUDFLARE_HEADERS"]["invalid"]
    assert entries["TRUSTED_CLOUDFLARE_NETWORKS"]["invalid"] is None


@pytest.mark.asyncio
async def test_values_that_satisfy_a_rule_together_all_apply(config_env) -> None:
    store = FakeAppConfigStore(
        [
            row("TRUST_CLOUDFLARE_HEADERS", "true"),
            row("TRUSTED_CLOUDFLARE_NETWORKS", "10.1.0.0/16"),
            row("TRUST_PROXY_HEADERS", "true"),
        ]
    )

    await _boot(store)

    assert get_settings().trust_cloudflare_headers is True
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    for key in ("TRUST_CLOUDFLARE_HEADERS", "TRUSTED_CLOUDFLARE_NETWORKS", "TRUST_PROXY_HEADERS"):
        assert entries[key]["invalid"] is None


# --- restart-required and live changes ---------------------------------------


@pytest.mark.asyncio
async def test_restart_required_values_keep_their_boot_value(config_env) -> None:
    store = FakeAppConfigStore(
        [row("ENABLE_ROUTEWISE", "false"), row("CIRCUIT_FAILURE_THRESHOLD", "3")]
    )
    await _boot(store)
    assert app_config.get_config_health().pending_restart == ()

    store.rows["ENABLE_ROUTEWISE"] = row("ENABLE_ROUTEWISE", "true")
    store.rows["CIRCUIT_FAILURE_THRESHOLD"] = row("CIRCUIT_FAILURE_THRESHOLD", "9")
    await app_config.refresh()

    assert get_settings().enable_routewise is False
    assert app_config.config_value("CIRCUIT_FAILURE_THRESHOLD") == "3"
    assert set(app_config.get_config_health().pending_restart) == {
        "ENABLE_ROUTEWISE",
        "CIRCUIT_FAILURE_THRESHOLD",
    }


@pytest.mark.asyncio
async def test_wecom_webhook_takes_effect_only_after_a_restart(config_env) -> None:
    """The DB failed-request detector registers once at startup.

    Applying a WeCom URL live would leave it configured in the console while
    the detector that reads it was never registered.
    """
    store = FakeAppConfigStore()
    await _boot(store)
    url = "https://qyapi.weixin.test/cgi-bin/webhook/send?key=abc"

    await app_config.update({"WECOM_ALERTS_WEBHOOK_URL": url}, updated_by="admin")

    assert app_config.config_value("WECOM_ALERTS_WEBHOOK_URL", "") == ""
    assert get_settings().wecom_alerts_webhook_url == ""
    assert "WECOM_ALERTS_WEBHOOK_URL" in app_config.get_config_health().pending_restart

    await _restart(store)

    assert app_config.config_value("WECOM_ALERTS_WEBHOOK_URL", "") == url
    assert get_settings().wecom_alerts_webhook_url == url
    assert app_config.get_config_health().pending_restart == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_key", "new_key", "old_url", "new_url", "old_name", "new_name"),
    [
        (
            "SLACK_ALERTS_WEBHOOK_URL",
            "WECOM_ALERTS_WEBHOOK_URL",
            "https://hooks.slack.test/old",
            "https://qyapi.weixin.test/cgi-bin/webhook/send?key=new",
            "slack",
            "wecom",
        ),
        (
            "WECOM_ALERTS_WEBHOOK_URL",
            "SLACK_ALERTS_WEBHOOK_URL",
            "https://qyapi.weixin.test/cgi-bin/webhook/send?key=old",
            "https://hooks.slack.test/new",
            "wecom",
            "slack",
        ),
    ],
)
async def test_switching_alert_channels_waits_for_restart(
    config_env, old_key, new_key, old_url, new_url, old_name, new_name
) -> None:
    """Clearing one channel and setting the other must not leave a gap.

    Both channel settings are restart-required and are judged together, so the
    runtime keeps the boot channel until the restart that installs the other.
    """
    from serving.observability.alerts import configured_sink

    store = FakeAppConfigStore([row(old_key, old_url)])
    await _boot(store)
    assert configured_sink() is not None and configured_sink().name == old_name

    # One admin save clears the old channel and installs the new one.
    await app_config.update({old_key: "", new_key: new_url}, updated_by="admin")

    # Neither side is applied yet: the old channel keeps serving, and there is
    # no moment with both (mutual-exclusion error) or neither (missed alert).
    assert configured_sink() is not None and configured_sink().name == old_name
    pending = app_config.get_config_health().pending_restart
    assert old_key in pending
    assert new_key in pending

    await _restart(store)

    assert configured_sink() is not None and configured_sink().name == new_name


@pytest.mark.asyncio
async def test_an_equivalent_spelling_is_not_pending(config_env, monkeypatch) -> None:
    monkeypatch.setenv("ENABLE_ROUTEWISE", "1")
    get_settings.cache_clear()
    store = FakeAppConfigStore()
    await _boot(store)  # imports "1"

    store.rows["ENABLE_ROUTEWISE"] = row("ENABLE_ROUTEWISE", "true")
    await app_config.refresh()

    assert "ENABLE_ROUTEWISE" not in app_config.get_config_health().pending_restart


@pytest.mark.asyncio
async def test_live_values_apply_on_refresh(config_env) -> None:
    store = FakeAppConfigStore([row("BASE_URL", "https://old.example")])
    await _boot(store)

    store.rows["BASE_URL"] = row("BASE_URL", "https://new.example")
    await app_config.refresh()

    assert get_settings().base_url == "https://new.example"
    assert app_config.config_value("BASE_URL") == "https://new.example"
    assert app_config.get_config_health().pending_restart == ()


@pytest.mark.asyncio
async def test_a_stale_refresh_never_replaces_a_newer_apply(config_env) -> None:
    store = FakeAppConfigStore([row("SITE_NAME", "old")])
    await _boot(store)

    class _SlowStore(FakeAppConfigStore):
        writer: asyncio.Task | None = None

        async def fetch_all(self, **options):
            snapshot = await super().fetch_all(**options)
            if self.writer is None:
                # An administrator's write, served by another request, lands
                # while this read is in flight.
                self.writer = asyncio.create_task(
                    app_config.update({"SITE_NAME": "new"}, updated_by="admin")
                )
                for _ in range(5):
                    await asyncio.sleep(0)
            return snapshot

    slow = _SlowStore(store.rows.values())
    app_config.attach(slow)
    await asyncio.wait_for(app_config.refresh(), timeout=5)
    assert slow.writer is not None
    await asyncio.wait_for(slow.writer, timeout=5)

    assert app_config.config_value("SITE_NAME") == "new"


@pytest.mark.asyncio
async def test_a_refresh_that_breaks_a_rule_keeps_the_values_in_force(
    config_env, monkeypatch, caplog
) -> None:
    """Only a row changed outside these writes can do it; startup would refuse the result."""
    monkeypatch.setenv("TRUST_X_REAL_IP", "true")
    get_settings.cache_clear()
    store = FakeAppConfigStore([row("TRUST_PROXY_HEADERS", "true"), row("SITE_NAME", "old")])
    await _boot(store)

    # Deleted by hand, with another change.
    del store.rows["TRUST_PROXY_HEADERS"]
    store.rows["SITE_NAME"] = row("SITE_NAME", "new")
    with caplog.at_level("ERROR", logger="serving.config.app_config"):
        await app_config.refresh()

    assert get_settings().trust_proxy_headers is True
    assert get_settings().trust_x_real_ip is True
    assert "TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS" in caplog.text
    # A setting outside Settings still follows the table.
    assert app_config.config_value("SITE_NAME") == "new"


def test_listeners_recompute_module_constants(config_env, monkeypatch) -> None:
    import routing.prefill_load as prefill_load
    import routing.routers as routers
    from serving.adapters import openai_compat
    from serving.servers.routers import anthropic_messages

    app_config._apply(
        {
            "ROUTING_AFFINITY_ENABLED": row("ROUTING_AFFINITY_ENABLED", "0"),
            "ROUTING_AFFINITY_MAX_AGE_SEC": row("ROUTING_AFFINITY_MAX_AGE_SEC", "60"),
            "ROUTING_PREFILL_AWARE_ENABLED": row("ROUTING_PREFILL_AWARE_ENABLED", "0"),
            "ROUTING_PREFILL_ELEPHANT_TOKENS": row("ROUTING_PREFILL_ELEPHANT_TOKENS", "1000"),
            "ROUTING_PRIORITY_INTERACTIVE": row("ROUTING_PRIORITY_INTERACTIVE", "30"),
            "UPSTREAM_COMPLETION_TIMEOUT_S": row("UPSTREAM_COMPLETION_TIMEOUT_S", "42"),
            "STREAM_MAX_IDLE_S": row("STREAM_MAX_IDLE_S", "100"),
            "STREAM_MAX_FIRST_FRAME_IDLE_S": row("STREAM_MAX_FIRST_FRAME_IDLE_S", "50"),
            "SMALL_MAXTOK_REASONING_THRESHOLD": row("SMALL_MAXTOK_REASONING_THRESHOLD", "0"),
        },
        boot=True,
    )

    assert routers.AFFINITY_ENABLED is False
    assert routers.AFFINITY_MAX_AGE_SECONDS == 60.0
    assert prefill_load.PREFILL_AWARE_ENABLED is False
    assert prefill_load.ELEPHANT_TOKENS == 1000
    assert prefill_load.PRIORITY_INTERACTIVE == 30
    # A tracker built before the change follows it too.
    assert prefill_load.PrefillLoadTracker().is_elephant(1000)
    assert openai_compat._COMPLETION_TIMEOUT_S == 42.0
    assert anthropic_messages._MAX_STREAM_IDLE == 100
    # Never less head room for the first frame than for the stream.
    assert anthropic_messages._MAX_FIRST_FRAME_IDLE == 100
    assert anthropic_messages._SMALL_MAXTOK_THRESHOLD == 0

    app_config.reset_state()

    assert routers.AFFINITY_ENABLED is True
    assert prefill_load.ELEPHANT_TOKENS == 200_000
    assert openai_compat._COMPLETION_TIMEOUT_S == 600.0
    assert anthropic_messages._MAX_STREAM_IDLE == 240


def test_log_level_and_format_follow_the_stored_value(config_env, monkeypatch) -> None:
    from serving.utils.logging import JsonFormatter

    monkeypatch.setenv("LOG_LEVEL", "INFO")
    root = logging.getLogger()
    level, formatters = root.level, [handler.formatter for handler in root.handlers]
    try:
        app_config._apply(
            {"LOG_LEVEL": row("LOG_LEVEL", "WARNING"), "LOG_FORMAT": row("LOG_FORMAT", "json")},
            boot=True,
        )
        assert root.level == logging.WARNING
        assert all(isinstance(handler.formatter, JsonFormatter) for handler in root.handlers)
    finally:
        app_config.reset_state()
        root.setLevel(level)
        for handler, formatter in zip(root.handlers, formatters, strict=False):
            handler.setFormatter(formatter)


# --- health ------------------------------------------------------------------


def test_missing_secrets_are_reported_when_the_database_was_unreachable(config_env) -> None:
    app_config.use_environment(database_enabled=True)

    missing = app_config.get_config_health().missing
    assert "JWT_SECRET_KEY" in missing
    assert "API_KEY_SECRET" in missing
    assert app_config.get_config_health().incomplete


def test_a_database_free_router_without_auth_needs_no_secrets(config_env, monkeypatch) -> None:
    monkeypatch.setenv("USER_AUTH_ENABLED", "false")
    monkeypatch.setenv("SIGNUP_ENABLED", "false")
    get_settings.cache_clear()

    app_config.use_environment(database_enabled=False)

    assert app_config.get_config_health().missing == ()


@pytest.mark.parametrize(
    "signup_enabled,verification,required",
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_smtp_is_required_only_while_signup_needs_verification(
    config_env, monkeypatch, signup_enabled, verification, required
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from serving.config.runtime_settings import init_runtime_settings

    runtime = init_runtime_settings(MagicMock(list_settings=AsyncMock(return_value=[])))
    runtime.set_cached("signup_enabled", signup_enabled)
    runtime.set_cached("signup_require_email_verification", verification)

    app_config.use_environment(database_enabled=True)

    missing = app_config.get_config_health().missing
    # No SMTP server or account is assumed, so all three are required together.
    for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"):
        assert (key in missing) is required


@pytest.mark.parametrize("email_enabled", [True, False])
def test_smtp_health_uses_the_deployments_mail_transport(
    config_env, monkeypatch, email_enabled
) -> None:
    from serving.utils import email

    monkeypatch.setenv("SMTP_HOST", "")
    monkeypatch.setenv("SMTP_USER", "")
    monkeypatch.setenv("SMTP_PASSWORD", "")
    monkeypatch.setenv("SIGNUP_ENABLED", "true")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "true")
    monkeypatch.setattr(email, "is_email_enabled", lambda: email_enabled)
    get_settings.cache_clear()
    app_config.use_environment(database_enabled=True)

    missing = app_config.get_config_health().missing
    for key in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"):
        assert (key in missing) is not email_enabled


@pytest.mark.parametrize(
    "signup_enabled,verification,required",
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_cloudflare_credentials_are_required_only_while_cloudflare_must_verify_signups(
    config_env, monkeypatch, signup_enabled, verification, required
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from serving.config.runtime_settings import init_runtime_settings

    monkeypatch.setenv("EMAIL_PROVIDER", "cloudflare")
    get_settings.cache_clear()
    runtime = init_runtime_settings(MagicMock(list_settings=AsyncMock(return_value=[])))
    runtime.set_cached("signup_enabled", signup_enabled)
    runtime.set_cached("signup_require_email_verification", verification)

    app_config.use_environment(database_enabled=True)

    missing = app_config.get_config_health().missing
    for key in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_EMAIL_API_TOKEN"):
        assert (key in missing) is required
    # Cloudflare carries the mail, so no SMTP setting is ever asked for.
    assert not any(key.startswith("SMTP_") for key in missing)


def test_cloudflare_credentials_are_not_asked_for_while_smtp_carries_the_mail(
    config_env, monkeypatch
) -> None:
    monkeypatch.setenv("SIGNUP_ENABLED", "true")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "true")
    get_settings.cache_clear()
    app_config.use_environment(database_enabled=True)

    missing = app_config.get_config_health().missing
    assert "SMTP_PASSWORD" in missing
    assert not any(key.startswith("CLOUDFLARE_") for key in missing)


CLOUDFLARE_ACCOUNT_ID = "0123456789abcdef0123456789abcdef"


@pytest.mark.asyncio
async def test_an_administrator_moves_mail_to_cloudflare_in_one_save(
    config_env, monkeypatch
) -> None:
    from serving.utils import cloudflare_email, email

    monkeypatch.setenv("SIGNUP_ENABLED", "true")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "true")
    get_settings.cache_clear()
    # Simulate process startup after the fixture clears the cached instance.
    monkeypatch.setattr(email, "settings", get_settings())
    monkeypatch.setattr(cloudflare_email, "settings", get_settings())
    store = FakeAppConfigStore()
    await _boot(store)
    assert {"SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"} <= set(
        app_config.get_config_health().missing
    )

    await app_config.update(
        {
            "EMAIL_PROVIDER": "cloudflare",
            "CLOUDFLARE_ACCOUNT_ID": CLOUDFLARE_ACCOUNT_ID,
            "CLOUDFLARE_EMAIL_API_TOKEN": "synthetic-cloudflare-token",
        },
        updated_by="admin",
    )

    assert email.is_email_enabled()
    assert app_config.get_config_health().missing == ()
    assert store.rows["CLOUDFLARE_EMAIL_API_TOKEN"].secret
    assert "synthetic-cloudflare-token" not in str(app_config.describe())
    # Clearing the token leaves the gateway unable to send, and says so.
    await app_config.update({"CLOUDFLARE_EMAIL_API_TOKEN": ""}, updated_by="admin")
    assert not email.is_email_enabled()
    assert app_config.get_config_health().missing == ("CLOUDFLARE_EMAIL_API_TOKEN",)


@pytest.mark.asyncio
async def test_the_console_learns_each_choice_and_which_transport_a_setting_serves(
    config_env,
) -> None:
    await _boot(FakeAppConfigStore())

    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["EMAIL_PROVIDER"]["choices"] == ["smtp", "cloudflare"]
    assert entries["EMAIL_PROVIDER"]["case_sensitive"] is True
    # Compared ignoring case: the console must find `info` among these.
    assert entries["LOG_LEVEL"]["case_sensitive"] is False
    assert entries["SMTP_HOST"]["choices"] == []
    with_smtp = {"key": "EMAIL_PROVIDER", "values": ["smtp"]}
    with_cloudflare = {"key": "EMAIL_PROVIDER", "values": ["cloudflare"]}
    for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD"):
        assert entries[key]["applies_when"] == with_smtp, key
    for key in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_EMAIL_API_TOKEN"):
        assert entries[key]["applies_when"] == with_cloudflare, key
        assert entries[key]["setup"] is True, key
    # The sender serves every built-in transport.
    assert entries["SMTP_FROM_EMAIL"]["applies_when"] is None
    assert entries["EMAIL_PROVIDER"]["applies_when"] is None


def test_where_cloudflare_mail_goes_needs_the_administrators_password(config_env) -> None:
    assert app_config.security_relevant("EMAIL_PROVIDER")
    assert app_config.security_relevant("CLOUDFLARE_ACCOUNT_ID")
    assert app_config.security_relevant("CLOUDFLARE_EMAIL_API_TOKEN")


@pytest.mark.asyncio
async def test_a_pasted_cloudflare_account_id_applies_without_its_whitespace(
    config_env,
) -> None:
    await _boot(FakeAppConfigStore())

    await app_config.update(
        {"CLOUDFLARE_ACCOUNT_ID": f"  {CLOUDFLARE_ACCOUNT_ID}\n"}, updated_by="admin"
    )

    assert get_settings().cloudflare_account_id == CLOUDFLARE_ACCOUNT_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "account_id",
    ["my-account", "0123456789abcdef0123456789abcde", "../../zones/0123456789abcdef0123456789abcd"],
)
async def test_a_cloudflare_account_id_is_32_hexadecimal_digits(config_env, account_id) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update({"CLOUDFLARE_ACCOUNT_ID": account_id}, updated_by="admin")

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == (
        "CLOUDFLARE_ACCOUNT_ID: must be the 32 hexadecimal digits Cloudflare shows as the "
        "Account ID"
    )
    assert store.writes == []


def test_a_variable_the_model_registry_references_is_never_missing(config_env) -> None:
    """Provider keys and URLs may be left unset.

    The registry skips the route (``optional: true``) or drops its model when
    one is unset; the deployment is not reported incomplete for it.
    """
    _write_models(
        config_env,
        """
        models:
          - id: chat
            base_url: ${CHAT_UPSTREAM_URL}
            api_key: ${CHAT_UPSTREAM_KEY}
          - id: canary
            route:
              - kind: openai_compat
                base_url: https://canary.example/v1
                api_key: ${CANARY_KEY}
                optional: true
        """,
    )
    app_config.use_environment(database_enabled=False)
    missing = app_config.get_config_health().missing
    for key in ("CHAT_UPSTREAM_URL", "CHAT_UPSTREAM_KEY", "CANARY_KEY"):
        assert key not in missing


# --- describe ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_describe_never_returns_a_secret(config_env, monkeypatch) -> None:
    monkeypatch.setenv("SMTP_PASSWORD", "env-password")
    store = FakeAppConfigStore([row("SMTP_PASSWORD", "db-password", secret=True)])
    await _boot(store)

    body = app_config.describe()
    entries = {entry["key"]: entry for entry in body["entries"]}
    smtp = entries["SMTP_PASSWORD"]
    assert smtp["secret"] is True
    assert smtp["value"] is None and smtp["default"] is None
    assert smtp["is_set"] is True
    assert smtp["source"] == "database"
    assert smtp["environment_ignored"] is True
    for generated in ("JWT_SECRET_KEY", "API_KEY_SECRET"):
        assert entries[generated]["value"] is None
    text = repr(body)
    assert "db-password" not in text and "env-password" not in text
    for secret in (store.rows["JWT_SECRET_KEY"].value, store.rows["API_KEY_SECRET"].value):
        assert secret not in text


@pytest.mark.asyncio
async def test_describe_types_values_and_names_their_source(config_env, monkeypatch) -> None:
    monkeypatch.setenv("SMTP_PORT", "465")
    store = FakeAppConfigStore(
        [row("COOKIE_SECURE", "false"), row("ROUTING_AFFINITY_ENABLED", "0")]
    )
    await _boot(store)

    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["COOKIE_SECURE"]["value"] is False
    assert entries["COOKIE_SECURE"]["default"] is True
    assert entries["ROUTING_AFFINITY_ENABLED"]["value"] is False
    assert entries["SMTP_PORT"]["value"] == 465
    assert entries["SMTP_PORT"]["source"] == "database"  # imported at boot
    assert entries["SITE_DOCS_URL"]["source"] == "default"
    assert entries["CORS_ALLOWED_ORIGINS"]["value"].startswith("http://localhost:3000,")
    assert entries["SMTP_PASSWORD"]["setup"] is True
    assert entries["COOKIE_SECURE"]["one_time"] is True
    assert entries["SMTP_PORT"]["one_time"] is True  # by its category
    assert entries["ROUTING_AFFINITY_ENABLED"]["one_time"] is False


@pytest.mark.asyncio
async def test_log_format_text_is_a_valid_spelling_of_plain(config_env, monkeypatch) -> None:
    # The logger treats every value but "json" as plain; "text" is in use.
    monkeypatch.setenv("LOG_FORMAT", "text")
    store = FakeAppConfigStore()
    await _boot(store)

    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["LOG_FORMAT"]["value"] == "text"
    assert entries["LOG_FORMAT"]["invalid"] is None


@pytest.mark.asyncio
async def test_describe_compares_the_environment_as_a_typed_value(config_env, monkeypatch) -> None:
    # Compose injects "1"; a value saved from the console is stored as "true".
    monkeypatch.setenv("COOKIE_SECURE", "1")
    monkeypatch.setenv("SMTP_PORT", "587")
    store = FakeAppConfigStore([row("COOKIE_SECURE", "true"), row("SMTP_PORT", "465")])
    await _boot(store)

    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["COOKIE_SECURE"]["environment_ignored"] is False
    assert entries["SMTP_PORT"]["environment_ignored"] is True


@pytest.mark.asyncio
async def test_the_console_listing_leaves_out_settings_with_nothing_to_choose(
    config_env, extension_registry
) -> None:
    # No extension registers a delivery provider: the phone settings can do
    # nothing without an SMS provider, and SMS_PROVIDER has "none" alone. Email
    # still has a choice, between the built-in SMTP and Cloudflare transports.
    await _boot(FakeAppConfigStore())

    offered = {entry["key"] for entry in app_config.describe(offered_only=True)["entries"]}
    assert "EMAIL_PROVIDER" in offered
    assert not {"SMS_PROVIDER", "SMS_AUTH_ENABLED", "SMS_OTP_MAX_ATTEMPTS"} & offered
    assert {"SMTP_HOST", "LOG_LEVEL", "BATCH_MIN_ROLE"} <= offered
    # The full description, which the command line lists, keeps them.
    described = {entry["key"] for entry in app_config.describe()["entries"]}
    assert {"EMAIL_PROVIDER", "SMS_PROVIDER", "SMS_AUTH_ENABLED"} <= described


@pytest.mark.asyncio
async def test_the_console_lists_delivery_settings_once_an_extension_offers_a_choice(
    config_env, sample_delivery
) -> None:
    await _boot(FakeAppConfigStore())

    offered = {entry["key"] for entry in app_config.describe(offered_only=True)["entries"]}
    assert {"EMAIL_PROVIDER", "SMS_PROVIDER", "SMS_AUTH_ENABLED", "SAMPLE_SMS_REGION"} <= offered


@pytest.mark.asyncio
async def test_the_console_lists_a_setting_it_does_not_offer_while_it_needs_attention(
    config_env, extension_registry
) -> None:
    # Required and unset, in a category this gateway does not offer (it loads
    # no SMS provider).
    extension_registry.register_config_entries(
        [extension_registry.ConfigEntry("SMS_SENDER_ID", "phone", "Sender.", required=True)]
    )
    store = FakeAppConfigStore(
        [row("EMAIL_PROVIDER", "unloaded_email"), row("SMS_OTP_MAX_ATTEMPTS", "99")]
    )
    await _boot(store)

    entries = {entry["key"]: entry for entry in app_config.describe(offered_only=True)["entries"]}
    assert entries["EMAIL_PROVIDER"]["invalid"] == "must be one of smtp, cloudflare"
    assert entries["SMS_OTP_MAX_ATTEMPTS"]["invalid"] == "must be at most 10"
    assert entries["SMS_SENDER_ID"]["missing"] is True
    assert "SMS_AUTH_ENABLED" not in entries


# --- writes ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_stores_values_in_their_environment_form(config_env) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    changes = await app_config.update(
        {
            "COOKIE_SECURE": False,
            "ROUTING_AFFINITY_ENABLED": False,
            "SMTP_PORT": 2525,
            "CIRCUIT_COOLDOWN_SECONDS": 12.5,
            "CORS_ALLOWED_ORIGINS": "https://a.example,https://b.example",
            "SMTP_PASSWORD": "hunter2",
        },
        updated_by="admin@example.com",
    )

    assert store.rows["COOKIE_SECURE"].value == "false"
    assert store.rows["ROUTING_AFFINITY_ENABLED"].value == "0"
    assert store.rows["SMTP_PORT"].value == "2525"
    assert store.rows["CIRCUIT_COOLDOWN_SECONDS"].value == "12.5"
    assert store.rows["SMTP_PASSWORD"].secret
    assert store.rows["SMTP_PASSWORD"].updated_by == "admin@example.com"
    assert len(store.writes) == 1  # one transaction
    # Live entries apply at once in this process.
    assert get_settings().smtp_port == 2525
    assert get_settings().cors_allowed_origins == ["https://a.example", "https://b.example"]
    audit = {change.key: change.audit_details() for change in changes}
    assert audit["SMTP_PASSWORD"] == {"key": "SMTP_PASSWORD", "changed": True}
    assert audit["SMTP_PORT"] == {"key": "SMTP_PORT", "old_value": 587, "new_value": 2525}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values,detail",
    [
        ({"SMTP_PORT": "2525"}, "SMTP_PORT: must be an integer"),
        ({"SMTP_PORT": True}, "SMTP_PORT: must be an integer"),
        ({"SMTP_PORT": 25.5}, "SMTP_PORT: must be an integer"),
        ({"SMTP_PORT": 0}, "SMTP_PORT: must be at least 1"),
        ({"COOKIE_SECURE": "false"}, "COOKIE_SECURE: must be true or false"),
        ({"SITE_NAME": 5}, "SITE_NAME: must be a string"),
        ({"LOG_LEVEL": "LOUD"}, "LOG_LEVEL: must be one of"),
        ({"JWT_SECRET_KEY": "  "}, "JWT_SECRET_KEY: must not be blank"),
        ({"SITE_NAME": None}, "SITE_NAME: a value is required"),
        ({"TRUSTED_PROXIES": "not-a-cidr"}, "TRUSTED_PROXIES:"),
        ({"PROVIDER_ROUTE_TYPES": "chutes=forever"}, "PROVIDER_ROUTE_TYPES:"),
        ({"lowercase_name": "x"}, "lowercase_name: a name is"),
        ({"USER_AUTH_ENABLED": "true"}, "USER_AUTH_ENABLED: change it on the Settings tab"),
    ],
)
async def test_update_rejects_invalid_values(config_env, values, detail) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update(values, updated_by="admin")

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail.startswith(detail)
    assert store.writes == []


@pytest.mark.asyncio
async def test_a_batch_is_stored_whole_or_not_at_all(config_env) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    with pytest.raises(app_config.ConfigUpdateError):
        await app_config.update({"SITE_NAME": "fine", "SMTP_PORT": "bad"}, updated_by="admin")

    assert store.writes == []
    assert "SITE_NAME" not in store.rows


@pytest.mark.asyncio
async def test_a_batch_may_satisfy_a_cross_field_rule_together(config_env) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update({"TRUST_X_REAL_IP": True}, updated_by="admin")
    assert excinfo.value.detail == "TRUST_X_REAL_IP: TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS"

    await app_config.update(
        {"TRUST_X_REAL_IP": True, "TRUST_PROXY_HEADERS": True}, updated_by="admin"
    )
    assert get_settings().trust_x_real_ip is True


_ALL_TRUSTED = (
    row("TRUST_PROXY_HEADERS", "true"),
    row("TRUSTED_CLOUDFLARE_NETWORKS", "10.1.0.0/16"),
    row("TRUST_CLOUDFLARE_HEADERS", "true"),
    row("TRUST_X_REAL_IP", "true"),
)


#: TRUST_PROXY_HEADERS stored; TRUST_X_REAL_IP reset, so it follows the environment.
_FOLLOWS_THE_ENVIRONMENT = (
    row("TRUST_PROXY_HEADERS", "true"),
    row("TRUST_X_REAL_IP", "", source="reset"),
)


def _in_force_trust() -> tuple[bool, bool, bool]:
    settings = get_settings()
    return (
        settings.trust_proxy_headers,
        settings.trust_cloudflare_headers,
        settings.trust_x_real_ip,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values,detail",
    [
        (
            {"TRUST_PROXY_HEADERS": False},
            "TRUST_PROXY_HEADERS: TRUST_CLOUDFLARE_HEADERS requires TRUST_PROXY_HEADERS; "
            "TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS; change TRUST_CLOUDFLARE_HEADERS, "
            "TRUST_X_REAL_IP in the same save",
        ),
        (
            {"TRUSTED_CLOUDFLARE_NETWORKS": ""},
            "TRUSTED_CLOUDFLARE_NETWORKS: TRUST_CLOUDFLARE_HEADERS requires "
            "TRUSTED_CLOUDFLARE_NETWORKS; change TRUST_CLOUDFLARE_HEADERS in the same save",
        ),
    ],
)
async def test_a_save_that_would_stop_another_stored_value_applying_is_refused(
    config_env, values, detail
) -> None:
    """The batch is judged with what it leaves in force, its dependents included."""
    store = FakeAppConfigStore(_ALL_TRUSTED)
    await _boot(store)
    before = dict(store.rows)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update(values, updated_by="admin")

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == detail
    assert store.rows == before
    assert _in_force_trust() == (True, True, True)


@pytest.mark.asyncio
async def test_values_that_depend_on_each_other_may_change_together(config_env) -> None:
    store = FakeAppConfigStore(_ALL_TRUSTED)
    await _boot(store)

    await app_config.update(
        {"TRUST_PROXY_HEADERS": False, "TRUST_CLOUDFLARE_HEADERS": False, "TRUST_X_REAL_IP": False},
        updated_by="admin",
    )

    assert _in_force_trust() == (False, False, False)
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert all(entries[row.key]["invalid"] is None for row in _ALL_TRUSTED)


@pytest.mark.asyncio
async def test_a_save_may_not_break_a_rule_an_environment_value_relies_on(
    config_env, monkeypatch
) -> None:
    monkeypatch.setenv("TRUST_X_REAL_IP", "true")
    get_settings.cache_clear()
    store = FakeAppConfigStore(_FOLLOWS_THE_ENVIRONMENT)
    await _boot(store)
    assert "TRUST_X_REAL_IP" not in await store.fetch_all()

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update({"TRUST_PROXY_HEADERS": False}, updated_by="admin")
    assert excinfo.value.detail == (
        "TRUST_PROXY_HEADERS: TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS; "
        "change TRUST_X_REAL_IP in the same save"
    )
    assert get_settings().trust_proxy_headers is True

    # A stored value replaces the environment's, so the two can change together.
    await app_config.update(
        {"TRUST_PROXY_HEADERS": False, "TRUST_X_REAL_IP": False}, updated_by="admin"
    )
    assert _in_force_trust() == (False, False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("slack_key", ["SLACK_ALERTS_WEBHOOK_URL", "SLACK_WEBHOOK_URL"])
async def test_a_save_may_not_configure_two_alert_channels(config_env, slack_key) -> None:
    """Slack and WeCom are alternatives, not a fan-out pair."""
    store = FakeAppConfigStore()
    await _boot(store)
    slack = "https://hooks.slack.test/x"
    wecom = "https://qyapi.weixin.test/cgi-bin/webhook/send?key=abc"

    with pytest.raises(app_config.ConfigUpdateError, match="mutually exclusive"):
        await app_config.update(
            {slack_key: slack, "WECOM_ALERTS_WEBHOOK_URL": wecom},
            updated_by="admin",
        )
    assert slack_key not in await store.fetch_all()

    await app_config.update({slack_key: slack}, updated_by="admin")
    with pytest.raises(app_config.ConfigUpdateError, match="mutually exclusive"):
        await app_config.update({"WECOM_ALERTS_WEBHOOK_URL": wecom}, updated_by="admin")
    assert "WECOM_ALERTS_WEBHOOK_URL" not in await store.fetch_all()


@pytest.mark.asyncio
async def test_a_rule_already_broken_blocks_only_what_makes_it_worse(
    config_env, monkeypatch
) -> None:
    """Where startup refuses, the manage command still stores what repairs it."""
    monkeypatch.setenv("TRUST_X_REAL_IP", "true")
    get_settings.cache_clear()
    store = FakeAppConfigStore()
    await _boot(store)
    with pytest.raises(app_config.ConfigBootstrapError):
        app_config.require_valid_environment()

    await app_config.update({"SMTP_PORT": 2525}, updated_by="admin")
    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update({"TRUST_CLOUDFLARE_HEADERS": True}, updated_by="admin")
    assert excinfo.value.detail.startswith(
        "TRUST_CLOUDFLARE_HEADERS: TRUST_CLOUDFLARE_HEADERS requires TRUST_PROXY_HEADERS"
    )
    await app_config.update({"TRUST_PROXY_HEADERS": True}, updated_by="admin")

    app_config.require_valid_environment()
    assert _in_force_trust() == (True, False, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "environment,stored,key,detail",
    [
        (
            {},
            _ALL_TRUSTED,
            "TRUST_PROXY_HEADERS",
            "TRUST_PROXY_HEADERS cannot be reset: TRUST_CLOUDFLARE_HEADERS requires "
            "TRUST_PROXY_HEADERS; TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS; change "
            "TRUST_CLOUDFLARE_HEADERS, TRUST_X_REAL_IP first",
        ),
        (
            {},
            _ALL_TRUSTED,
            "TRUSTED_CLOUDFLARE_NETWORKS",
            "TRUSTED_CLOUDFLARE_NETWORKS cannot be reset: TRUST_CLOUDFLARE_HEADERS requires "
            "TRUSTED_CLOUDFLARE_NETWORKS; change TRUST_CLOUDFLARE_HEADERS first",
        ),
        (
            {"TRUST_X_REAL_IP": "true"},
            _FOLLOWS_THE_ENVIRONMENT,
            "TRUST_PROXY_HEADERS",
            "TRUST_PROXY_HEADERS cannot be reset: TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS; "
            "change TRUST_X_REAL_IP first",
        ),
        (
            {"TRUSTED_PROXIES": "not-a-cidr"},
            (row("TRUSTED_PROXIES", "10.0.0.0/8"),),
            "TRUSTED_PROXIES",
            "TRUSTED_PROXIES cannot be reset: its environment value is not valid "
            "(trusted_proxies entry 'not-a-cidr' is not a valid CIDR range",
        ),
    ],
    ids=["dependents", "cloudflare-networks", "environment-dependent", "invalid-environment"],
)
async def test_a_reset_that_would_leave_the_configuration_worse_is_refused(
    config_env, monkeypatch, environment, stored, key, detail
) -> None:
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    store = FakeAppConfigStore(stored)
    await _boot(store)
    before = dict(store.rows)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.delete(key, updated_by="admin")

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail.startswith(detail)
    assert store.resets == []
    assert store.rows == before


@pytest.mark.asyncio
async def test_a_reset_to_an_environment_value_that_keeps_every_rule_is_allowed(
    config_env, monkeypatch
) -> None:
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    get_settings.cache_clear()
    store = FakeAppConfigStore(_ALL_TRUSTED)
    await _boot(store)

    await app_config.delete("TRUST_PROXY_HEADERS", updated_by="admin")
    # Nothing depends on a dependent value: it resets on its own.
    await app_config.delete("TRUST_X_REAL_IP", updated_by="admin")

    assert store.resets == ["TRUST_PROXY_HEADERS", "TRUST_X_REAL_IP"]
    assert _in_force_trust() == (True, True, False)


@pytest.mark.asyncio
async def test_environment_only_names_are_forbidden(config_env) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    for call in (
        app_config.update({"DB_PASSWORD": "x"}, updated_by="admin"),
        app_config.delete("DB_HOST", updated_by="admin"),
    ):
        with pytest.raises(app_config.ConfigUpdateError) as excinfo:
            await call
        assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_immutable_secrets_cannot_change_once_set(config_env) -> None:
    store = FakeAppConfigStore()
    await _boot(store)  # generates API_KEY_SECRET

    for call in (
        app_config.update({"API_KEY_SECRET": "replacement"}, updated_by="admin"),
        # The fence secret falls back to API_KEY_SECRET, which is already in use.
        app_config.update({"ERASURE_FENCE_SECRET": "dedicated"}, updated_by="admin"),
        app_config.delete("API_KEY_SECRET", updated_by="admin"),
    ):
        with pytest.raises(app_config.ConfigUpdateError) as excinfo:
            await call
        assert excinfo.value.status_code == 409
    assert store.writes == []


@pytest.mark.asyncio
async def test_custom_variables_take_their_secret_flag_when_added(config_env) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    await app_config.update(
        {"MY_PRIVATE_BOX_TOKEN": "t0k3n", "MY_BOX_REGION": "east"},
        {"MY_PRIVATE_BOX_TOKEN": True},
        updated_by="admin",
    )
    assert store.rows["MY_PRIVATE_BOX_TOKEN"].secret
    assert not store.rows["MY_BOX_REGION"].secret

    # Changing an existing custom variable keeps its flag.
    await app_config.update(
        {"MY_PRIVATE_BOX_TOKEN": "rotated"}, {"MY_PRIVATE_BOX_TOKEN": False}, updated_by="admin"
    )
    assert store.rows["MY_PRIVATE_BOX_TOKEN"].secret

    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["MY_PRIVATE_BOX_TOKEN"]["custom"] is True
    assert entries["MY_PRIVATE_BOX_TOKEN"]["value"] is None
    # Captured by the model registry at startup.
    assert entries["MY_BOX_REGION"]["pending_restart"] is True

    await app_config.delete("MY_BOX_REGION", updated_by="admin")
    assert "MY_BOX_REGION" not in {entry["key"] for entry in app_config.describe()["entries"]}


@pytest.mark.asyncio
async def test_delete_refusals(config_env) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.delete("SITE_NAME", updated_by="admin")
    assert excinfo.value.status_code == 404

    # A reset stores nothing, so there is nothing left to reset a second time.
    await app_config.update({"SITE_NAME": "x"}, updated_by="admin")
    await app_config.delete("SITE_NAME", updated_by="admin")
    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.delete("SITE_NAME", updated_by="admin")
    assert excinfo.value.status_code == 404

    # A generated secret with nothing in the environment to fall back to.
    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.delete("JWT_SECRET_KEY", updated_by="admin")
    assert excinfo.value.status_code == 409


@pytest.mark.asyncio
async def test_an_invalid_environment_value_refuses_only_itself(config_env, monkeypatch) -> None:
    """An environment value that is not valid says nothing about other values."""
    monkeypatch.setenv("TRUSTED_PROXIES", "not-a-cidr")
    get_settings.cache_clear()
    store = FakeAppConfigStore()
    await _boot(store)
    # Not imported: stored, it would outlive a corrected environment.
    assert "TRUSTED_PROXIES" not in store.rows

    await app_config.update({"SMTP_PORT": 2525}, updated_by="admin")
    assert store.rows["SMTP_PORT"].value == "2525"

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update({"TRUSTED_PROXIES": "also-not-a-cidr"}, updated_by="admin")
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail.startswith("TRUSTED_PROXIES: trusted_proxies entry")

    await app_config.update({"TRUSTED_PROXIES": "10.0.0.0/8"}, updated_by="admin")
    assert store.rows["TRUSTED_PROXIES"].value == "10.0.0.0/8"


@pytest.mark.asyncio
async def test_writes_need_the_database(config_env) -> None:
    app_config.use_environment(database_enabled=False)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update({"SITE_NAME": "x"}, updated_by="admin")
    assert excinfo.value.status_code == 503


# --- limits that keep one value from locking everyone out --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values,detail",
    [
        ({"JWT_ALGORITHM": "HS265"}, "JWT_ALGORITHM: must be one of HS256, HS384, HS512."),
        # PyJWT names algorithms exactly; "hs256" signs nothing.
        ({"JWT_ALGORITHM": "hs256"}, "JWT_ALGORITHM: must be one of HS256, HS384, HS512."),
        ({"JWT_ALGORITHM": ""}, "JWT_ALGORITHM: must be one of HS256, HS384, HS512."),
        (
            {"JWT_ACCESS_TOKEN_EXPIRE_MINUTES": 43_201},
            "JWT_ACCESS_TOKEN_EXPIRE_MINUTES: must be at most 43200.",
        ),
        (
            {"JWT_REFRESH_TOKEN_EXPIRE_DAYS": 10**10},
            "JWT_REFRESH_TOKEN_EXPIRE_DAYS: must be at most 3650.",
        ),
        ({"STREAM_MAX_IDLE_S": 0}, "STREAM_MAX_IDLE_S: must be at least 1."),
        ({"REQUEST_TIMEOUT_SECONDS": 0.01}, "REQUEST_TIMEOUT_SECONDS: must be at least 1."),
        ({"COOKIE_SAMESITE": ""}, "COOKIE_SAMESITE: must be one of lax, strict, none."),
        ({"SMTP_PORT": 70_000}, "SMTP_PORT: must be at most 65535."),
    ],
)
async def test_values_that_would_break_sign_in_or_every_request_are_refused(
    config_env, values, detail
) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update(values, updated_by="admin")

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == detail
    assert store.writes == []


@pytest.mark.asyncio
async def test_values_within_the_limits_are_accepted(config_env) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    await app_config.update(
        {
            "JWT_ALGORITHM": "HS512",
            "JWT_ACCESS_TOKEN_EXPIRE_MINUTES": 43_200,
            "JWT_REFRESH_TOKEN_EXPIRE_DAYS": 3650,
            "COOKIE_SAMESITE": "Strict",
        },
        updated_by="admin",
    )

    settings = get_settings()
    assert settings.jwt_algorithm == "HS512"
    assert settings.jwt_access_token_expire_minutes == 43_200
    assert settings.cookie_samesite == "Strict"


@pytest.mark.asyncio
async def test_a_stored_value_outside_the_limits_is_reported_and_skipped(config_env) -> None:
    """A row the registry refuses never applies: the environment or default does."""
    import routing.prefill_load  # noqa: F401 — registers its listener
    from serving.servers.routers import anthropic_messages

    store = FakeAppConfigStore(
        [
            row("JWT_ALGORITHM", "HS265"),  # Settings alone would accept it
            row("JWT_REFRESH_TOKEN_EXPIRE_DAYS", "10000000000"),
            row("STREAM_MAX_IDLE_S", "0"),  # read through config_value
            row("SITE_NAME", "Still applied"),
        ]
    )

    await _boot(store)

    settings = get_settings()
    assert settings.jwt_algorithm == "HS256"
    assert settings.jwt_refresh_token_expire_days == 30
    assert app_config.config_value("STREAM_MAX_IDLE_S") is None
    assert anthropic_messages._MAX_STREAM_IDLE == 240
    assert app_config.config_value("SITE_NAME") == "Still applied"
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["JWT_ALGORITHM"]["invalid"] == "must be one of HS256, HS384, HS512"
    assert entries["JWT_REFRESH_TOKEN_EXPIRE_DAYS"]["invalid"] == "must be at most 3650"
    assert entries["STREAM_MAX_IDLE_S"]["invalid"] == "must be at least 1"


@pytest.mark.asyncio
async def test_an_environment_value_outside_the_limits_is_imported_but_skipped(
    config_env, monkeypatch
) -> None:
    monkeypatch.setenv("STREAM_MAX_IDLE_S", "0")
    store = FakeAppConfigStore()

    await _boot(store)

    assert store.rows["STREAM_MAX_IDLE_S"].value == "0"
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["STREAM_MAX_IDLE_S"]["invalid"] == "must be at least 1"
    # Skipping the row leaves the environment in charge, as before the import.
    assert app_config.config_value("STREAM_MAX_IDLE_S") == "0"


# --- CORS origins: never one that admits every site ----------------------------
#
# The API allows credentials, so '*' or 'null' in CORS_ALLOWED_ORIGINS would let
# any site read what a signed-in browser is sent. Settings refuses either, on
# every path a value takes.

EVERY_SITE = ("*", "https://console.example, *", "null")
DEFAULT_CORS_ORIGINS = Settings.model_fields["cors_allowed_origins"].get_default()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", EVERY_SITE)
async def test_admin_refuses_cors_origins_that_admit_every_site(config_env, value) -> None:
    store = FakeAppConfigStore()
    await _boot(store)

    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.update({"CORS_ALLOWED_ORIGINS": value}, updated_by="admin")

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail.startswith("CORS_ALLOWED_ORIGINS: '")
    assert "admits every site" in excinfo.value.detail
    assert excinfo.value.detail.endswith("list each origin instead")
    assert store.writes == []
    assert get_settings().cors_allowed_origins == DEFAULT_CORS_ORIGINS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "in_force"),
    [("https://console.example", ["https://console.example"]), (None, DEFAULT_CORS_ORIGINS)],
    ids=["environment", "default"],
)
async def test_stored_cors_origins_that_admit_every_site_do_not_apply(
    config_env, monkeypatch, caplog, environment, in_force
) -> None:
    """A row stored before the rule stops applying, and the gateway still starts."""
    if environment is not None:
        monkeypatch.setenv("CORS_ALLOWED_ORIGINS", environment)
    get_settings.cache_clear()
    caplog.set_level(logging.WARNING)
    store = FakeAppConfigStore([row("CORS_ALLOWED_ORIGINS", "https://console.example,*")])

    await _boot(store)

    app_config.require_valid_environment()
    assert get_settings().cors_allowed_origins == in_force
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert "admits every site" in entries["CORS_ALLOWED_ORIGINS"]["invalid"]
    assert any(
        record.getMessage().startswith("Ignoring stored CORS_ALLOWED_ORIGINS: '*' admits")
        for record in caplog.records
    )

    # Nor does one that turns up while the gateway runs.
    app_config._apply({"CORS_ALLOWED_ORIGINS": row("CORS_ALLOWED_ORIGINS", "null")}, boot=False)
    assert get_settings().cors_allowed_origins == in_force


@pytest.mark.asyncio
@pytest.mark.parametrize("value", EVERY_SITE)
async def test_cors_origins_from_the_environment_that_admit_every_site_stop_the_gateway(
    config_env, monkeypatch, value
) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", value)
    get_settings.cache_clear()
    store = FakeAppConfigStore()

    await _boot(store)

    # Not imported, and the default list stands in until startup refuses.
    assert "CORS_ALLOWED_ORIGINS" not in store.rows
    assert get_settings().cors_allowed_origins == DEFAULT_CORS_ORIGINS
    with pytest.raises(app_config.ConfigBootstrapError) as refused:
        app_config.require_valid_environment()
    assert "CORS_ALLOWED_ORIGINS: '" in str(refused.value)
    assert "admits every site" in str(refused.value)
    assert "python -m serving.config.manage set CORS_ALLOWED_ORIGINS" in str(refused.value)

    # The remedy it names: store a list of origins, then start again.
    await app_config.update({"CORS_ALLOWED_ORIGINS": "https://console.example"}, updated_by="admin")
    await _restart(store)
    app_config.require_valid_environment()
    assert get_settings().cors_allowed_origins == ["https://console.example"]
    # A reset would put the environment's value back in force, so it is refused.
    with pytest.raises(app_config.ConfigUpdateError) as excinfo:
        await app_config.delete("CORS_ALLOWED_ORIGINS", updated_by="admin")
    assert excinfo.value.status_code == 409
    assert "admits every site" in excinfo.value.detail
    assert get_settings().cors_allowed_origins == ["https://console.example"]


# --- switches spelled as words ------------------------------------------------


@pytest.mark.asyncio
async def test_a_switch_spelled_as_a_word_in_the_environment_reads_as_the_word_says(
    config_env, monkeypatch
) -> None:
    # Every reader of a switch compares it with "0", and the environment value
    # is imported into a row as written: "false" once turned these on, letting
    # webhooks reach the gateway's own network and leaving batches enabled.
    monkeypatch.setenv("BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS", "false")
    monkeypatch.setenv("BATCH_ENABLED", "Off")
    monkeypatch.setenv("ROUTING_AFFINITY_ENABLED", "no")
    monkeypatch.setenv("BATCH_YIELD_TO_INTERACTIVE", "yes")
    store = FakeAppConfigStore()

    await _boot(store)

    assert app_config.config_value("BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS") == "0"
    assert app_config.config_value("BATCH_ENABLED") == "0"
    assert app_config.config_value("ROUTING_AFFINITY_ENABLED", "1") == "0"
    assert app_config.config_value("BATCH_YIELD_TO_INTERACTIVE") == "1"
    cfg = batch_config()
    assert not cfg.webhook_allow_private
    assert not cfg.enabled
    assert cfg.yield_to_interactive
    # The Settings tab shows each switch as it is read.
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS"]["value"] is False
    assert entries["BATCH_ENABLED"]["value"] is False
    assert entries["BATCH_YIELD_TO_INTERACTIVE"]["value"] is True


@pytest.mark.asyncio
async def test_a_switch_stored_as_a_word_reads_as_the_word_says(config_env) -> None:
    # A row imported before switches were read this way keeps its word.
    store = FakeAppConfigStore(
        [
            row("BATCH_ENABLED", "false"),
            row("BATCH_SHARED_INTERACTIVE_LOAD", "0"),
            row("BATCH_YIELD_TO_INTERACTIVE", "1"),
            row("COOKIE_SECURE", "false"),
        ]
    )

    await _boot(store)

    assert app_config.config_value("BATCH_ENABLED") == "0"
    assert app_config.config_value("BATCH_SHARED_INTERACTIVE_LOAD") == "0"
    assert app_config.config_value("BATCH_YIELD_TO_INTERACTIVE") == "1"
    # A boolean that is not a switch is read with parse_bool, and kept as written.
    assert app_config.config_value("COOKIE_SECURE") == "false"


def test_an_extension_switch_spelled_as_a_word_reads_as_the_word_says(
    config_env, extension_registry, monkeypatch
) -> None:
    from serving.config import app_config_registry as registry

    registry.register_config_entries(
        [
            registry.ConfigEntry(
                "SAMPLE_FEATURE_ENABLED",
                "integrations",
                "Extension switch.",
                type="bool",
                default="1",
                flag=True,
            ),
            registry.ConfigEntry("SAMPLE_FEATURE_MODE", "integrations", "Extension text."),
        ]
    )
    monkeypatch.setenv("SAMPLE_FEATURE_ENABLED", "off")
    monkeypatch.setenv("SAMPLE_FEATURE_MODE", "off")

    assert app_config.config_value("SAMPLE_FEATURE_ENABLED") == "0"
    # A setting that is not a switch keeps the word as written.
    assert app_config.config_value("SAMPLE_FEATURE_MODE") == "off"


# --- environment names Settings matches case-insensitively -------------------


@pytest.mark.asyncio
async def test_a_lower_case_secret_in_the_environment_is_imported(config_env, monkeypatch) -> None:
    """Upgrade path: `api_key_secret=` in .env has always configured the gateway."""
    monkeypatch.setenv("api_key_secret", "lower-case-api-secret")
    monkeypatch.setenv("jwt_secret_key", "lower-case-jwt-secret")
    store = FakeAppConfigStore(api_keys_exist=True)

    await _boot(store)

    assert store.rows["API_KEY_SECRET"].value == "lower-case-api-secret"
    assert store.rows["API_KEY_SECRET"].source == "env_import"
    assert store.rows["JWT_SECRET_KEY"].value == "lower-case-jwt-secret"
    assert get_settings().jwt_secret_key == "lower-case-jwt-secret"


@pytest.mark.asyncio
async def test_the_exact_upper_case_name_wins(config_env, monkeypatch) -> None:
    monkeypatch.setenv("site_name", "lower")
    monkeypatch.setenv("smtp_host", "lower.example")
    monkeypatch.setenv("SMTP_HOST", "upper.example")
    store = FakeAppConfigStore()

    await _boot(store)

    assert store.rows["SMTP_HOST"].value == "upper.example"
    # SITE_NAME is read through config_value with its exact name, never folded.
    assert "SITE_NAME" not in store.rows


def test_describe_finds_a_lower_case_environment_value(config_env, monkeypatch) -> None:
    monkeypatch.setenv("smtp_password", "lower-case-smtp")
    get_settings.cache_clear()

    app_config.use_environment(database_enabled=True)

    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["SMTP_PASSWORD"]["source"] == "environment"
    assert entries["SMTP_PASSWORD"]["is_set"] is True
    assert "SMTP_PASSWORD" not in app_config.get_config_health().missing


@pytest.mark.asyncio
async def test_a_lower_case_environment_value_is_compared_for_environment_ignored(
    config_env, monkeypatch
) -> None:
    monkeypatch.setenv("smtp_host", "env.example")
    store = FakeAppConfigStore([row("SMTP_HOST", "db.example")])
    await _boot(store)

    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["SMTP_HOST"]["environment_ignored"] is True


@pytest.mark.asyncio
async def test_sms_delivery_settings_use_db_precedence_and_redact_credentials(
    config_env, monkeypatch, sample_delivery
):
    from serving.utils.sms import is_sms_enabled

    monkeypatch.setenv("SMS_AUTH_ENABLED", "true")
    store = FakeAppConfigStore(
        [
            row("SMS_AUTH_ENABLED", "false"),
            row("SMS_PROVIDER", "sample_sms"),
            row("SAMPLE_DELIVERY_ID", "synthetic-sms-id"),
            row("SAMPLE_DELIVERY_SECRET", "synthetic-sms-secret"),
            row("SAMPLE_DELIVERY_TOKEN", "synthetic-sms-session"),
            row("SAMPLE_SMS_APP_ID", "1400000000"),
            row("SAMPLE_SMS_SIGN_NAME", "Test sign"),
            row("SAMPLE_SMS_TEMPLATE_ID", "201"),
        ]
    )
    # Match a process boot: the delivery modules share the instance overlaid
    # by app_config; the test suite clears get_settings between test cases.
    from serving.utils import sms

    monkeypatch.setattr(sms, "settings", get_settings())
    await _boot(store)
    assert not is_sms_enabled()
    await app_config.update({"SMS_AUTH_ENABLED": True}, updated_by="admin")
    assert is_sms_enabled()
    description = str(app_config.describe())
    assert "synthetic-sms-secret" not in description
    assert "synthetic-sms-session" not in description
    await _restart(store)
    monkeypatch.setattr(sms, "settings", get_settings())
    assert is_sms_enabled()


# --- the erasure fence secret, once API_KEY_SECRET stands in for it ----------


@pytest.mark.asyncio
async def test_the_fence_secret_is_not_imported_once_api_key_secret_stands_in(
    config_env, monkeypatch, caplog
) -> None:
    """Stored, it would pin another fingerprint for good; left out, removing it undoes it."""
    store = FakeAppConfigStore()
    await _boot(store)  # generates API_KEY_SECRET, which the fence falls back to
    assert "ERASURE_FENCE_SECRET" not in store.rows

    # The operator sets a dedicated secret afterwards.
    monkeypatch.setenv("ERASURE_FENCE_SECRET", "dedicated")
    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        await _restart(store)

    assert "ERASURE_FENCE_SECRET" not in store.rows
    assert (
        "Not importing ERASURE_FENCE_SECRET from the environment: ERASURE_FENCE_SECRET cannot "
        "be set: the gateway already uses API_KEY_SECRET in its place" in caplog.text
    )
    assert "Remove the variable" in caplog.text
    entry = {entry["key"]: entry for entry in app_config.describe()["entries"]}[
        "ERASURE_FENCE_SECRET"
    ]
    assert entry["locked"] is True

    # Removed again, nothing of it is left behind.
    monkeypatch.delenv("ERASURE_FENCE_SECRET")
    await _restart(store)
    assert get_settings().erasure_fence_secret == ""
    assert "ERASURE_FENCE_SECRET" not in store.rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "environment",
    [
        # An upgrade: the environment always held both, and the fence uses its own.
        {"API_KEY_SECRET": "from-env-api", "ERASURE_FENCE_SECRET": "from-env-fence"},
        # A first start with a dedicated secret: API_KEY_SECRET is generated after.
        {"ERASURE_FENCE_SECRET": "from-env-fence"},
    ],
    ids=["upgrade", "first-start"],
)
async def test_a_fence_secret_the_database_does_not_settle_yet_is_imported(
    config_env, monkeypatch, environment
) -> None:
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    store = FakeAppConfigStore()

    await _boot(store)

    assert store.rows["ERASURE_FENCE_SECRET"].value == "from-env-fence"
    assert store.rows["ERASURE_FENCE_SECRET"].source == "env_import"
    assert store.rows["API_KEY_SECRET"].value
    # The variable can go: the stored value keeps the fence where it was.
    monkeypatch.delenv("ERASURE_FENCE_SECRET")
    await _restart(store)
    assert get_settings().erasure_fence_secret == "from-env-fence"


def test_the_fence_secret_is_not_locked_while_nothing_stands_in(config_env, monkeypatch) -> None:
    monkeypatch.setenv("USER_AUTH_ENABLED", "false")
    get_settings.cache_clear()
    app_config.use_environment(database_enabled=False)

    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}

    assert entries["ERASURE_FENCE_SECRET"]["locked"] is False
    assert entries["API_KEY_SECRET"]["locked"] is False
    monkeypatch.setenv("API_KEY_SECRET", "now-set")
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["ERASURE_FENCE_SECRET"]["locked"] is True
    assert entries["API_KEY_SECRET"]["locked"] is True


def test_the_fence_warning_no_longer_asks_for_a_dedicated_secret(monkeypatch, caplog) -> None:
    """The fence pins API_KEY_SECRET on the first start; setting one later fails startup."""
    from serving.config.settings import Settings
    from serving.storage import erasure_fence

    # Settings reads the process environment too, and CI's database job sets one.
    monkeypatch.delenv("ERASURE_FENCE_SECRET", raising=False)
    monkeypatch.setattr(
        "serving.config.settings.get_settings",
        lambda: Settings(api_key_secret="fallback-secret"),
    )
    with caplog.at_level("WARNING"):
        assert erasure_fence.resolve_fence_secret(None) == "fallback-secret"

    assert "set erasure_fence_secret" not in caplog.text.lower()
    assert "keep API_KEY_SECRET unchanged and ERASURE_FENCE_SECRET empty" in caplog.text


# --- a stored row wins over the environment, rules between settings included --


def _entry(key: str) -> dict:
    return {entry["key"]: entry for entry in app_config.describe()["entries"]}[key]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_key,environment_keys,channel",
    [
        ("SLACK_ALERTS_WEBHOOK_URL", ("WECOM_ALERTS_WEBHOOK_URL",), "slack"),
        ("SLACK_WEBHOOK_URL", ("WECOM_ALERTS_WEBHOOK_URL",), "slack"),
        ("WECOM_ALERTS_WEBHOOK_URL", ("SLACK_ALERTS_WEBHOOK_URL",), "wecom"),
        ("WECOM_ALERTS_WEBHOOK_URL", ("SLACK_WEBHOOK_URL",), "wecom"),
        (
            "WECOM_ALERTS_WEBHOOK_URL",
            ("SLACK_ALERTS_WEBHOOK_URL", "SLACK_WEBHOOK_URL"),
            "wecom",
        ),
    ],
    ids=[
        "canonical-slack-stored",
        "legacy-slack-stored",
        "wecom-stored-canonical-slack-env",
        "wecom-stored-legacy-slack-env",
        "wecom-stored-both-slack-env",
    ],
)
async def test_stored_alert_channel_wins_over_conflicting_environment_at_startup(
    config_env, monkeypatch, caplog, stored_key, environment_keys, channel
) -> None:
    from serving.observability.alerts import configured_sink

    urls = {
        "slack": "https://hooks.slack.test/services/stored/test/token",
        "wecom": "https://qyapi.weixin.test/cgi-bin/webhook/send?key=stored-token",
    }
    other_channel = "wecom" if channel == "slack" else "slack"
    for key in environment_keys:
        monkeypatch.setenv(key, urls[other_channel])
    get_settings.cache_clear()
    store = FakeAppConfigStore([row(stored_key, urls[channel], secret=True)])

    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        await _boot(store)
    app_config.require_valid_environment()

    settings = get_settings()
    assert settings.broken_rules() == {}
    assert settings.slack_alerts_webhook_url == (urls["slack"] if channel == "slack" else "")
    assert settings.wecom_alerts_webhook_url == (urls["wecom"] if channel == "wecom" else "")
    assert settings.slack_webhook_url == (
        urls["slack"] if stored_key == "SLACK_WEBHOOK_URL" else ""
    )
    sink = configured_sink()
    assert sink is not None
    assert sink.name == channel
    assert sink.webhook_url == urls[channel]
    stored = _entry(stored_key)
    assert (stored["source"], stored["is_set"], stored["invalid"]) == ("database", True, None)
    assert store.rows[stored_key].value == urls[channel]
    for key in environment_keys:
        # Importing the losing environment value would make the conflict
        # permanent in the database on the next restart.
        assert key not in store.rows
        assert key in app_config._STATE.environment_aside
        assert app_config.configured_value(key, "") == ""
        ignored = _entry(key)
        assert (ignored["source"], ignored["is_set"], ignored["invalid"]) == (
            "default",
            False,
            None,
        )
        assert f"Not importing {key} from the environment" in caplog.text


@pytest.mark.asyncio
async def test_an_environment_value_never_beats_a_stored_row_through_a_rule(
    config_env, monkeypatch, caplog
) -> None:
    """Compose's TRUST_PROXY_HEADERS=0 default was imported; the operator later edits .env."""
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "0")
    monkeypatch.setenv("TRUST_CLOUDFLARE_HEADERS", "0")
    store = FakeAppConfigStore()
    await _boot(store)
    assert store.rows["TRUST_PROXY_HEADERS"].value == "0"

    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.0/8")
    monkeypatch.setenv("TRUST_X_REAL_IP", "1")
    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        await _restart(store)
    app_config.require_valid_environment()

    # The stored value is in force, and so is everything that agrees with it.
    assert _in_force_trust() == (False, False, False)
    assert [str(network) for network in get_settings().trusted_proxies_parsed] == ["10.0.0.0/8"]
    # Stored, the dependent value would break the rule for good.
    assert "TRUST_X_REAL_IP" not in store.rows
    assert (
        "Not importing TRUST_X_REAL_IP from the environment: it breaks a rule with a value "
        "stored in the database (TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS)" in caplog.text
    )
    # The console says what is in force.
    proxy = _entry("TRUST_PROXY_HEADERS")
    assert (proxy["value"], proxy["source"], proxy["invalid"]) == (False, "database", None)
    assert proxy["environment_ignored"] is True
    real_ip = _entry("TRUST_X_REAL_IP")
    assert (real_ip["value"], real_ip["source"], real_ip["invalid"]) == (False, "default", None)
    assert real_ip["environment_ignored"] is False

    # Storing both turns them on together, as the console offers.
    await app_config.update(
        {"TRUST_PROXY_HEADERS": True, "TRUST_X_REAL_IP": True}, updated_by="admin"
    )
    assert _in_force_trust() == (True, False, True)


@pytest.mark.asyncio
async def test_an_environment_value_is_set_aside_rather_than_a_stored_row_refused(
    config_env, monkeypatch
) -> None:
    """Both sides stored before the fix: the stored ones decide, not the environment."""
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("TRUST_X_REAL_IP", "1")
    get_settings.cache_clear()
    store = FakeAppConfigStore([row("TRUST_PROXY_HEADERS", "0"), row("TRUST_X_REAL_IP", "1")])

    await _boot(store)
    app_config.require_valid_environment()

    assert _in_force_trust() == (False, False, False)
    proxy = _entry("TRUST_PROXY_HEADERS")
    assert (proxy["value"], proxy["source"], proxy["environment_ignored"]) == (
        False,
        "database",
        True,
    )
    # Two stored rows conflict: the later one is refused, and reported in force.
    real_ip = _entry("TRUST_X_REAL_IP")
    assert real_ip["invalid"] == "TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS"
    assert (real_ip["value"], real_ip["source"]) == (False, "default")
    assert real_ip["environment_ignored"] is False
    assert real_ip["updated_by"] == "admin@example.com"  # the refused row is still there


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored,environment,in_force,ignored",
    [
        # The stored dependent needs a prerequisite only the environment could
        # give, and it says no: the row cannot apply on its own. The
        # environment's value is what applies, and is imported.
        (
            [row("TRUST_X_REAL_IP", "1")],
            {"TRUST_PROXY_HEADERS": "0"},
            (False, False, False),
            False,
        ),
        # The stored prerequisite wins over the environment's.
        (
            [row("TRUST_PROXY_HEADERS", "1"), row("TRUST_X_REAL_IP", "1")],
            {"TRUST_PROXY_HEADERS": "0"},
            (True, False, True),
            True,
        ),
        # And a stored dependent applies on a prerequisite from the environment.
        (
            [row("TRUST_X_REAL_IP", "1")],
            {"TRUST_PROXY_HEADERS": "1"},
            (True, False, True),
            False,
        ),
    ],
    ids=["dependent-alone", "prerequisite-stored", "prerequisite-from-environment"],
)
async def test_a_stored_dependent_against_the_environments_prerequisite(
    config_env, monkeypatch, stored, environment, in_force, ignored
) -> None:
    """The reverse direction: the stored row is the side that needs the other."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    store = FakeAppConfigStore(stored)

    await _boot(store)
    app_config.require_valid_environment()

    assert _in_force_trust() == in_force
    real_ip = _entry("TRUST_X_REAL_IP")
    if in_force[2]:
        assert (real_ip["value"], real_ip["source"], real_ip["invalid"]) == (
            True,
            "database",
            None,
        )
    else:
        assert real_ip["invalid"] == "TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS"
        assert (real_ip["value"], real_ip["source"]) == (False, "default")
    proxy = _entry("TRUST_PROXY_HEADERS")
    assert (proxy["value"], proxy["source"]) == (in_force[0], "database")
    assert proxy["environment_ignored"] is ignored


@pytest.mark.asyncio
async def test_a_refused_row_reports_the_value_in_force(config_env, monkeypatch) -> None:
    monkeypatch.setenv("SMTP_PORT", "465")
    get_settings.cache_clear()
    store = FakeAppConfigStore([row("SMTP_PORT", "not-a-port"), row("JWT_ALGORITHM", "HS265")])

    await _boot(store)

    port = _entry("SMTP_PORT")
    assert (port["value"], port["source"], port["environment_ignored"]) == (
        465,
        "environment",
        False,
    )
    assert "integer" in port["invalid"]
    algorithm = _entry("JWT_ALGORITHM")
    assert (algorithm["value"], algorithm["source"]) == ("HS256", "default")
    assert algorithm["invalid"] == "must be one of HS256, HS384, HS512"


# --- phone authentication health ----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_sms_settings_are_missing_only_while_phone_sign_in_is_on(
    config_env, sample_delivery, enabled
) -> None:
    store = FakeAppConfigStore(
        [row("SMS_PROVIDER", "sample_sms"), row("SMS_AUTH_ENABLED", "true" if enabled else "false")]
    )

    await _boot(store)

    missing = set(app_config.get_config_health().missing)
    needed = {
        "SAMPLE_DELIVERY_ID",
        "SAMPLE_DELIVERY_SECRET",
        "SAMPLE_SMS_APP_ID",
        "SAMPLE_SMS_SIGN_NAME",
        "SAMPLE_SMS_TEMPLATE_ID",
    }
    if enabled:
        assert needed <= missing
    else:
        assert not needed & missing
    # SMS_REGION has a default, so it is set either way.
    assert "SAMPLE_SMS_REGION" not in missing
    assert "SAMPLE_DELIVERY_TOKEN" not in missing


# --- distribution extension boundaries ---------------------------------------


@pytest.mark.asyncio
async def test_unloaded_distribution_rows_list_as_custom_and_keep_their_secrecy(
    config_env, extension_registry
) -> None:
    store = FakeAppConfigStore(
        [
            row("EMAIL_PROVIDER", "unloaded_email"),
            row("SMS_PROVIDER", "unloaded_sms"),
            row("SMS_SIGN_NAME", "former-sign"),
            row("VENDOR_DELIVERY_TOKEN", "former-token", secret=True),
        ]
    )
    await _boot(store)

    described = app_config.describe()
    entries = {entry["key"]: entry for entry in described["entries"]}
    assert entries["EMAIL_PROVIDER"]["value"] == "smtp"
    assert entries["SMS_PROVIDER"]["value"] == "none"
    assert entries["EMAIL_PROVIDER"]["invalid"] == "must be one of smtp, cloudflare"
    assert entries["SMS_SIGN_NAME"]["origin"] == "custom"
    assert entries["SMS_SIGN_NAME"]["value"] == "former-sign"
    assert entries["VENDOR_DELIVERY_TOKEN"]["origin"] == "custom"
    assert entries["VENDOR_DELIVERY_TOKEN"]["secret"] is True
    assert "former-token" not in str(described)
    assert app_config.config_value("SMS_SIGN_NAME") == "former-sign"


@pytest.mark.asyncio
async def test_registered_extension_reclaims_legacy_rows_and_refreshes(
    config_env, extension_registry, monkeypatch
) -> None:
    from serving.config import app_config_registry as registry

    registry.register_config_entries(
        [
            registry.ConfigEntry(
                "SMS_REGION",
                "phone",
                "Extension region.",
                default="region-a",
                choices=("region-a", "region-b"),
            ),
            registry.ConfigEntry(
                "TENCENT_CLOUD_SECRET_KEY", "integrations", "Extension secret.", secret=True
            ),
        ]
    )
    monkeypatch.setenv("SMS_REGION", "region-a")
    store = FakeAppConfigStore(
        [row("SMS_REGION", "region-b"), row("TENCENT_CLOUD_SECRET_KEY", "retained-secret")]
    )
    await _boot(store)
    assert app_config.config_value("SMS_REGION") == "region-b"
    assert app_config.config_value("TENCENT_CLOUD_SECRET_KEY") == "retained-secret"
    assert store.rows["TENCENT_CLOUD_SECRET_KEY"].secret
    assert "retained-secret" not in str(app_config.describe())
    await app_config.update({"SMS_REGION": "region-a"}, updated_by="admin")
    assert app_config.config_value("SMS_REGION") == "region-a"
    assert "SMS_REGION" not in app_config.get_config_health().pending_restart
    with pytest.raises(app_config.ConfigUpdateError, match="must be one of"):
        await app_config.update({"SMS_REGION": "invalid-region"}, updated_by="admin")


def test_extension_defaults_and_invalid_environment_are_safe_before_load(
    config_env, extension_registry, monkeypatch
) -> None:
    from serving.config import app_config_registry as registry

    registry.register_config_entries(
        [
            registry.ConfigEntry(
                "SAMPLE_TEMPLATE", "email", "Template ID.", type="int", minimum=1, default="10"
            ),
        ]
    )
    assert app_config.config_value("SAMPLE_TEMPLATE") == "10"
    monkeypatch.setenv("SAMPLE_TEMPLATE", "not-an-integer")
    assert app_config.config_value("SAMPLE_TEMPLATE") == "10"
    app_config.use_environment(database_enabled=False)
    with pytest.raises(app_config.ConfigBootstrapError, match="SAMPLE_TEMPLATE"):
        app_config.require_valid_environment()


@pytest.mark.asyncio
async def test_extension_database_value_overrides_invalid_environment(
    config_env, extension_registry, monkeypatch
) -> None:
    from serving.config import app_config_registry as registry

    registry.register_config_entries(
        [
            registry.ConfigEntry("SAMPLE_TEMPLATE", "email", "Template ID.", type="int", minimum=1),
        ]
    )
    monkeypatch.setenv("SAMPLE_TEMPLATE", "not-an-integer")
    store = FakeAppConfigStore([row("SAMPLE_TEMPLATE", "42")])
    await _boot(store)
    app_config.require_valid_environment()
    assert app_config.config_value("SAMPLE_TEMPLATE") == "42"
    with pytest.raises(app_config.ConfigUpdateError, match="must be an integer"):
        await app_config.delete("SAMPLE_TEMPLATE", updated_by="admin")
    assert store.rows["SAMPLE_TEMPLATE"].value == "42"


@pytest.mark.asyncio
async def test_invalid_extension_env_is_not_imported(
    config_env, extension_registry, monkeypatch
) -> None:
    from serving.config import app_config_registry as registry

    registry.register_config_entries(
        [
            registry.ConfigEntry("SAMPLE_TEMPLATE", "email", "Template ID.", type="int", minimum=1),
        ]
    )
    monkeypatch.setenv("SAMPLE_TEMPLATE", "0")
    store = FakeAppConfigStore()
    await _boot(store)
    assert "SAMPLE_TEMPLATE" not in store.rows
    assert app_config.config_value("SAMPLE_TEMPLATE") is None
    with pytest.raises(app_config.ConfigBootstrapError, match="SAMPLE_TEMPLATE"):
        app_config.require_valid_environment()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("secret", "command"),
    [
        (False, "python -m serving.config.manage set SAMPLE_TEMPLATE VALUE"),
        (
            True,
            "read -rs VALUE; printf '%s' \"$VALUE\" | python -m serving.config.manage set "
            "SAMPLE_TEMPLATE --value-file -",
        ),
    ],
    ids=["ordinary", "secret"],
)
async def test_the_remedy_for_an_invalid_variable_keeps_a_secret_off_the_command_line(
    config_env, extension_registry, monkeypatch, secret, command
) -> None:
    from serving.config import app_config_registry as registry

    registry.register_config_entries(
        [
            registry.ConfigEntry(
                "SAMPLE_TEMPLATE", "email", "Template ID.", type="int", minimum=1, secret=secret
            ),
        ]
    )
    monkeypatch.setenv("SAMPLE_TEMPLATE", "0")
    await _boot(FakeAppConfigStore())

    with pytest.raises(app_config.ConfigBootstrapError) as excinfo:
        app_config.require_valid_environment()

    assert f"store a valid value with `{command}`" in str(excinfo.value)


@pytest.mark.parametrize(
    "key,value", [("EMAIL_PROVIDER", "tencent_ses"), ("SMS_PROVIDER", "tencent")]
)
def test_unloaded_provider_environment_is_rejected(
    config_env, extension_registry, monkeypatch, key, value
) -> None:
    monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    app_config.use_environment(database_enabled=False)
    with pytest.raises(app_config.ConfigBootstrapError, match=key):
        app_config.require_valid_environment()


@pytest.mark.parametrize("slack_key", ["SLACK_ALERTS_WEBHOOK_URL", "SLACK_WEBHOOK_URL"])
def test_startup_refuses_two_alert_channels(config_env, monkeypatch, slack_key) -> None:
    monkeypatch.setenv(slack_key, "https://hooks.slack.test/x")
    monkeypatch.setenv(
        "WECOM_ALERTS_WEBHOOK_URL",
        "https://qyapi.weixin.test/cgi-bin/webhook/send?key=abc",
    )
    get_settings.cache_clear()
    app_config.use_environment(database_enabled=False)

    with pytest.raises(app_config.ConfigBootstrapError, match="mutually exclusive"):
        app_config.require_valid_environment()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,stored,fallback",
    [("EMAIL_PROVIDER", "tencent_ses", "smtp"), ("SMS_PROVIDER", "tencent", "none")],
)
async def test_unloaded_stored_provider_refuses_startup_even_with_valid_env(
    config_env, extension_registry, monkeypatch, key, stored, fallback
) -> None:
    monkeypatch.setenv(key, fallback)
    get_settings.cache_clear()
    store = FakeAppConfigStore([row(key, stored)])
    await _boot(store)
    with pytest.raises(app_config.ConfigBootstrapError, match="Stored delivery provider selection"):
        app_config.require_valid_environment()
    assert store.rows[key].value == stored


@pytest.mark.asyncio
async def test_registered_provider_selection_starts_with_db_override(
    config_env, sample_delivery, monkeypatch
) -> None:
    monkeypatch.setenv("EMAIL_PROVIDER", "unavailable")
    get_settings.cache_clear()
    store = FakeAppConfigStore(
        [row("EMAIL_PROVIDER", "sample_email"), row("SMS_PROVIDER", "sample_sms")]
    )
    await _boot(store)
    app_config.require_valid_environment()
    assert get_settings().email_provider == "sample_email"
    assert get_settings().sms_provider == "sample_sms"
