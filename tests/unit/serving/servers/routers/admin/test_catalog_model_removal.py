"""Removing a model from the stored catalog, and other processes following that."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from routing.routers import FixedRouter
from serving.config import app_config
from serving.config.documents import encode, without_model
from serving.config.model_visibility import ModelVisibilityResolver
from serving.servers.registry import register_from_models_document
from serving.servers.routers.admin.provider_routes import (
    BASELINE_ENTRIES_ATTR,
    retire_models_removed_from_catalog,
)
from tests.fixtures.app_config_store import FakeAppConfigStore, row


def _model(model_id: str, *, alias: str | None = None) -> dict:
    entry = {
        "id": model_id,
        "provider": "vllm",
        "base_url": "http://localhost:9/v1",
    }
    if alias is not None:
        entry["aliases"] = [alias]
    return entry


def _register(*models: dict) -> FixedRouter:
    router = FixedRouter()
    register_from_models_document(router, {"models": list(models)})
    return router


def _namespace(router: FixedRouter) -> SimpleNamespace:
    return SimpleNamespace(
        router=router,
        model_router_registry=None,
        model_router_transition_locks={},
        managed_routers=[],
    )


async def _load(text: str) -> FakeAppConfigStore:
    store = FakeAppConfigStore([row("MODEL_CATALOG", text)])
    await app_config.load(store, bootstrap=False)
    app_config.attach(store)
    return store


def test_without_model_keeps_every_other_model_and_every_other_key():
    document = {
        "auto": {"enabled": False},
        "x-local": {"kind": "vllm"},
        "models": [_model("gone", alias="gone-alias"), _model("keep-me"), "not-an-entry"],
    }

    updated, removed = without_model(document, "gone")

    assert removed is True
    assert updated["models"] == [_model("keep-me"), "not-an-entry"]
    assert updated["auto"] == {"enabled": False}
    assert updated["x-local"] == {"kind": "vllm"}
    assert document["models"][0]["id"] == "gone"


def test_without_model_leaves_a_catalog_that_does_not_list_the_model():
    document = {"models": [_model("keep-me")]}

    updated, removed = without_model(document, "gone")

    assert removed is False
    assert updated is document


@pytest.mark.unit
async def test_retirement_drops_a_config_model_the_catalog_no_longer_lists():
    router = _register(
        _model("gone", alias="gone-alias"),
        _model("keep-me"),
        _model("runtime-one"),
    )
    setattr(router.routes["runtime-one"], BASELINE_ENTRIES_ATTR, [])
    await _load(encode({"models": [_model("keep-me")], "auto": {"enabled": False}}))

    await retire_models_removed_from_catalog(_namespace(router))

    assert "gone" not in router.routes
    assert "gone-alias" not in router.routes
    assert "keep-me" in router.routes
    assert "runtime-one" in router.routes


@pytest.mark.unit
async def test_an_empty_catalog_retires_config_models_and_keeps_runtime_models():
    router = _register(_model("gone", alias="gone-alias"), _model("runtime-one"))
    setattr(router.routes["runtime-one"], BASELINE_ENTRIES_ATTR, [])
    await _load(encode({"models": None}))

    await retire_models_removed_from_catalog(_namespace(router))

    assert "gone" not in router.routes
    assert "gone-alias" not in router.routes
    assert "runtime-one" in router.routes


@pytest.mark.unit
async def test_retirement_does_nothing_until_configuration_is_loaded():
    router = _register(_model("keep-me"))

    await retire_models_removed_from_catalog(_namespace(router))

    assert "keep-me" in router.routes


@pytest.mark.unit
async def test_an_invalid_catalog_does_not_retire_config_models():
    router = _register(_model("keep-me", alias="keep-alias"))
    await _load("not-json")
    assert app_config.validation_problem("MODEL_CATALOG")

    await retire_models_removed_from_catalog(_namespace(router))

    assert "keep-me" in router.routes
    assert "keep-alias" in router.routes


class _Store:
    """The visibility overrides and settings of the operational store."""

    def __init__(self, overrides: dict[str, str], settings: dict[str, str] | None = None):
        self.overrides = dict(overrides)
        self.settings = dict(settings or {})

    async def get_model_visibility_override(self, model_id):
        role = self.overrides.get(model_id)
        return None if role is None else {"model_id": model_id, "required_role": role}

    async def delete_model_visibility_override(self, model_id):
        return self.overrides.pop(model_id, None) is not None

    async def get_setting(self, key):
        return self.settings.get(key)


def _with_store(router: FixedRouter, store) -> SimpleNamespace:
    services = _namespace(router)
    services.operational_store = store
    services.model_visibility_resolver = ModelVisibilityResolver(store)
    return services


@pytest.mark.unit
async def test_retirement_deletes_an_override_that_opened_the_model_to_more_accounts():
    """It would open the next model of that id, a catalog entry put back or a model
    created in Admin, to the same accounts."""
    router = _register({**_model("gone"), "required_role": "admin"}, _model("keep-me"))
    store = _Store({"gone": "free", "keep-me": "pro"})
    services = _with_store(router, store)
    # Cached while the model was served.
    assert (
        await services.model_visibility_resolver.get_effective_required_role("gone", "admin")
        == "free"
    )
    await _load(encode({"models": [_model("keep-me")]}))

    await retire_models_removed_from_catalog(services)

    assert "gone" not in router.routes
    assert store.overrides == {"keep-me": "pro"}
    assert (
        await services.model_visibility_resolver.get_effective_required_role("gone", "admin")
        == "admin"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("catalog_role", "override"),
    [("free", "pro"), ("pro", "pro"), ("pro", "no-such-role")],
    ids=["narrower", "same", "unknown-reads-as-admin"],
)
async def test_retirement_keeps_an_override_that_did_not_widen_the_model(catalog_role, override):
    """Another process serves the model until its next refresh: deleting an override that
    narrowed it would open it there meanwhile."""
    router = _register({**_model("gone"), "required_role": catalog_role})
    store = _Store({"gone": override})
    await _load(encode({"models": []}))

    await retire_models_removed_from_catalog(_with_store(router, store))

    assert "gone" not in router.routes
    assert store.overrides == {"gone": override}


@pytest.mark.unit
async def test_retirement_keeps_the_override_of_a_model_created_in_admin_under_the_id():
    router = _register({**_model("gone"), "required_role": "admin"})
    store = _Store({"gone": "free"}, {"model_required_role:gone": "free"})
    await _load(encode({"models": []}))

    await retire_models_removed_from_catalog(_with_store(router, store))

    assert "gone" not in router.routes
    assert store.overrides == {"gone": "free"}


@pytest.mark.unit
async def test_retirement_survives_a_store_that_cannot_be_read(caplog):
    class Broken(_Store):
        async def get_model_visibility_override(self, model_id):
            raise RuntimeError("database unavailable")

    router = _register({**_model("gone"), "required_role": "admin"}, _model("also-gone"))
    await _load(encode({"models": []}))

    await retire_models_removed_from_catalog(_with_store(router, Broken({})))

    assert "gone" not in router.routes
    assert "also-gone" not in router.routes
    assert "Failed to delete the visibility override" in caplog.text
