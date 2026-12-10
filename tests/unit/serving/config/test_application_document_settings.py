"""Application documents: where Admin lists them, the environment, the reasons and the audit log."""

from __future__ import annotations

import json

import pytest

from serving.config import app_config
from serving.config.app_config_registry import static_entries
from serving.config.distribution import DistributionConfigError, get_active_distribution_config
from serving.config.documents import DOCUMENT_KEYS, WITHHELD_COOKIE, get
from serving.config.settings import get_settings
from serving.schemas_config import ConfigEntryItem
from tests.fixtures.app_config_store import FakeAppConfigStore, row

INLINE = "inline-provider-credential"
INVALID_CATALOG = json.dumps({"models": [{"id": "one", "api_key": INLINE}]})
VALID_CATALOG = json.dumps({"models": [{"id": "one", "provider": "vllm", "api_key": "${ONE_KEY}"}]})
COOKIE = "sid=inline-browser-session"
#: Saved before cookies counted as credentials: a deployment's extension reads
#: ``session_cookies`` from the catalog.
COOKIE_CATALOG = json.dumps(
    {
        "models": [{"id": "one", "provider": "vllm", "api_key": "${ONE_KEY}"}],
        "session_cookies": {"chat": COOKIE, "kept": "${KEPT_COOKIE}"},
    }
)
REFERENCED_CATALOG = COOKIE_CATALOG.replace(COOKIE, "${CHAT_COOKIE}")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """No registered setting set, application documents included."""
    for entry in static_entries():
        monkeypatch.delenv(entry.key, raising=False)
    get_settings.cache_clear()


async def load(rows=(), *, bootstrap=False):
    store = FakeAppConfigStore(list(rows))
    await app_config.load(store, bootstrap=bootstrap)
    app_config.attach(store)
    return store


# --- where Admin lists them ---------------------------------------------------


async def test_the_model_catalog_has_a_category_of_its_own_and_still_asks_for_a_password():
    """Admin → Models edits the catalog; Admin → Settings the other documents, as Application."""
    await load()
    described = app_config.describe(offered_only=True)
    entries = {entry["key"]: entry for entry in described["entries"]}
    labels = {category["id"]: category["label"] for category in described["categories"]}

    assert labels["models"] == "Model catalog"
    assert labels["application"] == "Application"
    assert [key for key, entry in entries.items() if entry["category"] == "models"] == [
        "MODEL_CATALOG"
    ]
    assert {key: entries[key]["category"] for key in DOCUMENT_KEYS.values()} == {
        "MODEL_CATALOG": "models",
        "ROUTING_POLICY": "application",
        "ALERT_RULES": "application",
        "SITE_CONFIGURATION": "application",
        "SITE_BRANDING": "application",
        "SSO_PROVIDERS": "application",
    }
    # Where requests go and who may sign in: saving any document asks for the password.
    for key in DOCUMENT_KEYS.values():
        assert entries[key]["security_relevant"] is True, key


async def test_the_console_learns_which_settings_are_documents_to_edit_as_fields():
    """Only the JSON objects: not a secret JSON list, not a PEM, not an ordinary setting."""
    await load()
    entries = app_config.describe()["entries"]

    documents = sorted(entry["key"] for entry in entries if entry["document"])
    assert documents == sorted(DOCUMENT_KEYS.values())
    by_key = {entry["key"]: entry for entry in entries}
    for key in ("ALERT_HISTORY_READ_CREDENTIALS", "IDENTITY_JWT_RETIRING_PUBLIC_KEYS", "SITE_NAME"):
        assert by_key[key]["document"] is False, key
    # The API keeps the field, so a console can rely on it.
    assert ConfigEntryItem.model_validate(by_key["MODEL_CATALOG"]).document is True


# --- the reason Admin gives ---------------------------------------------------


async def test_admin_names_why_a_document_is_refused_but_never_its_value():
    await load([row("ROUTING_POLICY", json.dumps({"timeout": -1}))])
    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.update({"MODEL_CATALOG": INVALID_CATALOG}, updated_by="admin")
    assert refused.value.detail == (
        "MODEL_CATALOG: /models/0/api_key must reference a separate secret setting as ${NAME}."
    )
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["ROUTING_POLICY"]["invalid"] == "/timeout value must be non-negative"


async def test_a_reason_never_repeats_a_reference_the_validator_expanded(monkeypatch):
    monkeypatch.setenv("PRIVATE_ENDPOINT", "private-endpoint-credential")
    await load()
    policy = {"local_deployment": [{"endpoint": "${PRIVATE_ENDPOINT}", "models": ["m"]}]}
    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.update({"ROUTING_POLICY": json.dumps(policy)}, updated_by="admin")
    assert "/local_deployment/0/endpoint endpoint must start with http://" in refused.value.detail
    assert "private-endpoint-credential" not in refused.value.detail


async def test_a_stored_policy_naming_no_strategy_is_reported_instead_of_served():
    """Saved before the check existed, it failed every startup; now the default policy applies."""
    await load([row("ROUTING_POLICY", json.dumps({"default_router": "fixd"}))])

    assert get("routing") == {}
    entries = {entry["key"]: entry for entry in app_config.describe()["entries"]}
    assert entries["ROUTING_POLICY"]["invalid"].startswith(
        "/default_router names no routing strategy"
    )


# --- documents from the environment -------------------------------------------


async def test_an_invalid_environment_document_is_neither_imported_nor_served(monkeypatch, caplog):
    monkeypatch.setenv("MODEL_CATALOG", INVALID_CATALOG)
    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        store = await load(bootstrap=True)
    assert "MODEL_CATALOG" not in store.rows
    assert "Not importing invalid MODEL_CATALOG from the environment" in caplog.text
    assert INLINE not in caplog.text
    # It counts as unset: never served, inline credential and all.
    assert app_config.config_value("MODEL_CATALOG") is None
    assert get("models") == {}


async def test_a_valid_environment_document_is_still_imported(monkeypatch):
    monkeypatch.setenv("MODEL_CATALOG", VALID_CATALOG)
    store = await load(bootstrap=True)
    assert store.rows["MODEL_CATALOG"].value == VALID_CATALOG
    assert get("models")["models"][0]["api_key"] == "${ONE_KEY}"


async def test_startup_refuses_an_invalid_environment_document_nothing_replaces(monkeypatch):
    monkeypatch.setenv("MODEL_CATALOG", INVALID_CATALOG)
    await load()
    with pytest.raises(app_config.ConfigBootstrapError) as refused:
        app_config.require_valid_environment()
    assert "MODEL_CATALOG: /models/0/api_key must reference" in str(refused.value)
    assert INLINE not in str(refused.value)


async def test_a_valid_stored_document_wins_over_an_invalid_environment_one(monkeypatch, caplog):
    monkeypatch.setenv("MODEL_CATALOG", INVALID_CATALOG)
    await load([row("MODEL_CATALOG", VALID_CATALOG)])
    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        app_config.require_valid_environment()
    assert "Ignoring invalid MODEL_CATALOG from the environment" in caplog.text
    assert INLINE not in caplog.text
    assert get("models")["models"][0]["api_key"] == "${ONE_KEY}"


async def test_a_reset_cannot_put_an_invalid_environment_document_back_in_force(monkeypatch):
    monkeypatch.setenv("MODEL_CATALOG", INVALID_CATALOG)
    store = await load([row("MODEL_CATALOG", VALID_CATALOG)])
    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.delete("MODEL_CATALOG", updated_by="admin")
    assert refused.value.status_code == 409
    assert "its environment value is not valid" in refused.value.detail
    assert INLINE not in refused.value.detail
    assert store.rows["MODEL_CATALOG"].value == VALID_CATALOG


def test_an_invalid_environment_site_document_closes_the_site_before_anything_loads(
    monkeypatch,
):
    # Counting it as unset would drop the restriction it was meant to carry.
    monkeypatch.setenv(
        "SITE_CONFIGURATION",
        json.dumps(
            {"schema_version": 1, "distribution": {"id": "x"}, "features": {"public-signup": False}}
        ),
    )
    with pytest.raises(DistributionConfigError):
        get_active_distribution_config()


# --- the audit log -------------------------------------------------------------


async def test_the_audit_log_withholds_a_refused_document_an_update_replaces():
    await load([row("MODEL_CATALOG", INVALID_CATALOG)])
    [change] = await app_config.update({"MODEL_CATALOG": VALID_CATALOG}, updated_by="admin")
    assert change.audit_details() == {"key": "MODEL_CATALOG", "changed": True}


async def test_the_audit_log_withholds_a_refused_document_a_reset_removes():
    await load([row("MODEL_CATALOG", INVALID_CATALOG)])
    change = await app_config.delete("MODEL_CATALOG", updated_by="admin")
    assert change.audit_details() == {"key": "MODEL_CATALOG", "changed": True}


async def test_the_audit_log_still_records_a_valid_document():
    await load([row("MODEL_CATALOG", VALID_CATALOG)])
    replacement = json.dumps({"models": []})
    [change] = await app_config.update({"MODEL_CATALOG": replacement}, updated_by="admin")
    assert change.audit_details() == {
        "key": "MODEL_CATALOG",
        "old_value": VALID_CATALOG,
        "new_value": replacement,
    }


# --- restoring a backup -------------------------------------------------------


async def test_a_restore_keeps_the_documents_and_credentials_a_backup_predates():
    store = await load(
        [
            row("MODEL_CATALOG", VALID_CATALOG),
            row("CATALOG_SECRET_0123456789ABCDEF0123", "lifted-credential", secret=True),
            row("ROUTING_POLICY", "", source="reset"),
            row("SITE_NAME", "Before"),
        ]
    )
    # Taken before the upgrade: it names no document and no lifted credential.
    summary = await app_config.restore_rows(
        [{"key": "SITE_NAME", "value": "After", "source": "admin"}], updated_by="restore"
    )
    assert store.rows["MODEL_CATALOG"].value == VALID_CATALOG
    assert store.rows["CATALOG_SECRET_0123456789ABCDEF0123"].value == "lifted-credential"
    assert store.rows["ROUTING_POLICY"].source == "reset"
    assert store.rows["SITE_NAME"].value == "After"
    assert summary.changed == ("SITE_NAME",)


async def test_a_restore_still_replaces_a_document_the_backup_names():
    store = await load([row("MODEL_CATALOG", VALID_CATALOG)])
    replacement = json.dumps({"models": []})
    await app_config.restore_rows(
        [{"key": "MODEL_CATALOG", "value": replacement, "source": "admin"}], updated_by="restore"
    )
    assert store.rows["MODEL_CATALOG"].value == replacement


# --- a cookie a document holds inline --------------------------------------------


def _described(key: str) -> dict:
    return next(entry for entry in app_config.describe()["entries"] if entry["key"] == key)


async def test_a_stored_catalog_holding_a_cookie_inline_keeps_serving_unseen(caplog):
    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        await load([row("MODEL_CATALOG", COOKIE_CATALOG)])

    # In force as it is stored, the cookie included, for whatever reads it.
    assert app_config.validation_problem("MODEL_CATALOG") is None
    assert get("models")["session_cookies"]["chat"] == COOKIE
    # Never on the Settings tab, which shows where it is.
    entry = _described("MODEL_CATALOG")
    assert entry["invalid"] is None
    assert entry["source"] == "database"
    assert json.loads(entry["value"])["session_cookies"] == {
        "chat": WITHHELD_COOKIE,
        "kept": "${KEPT_COOKIE}",
    }
    assert COOKIE not in json.dumps(app_config.describe(), default=str)
    # Nor in the log, which names the place.
    assert "Stored MODEL_CATALOG holds a cookie inline at /session_cookies/chat" in caplog.text
    assert COOKIE not in caplog.text


async def test_no_write_stores_a_cookie_inline():
    store = await load([row("MODEL_CATALOG", COOKIE_CATALOG)])
    shown = _described("MODEL_CATALOG")["value"]
    for text in (COOKIE_CATALOG, shown):
        with pytest.raises(app_config.ConfigUpdateError) as refused:
            await app_config.update({"MODEL_CATALOG": text}, updated_by="admin")
        assert refused.value.status_code == 400
        assert refused.value.detail == (
            "MODEL_CATALOG: /session_cookies/chat must reference a separate secret setting "
            "as ${NAME}."
        )
    assert store.rows["MODEL_CATALOG"].value == COOKIE_CATALOG

    await app_config.update(
        {"MODEL_CATALOG": REFERENCED_CATALOG, "CHAT_COOKIE": COOKIE}, updated_by="admin"
    )
    assert store.rows["MODEL_CATALOG"].value == REFERENCED_CATALOG
    # The setting the cookie moved to is secret by its name.
    assert _described("CHAT_COOKIE")["secret"] is True
    assert COOKIE not in json.dumps(app_config.describe(), default=str)


async def test_backups_and_the_audit_log_withhold_a_cookie_held_inline():
    store = await load([row("MODEL_CATALOG", COOKIE_CATALOG)])

    exported = await app_config.export_rows()
    [catalog] = [item for item in exported if item["key"] == "MODEL_CATALOG"]
    assert (catalog["value"], catalog["secret"], catalog["is_set"]) == (None, True, True)
    assert COOKIE not in json.dumps(exported)
    # Restoring that backup keeps the catalog stored here.
    await app_config.restore_rows(exported, updated_by="restore")
    assert store.rows["MODEL_CATALOG"].value == COOKIE_CATALOG

    [change] = await app_config.update({"MODEL_CATALOG": VALID_CATALOG}, updated_by="admin")
    assert change.audit_details() == {"key": "MODEL_CATALOG", "changed": True}


async def test_the_audit_log_withholds_a_cookie_held_inline_that_a_reset_removes():
    await load([row("MODEL_CATALOG", COOKIE_CATALOG)])
    change = await app_config.delete("MODEL_CATALOG", updated_by="admin")
    assert change.audit_details() == {"key": "MODEL_CATALOG", "changed": True}


async def test_a_restore_does_not_store_a_cookie_inline():
    store = await load([row("MODEL_CATALOG", VALID_CATALOG)])
    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.restore_rows(
            [{"key": "MODEL_CATALOG", "value": COOKIE_CATALOG, "source": "admin"}],
            updated_by="restore",
        )
    assert refused.value.detail == (
        "MODEL_CATALOG: /session_cookies/chat must reference a separate secret setting as ${NAME}."
    )
    assert store.rows["MODEL_CATALOG"].value == VALID_CATALOG


async def test_an_environment_catalog_holding_a_cookie_inline_applies_without_being_imported(
    monkeypatch, caplog
):
    monkeypatch.setenv("MODEL_CATALOG", COOKIE_CATALOG)
    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        store = await load(bootstrap=True)
    app_config.require_valid_environment()

    assert "MODEL_CATALOG" not in store.rows
    assert (
        "Not importing MODEL_CATALOG from the environment: /session_cookies/chat must "
        "reference a separate secret setting as ${NAME}"
    ) in caplog.text
    assert COOKIE not in caplog.text
    assert get("models")["session_cookies"]["chat"] == COOKIE
    entry = _described("MODEL_CATALOG")
    assert entry["source"] == "environment"
    assert COOKIE not in entry["value"]


async def test_restoring_an_edited_full_backup_shows_the_document_again():
    """A backup marks the catalog secret to withhold its cookie, not because it is one.

    Edited to reference the cookie, it is restored as any document: on the
    Settings tab and in ordinary backups. A row's secret flag is one-way, so
    the backup's mark carried over would have hidden the catalog for good.
    """
    store = await load([row("MODEL_CATALOG", COOKIE_CATALOG)])
    full = await app_config.export_rows(include_secret_values=True)
    [catalog] = [item for item in full if item["key"] == "MODEL_CATALOG"]
    assert (catalog["secret"], catalog["value"]) == (True, COOKIE_CATALOG)

    catalog["value"] = REFERENCED_CATALOG
    moved = {"key": "CHAT_COOKIE", "value": COOKIE, "secret": True, "source": "admin"}
    await app_config.restore_rows([*full, moved], updated_by="restore")

    assert store.rows["MODEL_CATALOG"].value == REFERENCED_CATALOG
    assert store.rows["MODEL_CATALOG"].secret is False
    entry = _described("MODEL_CATALOG")
    assert (entry["secret"], entry["value"]) == (False, REFERENCED_CATALOG)
    exported = await app_config.export_rows()
    [after] = [item for item in exported if item["key"] == "MODEL_CATALOG"]
    assert (after["secret"], after["value"]) == (False, REFERENCED_CATALOG)
    assert COOKIE not in json.dumps(exported)


# --- the site configuration keeps the rule it had --------------------------------

#: Its ``site`` section keeps a cookie policy under a key the schema ignores,
#: named like a cookie: no credential, in the one document that holds none.
COOKIE_POLICY_SITE = json.dumps(
    {
        "schema_version": 1,
        "distribution": {"id": "example-site", "display_name": "Example"},
        "site": {"public_base_url": "https://example.test", "cookies": "essential-only"},
        "features": {"public_signup": False},
    }
)


async def test_a_stored_site_configuration_with_a_key_named_like_a_cookie_still_applies(caplog):
    """Stored before cookies counted as credentials, it is served, shown and saved as before.

    Refused, the site would have the neutral identity and closed signup.
    """
    with caplog.at_level("WARNING"):
        store = await load([row("SITE_CONFIGURATION", COOKIE_POLICY_SITE)])

    assert app_config.validation_problem("SITE_CONFIGURATION") is None
    config = get_active_distribution_config()
    assert (config.distribution.id, config.features.public_signup) == ("example-site", False)
    entry = _described("SITE_CONFIGURATION")
    assert (entry["source"], entry["invalid"], entry["value"]) == (
        "database",
        None,
        COOKIE_POLICY_SITE,
    )
    assert "Ignoring stored SITE_CONFIGURATION" not in caplog.text
    assert "public site configuration is not valid" not in caplog.text

    changed = COOKIE_POLICY_SITE.replace('"Example"', '"Changed"')
    await app_config.update({"SITE_CONFIGURATION": changed}, updated_by="admin")
    assert store.rows["SITE_CONFIGURATION"].value == changed
    exported = await app_config.export_rows()
    [site] = [item for item in exported if item["key"] == "SITE_CONFIGURATION"]
    assert (site["secret"], site["value"]) == (False, changed)


async def test_an_environment_site_configuration_with_a_key_named_like_a_cookie_is_imported(
    monkeypatch,
):
    """Refused, it would stop the gateway from starting, with nothing stored in its place."""
    monkeypatch.setenv("SITE_CONFIGURATION", COOKIE_POLICY_SITE)
    store = await load(bootstrap=True)
    app_config.require_valid_environment()

    assert store.rows["SITE_CONFIGURATION"].value == COOKIE_POLICY_SITE
    assert get_active_distribution_config().distribution.id == "example-site"
