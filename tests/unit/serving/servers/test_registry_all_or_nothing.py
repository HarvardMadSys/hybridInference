"""Registration of a model catalog is all or nothing.

Registration that stopped at a bad entry left everything before it registered:
on the router, in the embedding table, and in the provider-key registry, which
then handed runtime keys to adapters nothing served. Every entry is checked and
every adapter built before any of that is written now.
"""

from __future__ import annotations

import pytest

from routing.routers import FixedRouter
from serving.adapters import dynamic_keys
from serving.servers import registry
from serving.servers.registry import RegistryConfigError, register_from_models_document


def _model(model_id: str, **route_fields) -> dict:
    return {
        "id": model_id,
        "name": model_id,
        "provider": "openai_compat",
        "route": [
            {
                "kind": "openai_compat",
                "weight": 1.0,
                "base_url": f"https://{model_id}.example/v1",
                **route_fields,
            }
        ],
    }


def _catalog(middle: dict) -> dict:
    return {"models": [_model("valid-before"), middle, _model("valid-after")]}


def test_an_adapter_that_will_not_build_registers_nothing_and_names_its_model(monkeypatch):
    build = registry._make_adapter

    def make_adapter(kind, cfg):
        if cfg["id"] == "broken-middle":
            raise RuntimeError("factory failed")
        return build(kind, cfg)

    monkeypatch.setattr(registry, "_make_adapter", make_adapter)
    router = FixedRouter()

    with pytest.raises(RegistryConfigError, match="model 'broken-middle' could not be registered"):
        register_from_models_document(router, _catalog(_model("broken-middle")), {})

    assert router.routes == {}
    assert dynamic_keys.get_known_providers() == set()


@pytest.mark.parametrize("mapping", [{"high": "high"}, None])
def test_invalid_strict_model_isolated_before_boot_publication(mapping):
    bad = _model("bad", **({"reasoning_effort_map": mapping} if mapping else {}))
    bad.update(strict_reasoning=True, default_reasoning_effort="max")
    router = FixedRouter()
    with pytest.raises(RegistryConfigError, match="reasoning"):
        register_from_models_document(router, _catalog(bad))
    assert not router.routes
    register_from_models_document(router, _catalog(bad), skip_invalid_entries=True)
    assert set(router.routes) == {"valid-before", "valid-after"}


def test_catalog_rejects_impossible_explicit_strict_default():
    bad = _model("bad", reasoning_effort_map={"high": "high"})
    bad.update(strict_reasoning=True, default_reasoning_effort="max")
    with pytest.raises(RegistryConfigError, match="default_reasoning_effort"):
        registry.check_model_entry(bad)
    bad["route"].append(dict(bad["route"][0], weight=0, reasoning_effort_map={"max": "xhigh"}))
    registry.check_model_entry(bad)
