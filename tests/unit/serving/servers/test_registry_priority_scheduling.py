"""Registry tests for the route-level ``priority_scheduling`` declaration.

The flag says "this endpoint's server was started with sglang's
``--enable-priority-scheduling``", which is a fact about one server rather than
about the model. Every local model here also carries a remote fallback through
the same adapter class, so the per-route resolution is what keeps the field off
an API that never agreed to accept it.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

from routing.routers import FixedRouter
from tests.fixtures.model_catalog import register_models_file

if TYPE_CHECKING:
    from pathlib import Path


def _load(tmp_path: Path, monkeypatch, body: str) -> list:
    monkeypatch.setenv("LOCAL_API_KEY", "local-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "remote-key")
    path = tmp_path / "models.yaml"
    path.write_text(textwrap.dedent(body))
    router = FixedRouter()
    register_models_file(router, path)
    return [adapter.config for adapter, _weight in router.routes["ds-test"].adapters]


def test_route_can_opt_out_of_an_inherited_flag(tmp_path, monkeypatch):
    # A model-level declaration must not follow a fallback route to a provider
    # that would reject the field.
    body = """
    models:
      - id: ds-test
        name: ds-test
        provider: sglang
        base_url: http://local-gpu:8003/v1
        priority_scheduling: true
        route:
          - kind: sglang
            weight: 1.0
            base_url: http://local-gpu:8003/v1
            api_keys:
              - ${LOCAL_API_KEY}
          - kind: deepseek
            weight: 1.0
            base_url: https://api.deepseek.com
            api_keys:
              - ${DEEPSEEK_API_KEY}
            priority_scheduling: false
    """

    local, remote = _load(tmp_path, monkeypatch, body)

    assert local.priority_scheduling is True
    assert remote.priority_scheduling is False
