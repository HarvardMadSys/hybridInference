"""Tests for parse_openrouter_kind and _make_adapter dispatch."""

from __future__ import annotations

import pytest

from serving.servers.registry import _make_adapter, parse_openrouter_kind


@pytest.mark.parametrize(
    "kind",
    [
        "openrouter[]",
        "openrouter[ ]",
        "openrouter[deep infra]",
        "openrouter[deep[infra]]",
        "openrouter[deepinfra",
    ],
)
def test_parse_rejects_invalid(kind: str) -> None:
    with pytest.raises(ValueError):
        parse_openrouter_kind(kind)


def test_make_adapter_rejects_pseudo_openrouter_kind() -> None:
    """`openrouter]deepinfra[` doesn't match the bracket form, so the parser
    returns it unchanged. _make_adapter then rejects it as unknown."""
    base_kind, pinned = parse_openrouter_kind("openrouter]deepinfra[")
    assert base_kind == "openrouter]deepinfra["
    assert pinned is None
    with pytest.raises(ValueError, match="Unknown adapter kind"):
        _make_adapter("openrouter]deepinfra[", _cfg())


def _cfg(**overrides):
    base = {
        "id": "m",
        "name": "M",
        "provider": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key": "sk-or-test",
        "provider_model_id": "meta-llama/llama-3.3-70b-instruct",
    }
    base.update(overrides)
    return base


def test_make_adapter_invalid_openrouter_kind_raises() -> None:
    with pytest.raises(ValueError):
        _make_adapter("openrouter[]", _cfg())
