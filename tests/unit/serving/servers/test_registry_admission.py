"""Nimbus admission and the lease socket belong to a single self-hosted engine."""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

import pytest

from routing.routers import FixedRouter
from serving.servers.registry import RegistryConfigError, check_models_document
from tests.fixtures.model_catalog import register_models_file

if TYPE_CHECKING:
    from pathlib import Path


_LEASE_ROUTE = {
    "kind": "sglang",
    "admission": "nimbus",
    "deployment_type": "self_hosted",
    "admission_lease_socket": "/run/nimbus/leases.sock",
}
_ADMISSION = "        admission: nimbus\n        admission_lease_socket: /run/nimbus/leases.sock\n"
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
        deployment_type: self_hosted
        admission: nimbus
        admission_lease_socket: /run/nimbus/leases.sock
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
    ).replace(_ADMISSION, "")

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
    local = _LEASE_ROUTE.copy()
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


# The leased engine must explicitly support structured output.

_MODEL_FORMATS = "    supports_structured_output: true\n    route:"
_FORMATS_BESIDE_ADMISSION = _ADMISSION + "        admission_json_formats: true\n"


def _with_formats(*, model: bool = True, declared: str = _FORMATS_BESIDE_ADMISSION) -> str:
    body = _LOCAL_PLUS_REMOTE.replace(_ADMISSION, declared)
    return body.replace("    route:", _MODEL_FORMATS) if model else body


def test_json_formats_are_declared_for_the_admission_route_only(tmp_path, monkeypatch):
    local, remote = _load(tmp_path, monkeypatch, _with_formats())

    assert (local.admission_json_formats, local.supports_structured_output) == (True, True)
    assert (remote.admission_json_formats, remote.supports_structured_output) == (False, True)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        # An ordinary route cannot declare a Nimbus-specific capability.
        (
            _with_formats(declared="        admission_json_formats: true\n"),
            "only on a route that declares admission",
        ),
        # A null admission value also describes an ordinary route.
        (
            _with_formats(
                declared="        admission: null\n        admission_json_formats: true\n"
            ),
            "only on a route that declares admission",
        ),
        # A quoted "false" would read as on.
        (
            _with_formats(declared=_ADMISSION + "        admission_json_formats: 'false'\n"),
            "must be a boolean",
        ),
        # The model must advertise structured output before a route can support it.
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


@pytest.mark.parametrize("kind", ["sglang", "openai_compat"])
def test_lease_socket_only_reaches_its_engine(tmp_path, monkeypatch, kind):
    body = _LOCAL_PLUS_REMOTE.replace("kind: sglang", f"kind: {kind}")
    local, cloud = _load(tmp_path, monkeypatch, body)
    assert (local.admission, local.admission_lease_socket) == ("nimbus", "/run/nimbus/leases.sock")
    assert cloud.admission is None
    assert cloud.admission_lease_socket is None


def test_legacy_nimbus_route_without_socket_is_rejected(tmp_path, monkeypatch):
    body = _LOCAL_PLUS_REMOTE.replace(
        "        admission_lease_socket: /run/nimbus/leases.sock\n", ""
    )
    with pytest.raises(RegistryConfigError, match="admission_lease_socket"):
        _load(tmp_path, monkeypatch, body)


def test_ordinary_route_cannot_use_a_lease_socket():
    route = _LEASE_ROUTE.copy()
    del route["admission"]
    with pytest.raises(RegistryConfigError, match="admission_lease_socket"):
        check_models_document({"models": [{"id": "m", "route": [route]}]})


@pytest.mark.parametrize(
    "change",
    [
        {"admission_lease_socket": bad}
        for bad in (
            None,
            False,
            123,
            "",
            " ",
            "relative.sock",
            "http://localhost",
            "/tmp/unix://leases.sock",
            "/a\0b",
            "/tmp/lease\n.sock",
            "/tmp/",
            "/tmp/.",
            "/tmp/..",
        )
    ]
    + [
        {"admission": None},
        {"deployment_type": "provider_api"},
        {"kind": "vllm"},
        {"kind": "anthropic"},
    ],
)
def test_invalid_lease_socket_refused_before_registration(change):
    route = {**_LEASE_ROUTE, **change}
    with pytest.raises(RegistryConfigError, match="admission_lease_socket"):
        check_models_document({"models": [{"id": "m", "route": [route]}]})


@pytest.mark.parametrize("type_field", ["type", "model_type"])
def test_nimbus_requires_a_chat_model(type_field):
    model = {"id": "m", type_field: "embedding", "route": [_LEASE_ROUTE.copy()]}
    with pytest.raises(RegistryConfigError, match="chat"):
        check_models_document({"models": [model]})


def test_lease_socket_cannot_be_inherited_from_model():
    model = {"id": "m", "provider": "sglang", "admission_lease_socket": "/run/nimbus/leases.sock"}
    with pytest.raises(
        RegistryConfigError, match="admission_lease_socket must be declared on a route"
    ):
        check_models_document({"models": [model]})
