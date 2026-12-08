"""A deployment declaration belongs to an endpoint, not a model or protocol."""

from __future__ import annotations

import pytest
import yaml

from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.servers.registry import register_from_models_yaml


def _model() -> dict:
    return {
        "id": "engine-model",
        "name": "Engine model",
        "provider": "deepseek",
        "route": [
            {
                "kind": "openai_compat",
                "base_url": "http://10.0.0.5:8000/v1",
                "deployment_type": "self_hosted",
                "provider_type": "concurrency",
                "concurrency_pool": "shared-engine",
            },
            {"kind": "deepseek", "base_url": "https://api.example.com/v1"},
        ],
    }


def _load_adapters(tmp_path, model: dict, **kwargs) -> list:
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({"models": [model]}))
    router = FixedRouter()
    register_from_models_yaml(router, path, **kwargs)
    return [adapter for adapter, _ in router.routes[model["id"]].adapters]


def _load(tmp_path, model: dict, **kwargs) -> list:
    return [adapter.config for adapter in _load_adapters(tmp_path, model, **kwargs)]


def test_deployment_is_route_only_and_keeps_resource_type_and_endpoint_identity(tmp_path):
    model = _model()
    owned, vendor = _load(tmp_path, model)
    assert owned.deployment_type == "self_hosted"
    assert owned.provider_type == "concurrency"
    assert owned.concurrency_pool == "shared-engine"
    assert vendor.deployment_type == "provider_api"

    del model["route"][0]["deployment_type"]
    inferred, _ = _load(tmp_path, model)
    assert inferred.deployment_type == "provider_api"
    assert inferred.endpoint_id == owned.endpoint_id
    assert inferred.provider == owned.provider
    assert inferred.base_url == owned.base_url

    model["route"][0]["base_url"] = "http://localhost:8000/v1"
    local_inferred, _ = _load(tmp_path, model)
    assert local_inferred.deployment_type == "self_hosted"


def test_localhost_provider_override_loads(tmp_path):
    model = _model()
    model["route"][0].update(base_url="http://localhost:8000/v1", deployment_type="provider_api")
    local_proxy, _ = _load(tmp_path, model)
    assert local_proxy.deployment_type == "provider_api"
    assert local_proxy.deployment_type_inferred is False


@pytest.mark.asyncio
async def test_omitted_lan_catalog_route_keeps_remote_media_ssrf_protection(tmp_path):
    model = _model()
    del model["route"][0]["deployment_type"]
    inferred_adapter, _ = _load_adapters(tmp_path, model)
    assert inferred_adapter.config.deployment_type == "provider_api"
    assert inferred_adapter.config.deployment_type_inferred is True
    assert await inferred_adapter._engine_reads_our_network() is True

    model["route"][0]["deployment_type"] = "provider_api"
    explicit_adapter, _ = _load_adapters(tmp_path, model)
    assert explicit_adapter.config.deployment_type == "provider_api"
    assert explicit_adapter.config.deployment_type_inferred is False
    assert await explicit_adapter._engine_reads_our_network() is False


def test_remote_nimbus_route_without_deployment_type_still_fails_nimbus_validation(tmp_path):
    from routing.nimbus import NimbusRouter, NimbusRoutingError
    from routing.strategies.nimbus import CloudTtft, NimbusParams

    model = {
        "id": "nimbus-model",
        "name": "Nimbus model",
        "provider": "vllm",
        "route": [
            {
                "kind": "openai_compat",
                "base_url": "https://engine.example.com/v1",
                "admission": "nimbus",
            },
            {
                "kind": "openrouter",
                "base_url": "https://openrouter.ai/api/v1",
            },
        ],
    }
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump({"models": [model]}))
    fixed = FixedRouter()
    register_from_models_yaml(fixed, path)
    nimbus = NimbusRouter(
        params=NimbusParams(cloud_ttft=CloudTtft(fixed_ms=100, per_input_token_ms=0.01))
    )
    with pytest.raises(NimbusRoutingError, match="set deployment_type: self_hosted"):
        nimbus.attach_route_table(fixed, model_scope={"nimbus-model"})


@pytest.mark.parametrize("shorthand", [False, True])
def test_model_level_declaration_is_rejected_even_without_credentials(tmp_path, shorthand):
    model = _model()
    model["deployment_type"] = "self_hosted"
    if shorthand:
        del model["route"]
        model.update(base_url="http://10.0.0.5:8000/v1", api_key="${UNSET_ENGINE_KEY}")
    else:
        model["route"][0]["api_key"] = "${UNSET_ENGINE_KEY}"
    with pytest.raises(ValueError, match=r"deployment_type.*must be declared on a route"):
        _load(tmp_path, model, continue_on_missing_env=True)


@pytest.mark.parametrize(
    "value", [None, True, 1, "auto", "local", "SELF_HOSTED", " self_hosted ", [], {}]
)
def test_invalid_route_declaration_is_rejected_before_optional_credential_skip(tmp_path, value):
    model = _model()
    model["route"][0].update(deployment_type=value, optional=True, api_key="${UNSET_ENGINE_KEY}")
    with pytest.raises(ValueError, match=r"deployment_type must be one of.*route 1"):
        _load(tmp_path, model, continue_on_missing_env=True)


@pytest.mark.parametrize("value", [None, True, 1, "local", "SELF_HOSTED", [], {}])
def test_direct_model_config_also_rejects_invalid_deployment(value):
    with pytest.raises(ValueError, match="deployment_type must be one of"):
        ModelConfig(
            id="engine-model",
            name="Engine model",
            provider="openai_compat",
            base_url="http://10.0.0.5:8000/v1",
            deployment_type=value,
        )
