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
