"""The old name of the providers' default base URLs, which a distribution extends.

FreeInference's backend extension imports ``PROVIDER_DEFAULT_BASE_URLS`` from
``provider_definitions`` and updates it at registration. Without the name the
extension fails to load and the gateway does not start (staging, 2026-12-23,
after #2193 moved the table to ``serving.routing_runtime.provider_specs``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from serving.routing_runtime import provider_specs
from serving.routing_runtime.provider_specs import base_url_with_provider_default
from serving.servers.routers.admin.provider_definitions import PROVIDER_DEFAULT_BASE_URLS

if TYPE_CHECKING:
    import pytest


def test_old_name_is_the_table_routes_read():
    assert PROVIDER_DEFAULT_BASE_URLS is provider_specs._PROVIDER_DEFAULT_BASE_URLS


def test_an_extensions_update_through_the_old_name_reaches_new_routes(
    monkeypatch: pytest.MonkeyPatch,
):
    # As the extension registers its coding-plan URLs: through the old name.
    monkeypatch.setitem(PROVIDER_DEFAULT_BASE_URLS, "kimi", "https://coding.example/v1")

    assert base_url_with_provider_default("kimi", "") == "https://coding.example/v1"
    assert (
        base_url_with_provider_default("kimi", "https://set.example/v1") == "https://set.example/v1"
    )
