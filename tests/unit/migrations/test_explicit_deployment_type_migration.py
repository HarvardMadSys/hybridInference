"""Unit checks for 0040_explicit_deployment_type data normalization helpers."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from migrations import MIGRATIONS_DIR
from serving.servers.registry import normalize_legacy_catalog_deployment_types


def _load_revision():
    path = MIGRATIONS_DIR / "versions" / "0040_explicit_deployment_type.py"
    spec = importlib.util.spec_from_file_location("rev_0040_explicit_deployment_type", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://localhost:8000/v1", "self_hosted"),
        ("http://127.0.0.1:8000/v1", "self_hosted"),
        ("http://0.0.0.0:8000/v1", "self_hosted"),
        ("http://host.docker.internal:18800/v1", "self_hosted"),
        ("http://10.0.0.5:8000/v1", "provider_api"),
        ("http://203.0.113.9:30000/v1", "provider_api"),
        ("https://openrouter.ai/api/v1", "provider_api"),
        (None, "provider_api"),
    ],
)
def test_infer_deployment_type(base_url, expected):
    rev = _load_revision()
    assert rev._infer_deployment_type(base_url) == expected


def test_normalize_catalog_document_matches_runtime_normalizer():
    rev = _load_revision()
    doc = {
        "models": [
            {
                "id": "hybrid-model",
                "route": [
                    {
                        "kind": "sglang",
                        "base_url": "http://10.0.0.8:18800/v1",
                        "admission": "nimbus",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "vllm",
                        "base_url": "http://localhost:30000/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openrouter",
                        "base_url": "https://openrouter.ai/api/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openai_compat",
                        "base_url": "${EXAMPLE_UPSTREAM_BASE_URL}",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "openai_compat",
                        "base_url": "http://10.0.0.5:8000/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "vllm",
                        "base_url": "https://gpu.example.com/v1",
                        "deployment_type": "auto",
                    },
                    {
                        "kind": "zai",
                        "base_url": "https://api.z.ai/v4",
                        "deployment_type": "provider_api",
                    },
                ],
            }
        ]
    }
    raw = json.dumps(doc)
    rewritten = rev._normalize_catalog_document(raw)
    assert rewritten is not None
    assert rewritten == normalize_legacy_catalog_deployment_types(raw)

    routes = json.loads(rewritten)["models"][0]["route"]
    # Non-loopback nimbus + auto is omitted rather than silently forced to self_hosted.
    assert "deployment_type" not in routes[0]
    assert routes[1]["deployment_type"] == "self_hosted"
    assert routes[2]["deployment_type"] == "provider_api"
    assert "deployment_type" not in routes[3]
    assert "deployment_type" not in routes[4]
    assert "deployment_type" not in routes[5]
    assert routes[6]["deployment_type"] == "provider_api"

    # Idempotent: already-clean document returns None.
    assert rev._normalize_catalog_document(rewritten) is None
    assert normalize_legacy_catalog_deployment_types(rewritten) is None


def test_migration_file_stays_within_alembic_version_limit():
    rev = _load_revision()
    assert Path(MIGRATIONS_DIR / "versions" / "0040_explicit_deployment_type.py").exists()
    assert len(rev.revision) <= 32
    assert rev.compatibility == "expand"


@pytest.mark.parametrize(
    "base_url",
    [
        "http://[fec0::5]:8000/v1",  # site-local, which ipaddress counts as global
        "http://[64:ff9b::a00:5]:8000/v1",  # NAT64 to 10.0.0.5
        "http://[5f00::5]:8000/v1",
    ],
)
def test_a_legacy_auto_route_to_a_non_public_ipv6_host_is_left_to_inference(base_url):
    """Such a host is not public, so the route is not pinned to provider_api."""
    raw = json.dumps(
        {
            "models": [
                {
                    "id": "m",
                    "route": [
                        {"kind": "openai_compat", "base_url": base_url, "deployment_type": "auto"}
                    ],
                }
            ]
        }
    )
    rewritten = normalize_legacy_catalog_deployment_types(raw)
    assert rewritten is not None
    assert "deployment_type" not in json.loads(rewritten)["models"][0]["route"][0]
