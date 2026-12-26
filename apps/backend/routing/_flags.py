"""Shared boolean flag parsing for routing configuration switches."""

from __future__ import annotations

_FALSE_FLAG_WORDS = frozenset({"0", "off", "f", "false", "n", "no"})
_TRUE_FLAG_WORDS = frozenset({"1", "on", "t", "true", "y", "yes"})


def parse_routing_flag(raw: str | None, *, default: bool = True) -> bool:
    """Parse a boolean routing flag matching ``app_config_registry.flag_form() != "0"``."""
    if raw is None:
        return default
    word = raw.strip().lower()
    if word in _FALSE_FLAG_WORDS:
        return False
    if word in _TRUE_FLAG_WORDS:
        return True
    return raw != "0"
