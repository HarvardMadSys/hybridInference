"""Unit tests for the Anthropic public-display-id alias map."""

from __future__ import annotations

from serving.adapters.anthropic_aliases import ANTHROPIC_MODEL_ALIASES


def test_alias_map_has_required_entries():
    required_aliases = {
        "claude-3-5-sonnet-latest",
        "claude-3-5-sonnet-20241022",
        "claude-3-opus-latest",
        "claude-3-opus-20240229",
    }
    assert required_aliases.issubset(ANTHROPIC_MODEL_ALIASES.keys())
