"""Tests for the serving-to-routing route-table refresh boundary."""

from __future__ import annotations

import pytest

from serving.servers.routewise_rebuild import rebuild_cached_routewise_routers


@pytest.mark.unit
def test_rebuild_cached_routers_accepts_missing_registry() -> None:
    rebuild_cached_routewise_routers(None)
