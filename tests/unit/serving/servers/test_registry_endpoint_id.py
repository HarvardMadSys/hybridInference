"""Regression tests for serving.servers.registry — endpoint ID generation."""

from __future__ import annotations

import pytest

from routing.routers import FixedRouter
from routing.routewise.router import ProviderType, RouteWiseRouter
from serving.servers.registry import _make_adapter, _make_provider_id
from tests.fixtures.model_catalog import register_models_file

# ---------------------------------------------------------------------------
# Endpoint IDs — local endpoints must include port to avoid collisions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "base_url", "expected"),
    [
        pytest.param(
            "sglang", "http://localhost:8003", "m:local-8003", id="localhost-includes-port"
        ),
        pytest.param(
            "openai_compat",
            "http://host.docker.internal:8004/v1",
            "m:local-8004",
            id="host-docker-internal-includes-port",
        ),
        pytest.param("vllm", "http://127.0.0.1:5000", "m:local-5000", id="127-includes-port"),
        pytest.param("sglang", "http://localhost", "m:local", id="local-without-port"),
        # Remote endpoints: unchanged behavior.
        pytest.param("zai", "https://api.z.ai/v4/", "m:zai-api", id="zai-api"),
        pytest.param("chutes", "https://llm.chutes.ai", "m:chutes-api", id="chutes-api"),
        pytest.param(
            "openai_compat",
            "https://api.minimax.io",
            "m:minimax-api",
            id="minimax-extracted-from-hostname",
        ),
        pytest.param(
            "minimax",
            "https://api.minimax.io",
            "m:minimax-api",
            id="minimax-kind-uses-kind-api-format",
        ),
        # urlparse doesn't raise on malformed URLs; hostname becomes None → "unknown"
        pytest.param("sglang", "not-a-url", "m:unknown-api", id="fallback-on-bad-url"),
    ],
)
def test_make_provider_id(kind: str, base_url: str, expected: str) -> None:
    assert _make_provider_id("m", kind, base_url) == expected


def test_different_ports_produce_different_ids() -> None:
    a = _make_provider_id("m", "sglang", "http://host.docker.internal:8004")
    b = _make_provider_id("m", "sglang", "http://host.docker.internal:8007")
    assert a != b


def test_sglang_routes_request_stream_usage() -> None:
    adapter = _make_adapter(
        "sglang",
        {
            "id": "qwen3.6-35b",
            "name": "Qwen3.6 35B",
            "provider": "sglang",
            "base_url": "http://localhost:8001",
        },
    )

    assert adapter.config.include_usage_in_stream is True


def test_minimax_routes_request_stream_usage() -> None:
    # Regression: MiniMax requires stream_options.include_usage so cached
    # tokens surface in recent requests (parity with sglang).
    adapter = _make_adapter(
        "minimax",
        {
            "id": "minimax-m2.7",
            "name": "MiniMax M2.7",
            "provider": "minimax",
            "base_url": "https://api.minimax.io/v1",
        },
    )

    assert adapter.config.include_usage_in_stream is True
    assert adapter.config.provider_profile == "minimax"


@pytest.mark.parametrize(
    "kind",
    ["deepseek", "zai", "kimi", "sglang", "vllm"],
)
def test_tool_capable_kinds_request_stream_usage(kind: str) -> None:
    # Regression: tool-call-only streams reported completion_tokens=0 because
    # these providers never sent an upstream usage chunk. Requesting
    # stream_options.include_usage makes upstream report real completion tokens.
    adapter = _make_adapter(
        kind,
        {
            "id": f"{kind}-model",
            "name": f"{kind} model",
            "provider": kind,
            "base_url": "https://api.example.com/v1",
        },
    )

    assert adapter.config.include_usage_in_stream is True


def test_register_merges_route_entry_route_metadata(tmp_path) -> None:
    path = tmp_path / "models.yaml"
    path.write_text(
        """
models:
  - id: glm-4.7
    name: GLM 4.7
    provider: openai_compat
    base_url: https://api.example.test/v1
    route_metadata:
      owner: model-level
    route:
      - kind: openai_compat
        weight: 1.0
        base_url: https://api.example.test/v1
        provider_type: quota
        quota_source:
          provider: chutes
          usage_label: "Daily requests"
          unit: requests
        quota:
          limit: 100
        route_metadata:
          provider_type: on_demand
          lane: quota-provider
"""
    )
    fixed = FixedRouter()

    register_models_file(fixed, path)

    adapter = fixed.routes["glm-4.7"].adapters[0][0]
    assert adapter.config.route_metadata == {
        "owner": "model-level",
        "provider_type": "quota",
        "lane": "quota-provider",
    }
    assert adapter.config.provider_type == "quota"

    routewise = RouteWiseRouter()
    routewise.attach_route_table(fixed)
    assert routewise.classified["glm-4.7"][0][2] is ProviderType.QUOTA
