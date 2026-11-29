"""Fixtures several modules here share: admin_client.

Defined in ``tests/fixtures/admin_routes.py``. A module that defines its own fixture of the same
name keeps using that one.
"""

from tests.fixtures.admin_routes import admin_client  # noqa: F401
