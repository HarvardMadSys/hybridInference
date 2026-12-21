"""``PROVIDER_ROUTE_TYPES``: the deployment's per-provider route-type policy."""

from __future__ import annotations

import pytest

from serving.config.settings import parse_provider_route_types


@pytest.mark.parametrize("raw", ["chutes", "chutes=", "=quota", "chutes=|"])
def test_parse_rejects_a_malformed_entry(raw):
    with pytest.raises(ValueError, match="must look like provider=type"):
        parse_provider_route_types(raw)
