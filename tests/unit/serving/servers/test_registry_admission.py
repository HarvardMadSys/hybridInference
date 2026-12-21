"""Registry tests for the route-level ``admission`` declaration.

The field says "a Nimbus router in admission-only mode answers at this address,
in the engine's place", which is a fact about one address. A model with such a
route always has cloud routes beside it, served by the same adapter class, so the
declaration must stay on the route that made it: inherited by a cloud route, it
would have that provider's 409s read as declines.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

import pytest

from routing.routers import FixedRouter
from serving.servers.registry import RegistryConfigError, check_models_document
from tests.fixtures.model_catalog import register_models_file

if TYPE_CHECKING:
    from pathlib import Path


_LOCAL_PLUS_REMOTE = """
models:
  - id: ds-test
    name: ds-test
    provider: deepseek
    base_url: https://api.deepseek.com
    route:
      - kind: sglang
        weight: 1.0
        base_url: http://local-gpu:8000/v1
        api_keys:
          - ${LOCAL_API_KEY}
        admission: nimbus
      - kind: deepseek
        weight: 1.0
        base_url: https://api.deepseek.com
        api_keys:
          - ${DEEPSEEK_API_KEY}
"""


def _load(tmp_path: Path, monkeypatch, body: str) -> list:
    monkeypatch.setenv("LOCAL_API_KEY", "local-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "remote-key")
    path = tmp_path / "models.yaml"
    path.write_text(textwrap.dedent(body))
    router = FixedRouter()
    register_models_file(router, path)
    return [adapter.config for adapter, _weight in router.routes["ds-test"].adapters]


def test_a_model_cannot_declare_it_for_all_its_routes(tmp_path, monkeypatch):
    body = _LOCAL_PLUS_REMOTE.replace(
        "    base_url: https://api.deepseek.com\n    route:",
        "    base_url: https://api.deepseek.com\n    admission: nimbus\n    route:",
    ).replace("        admission: nimbus\n", "")

    with pytest.raises(RegistryConfigError, match="admission"):
        _load(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("value", ["true", "Nimbus", "greedy", "1"])
def test_a_value_other_than_nimbus_is_refused(tmp_path, monkeypatch, value):
    body = _LOCAL_PLUS_REMOTE.replace("admission: nimbus", f"admission: {value}")

    with pytest.raises(RegistryConfigError, match="admission"):
        _load(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("provider_type", ["quota", "concurrency"])
def test_nimbus_resource_routes_need_a_routewise_cloud_pool(provider_type):
    params = {"cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0}}
    local = {"kind": "sglang", "admission": "nimbus"}
    cloud = {"kind": "openai_compat", "provider_type": provider_type}
    model = {"id": "m", "router": "nimbus", "router_params": params, "route": [local, cloud]}
    catalog = {"models": [model]}
    with pytest.raises(
        RegistryConfigError, match=rf"{provider_type}.*router_params.routewise.*route 2"
    ):
        check_models_document(catalog)

    params["routewise"] = {}
    assert check_models_document(catalog) == [model]
    local["provider_type"] = provider_type
    with pytest.raises(
        RegistryConfigError, match=rf"Nimbus admission routes cannot use.*{provider_type}.*route 1"
    ):
        check_models_document(catalog)


# ``admission_json_formats``: what the process at an admission route passes on.

_MODEL_FORMATS = "    supports_structured_output: true\n    route:"
_FORMATS_BESIDE_ADMISSION = "        admission: nimbus\n        admission_json_formats: true\n"


def _with_formats(*, model: bool = True, declared: str = _FORMATS_BESIDE_ADMISSION) -> str:
    body = _LOCAL_PLUS_REMOTE.replace("        admission: nimbus\n", declared)
    return body.replace("    route:", _MODEL_FORMATS) if model else body


def test_json_formats_are_declared_for_the_admission_route_only(tmp_path, monkeypatch):
    local, remote = _load(tmp_path, monkeypatch, _with_formats())

    assert (local.admission_json_formats, local.supports_structured_output) == (True, True)
    assert (remote.admission_json_formats, remote.supports_structured_output) == (False, True)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        # On a route the engine answers itself, there is no process to pass it on.
        (
            _with_formats(declared="        admission_json_formats: true\n"),
            "only on a route that declares admission",
        ),
        # Nor on one whose admission names no process.
        (
            _with_formats(
                declared="        admission: null\n        admission_json_formats: true\n"
            ),
            "only on a route that declares admission",
        ),
        # A quoted "false" would read as on.
        (
            _with_formats(
                declared="        admission: nimbus\n        admission_json_formats: 'false'\n"
            ),
            "must be a boolean",
        ),
        # Without it the adapter sends the route no format to pass on.
        (_with_formats(model=False), "supports_structured_output"),
        # A model's value would reach its cloud routes.
        (
            _LOCAL_PLUS_REMOTE.replace(
                "    route:", "    admission_json_formats: true\n" + _MODEL_FORMATS
            ),
            "must be declared on a route",
        ),
    ],
)
def test_json_formats_that_could_not_mean_what_they_say_are_refused(
    tmp_path, monkeypatch, body, reason
):
    with pytest.raises(RegistryConfigError, match=reason):
        _load(tmp_path, monkeypatch, body)
