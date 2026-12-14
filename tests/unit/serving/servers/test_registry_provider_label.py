"""Loader tests for per-route provider relabelling (`provider:` on a route).

Two endpoints of the same kind — e.g. two local GPU boxes both served by vLLM
— collapse into one cohort in every provider-scoped dashboard view because the
label they report is the route kind. A route-level `provider:` splits them,
while everything that must keep following the *real* upstream (API-key pools,
admin route targets) stays bound to the kind.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING

import pytest

from routing.routers import FixedRouter
from serving.config.provider_labels import (
    display_names_from_router,
    resolve_display_names,
)
from serving.servers.registry import (
    RESERVED_PROVIDER_LABELS,
    parse_route_provider_label,
)
from tests.fixtures.model_catalog import register_models_file

if TYPE_CHECKING:
    from pathlib import Path


def _write_yaml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(textwrap.dedent(body))
    return path


def _two_local_boxes_yaml(tmp_path: Path, extra: str = "") -> Path:
    return _write_yaml(
        tmp_path,
        f"""
        models:
          - id: qwen-local
            name: qwen-local
            provider: vllm
            base_url: http://localhost:8002/v1
            route:
              - kind: vllm
                weight: 1.0
                provider: local-a
                provider_display_name: "Local box A"
                base_url: http://localhost:8002/v1
                api_key: ${{LOCAL_API_KEY}}
              - kind: vllm
                weight: 1.0
                provider: local-b
                provider_display_name: "Local box B"
                base_url: http://localhost:8003/v1
                api_key: ${{LOCAL_API_KEY}}
        {extra}
        """,
    )


def test_label_records_upstream_identity_in_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_API_KEY", "local-key")
    router = FixedRouter()
    register_models_file(router, _two_local_boxes_yaml(tmp_path))

    adapter = router.routes["qwen-local"].adapters[0][0]
    metadata = adapter.config.route_metadata
    # The admin Routing tab resolves route targets through these keys; without
    # them a label like "local-a" would fall through to the OpenRouter-pin
    # branch of _target_for_provider and misrepresent a local vLLM route.
    assert metadata["key_provider"] == "vllm"
    assert metadata["route_provider"] == "vllm"
    assert metadata["upstream_provider"] == "vllm"
    # route_provider == upstream_provider, so RouteWise does not read the pair
    # as an override provider and switch the route to local quota state.
    assert metadata["route_provider"] == metadata["upstream_provider"]


def test_display_names_are_exposed_for_the_dashboard(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_API_KEY", "local-key")
    router = FixedRouter()
    register_models_file(router, _two_local_boxes_yaml(tmp_path))

    assert display_names_from_router(router) == {"local-a": "Local box A", "local-b": "Local box B"}
    resolved = resolve_display_names(router)
    assert resolved["local-a"] == "Local box A"
    # Built-in labels keep their names alongside the config-declared ones.
    assert resolved["vllm"] == "vLLM"


# --- parse_route_provider_label ------------------------------------------


@pytest.mark.parametrize(
    "label",
    ["Local-A", "local a", "-local", "", "local.a", "x" * 65, 7, True],
)
def test_parse_rejects_malformed_labels(label):
    with pytest.raises(ValueError, match="must use lowercase"):
        parse_route_provider_label({"provider": label}, "vllm", "m")


@pytest.mark.parametrize("label", ["zai", "openrouter", "router", "minimax"])
def test_parse_rejects_labels_reserved_by_other_providers(label):
    """Borrowing another provider's label would fold this route's traffic into
    that provider's quota reporting, disable switch, and stats cohort."""
    with pytest.raises(ValueError, match="reserved"):
        parse_route_provider_label({"provider": label}, "vllm", "m")


@pytest.mark.parametrize("display_name", ["", "   ", 5])
def test_parse_rejects_blank_display_name(display_name):
    with pytest.raises(ValueError, match="provider_display_name"):
        parse_route_provider_label(
            {"provider": "local-a", "provider_display_name": display_name}, "vllm", "m"
        )


def test_reserved_labels_cover_every_dispatchable_kind():
    """Guard against drift: a new adapter kind must be added to
    RESERVED_PROVIDER_LABELS, or a route could relabel itself onto it."""
    import inspect

    from serving.servers import registry

    source = inspect.getsource(registry._build_adapter)
    quoted = set(__import__("re").findall(r'"([a-z0-9_]+)"', source))
    # Names in _build_adapter that are config keys or profile values, not kinds.
    non_kinds = {
        "provider_profile",
        "openrouter_pinned_provider",
        "chat_path",
        "include_usage_in_stream",
        "vllm_structured_outputs",
    }
    kinds = quoted - non_kinds
    assert kinds <= RESERVED_PROVIDER_LABELS, sorted(kinds - RESERVED_PROVIDER_LABELS)
