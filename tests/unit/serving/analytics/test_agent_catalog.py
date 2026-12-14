"""Client identification for the public usage stats."""

from __future__ import annotations

import pytest

from serving.analytics import agent_catalog as catalog


@pytest.mark.parametrize(
    ("user_agent", "name"),
    [
        ("codex-tui/0.160.0 (Pop!_OS 22.4.0; x86_64) gnome-terminal", "codex-tui"),
        ("Codex Desktop/0.159.0 (Windows 10.0.26200; x86_64)", "codex desktop"),
        ("pi (win32 10.0.26300; x64)", "pi"),
        ("Zed/1.16.1+stable.343 (windows; x86_64)", "zed"),
        ("zed/0.9", "zed"),
        (".atomcell/3.0.900", "atomcell"),
        ("UltimateResearchAgentV5", "ultimateresearchagent"),
        ("", ""),
        (None, ""),
    ],
)
def test_client_name_drops_version_and_platform(user_agent, name):
    assert catalog.client_name(user_agent) == name


def test_every_kind_is_listed_and_catalog_names_are_unique():
    assert {p.kind for p in catalog.CATALOG} <= set(catalog.KINDS)
    names = [p.name for p in catalog.CATALOG]
    assert len(names) == len(set(names))
