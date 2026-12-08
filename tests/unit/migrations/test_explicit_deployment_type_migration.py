"""Unit checks for 0040_explicit_deployment_type data normalization helpers."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from migrations import MIGRATIONS_DIR


def _load_revision():
    path = MIGRATIONS_DIR / "versions" / "0040_explicit_deployment_type.py"
    spec = importlib.util.spec_from_file_location("rev_0040_explicit_deployment_type", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("base_url", "provider", "admission", "expected"),
    [
        ("http://localhost:8000/v1", None, None, "self_hosted"),
        ("http://127.0.0.1:8000/v1", None, None, "self_hosted"),
        ("http://0.0.0.0:8000/v1", None, None, "self_hosted"),
        ("http://host.docker.internal:18800/v1", None, None, "self_hosted"),
        ("http://10.0.0.5:8000/v1", "vllm", None, "self_hosted"),
        ("http://203.0.113.9:30000/v1", "sglang", None, "self_hosted"),
        ("http://10.0.0.5:8000/v1", "openai_compat", None, "provider_api"),
        ("https://openrouter.ai/api/v1", "openrouter", None, "provider_api"),
        ("http://10.0.0.5:8000/v1", "openai_compat", "nimbus", "self_hosted"),
        (None, None, None, "provider_api"),
    ],
)
def test_infer_deployment_type(base_url, provider, admission, expected):
    rev = _load_revision()
    assert rev._infer_deployment_type(base_url, provider=provider, admission=admission) == expected


def test_normalize_catalog_document_replaces_auto_and_strips_templated_or_internal_auto():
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
    rewritten = rev._normalize_catalog_document(json.dumps(doc))
    assert rewritten is not None
    routes = json.loads(rewritten)["models"][0]["route"]
    assert routes[0]["deployment_type"] == "self_hosted"
    assert routes[1]["deployment_type"] == "self_hosted"
    assert routes[2]["deployment_type"] == "provider_api"
    assert "deployment_type" not in routes[3]
    assert "deployment_type" not in routes[4]
    assert "deployment_type" not in routes[5]
    assert routes[6]["deployment_type"] == "provider_api"

    # Idempotent: already-clean document returns None.
    assert rev._normalize_catalog_document(rewritten) is None


def test_migration_file_stays_within_alembic_version_limit():
    rev = _load_revision()
    assert Path(MIGRATIONS_DIR / "versions" / "0040_explicit_deployment_type.py").exists()
    assert len(rev.revision) <= 32
    assert rev.compatibility == "expand"
