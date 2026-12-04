"""``python -m serving.auth.rotate_user_keys``, without a database."""

from __future__ import annotations

import contextlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.auth import rotate_user_keys as cli
from serving.servers.auth import decrypt_api_key, hash_api_key


def _row(prefix: str, account: str | None, role: str | None, service: bool = False) -> dict:
    return {
        "account_id": account,
        "key_prefix": prefix,
        "role": role,
        "is_service_account": service,
    }


ROWS = [
    _row("hyi-free0001", "u1", "free"),
    _row("hyi-free0002", "u1", "free"),
    _row("hyi-pro00001", "u2", "pro"),
    _row("hyi-intern01", "u3", "internal"),
    _row("hyi-admin001", "u4", "admin"),
    _row("hyi-svc00001", "u5", "free", service=True),
    _row("hyi-orphan01", None, None),
]


@pytest.fixture(autouse=True)
def _key_secret(monkeypatch):
    from serving.config import settings as settings_module

    # The stored settings are the database's; these tests have the environment only.
    monkeypatch.setattr(cli, "load_stored_settings", lambda: False)

    monkeypatch.setenv("API_KEY_SECRET", "unit-test-api-key-secret")
    settings_module.get_settings.cache_clear()
    yield
    settings_module.get_settings.cache_clear()


def _rotated(candidates):
    return [c.key_prefix for c in candidates if c.skip_reason is None]


class TestClassify:
    def test_rotates_only_end_users_by_default(self):
        candidates = cli.classify(ROWS, include_internal=False, only=set())
        assert _rotated(candidates) == ["hyi-free0001", "hyi-free0002", "hyi-pro00001"]
        reasons = {c.key_prefix: c.skip_reason for c in candidates}
        assert reasons["hyi-intern01"] == "internal account"
        assert reasons["hyi-admin001"] == "admin account"
        assert reasons["hyi-svc00001"] == "service account"
        assert reasons["hyi-orphan01"] == "no account"

    def test_include_internal_still_skips_keys_without_an_account(self):
        candidates = cli.classify(ROWS, include_internal=True, only=set())
        assert "hyi-orphan01" not in _rotated(candidates)
        assert len(_rotated(candidates)) == 6

    def test_only_prefix(self):
        candidates = cli.classify(ROWS, include_internal=False, only={"hyi-pro00001"})
        assert _rotated(candidates) == ["hyi-pro00001"]

    def test_only_prefix_does_not_override_the_internal_filter(self):
        candidates = cli.classify(ROWS, include_internal=False, only={"hyi-admin001"})
        assert _rotated(candidates) == []


def test_plan_counts_keys_accounts_and_skips():
    lines = cli.describe_plan(cli.classify(ROWS, include_internal=False, only=set()))
    assert lines[0] == "Active keys: 7."
    assert lines[1] == "To rotate: 3 keys of 2 accounts."
    assert "  free: 2" in lines and "  pro: 1" in lines
    assert "  admin account: 1" in lines and "  service account: 1" in lines


def _store(rotate_result=None, *, rotate_side_effect=None) -> MagicMock:
    store = MagicMock()
    store.rotate_key = AsyncMock(return_value=rotate_result, side_effect=rotate_side_effect)
    store.log_admin_action = AsyncMock()
    return store


class TestRotate:
    async def test_rotates_like_regenerate_and_audits(self):
        store = _store({"id": 1, "created_at": None, "old_key_prefix": "x"})
        candidates = cli.classify(ROWS, include_internal=False, only=set())

        outcome = await cli.rotate(store, candidates)

        assert outcome.rotated == 3 and not outcome.failed and not outcome.vanished
        assert [c.args for c in store.rotate_key.await_args_list] == [
            ("u1", "hyi-free0001"),
            ("u1", "hyi-free0002"),
            ("u2", "hyi-pro00001"),
        ]
        kwargs = store.rotate_key.await_args_list[0].kwargs
        new_key = decrypt_api_key(kwargs["api_key_encrypted"])
        assert new_key.startswith("hyi-")
        assert kwargs["new_key_prefix"] == new_key[:12]
        assert kwargs["new_key_hash"] == hash_api_key(new_key)

        audit = store.log_admin_action.await_args_list[0].kwargs
        assert audit["action"] == "regenerate_key"
        assert audit["actor"].type == "system"
        assert audit["target"].id == "u1"
        assert audit["details"]["bulk_rotation"] is True
        assert audit["details"]["old_key_prefix"] == "hyi-free0001"
        assert audit["details"]["new_key_prefix"] == kwargs["new_key_prefix"]

    async def test_every_key_gets_a_distinct_secret(self):
        store = _store({"id": 1, "created_at": None, "old_key_prefix": "x"})
        await cli.rotate(store, cli.classify(ROWS, include_internal=True, only=set()))
        hashes = [c.kwargs["new_key_hash"] for c in store.rotate_key.await_args_list]
        assert len(set(hashes)) == len(hashes) == 6

    async def test_a_key_gone_meanwhile_is_reported_not_audited(self):
        store = _store(None)
        candidates = cli.classify(ROWS, include_internal=False, only={"hyi-pro00001"})

        outcome = await cli.rotate(store, candidates)

        assert outcome.rotated == 0 and outcome.vanished == ["hyi-pro00001"]
        store.log_admin_action.assert_not_awaited()

    async def test_a_failure_is_recorded_and_the_run_goes_on(self):
        ok = {"id": 1, "created_at": None, "old_key_prefix": "x"}
        store = _store(rotate_side_effect=[RuntimeError("boom"), ok, ok])

        outcome = await cli.rotate(store, cli.classify(ROWS, include_internal=False, only=set()))

        assert outcome.rotated == 2
        assert outcome.failed == [("hyi-free0001", "RuntimeError: boom")]
        lines = cli.describe_outcome(outcome)
        assert any("FAILED" in line for line in lines)
        assert "--only-prefix hyi-free0001" in lines[-1]

    async def test_an_audit_failure_does_not_undo_the_rotation(self):
        store = _store({"id": 1, "created_at": None, "old_key_prefix": "x"})
        store.log_admin_action.side_effect = RuntimeError("audit down")
        candidates = cli.classify(ROWS, include_internal=False, only={"hyi-pro00001"})

        outcome = await cli.rotate(store, candidates)

        assert outcome.rotated == 1 and len(outcome.audit_failed) == 1


class _Conn:
    async def fetch(self, sql: str, *args: Any) -> list[dict]:
        assert "FROM api_keys" in sql and "status = 'active'" in sql
        return ROWS


class _Pool:
    @contextlib.asynccontextmanager
    async def acquire(self):
        yield _Conn()

    async def close(self) -> None:
        pass


@pytest.fixture
def database(monkeypatch):
    import asyncpg

    from serving.storage import postgres_operational

    store = _store({"id": 1, "created_at": None, "old_key_prefix": "x"})
    monkeypatch.setattr(asyncpg, "create_pool", AsyncMock(return_value=_Pool()))
    monkeypatch.setattr(postgres_operational, "PostgresOperationalStore", lambda _pool: store)
    for name, value in {
        "DB_HOST": "localhost",
        "DB_NAME": "db",
        "DB_USER": "u",
        "DB_PASSWORD": "p",
    }.items():
        monkeypatch.setenv(name, value)
    return store


class TestMain:
    def test_loads_the_stored_settings_before_checking_the_secret(self, database, monkeypatch):
        order: list[str] = []
        monkeypatch.setattr(cli, "load_stored_settings", lambda: order.append("load") or True)
        real_check = cli.check_key_secret
        monkeypatch.setattr(cli, "check_key_secret", lambda: (order.append("check"), real_check()))
        assert cli.main([]) == 0
        assert order == ["load", "check"]

    def test_dry_run_changes_nothing(self, database, capsys):
        assert cli.main([]) == 0
        database.rotate_key.assert_not_awaited()
        assert "Dry run" in capsys.readouterr().out

    def test_apply_needs_the_count_typed(self, database):
        assert cli.main(["--apply"], confirm=lambda _n: False) == 1
        database.rotate_key.assert_not_awaited()

    def test_apply_rotates_after_confirmation(self, database, capsys):
        asked: list[int] = []
        assert cli.main(["--apply"], confirm=lambda n: asked.append(n) or True) == 0
        assert asked == [3]
        assert database.rotate_key.await_count == 3
        assert "Rotated 3 keys" in capsys.readouterr().out

    def test_yes_skips_the_prompt(self, database):
        def _never(_n):
            raise AssertionError("prompted")

        assert cli.main(["--apply", "--yes"], confirm=_never) == 0

    def test_missing_secret_stops_before_the_database(self, monkeypatch, database, capsys):
        from serving.config import settings as settings_module

        monkeypatch.setenv("API_KEY_SECRET", "")
        settings_module.get_settings.cache_clear()
        assert cli.main(["--apply", "--yes"]) == 1
        database.rotate_key.assert_not_awaited()
        assert "API_KEY_SECRET" in capsys.readouterr().err
