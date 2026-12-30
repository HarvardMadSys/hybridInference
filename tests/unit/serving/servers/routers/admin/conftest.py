"""Fixtures several modules here share: admin_client, and the rows of refused confirmations.

``admin_client`` is defined in ``tests/fixtures/admin_routes.py``. A module that defines its own
fixture of the same name keeps using that one.
"""

from unittest.mock import AsyncMock

import pytest

from tests.fixtures.admin_routes import admin_client  # noqa: F401


@pytest.fixture(autouse=True)
def refused_confirmations(monkeypatch) -> AsyncMock:
    """Record the audit rows of refused confirmations, which most stores faked here cannot take."""
    recorded = AsyncMock()
    monkeypatch.setattr("serving.servers.routers.admin.reauthentication.log_admin_action", recorded)
    return recorded
