"""Registry checks for ``route_metadata.lab_machine``, which makes a route a lab route.

Routing already treats any truthy value as a batch-only lab route, so a typo can
never make one interactive; the catalog check makes the typo visible before the
catalog is saved. An embedding model's routes serve ``/v1/embeddings`` directly,
past the router that keeps lab routes to batch work, so they may not be lab
routes at all.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING, Any

import pytest

from routing.routers import FixedRouter
from serving.servers.registry import (
    RegistryConfigError,
    check_model_entry,
)
from tests.fixtures.model_catalog import register_models_file

if TYPE_CHECKING:
    from pathlib import Path


def _model(route_metadata: Any = None, *, model_level: Any = None, **fields: Any) -> dict:
    route: dict[str, Any] = {"kind": "sglang", "base_url": "http://localhost:19301/v1"}
    if route_metadata is not None:
        route["route_metadata"] = route_metadata
    model: dict[str, Any] = {"id": "m", "provider": "deepseek", "route": [route], **fields}
    if model_level is not None:
        model["route_metadata"] = model_level
    return model


@pytest.mark.parametrize("machine", ["lab-a", "a", "0-box", "x" * 32])
def test_a_valid_machine_id_is_accepted(machine: str) -> None:
    check_model_entry(_model({"lab_machine": machine}))
    check_model_entry(_model(model_level={"lab_machine": machine}))


@pytest.mark.parametrize("machine", ["Lab-A", "lab_a", "-lab", "x" * 33, "", None, True, 7, ["a"]])
def test_an_invalid_machine_id_is_refused_without_showing_it(machine: Any) -> None:
    with pytest.raises(RegistryConfigError) as refused:
        check_model_entry(_model({"lab_machine": machine}))
    message = str(refused.value)
    assert "route_metadata.lab_machine" in message
    assert "route 1" in message
    if isinstance(machine, str) and machine:
        assert machine not in message

    with pytest.raises(RegistryConfigError):
        check_model_entry(_model(model_level={"lab_machine": machine}))


@pytest.mark.parametrize("type_field", ["type", "model_type"])
def test_an_embedding_model_may_not_have_a_lab_route(type_field: str) -> None:
    with pytest.raises(RegistryConfigError, match="chat routes"):
        check_model_entry(_model({"lab_machine": "lab-a"}, **{type_field: "embedding"}))
    with pytest.raises(RegistryConfigError, match="chat routes"):
        check_model_entry(_model(model_level={"lab_machine": "lab-a"}, **{type_field: "embedding"}))


def test_a_lab_machine_beside_route_metadata_is_refused() -> None:
    """Registration reads lab_machine only from route_metadata: anywhere else the route is interactive."""
    route_level = _model()
    route_level["route"][0]["lab_machine"] = "lab-a"
    with pytest.raises(RegistryConfigError, match="belongs in route_metadata") as refused:
        check_model_entry(route_level)
    assert "route 1" in str(refused.value)

    with pytest.raises(RegistryConfigError, match="belongs in route_metadata"):
        check_model_entry(_model(lab_machine="lab-a"))


_SHARED_ID_CATALOG = """
models:
  - id: m
    name: m
    provider: deepseek
    route:
      - kind: sglang
        weight: 1.0
        base_url: {first}
        api_keys:
          - ${{LOCAL_API_KEY}}
        route_metadata: {first_metadata}
      - kind: sglang
        weight: 1.0
        base_url: {second}
        api_keys:
          - ${{LOCAL_API_KEY}}
        route_metadata:
          lab_machine: lab-a
"""


@pytest.mark.parametrize(
    ("first", "second", "first_metadata"),
    [
        # Both "m:10-api": the id names the first DNS label only.
        ("http://10.31.0.9:8000/v1", "http://10.31.0.7:8016/v1", "{}"),
        # Both "m:local-19301".
        ("http://localhost:19301/v1", "http://host.docker.internal:19301/v1", "{}"),
        # Two lab machines, one switched on and one off.
        ("http://10.31.0.9:8000/v1", "http://10.31.0.7:8016/v1", "{lab_machine: lab-b}"),
    ],
)
def test_a_lab_route_that_shares_an_endpoint_id_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, second: str, first_metadata: str
) -> None:
    """Batch work is narrowed by endpoint id: a shared one would let a switched-off lab route in."""
    monkeypatch.setenv("LOCAL_API_KEY", "local-key")
    path = tmp_path / "models.yaml"
    path.write_text(
        textwrap.dedent(
            _SHARED_ID_CATALOG.format(first=first, second=second, first_metadata=first_metadata)
        )
    )
    router = FixedRouter()

    with pytest.raises(RegistryConfigError, match="shares the endpoint id"):
        register_models_file(router, path)
    assert "m" not in router.routes
