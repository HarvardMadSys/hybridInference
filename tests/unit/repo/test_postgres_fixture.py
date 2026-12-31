"""The test-database entry point resolves, refuses and gives up the way it says."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import sys
import tomllib
from unittest import mock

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


@pytest.fixture
def located(monkeypatch):
    """An environment that says where the test database is."""
    monkeypatch.setenv("TEST_DB_HOST", "db.test")
    monkeypatch.setenv("TEST_DB_PORT", "55432")


@pytest.fixture
def connections(monkeypatch):
    """Let no connection be made; return the ones that were tried."""
    tried: list[dict] = []

    async def refuse(*args, **kwargs):
        tried.append(kwargs)
        raise ConnectionRefusedError("this test makes no connection")

    monkeypatch.setattr(asyncpg, "connect", refuse)
    monkeypatch.setattr(asyncpg, "create_pool", refuse)
    return tried


def test_worker_suffix_is_applied_once_and_base_name_is_kept(monkeypatch, located):
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")

    db = postgres.target()

    assert db.base_name == "hybridinference_test_db"
    assert db.name == "hybridinference_test_db_gw3"
    assert postgres.target(worker="master").name == "hybridinference_test_db"


@pytest.mark.parametrize(
    "use",
    [
        postgres.target,
        postgres.worker_dsn,
        lambda: asyncio.run(postgres.worker_connect_kwargs()),
        lambda: asyncio.run(postgres.connect()),
        lambda: asyncio.run(postgres.connect_maintenance()),
        lambda: asyncio.run(postgres.create_pool()),
        lambda: asyncio.run(postgres.ensure_database("x_test_db")),
    ],
    ids=[
        "target",
        "worker_dsn",
        "worker_connect_kwargs",
        "connect",
        "connect_maintenance",
        "create_pool",
        "ensure_database",
    ],
)
def test_without_a_configured_database_a_test_skips_and_nothing_is_tried(connections, use):
    """``localhost:5432`` may be a real deployment's database."""
    with pytest.raises(pytest.skip.Exception, match="TEST_DB_HOST and TEST_DB_PORT"):
        use()

    assert connections == []


def test_required_mode_refuses_an_unset_database(monkeypatch, connections):
    monkeypatch.setenv("TEST_DB_REQUIRED", "1")

    with pytest.raises(postgres.TestDatabaseConfigError, match=r"^TEST_DB_HOST and TEST_DB_PORT"):
        postgres.target()

    assert connections == []


def test_a_run_without_database_tests_needs_no_configured_database():
    """``make test`` sets none; a problem here would end it before its first test."""
    assert postgres.configuration_problem() is None


@pytest.mark.parametrize("missing", ["TEST_DB_HOST", "TEST_DB_PORT"])
def test_half_an_address_is_refused_not_completed(monkeypatch, located, missing):
    monkeypatch.delenv(missing)

    problem = postgres.configuration_problem()

    assert problem is not None and problem.startswith(f"{missing} is not set")
    with pytest.raises(postgres.TestDatabaseConfigError):
        postgres.target()


@pytest.mark.parametrize("worker", [None, "gw3"])
def test_server_tests_without_a_configured_database_stay_off_the_default_port(
    monkeypatch, connections, worker
):
    """``make test`` runs the server suite's session fixture, under xdist, with nothing set."""
    from tests.fixtures.server_app import auth_test_env

    if worker is not None:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)

    with contextlib.contextmanager(inspect.unwrap(auth_test_env))():
        gateway = os.environ["DB_HOST"], os.environ["DB_PORT"]

    assert connections == []
    assert gateway == ("localhost", "1")  # nothing listens there


@pytest.mark.parametrize("exported", [None, "hybridinference"])
def test_the_real_app_without_a_configured_database_is_a_skip(monkeypatch, connections, exported):
    """Not a refusal of whatever ``DB_NAME`` holds: no database is about to be used."""
    from tests.fixtures.server_app import auth_app

    monkeypatch.delenv("DB_NAME", raising=False)
    if exported is not None:
        monkeypatch.setenv("DB_NAME", exported)

    with pytest.raises(pytest.skip.Exception, match="TEST_DB_HOST and TEST_DB_PORT"):
        asyncio.run(anext(inspect.unwrap(auth_app)(None, monkeypatch)))

    assert connections == []


@pytest.fixture
def start_of_a_run(monkeypatch):
    """Run ``tests/conftest.py``'s step before collection, with no ``DB_*`` set."""
    from tests import conftest
    from tests.fixtures import offline

    monkeypatch.setattr(offline, "install", lambda: None)  # done for this process already
    with mock.patch.dict(os.environ):
        for name in ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD"):
            os.environ.pop(name, None)
        yield conftest.pytest_collection


def _alert_history_address() -> tuple[str, int]:
    """Where a gateway that a test boots writes its alert history."""
    from serving.config.settings import get_settings
    from serving.servers import bootstrap

    get_settings.cache_clear()
    config = bootstrap._alert_history_db_config()
    return config["host"], config["port"]


def test_a_gateway_booted_by_any_test_stays_off_its_own_default_port(monkeypatch, start_of_a_run):
    """A test outside the server suites may boot one without ``DB_ENABLED=false``.

    Its alert history then connects in the background, and only logs a refusal.
    """
    monkeypatch.delenv("DB_ENABLED", raising=False)

    start_of_a_run()

    assert _alert_history_address() == ("localhost", 1)


def test_a_gateway_booted_by_accident_writes_to_no_configured_test_database(
    monkeypatch, located, start_of_a_run
):
    """Its rows would stay there between runs. A test that wants the database says so."""
    monkeypatch.delenv("DB_ENABLED", raising=False)

    start_of_a_run()

    assert _alert_history_address() == ("localhost", 1)


def test_the_start_of_a_run_overrides_the_database_of_the_environment(monkeypatch, start_of_a_run):
    """A shell that sourced a deployment's ``.env`` exports that deployment's address."""
    monkeypatch.delenv("DB_ENABLED", raising=False)
    os.environ.update(DB_HOST="db.internal", DB_PORT="5432")

    start_of_a_run()

    assert _alert_history_address() == ("localhost", 1)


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
def test_unsafe_values_are_refused(monkeypatch, located, name, value, fragment):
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


@pytest.mark.parametrize("command", ["prepare", "clean"])
def test_cli_refuses_an_unset_database(monkeypatch, capsys, connections, command):
    monkeypatch.setattr(sys, "path", list(sys.path))

    assert postgres._main([command]) == 2
    assert "TEST_DB_HOST and TEST_DB_PORT" in capsys.readouterr().err
    assert connections == []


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
