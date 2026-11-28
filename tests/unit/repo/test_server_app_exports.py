"""``tests/fixtures/server_app.py`` keeps exporting the fixtures that run unasked.

The conftests of ``tests/unit/serving/servers/`` and
``tests/integration/serving/servers/`` take its fixtures with ``import *``,
which brings in only what ``__all__`` lists. ``__all__`` is built with
``_pytest.fixtures.getfixturemarker``, which is private. If a pytest upgrade
changed what that recognises, a fixture a test asks for by name would fail
loudly, but an autouse one would just stop running.
"""

from __future__ import annotations

from tests.fixtures import server_app

AUTOUSE = frozenset(
    {
        "auth_test_env",
        "_reset_signup_rate_limit",
        "_reset_login_rate_limit",
        "_reset_mail_rate_limit",
        "_reset_auth_failure_block",
    }
)


def test_the_autouse_fixtures_are_exported() -> None:
    assert set(server_app.__all__) >= AUTOUSE
