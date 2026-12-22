"""A small calibrated profile for Nimbus manager and administration tests."""

from llm_nimbus import SLO, Profile, Provider, StepModel

NIMBUS_PROFILE_JSON = Profile(
    name="org/model",
    workload="chat",
    step=StepModel(1, 0.0001, 0, 1, 0.01, 0),
    slo=SLO(1000, 0, 0, 100),
    provider=Provider(100, 0, 25, 0, 0),
    context_tokens=4096,
    kv_capacity_tokens=65536,
).to_json()


def nimbus_backup_setting(
    model_id: str = "chat", *, weight: float = 1.0, instance_id: str | None = None
) -> dict[str, str]:
    """A runtime Nimbus setting for an external or managed SGLang engine."""
    import json

    from serving.config.nimbus_routes import SETTING_KEY

    from serving.nimbus_manager.contract import lease_path

    engine = {
        "route_id": "nimbus-0123456789abcdef",
        "instance_id": instance_id,
        "base_url": "http://127.0.0.1:30000/v1",
        "admission_lease_socket": lease_path(instance_id) if instance_id else "/tmp/external.sock",
        "provider_model_id": "org/model",
        "api_key_id": None,
        "weight": weight,
        "disabled": False,
    }
    model = {
        "active": True,
        "remote_strategy": "fixed",
        "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0},
        "cloud_max_input_tokens": 4096,
        "engines": [engine],
    }
    return {"key": SETTING_KEY, "value": json.dumps({model_id: model}), "value_type": "json"}
