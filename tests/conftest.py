"""Top-level shared pytest fixtures.

These fixtures apply to every test directory under ``test/`` (servers,
integration, unit, etc.).  Subdirectory ``conftest.py`` files extend
these without re-declaring them.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# pytest rewrites ``assert`` only in test modules, conftest files and plugins, so a
# failing assert in a shared helper said only ``AssertionError``. Registered before
# any of them is imported, ``tests/fixtures`` reports the values as a test does.
pytest.register_assert_rewrite("tests.fixtures")

# --- Never inherit whoever's .env is on this machine -------------------------
#
# ``bootstrap.initialize()`` calls ``load_dotenv()``, which searches upward from
# the working directory and injects what it finds into ``os.environ`` for the
# rest of the process. On a developer machine that resolves to a real
# deployment's file — including its credentials — so one test touching bootstrap
# silently rewrote settings for every later test in the same worker, and could
# hand live provider keys to tests that meant to use fakes. CI has no such file,
# which is why this only ever failed locally.
#
# Patched at conftest import time rather than in a fixture because a test
# module that calls load_dotenv() at module scope runs it during collection —
# before any fixture. Tests that need a setting use monkeypatch;
# none should depend on a file outside the repository.
#
# The exception is the ``external`` tier, which exists to call live providers
# and reads its credentials from a `.env` on purpose. Running it is already an
# explicit opt-in (``-m external``), so opting back in here is too:
#
#     TESTS_ALLOW_DOTENV=1 uv run pytest -m external tests/external/
#
# The variable is deliberately not honoured from a `.env` file — that would be
# circular — so it has to be set on the command line, where it is visible.
_ALLOW_DOTENV = os.environ.get("TESTS_ALLOW_DOTENV", "").strip() not in ("", "0", "false")


def _no_dotenv(*args, **kwargs):
    """Stand in for ``dotenv.load_dotenv`` and load nothing."""
    return False


if not _ALLOW_DOTENV:
    import dotenv

    dotenv.load_dotenv = _no_dotenv

    # Belt and braces: any module that already bound the name keeps its own
    # reference, so replace it there too.
    _bootstrap = sys.modules.get("serving.servers.bootstrap")
    if _bootstrap is not None and hasattr(_bootstrap, "load_dotenv"):  # pragma: no cover
        _bootstrap.load_dotenv = _no_dotenv


# --- Child interpreters must import *this* checkout --------------------------
#
# ``pythonpath = ["apps/backend", "."]`` in pyproject.toml is relative, so it
# resolves against the rootdir and in-process imports always come from the
# checkout pytest was started in. A subprocess inherits none of that: it resolves
# first-party packages through the editable install, whose ``.pth`` names one
# fixed checkout. AGENTS.md mandates developing in a git worktree, so that is
# routinely a *different* tree than the one under test — and the failure is
# quiet. A module missing there is a loud ``ModuleNotFoundError``; a module
# present in both is worse, because the child then exercises the other
# checkout's code and the assertions pass.
#
# CI never sees it: one checkout, so the editable path and the tree under test
# coincide. Only developers hit it, which is why it survives.
REPO_ROOT = Path(__file__).resolve().parents[1]


def subprocess_env(**overrides: str) -> dict[str, str]:
    """``os.environ`` plus a ``PYTHONPATH`` pointing at the checkout under test.

    Use for any test that spawns a Python child which imports first-party code.
    The entries mirror pyproject's ``pythonpath`` and are derived from this
    file's own location — never from the working directory, and never from an
    installed package's ``__file__``, either of which can point outside the tree
    being tested. Prepended, not appended: the editable install's entry is
    already on the child's ``sys.path``.
    """
    inherited = os.environ.get("PYTHONPATH", "")
    entries = [str(REPO_ROOT / "apps" / "backend"), str(REPO_ROOT)]
    if inherited:
        entries.append(inherited)
    return {**os.environ, "PYTHONPATH": os.pathsep.join(entries), **overrides}


# --- The test database is checked once, before anything runs -----------------
#
# A misconfigured database used to surface as hundreds of identical skips (or,
# under TEST_DB_REQUIRED, failures) spread over the whole run. One line at the
# start says it better. Only the controlling process checks: xdist workers start
# their own sessions, and one answer is enough.
#: Fixtures that reach the real test database. A test that depends on one,
#: directly or not, must carry ``dbtest``: unmarked, it is skipped by ``make
#: test`` (no database) and deselected by ``make test-db-local``, so it runs
#: nowhere but CI.
DATABASE_FIXTURES = frozenset({"auth_app", "auth_backend"})


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    unmarked = [
        item.nodeid
        for item in items
        if DATABASE_FIXTURES & set(getattr(item, "fixturenames", ()))
        and item.get_closest_marker("dbtest") is None
    ]
    if unmarked:
        raise pytest.UsageError(
            "These tests use a database fixture "
            f"({', '.join(sorted(DATABASE_FIXTURES))}) but are not marked dbtest; "
            "add @pytest.mark.dbtest (or pytestmark):\n  " + "\n  ".join(unmarked)
        )


_PRODUCTION_PASSWORD_CONTEXT = None


def _install_cheap_password_context():
    """Patch ``serving.utils.password.pwd_context`` to minimal Argon2id cost once.

    Runs in :func:`pytest_configure` before test modules are imported during
    collection, so module-level fixture hashes (e.g. ``PASSWORD_HASH =
    hash_password(...)``) do not bake in production's 64 MiB cost. Returns the
    saved production context for :func:`production_password_context`.
    """
    global _PRODUCTION_PASSWORD_CONTEXT
    from serving.utils import password

    if _PRODUCTION_PASSWORD_CONTEXT is None:
        _PRODUCTION_PASSWORD_CONTEXT = password.pwd_context
        password.pwd_context = _PRODUCTION_PASSWORD_CONTEXT.copy(
            argon2__memory_cost=8, argon2__time_cost=1, argon2__parallelism=1
        )
        password._dummy_hash = None
    return _PRODUCTION_PASSWORD_CONTEXT


def pytest_configure(config: pytest.Config) -> None:
    # Every process (the controller and each xdist worker) runs this before any
    # test: the gateway the server tests start resolves its fence secret from
    # the environment, and it must be the secret the storage suites pass
    # explicitly (tests/fixtures/postgres.py, FENCE_SECRET).
    from tests.fixtures.postgres import FENCE_SECRET

    os.environ["ERASURE_FENCE_SECRET"] = FENCE_SECRET

    # Before any test module is imported: use cheap Argon2id for fixture hashes.
    _install_cheap_password_context()

    # Before any test builds an app: route compilation is shared between apps.
    from tests.fixtures import route_contexts

    route_contexts.install()


def pytest_sessionstart(session: pytest.Session) -> None:
    if hasattr(session.config, "workerinput"):
        return
    from tests.fixtures import postgres

    problem = postgres.configuration_problem()
    if problem:
        pytest.exit(f"Test database: {problem}", returncode=pytest.ExitCode.USAGE_ERROR)
    if not postgres.database_required() or "not dbtest" in session.config.option.markexpr:
        # Deselecting the database tier leaves nothing that may reach one; a
        # test that does fails on its own (TEST_DB_REQUIRED).
        return

    import asyncio

    async def _reachable() -> str | None:
        # The server, not the test database: the entry point creates and
        # prepares that one on first use.
        try:
            conn = await postgres.connect_maintenance(timeout=5)
        except (pytest.skip.Exception, pytest.fail.Exception) as exc:
            return str(exc)
        await conn.close()
        return None

    failure = asyncio.run(_reachable())
    if failure:
        pytest.exit(f"Test database: {failure}", returncode=pytest.ExitCode.USAGE_ERROR)


def pytest_collection() -> None:
    """Before any test module is imported, hold the run to this machine and off its databases."""
    # Not in pytest_configure: xdist's workers start after it, and must still find
    # the proxy variables, which ``install`` takes out of the environment.
    from tests.fixtures import offline, postgres

    offline.install()
    # A gateway that a test boots connects by itself, and may only log a refusal.
    # Its default, localhost:5432, may be a real deployment's database, and so may
    # an address this shell exports; in the test database its rows would stay. A
    # test that wants the test database sets DB_* itself, as the server suites do.
    os.environ.update(postgres.NO_DATABASE_ENV)


def pytest_sessionfinish(session: pytest.Session) -> None:
    migrations = sys.modules.get("tests.fixtures.migrations")
    if migrations is not None:
        migrations.drop_templates()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item: pytest.Item):
    """Let a test marked ``external``, and its fixtures, reach the network."""
    if item.get_closest_marker("external") is None:
        return (yield)
    from tests.fixtures import offline

    with offline.lifted():
        return (yield)


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    """Invalidate the cached ``Settings`` instance before/after each test.

    Several tests use ``monkeypatch.setenv`` to override settings-driven
    env vars (``ADMIN_TOKEN``, ``USER_AUTH_ENABLED``,
    ``SIGNUP_REQUIRE_EMAIL_VERIFICATION``, etc.).  Because
    ``serving.config.settings.get_settings`` is ``lru_cache``-d at the
    module level, the cached instance won't see per-test overrides
    unless we explicitly invalidate it.  Clearing here ensures the next
    call to ``get_settings()`` (e.g. inside ``verify_admin_access`` or
    ``is_user_auth_enabled``) reflects the current process environment.
    """
    from serving.config.distribution import get_distribution_config
    from serving.config.settings import get_settings

    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    yield
    get_settings.cache_clear()
    get_distribution_config.cache_clear()


@pytest.fixture(autouse=True)
def _reset_runtime_settings_singleton():
    """Reset the global ``RuntimeSettings`` singleton between tests.

    ``bootstrap.initialize()`` warms the singleton from the (possibly
    mocked) operational store; without this reset, a later test calling
    ``is_user_auth_enabled()`` reads stale Mock values from the previous
    test and 401s on requests that should be auth-disabled.
    """
    import serving.config.runtime_settings as rs_mod

    rs_mod._runtime_settings = None
    yield
    rs_mod._runtime_settings = None


@pytest.fixture(autouse=True)
def _reset_setup_state():
    """Forget first-run setup state between tests.

    ``bootstrap.initialize()`` records it in process memory; a test that leaves
    setup pending would make every later signup in the worker answer 503.
    """
    from serving.setup_state import reset_setup_state

    reset_setup_state()
    yield
    reset_setup_state()


@pytest.fixture(autouse=True)
def _forget_spend_ledgers():
    """Drop the spend ledgers a test leaves behind.

    A cost a test's store refused stays in its ledger, and every later
    application shutdown in the worker then waits 10 seconds trying to write it.
    """
    yield
    from serving import spend_ledger

    spend_ledger._LEDGERS.clear()


@pytest.fixture(autouse=True)
def _reset_report_only_policy():
    """Hold no alert for the daily report unless a test asks to.

    ``bootstrap.initialize()`` installs the policy in module state; left in
    place, a later test that captures alert history would see its circuit and
    credential pages held instead of sent.
    """
    from serving.observability.report_only import reset_report_only_policy

    reset_report_only_policy()
    yield
    reset_report_only_policy()


@pytest.fixture(autouse=True)
def _reset_app_config():
    """Forget database-backed configuration a previous test loaded.

    ``serving.config.app_config`` keeps what it loaded in module state and
    ``config_value`` serves it ahead of the environment, so a test that boots
    the gateway or loads rows must not hand them to the next one. The skipped
    model list and a requested restart are module state too — the latter would
    end the worker process at the next lifespan teardown.
    """
    from serving.config import app_config
    from serving.servers import idle_connection, model_availability, restart

    app_config.reset_state()
    idle_connection._forget_idle_timeout()
    model_availability.reset()
    restart.reset()
    yield
    app_config.reset_state()
    idle_connection._forget_idle_timeout()
    model_availability.reset()
    restart.reset()


@pytest.fixture(autouse=True)
def _reset_dynamic_keys_registry():
    """Clear the in-process provider-key adapter registry between tests.

    ``serving.adapters.dynamic_keys`` keeps a process-global registry of
    adapters and known providers populated during model registration.
    Tests that call ``bootstrap.initialize()`` or otherwise build
    adapters would otherwise leak entries between cases.
    """
    from serving.adapters import dynamic_keys

    dynamic_keys.reset()
    yield
    dynamic_keys.reset()


@pytest.fixture(autouse=True)
def _reset_provider_registry():
    """Clear the in-process custom provider definitions between tests.

    ``serving.adapters.provider_registry`` keeps them process-global, and a
    test that saves, restores or boots a provider definition registers it. Left
    registered, a later test reads that name as a custom provider, not as the
    unknown name it means (an OpenRouter pin, say), while the key registry,
    reset above, no longer knows it.
    """
    from serving.adapters import provider_registry

    provider_registry.reset()
    yield
    provider_registry.reset()


@pytest.fixture(scope="session")
def production_password_context():
    """Return the unpatched production Argon2id context for ``test_password.py``.

    :func:`pytest_configure` already installs the cheap Argon2id context before
    any test module is imported. A hash carries its own parameters, so one made
    at either cost still verifies. ``tests/unit/serving/utils/test_password.py``
    puts the production context back for its tests.
    """
    return _install_cheap_password_context()


@pytest.fixture(autouse=True)
def _reset_password_work_state():
    """Give each test the stand-in hash budget unspent.

    ``serving.utils.password`` spends Argon2id on names nobody holds only
    within a process-wide budget; a test that signs in with several unknown
    names must not leave the next one answered without the work.
    """
    from serving.utils.password import reset_password_work_state

    reset_password_work_state()
    yield
    reset_password_work_state()


@pytest.fixture(autouse=True)
def _reset_auth_failure_block():
    """Give each test an empty auth-failure blocklist.

    A wrong API key, admin token or internal token counts against its source
    in a process-wide table (``serving.utils.auth_failure_blocklist``), and
    the test client is one source: without this, the failures one test sends
    on purpose add up across the tests sharing its worker, until an unrelated
    one is answered 429.
    """
    from serving.utils.auth_failure_blocklist import reset_auth_failure_block_state

    reset_auth_failure_block_state()
    yield
    reset_auth_failure_block_state()


@pytest.fixture(autouse=True)
def _reset_unresolved_hosts():
    """Let each test's route rebuilds look up every host afresh.

    A rebuild that could not resolve a route's host refuses it again without a
    lookup for a minute (``serving.routing_runtime.specs``), in
    a process-wide table: without this, a name one test's stand-in resolver
    failed would stay unresolved for the next test in that worker. The table
    is empty until the module is imported, so a test that never imports it
    does not pay for the import here.
    """

    def forget() -> None:
        module = sys.modules.get("serving.routing_runtime.specs")
        if module is not None:
            module._reset_unresolved_host_state()

    forget()
    yield
    forget()


@pytest.fixture(autouse=True)
def _unhurried_structured_output_checks(monkeypatch):
    """Let every reply check against a ``response_format`` schema finish.

    The checks of one request share a few milliseconds
    (``serving.protocols.structured_output``), and on a loaded runner the
    thread can wait longer than that between two steps of an ordinary check,
    which then holds its reply only to being JSON: a test expecting a mismatch
    would fail at random. The tests of those limits set them again
    (``tests.fixtures.structured_output``).
    """
    from tests.fixtures.structured_output import lift_limits

    lift_limits(monkeypatch)


@pytest.fixture
def untraced():
    """Run the test with this thread's coverage tracer removed (``tests.fixtures.timing``).

    For tests that bound the CPU time of pure-Python work, or run long
    pure-Python loops, which the tracer inflates several times over. Lines
    such a test alone reaches no longer count toward coverage.
    """
    from tests.fixtures.timing import untraced as untraced_block

    with untraced_block():
        yield


@pytest.fixture(autouse=True)
def _reset_request_context():
    """Start each test with an empty request context, and restore it afterwards.

    ``serving.utils.context`` keeps the request context in a ``ContextVar``. A
    synchronous test runs in the worker's main context, so whatever it writes
    with ``req_ctx.set``/``update`` stays visible to every later test in that
    worker. pytest-asyncio runs each async test in a copy, so async tests cannot
    leak — but they still read what a sync test left behind. A leaked
    ``affinity_key`` is the costly one: a later test's ``FixedRouter`` pins all
    its weighted draws to whichever backend it drew first. Under
    ``--dist loadfile`` that needs the writer and the victim on one worker, and
    any new test file reshuffles which files share one, so it surfaces as a
    rare flake on an unrelated change.
    """
    from serving.utils import context as req_ctx

    saved = req_ctx.get()
    req_ctx.set({})
    yield
    req_ctx.set(saved)


@pytest.fixture
def consent_policy(monkeypatch):
    """A distribution using the existing consent timestamps and account flows."""
    from serving.auth import research_consent

    async def pending(store, account):
        if account.get("research_consent_at") is not None:
            return False
        return await store.get_research_consent_at(account["id"]) is None

    terms = {
        "en": {
            "header": "Updated today",
            "overview": "Example service",
            "data_use": ["Example policy"],
            "signup": {
                "kicker": "Before signup",
                "title": "Review the terms",
                "intro": "Read and accept",
                "confirmations": ["age", "terms", "extra"],
                "submit": "Continue",
            },
            "sign_in": {
                "kicker": "Before continuing",
                "title": "Account terms",
                "intro": "Read and accept",
                "confirmations": ["terms", "extra"],
                "submit": "Agree",
                "decline": "Sign out",
            },
            "notice": "Example notice",
            "items": [{"id": "extra", "title": "Extra", "body": ["Details"], "label": "Agree"}],
        }
    }
    monkeypatch.setattr(research_consent, "_policy", None)
    research_consent.register_consent_policy(
        terms=terms,
        refusal="Consent required",
        signup=lambda given: "research" if given else None,
        pending=pending,
        eligible=lambda consent, request: consent <= request,
    )
    return terms
