"""Fixtures for database tests of the HTTP surface: the app, its clients and the test environment.

They are defined once, in ``tests/fixtures/server_app.py``, for this tree and
``tests/unit/serving/servers/``. Importing them here scopes them to this directory: the autouse
ones (the session's test environment and the per-test rate-limit resets) apply
to every test below it and to no other.
"""

from tests.fixtures.server_app import *  # noqa: F403
