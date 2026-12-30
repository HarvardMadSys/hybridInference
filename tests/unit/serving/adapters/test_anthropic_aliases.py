"""Older client model names supported by docs/user/claude-code-setup.md."""

import pytest

from serving.adapters.anthropic_aliases import resolve_anthropic_alias


@pytest.mark.parametrize(
    ("display_id", "registry_id"),
    [
        ("claude-sonnet-4-5", "claude-sonnet-4.6"),
        ("claude-3-5-sonnet-20241022", "claude-sonnet-4.6"),
        ("claude-3-5-sonnet-20240620", "claude-sonnet-4.6"),
        ("claude-3-opus-latest", "claude-opus-4.7"),
        ("claude-3-opus-20240229", "claude-opus-4.6"),
    ],
)
def test_legacy_display_id_resolves_to_the_documented_model(display_id, registry_id):
    assert resolve_anthropic_alias(display_id) == registry_id
