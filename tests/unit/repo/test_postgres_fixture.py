"""The test-database entry point resolves, refuses and gives up the way it says."""

from __future__ import annotations

import sys
import tomllib

import asyncpg
import pytest

from tests.fixtures import postgres

_ENV = (
    "TEST_DB_HOST",
    "TEST_DB_PORT",
    "TEST_DB_USER",
    "TEST_DB_PASSWORD",
    "TEST_DB_NAME",
    "TEST_DB_REQUIRED",
    "TEST_PG_DSN",
    "PG_TEST_DSN",
    "PYTEST_XDIST_WORKER",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def test_worker_suffix_is_applied_once_and_base_name_is_kept(monkeypatch):
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")

    db = postgres.target()

    assert db.base_name == "hybridinference_test_db"
    assert db.name == "hybridinference_test_db_gw3"
    assert postgres.target(worker="master").name == "hybridinference_test_db"


@pytest.mark.parametrize("retired", ["TEST_PG_DSN", "PG_TEST_DSN"])
def test_a_retired_variable_alone_is_refused(monkeypatch, retired):
    monkeypatch.setenv(retired, "postgresql://u:p@h:1/x_test_db")

    problem = postgres.configuration_problem()

    assert problem is not None and retired in problem and "TEST_DB_HOST" in problem
    with pytest.raises(postgres.TestDatabaseConfigError):
        postgres.target()


@pytest.mark.parametrize("missing", ["TEST_DB_HOST", "TEST_DB_PORT"])
def test_required_mode_does_not_fall_back_to_localhost(monkeypatch, missing):
    monkeypatch.setenv("TEST_DB_REQUIRED", "1")
    monkeypatch.setenv("TEST_DB_HOST", "db.test")
    monkeypatch.setenv("TEST_DB_PORT", "55432")
    monkeypatch.delenv(missing)

    problem = postgres.configuration_problem()

    assert problem is not None and missing in problem


@pytest.mark.parametrize(
    ("name", "value", "fragment"),
    [
        ("TEST_DB_PORT", "fivefourthreetwo", "port number"),
        ("TEST_DB_NAME", 'x_test_db"; DROP', "letters, digits"),
        ("TEST_DB_NAME", "hybridinference_prod", "_test_"),
    ],
)
def test_unsafe_values_are_refused(monkeypatch, name, value, fragment):
    monkeypatch.setenv(name, value)

    problem = postgres.configuration_problem()

    assert problem is not None and fragment in problem


def test_required_mode_turns_unavailable_into_a_failure(monkeypatch):
    monkeypatch.setenv("TEST_DB_REQUIRED", "1")

    with pytest.raises(pytest.fail.Exception, match="TEST_DB_REQUIRED"):
        postgres.database_unavailable("no database")


@pytest.mark.parametrize("value", [None, "0"])
def test_otherwise_unavailable_is_a_skip(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("TEST_DB_REQUIRED", value)

    with pytest.raises(pytest.skip.Exception, match="no database"):
        postgres.database_unavailable("no database")


def test_assert_test_db_name_rejects_a_non_test_database():
    postgres.assert_test_db_name("hybridinference_test_db")
    with pytest.raises(pytest.fail.Exception, match="refusing to run tests"):
        postgres.assert_test_db_name("hybridinference_prod")


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("refused"),
        asyncpg.InvalidPasswordError("bad password"),
        asyncpg.InvalidCatalogNameError("no such database"),
    ],
    ids=type,
)
def test_connecting_turns_an_unreachable_database_into_the_one_exit(error):
    with (
        pytest.raises(pytest.skip.Exception, match="db at h:1 is unavailable"),
        postgres.connecting("db at h:1"),
    ):
        raise error


@pytest.mark.parametrize(
    "error",
    [
        asyncpg.UndefinedColumnError("column does not exist"),
        TypeError("bad argument"),
    ],
    ids=type,
)
def test_connecting_lets_a_code_error_through(error):
    """An SQL or argument error is a bug, not a missing database: never a skip."""
    with pytest.raises(type(error)), postgres.connecting("db at h:1"):
        raise error


def test_cli_refuses_a_bad_environment(monkeypatch, capsys):
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("TEST_DB_NAME", "hybridinference_prod")

    assert postgres._main(["prepare"]) == 2
    assert "_test_" in capsys.readouterr().err


def test_cli_pythonpath_is_pytests():
    pyproject = tomllib.loads((postgres._REPO_ROOT / "pyproject.toml").read_text())

    assert tuple(pyproject["tool"]["pytest"]["ini_options"]["pythonpath"]) == postgres.PYTHONPATH


def test_cli_refuses_another_checkouts_gateway(monkeypatch):
    import serving

    assert postgres._gateway_source_problem() is None
    monkeypatch.setattr(serving, "__file__", "/elsewhere/apps/backend/serving/__init__.py")

    problem = postgres._gateway_source_problem()

    assert problem is not None and "/elsewhere" in problem


@pytest.mark.parametrize("required", [False, True])
def test_server_session_setup_survives_an_unreachable_database(monkeypatch, required):
    """The server suite's session fixture must not skip (or fail) on its own.

    It is session-scoped and autouse: a skip there skipped every server test,
    including the many that never touch a database (``pytest.skip`` raises a
    ``BaseException``, so ``suppress(Exception)`` did not hold it).
    """
    from tests.fixtures.server_app import _ensure_worker_database

    monkeypatch.setenv("TEST_DB_HOST", "127.0.0.1")
    monkeypatch.setenv("TEST_DB_PORT", "1")
    if required:
        monkeypatch.setenv("TEST_DB_REQUIRED", "1")

    _ensure_worker_database("hybridinference_test_db_gw9")
