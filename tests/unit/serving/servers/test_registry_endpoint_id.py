"""Regression tests for serving.servers.registry — endpoint ID generation."""

from __future__ import annotations

import pytest

from serving.servers.registry import _make_provider_id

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
