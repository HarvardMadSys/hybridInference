"""Application documents: where Admin lists them, the environment, the reasons and the audit log."""

from __future__ import annotations

import json

import pytest

from serving.config import app_config
from serving.config.app_config_registry import static_entries
from serving.config.distribution import DistributionConfigError, get_active_distribution_config
from serving.config.documents import DOCUMENT_KEYS, WITHHELD_COOKIE, get
from serving.config.settings import get_settings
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


# --- documents from the environment -------------------------------------------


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


# --- a stored catalog with an outdated model entry stays editable in Admin -----

LEGACY_NIMBUS_CATALOG = json.dumps(
    {
        "models": [
            {"id": "kept-chat", "provider": "vllm", "base_url": "http://localhost:9/v1"},
            {
                "id": "glm-5.3-flash-l4",
                "provider": "sglang",
                "router": "nimbus",
                "router_params": {"cloud_ttft": {"fixed_ms": 800, "per_input_token_ms": 0.04}},
                "route": [
                    {
                        "kind": "sglang",
                        "base_url": "http://127.0.0.1:30000/v1",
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
)


async def test_a_stored_catalog_with_an_invalid_model_entry_stays_visible_for_repair(caplog):
    """Valid models stay in force and Admin receives the full catalog to remove the bad entry."""
    from serving.config import nimbus_catalog

    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        store = await load([row("MODEL_CATALOG", LEGACY_NIMBUS_CATALOG)])

    assert [m["id"] for m in get("models")["models"]] == ["kept-chat", "glm-5.3-flash-l4"]
    assert nimbus_catalog.socket_models() == {}
    entry = _described("MODEL_CATALOG")
    assert entry["source"] == "database"
    assert entry["value"] == LEGACY_NIMBUS_CATALOG
    assert entry["invalid"] == (
        'admission: "nimbus" requires an absolute Unix socket path in '
        "admission_lease_socket (model 'glm-5.3-flash-l4', route 1)"
    )
    assert "Stored MODEL_CATALOG has invalid model entries" in caplog.text

    # Saving without fixing or removing the broken model is still refused.
    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.update({"MODEL_CATALOG": LEGACY_NIMBUS_CATALOG}, updated_by="admin")
    assert refused.value.status_code == 400
    assert "glm-5.3-flash-l4" in refused.value.detail

    # Removing the broken model saves cleanly and clears the invalid notice.
    repaired = json.dumps({"models": [json.loads(LEGACY_NIMBUS_CATALOG)["models"][0]]})
    [change] = await app_config.update({"MODEL_CATALOG": repaired}, updated_by="admin")
    assert change.audit_details() == {"key": "MODEL_CATALOG", "changed": True}
    assert store.rows["MODEL_CATALOG"].value == repaired
    after = _described("MODEL_CATALOG")
    assert (after["invalid"], after["value"]) == (None, repaired)


async def test_an_invalid_stored_catalog_does_not_block_a_restore_that_keeps_it():
    """The catalog row stays when a backup omits it, and when it withholds the value."""
    store = await load([row("MODEL_CATALOG", LEGACY_NIMBUS_CATALOG), row("SITE_NAME", "Before")])
    own_backup = [
        {"key": "MODEL_CATALOG", "value": None, "source": "admin", "secret": True},
        {"key": "SITE_NAME", "value": "From its own backup", "source": "admin"},
    ]
    without_catalog = [{"key": "SITE_NAME", "value": "After", "source": "admin"}]
    for backup in (own_backup, without_catalog):
        summary = await app_config.restore_rows(backup, updated_by="restore")
        assert summary.changed == ("SITE_NAME",)
        assert store.rows["SITE_NAME"].value == backup[-1]["value"]
        assert store.rows["MODEL_CATALOG"].value == LEGACY_NIMBUS_CATALOG

    # A backup that carries the invalid catalog itself is still refused.
    with pytest.raises(app_config.ConfigUpdateError, match=r"glm-5\.3-flash-l4"):
        await app_config.restore_rows(
            [{"key": "MODEL_CATALOG", "value": LEGACY_NIMBUS_CATALOG, "source": "admin"}],
            updated_by="restore",
        )


@pytest.mark.parametrize(("keep", "reason"), [(0, "cloud route"), (1, "admission")])
async def test_nimbus_requires_both_pools_on_save_and_restore(keep, reason):
    document = json.loads(LEGACY_NIMBUS_CATALOG)
    model = document["models"][1]
    model["route"][0]["admission_lease_socket"] = "/tmp/test.sock"
    model["route"] = [model["route"][keep]]
    raw = json.dumps(document)
    store = await load([row("MODEL_CATALOG", VALID_CATALOG)])
    with pytest.raises(app_config.ConfigUpdateError, match=reason):
        await app_config.update({"MODEL_CATALOG": raw}, updated_by="admin")
    with pytest.raises(app_config.ConfigUpdateError, match=reason):
        await app_config.restore_rows(
            [{"key": "MODEL_CATALOG", "value": raw, "source": "admin"}], updated_by="restore"
        )
    assert store.rows["MODEL_CATALOG"].value == VALID_CATALOG
    await load([row("MODEL_CATALOG", raw)])
    assert reason in _described("MODEL_CATALOG")["invalid"]


async def test_implicit_router_validates_against_the_proposed_policy():
    store = await load()
    model = {"id": "implicit", "provider": "vllm", "router_params": {"local_fraction": 2}}
    raw = json.dumps({"models": [model]})
    with pytest.raises(app_config.ConfigUpdateError, match="local_fraction"):
        await app_config.update({"MODEL_CATALOG": raw}, updated_by="admin")
    assert "MODEL_CATALOG" not in store.rows
    with pytest.raises(app_config.ConfigUpdateError, match="local_fraction"):
        await app_config.restore_rows(
            [{"key": "MODEL_CATALOG", "value": raw, "source": "admin"}], updated_by="restore"
        )
    model["router_params"] = {"latency_slo_sec": 2.5}
    valid = json.dumps({"models": [model]})
    await app_config.update(
        {"MODEL_CATALOG": valid, "ROUTING_POLICY": '{"default_router":"routewise"}'},
        updated_by="admin",
    )
    assert _described("MODEL_CATALOG")["invalid"] is None
    with pytest.raises(app_config.ConfigUpdateError, match="latency_slo_sec"):
        await app_config.update({"ROUTING_POLICY": "{}"}, updated_by="admin")
    await app_config.update({"ROUTING_POLICY": "{}", "ENABLE_ROUTEWISE": True}, updated_by="admin")
    assert _described("MODEL_CATALOG")["invalid"] is None


async def test_invalid_implicit_params_are_not_imported(monkeypatch):
    raw = '{"models":[{"id":"bad","provider":"vllm","router_params":{"local_fraction":2}}]}'
    monkeypatch.setenv("MODEL_CATALOG", raw)
    store = await load(bootstrap=True)
    assert "MODEL_CATALOG" not in store.rows
    assert "local_fraction" in _described("MODEL_CATALOG")["invalid"]


async def test_duplicate_json_keys_cannot_smuggle_inline_credentials_or_cookies():
    shadowed_key = (
        '{"models": [{"id": "one", "provider": "vllm", '
        f'"api_key": "{INLINE}", "api_key": "${{ONE_KEY}}"'
        "}]}"
    )
    await load([row("MODEL_CATALOG", shadowed_key)])
    entry = _described("MODEL_CATALOG")
    assert entry["source"] == "default"
    assert entry["value"] is None
    assert (
        entry["invalid"] == "/models/0/api_key must reference a separate secret setting as ${NAME}"
    )
    assert INLINE not in json.dumps(app_config.describe(), default=str)

    shadowed_cookie = (
        '{"models": [{"id": "one", "provider": "vllm"}], '
        f'"session_cookies": {{"chat": "{COOKIE}", "chat": "${{CHAT_COOKIE}}"}}}}'
    )
    await load([row("MODEL_CATALOG", shadowed_cookie)])
    cookie_entry = _described("MODEL_CATALOG")
    assert COOKIE not in cookie_entry["value"]
    with pytest.raises(app_config.ConfigUpdateError):
        await app_config.update({"MODEL_CATALOG": shadowed_cookie}, updated_by="admin")


# --- prices a request can be charged at ---------------------------------------


def _priced(model_id: str, pricing, **fields) -> dict:
    return {"id": model_id, "provider": "vllm", "pricing": pricing, **fields}


@pytest.mark.parametrize(
    ("pricing", "field", "on_route"),
    [
        ({"prompt": "$1", "completion": "2"}, "pricing.prompt", False),
        ({"prompt": "1", "completion": "1,5"}, "pricing.completion", False),
        ({"prompt": None, "completion": "2"}, "pricing.prompt", False),
        ({"prompt": -1, "completion": 2}, "pricing.prompt", False),
        ({"prompt": "nan", "completion": "2"}, "pricing.prompt", False),
        ({"prompt": True, "completion": "2"}, "pricing.prompt", False),
        (
            {"prompt": "1", "completion": "2", "input_cache_reads": "free"},
            "input_cache_reads",
            False,
        ),
        ("free", "pricing must be an object, not a string", False),
        (None, "pricing must be an object, not null", False),
        ({"prompt": "$1", "completion": "2"}, "pricing.prompt", True),
        (None, "pricing must be an object, not null", True),
    ],
)
async def test_a_price_no_request_can_be_charged_at_is_not_saved(pricing, field, on_route):
    """Such a model serves its requests uncharged, so no write stores one."""
    store = await load()
    route = {"kind": "vllm", "base_url": "http://localhost:9/v1", "pricing": pricing}
    model = {"id": "one", "provider": "vllm", "route": [route]}
    text = json.dumps({"models": [model if on_route else _priced("one", pricing)]})

    with pytest.raises(app_config.ConfigUpdateError) as refused:
        await app_config.update({"MODEL_CATALOG": text}, updated_by="admin")

    assert refused.value.status_code == 400
    assert field in refused.value.detail
    assert "model 'one'" in refused.value.detail
    assert "$1" not in refused.value.detail
    assert "MODEL_CATALOG" not in store.rows


async def test_usable_prices_are_saved():
    store = await load()
    models = [
        _priced("numbers", {"prompt": 0, "completion": 1.5}),
        _priced("strings", {"prompt": "0.1", "completion": "2", "request": "0"}),
        _priced("no-cache-price", {"prompt": "1", "completion": "2", "input_cache_reads": None}),
        _priced("empty", {"prompt": "1", "completion": "2", "input_cache_writes": ""}),
        {"id": "unpriced", "provider": "vllm"},
    ]
    text = json.dumps({"models": models})

    await app_config.update({"MODEL_CATALOG": text}, updated_by="admin")

    assert store.rows["MODEL_CATALOG"].value == text


async def test_a_bad_price_already_stored_blocks_only_changes_to_its_own_model(caplog):
    bad = _priced("bad", {"prompt": "$1", "completion": "2"})
    stored = json.dumps({"models": [_priced("good", {"prompt": "1"}), bad]})
    with caplog.at_level("WARNING", logger="serving.config.app_config"):
        store = await load([row("MODEL_CATALOG", stored)])
    assert "Stored MODEL_CATALOG has unusable prices (pricing.prompt" in caplog.text
    assert [model["id"] for model in get("models")["models"]] == ["good", "bad"]

    other = json.dumps({"models": [bad, _priced("good", {"prompt": "3"})]})
    await app_config.update({"MODEL_CATALOG": other}, updated_by="admin")
    assert store.rows["MODEL_CATALOG"].value == other

    renamed = json.dumps({"models": [{**bad, "name": "Renamed"}]})
    with pytest.raises(app_config.ConfigUpdateError, match="pricing"):
        await app_config.update({"MODEL_CATALOG": renamed}, updated_by="admin")
