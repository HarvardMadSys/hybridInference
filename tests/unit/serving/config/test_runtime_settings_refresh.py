"""Runtime settings: the refresh loop, a cache that does not expire, environment import."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.config import runtime_settings as runtime_module
from serving.config.runtime_settings import (
    RUNTIME_SETTINGS_REGISTRY,
    RuntimeSettings,
    import_environment_values,
    init_runtime_settings,
)
from serving.config.settings import get_settings


def _store(rows: list[dict] | None = None) -> MagicMock:
    store = MagicMock()
    store.list_settings = AsyncMock(return_value=rows or [])
    store.get_setting = AsyncMock(return_value=None)
    return store


def _row(key: str, value: str, value_type: str) -> dict:
    return {"key": key, "value": value, "value_type": value_type}


@pytest.fixture
def clock(monkeypatch):
    """Control ``time.monotonic`` as RuntimeSettings sees it."""
    now = [1_000.0]
    monkeypatch.setattr(runtime_module.time, "monotonic", lambda: now[0])
    return now


@pytest.mark.asyncio
async def test_cached_values_do_not_expire(clock) -> None:
    runtime = RuntimeSettings(_store([_row("signup_enabled", "False", "bool")]), ttl=30.0)
    await runtime.refresh()

    clock[0] += 3_600

    assert runtime.get_cached("signup_enabled") == (True, False)


@pytest.mark.asyncio
async def test_is_user_auth_enabled_tracks_the_stored_value(monkeypatch, clock) -> None:
    """Regression: the cache used to lapse after 30 s and fail open to the environment."""
    from serving.servers.auth import is_user_auth_enabled

    monkeypatch.setenv("USER_AUTH_ENABLED", "false")
    get_settings.cache_clear()
    store = _store([_row("user_auth_enabled", "True", "bool")])
    runtime = init_runtime_settings(store)
    await runtime.refresh()

    clock[0] += 31  # past the TTL the cache used to expire at
    assert is_user_auth_enabled() is True

    store.list_settings.return_value = [_row("user_auth_enabled", "False", "bool")]
    await runtime.refresh()
    assert is_user_auth_enabled() is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "expected"),
    [("on", True), (" true ", True), ("Yes", True), ("off", False), ("0", False)],
)
async def test_a_stored_boolean_reads_as_every_spelling_a_restore_accepts(stored, expected):
    """A configuration restore stored the word the backup held, ``on`` included.

    Only ``true``, ``1`` and ``yes`` read as true, so ``user_auth_enabled``
    restored as ``on`` turned API-key authentication off.
    """
    runtime = RuntimeSettings(_store([_row("user_auth_enabled", stored, "bool")]))

    await runtime.refresh()

    assert runtime.get_cached("user_auth_enabled") == (True, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value_type", "text"),
    [("user_concurrency_free", "int", "five"), ("user_daily_quota_free", "float", "nan")],
)
async def test_an_unreadable_row_keeps_the_previous_value(key, value_type, text) -> None:
    store = _store([_row(key, "5", value_type)])
    runtime = RuntimeSettings(store)
    await runtime.refresh()

    store.list_settings.return_value = [_row(key, text, value_type)]
    await runtime.refresh()

    assert runtime.get_cached(key) == (True, 5)


@pytest.mark.asyncio
async def test_a_refresh_in_flight_does_not_undo_a_local_write() -> None:
    gate = asyncio.Event()
    store = _store([_row("user_auth_enabled", "False", "bool")])

    async def slow_list_settings():
        await gate.wait()
        return [_row("user_auth_enabled", "False", "bool")]

    store.list_settings = slow_list_settings
    runtime = RuntimeSettings(store)
    refresh = asyncio.create_task(runtime.refresh())
    await asyncio.sleep(0)

    runtime.set_cached("user_auth_enabled", True)  # an administrator's write
    gate.set()
    await refresh

    assert runtime.get_cached("user_auth_enabled") == (True, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [_row("user_auth_enabled", "False", "bool"), None])
async def test_a_read_in_flight_does_not_undo_a_local_write(stored) -> None:
    gate = asyncio.Event()

    async def slow_get_setting(_key):
        await gate.wait()
        return stored

    store = _store()
    store.get_setting = slow_get_setting
    runtime = RuntimeSettings(store)
    read = asyncio.create_task(runtime.get_bool("user_auth_enabled"))
    await asyncio.sleep(0)

    runtime.set_cached("user_auth_enabled", True)  # an administrator's write
    gate.set()

    assert await read is True
    assert runtime.get_cached("user_auth_enabled") == (True, True)


@pytest.mark.asyncio
async def test_the_refresh_loop_runs_until_stopped() -> None:
    store = _store([_row("signup_enabled", "False", "bool")])
    runtime = RuntimeSettings(store)

    runtime.start_refresh(interval_seconds=0.01)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if store.list_settings.await_count >= 2:
            break
    await runtime.stop_refresh()

    assert store.list_settings.await_count >= 2
    assert runtime.get_cached("signup_enabled") == (True, False)


@pytest.mark.asyncio
async def test_seconds_since_refresh_tracks_start_and_successful_refreshes_only(clock) -> None:
    store = _store([_row("experiments_enabled", "True", "bool")])
    runtime = RuntimeSettings(store)

    # Before refresh or start_refresh: None (not falsely stale in unit tests).
    assert runtime.seconds_since_refresh() is None

    # start_refresh() initializes the baseline so the first 10s after boot are not stale.
    runtime.start_refresh(interval_seconds=60.0)
    try:
        assert runtime.seconds_since_refresh() == 0.0
        clock[0] += 10.0
        assert runtime.seconds_since_refresh() == 10.0

        # A failed refresh must not reset the freshness timestamp.
        store.list_settings = AsyncMock(side_effect=RuntimeError("db down"))
        clock[0] += 55.0
        with pytest.raises(RuntimeError, match="db down"):
            await runtime.refresh()
        assert runtime.seconds_since_refresh() == 65.0

        # A successful refresh resets the age back to 0.
        store.list_settings = AsyncMock(return_value=[_row("experiments_enabled", "False", "bool")])
        await runtime.refresh()
        assert runtime.seconds_since_refresh() == 0.0
        assert runtime.get_cached("experiments_enabled") == (True, False)
    finally:
        await runtime.stop_refresh()


# --- environment import ------------------------------------------------------


class _Connection:
    """Applies the import query's ON CONFLICT DO NOTHING to a dict."""

    def __init__(self, table: dict[str, tuple[str, str]]) -> None:
        self.table = table
        self.queries: list[str] = []

    async def fetch(self, sql, keys, values, types):
        self.queries.append(sql)
        added = []
        for key, value, value_type in zip(keys, values, types, strict=True):
            if key not in self.table:
                self.table[key] = (value, value_type)
                added.append({"key": key})
        return added


class _Pool:
    def __init__(self, table: dict[str, tuple[str, str]] | None = None) -> None:
        self.connection = _Connection({} if table is None else table)

    def acquire(self):
        connection = self.connection

        class _Acquired:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *exc_info):
                return False

        return _Acquired()


@pytest.fixture
def clean_runtime_env(monkeypatch):
    """Remove every spelling of every runtime setting's variable."""
    names = {key.upper() for key in RUNTIME_SETTINGS_REGISTRY}
    for variable in list(os.environ):
        if variable.upper() in names:
            monkeypatch.delenv(variable, raising=False)


@pytest.mark.asyncio
async def test_import_skips_blank_invalid_and_out_of_range_values(
    monkeypatch, clean_runtime_env
) -> None:
    monkeypatch.setenv("LOG_FULL_PAYLOAD", "   ")
    monkeypatch.setenv("SIGNUP_ENABLED", "maybe")
    monkeypatch.setenv("USER_CONCURRENCY_FREE", "0")  # min is 1
    monkeypatch.setenv("ROUTEWISE_BUDGET_ALPHA", "1.5")  # max is 1.0
    monkeypatch.setenv("USER_DAILY_QUOTA_FREE", "nan")  # compares false with every bound
    monkeypatch.setenv("USER_DAILY_QUOTA_PRO", "inf")  # has a min, no max
    pool = _Pool()

    assert await import_environment_values(pool) == []
    assert pool.connection.queries == []


@pytest.mark.asyncio
async def test_import_never_replaces_a_stored_value(monkeypatch, clean_runtime_env) -> None:
    monkeypatch.setenv("USER_AUTH_ENABLED", "true")
    monkeypatch.setenv("SIGNUP_ENABLED", "true")
    pool = _Pool({"user_auth_enabled": ("False", "bool")})

    imported = await import_environment_values(pool)

    assert imported == ["signup_enabled"]
    assert pool.connection.table["user_auth_enabled"] == ("False", "bool")
    # Twice is the same as once.
    assert await import_environment_values(pool) == []


@pytest.mark.asyncio
async def test_import_finds_a_lower_case_variable_settings_reads(
    monkeypatch, clean_runtime_env
) -> None:
    """``signup_enabled=false`` in .env turns signup off; trimming .env must not reopen it.

    ``Settings`` matches variable names case-insensitively, so that value is in
    force. The import used to look for the upper-case name only, store nothing,
    and leave signup to reopen once the line was deleted.
    """
    monkeypatch.setenv("signup_enabled", "false")
    get_settings.cache_clear()
    assert (
        RuntimeSettings._fallback("signup_enabled", RUNTIME_SETTINGS_REGISTRY["signup_enabled"])
        is False
    )
    pool = _Pool()

    assert await import_environment_values(pool) == ["signup_enabled"]
    assert pool.connection.table["signup_enabled"] == ("False", "bool")


@pytest.mark.asyncio
async def test_a_failed_read_serves_the_last_value_and_is_not_repeated_at_once(clock) -> None:
    # Once refreshes had failed for the TTL, every read went to the database and
    # raised, though the last value was in memory.
    store = _store([_row("force_chat_completions_streaming", "True", "bool")])
    runtime = RuntimeSettings(store)
    await runtime.refresh()
    store.get_setting.side_effect = OSError("down")

    clock[0] += 31
    assert await runtime.get_bool("force_chat_completions_streaming") is True
    assert await runtime.get_bool("force_chat_completions_streaming") is True
    assert store.get_setting.await_count == 1

    # Retried soon, not after another TTL: the store's answer counts again.
    store.get_setting.side_effect = None
    store.get_setting.return_value = _row("force_chat_completions_streaming", "False", "bool")
    clock[0] += runtime_module.FAILED_READ_RETRY_SECONDS
    assert await runtime.get_bool("force_chat_completions_streaming") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("dropped", [False, True])
async def test_a_failed_read_with_no_value_in_memory_raises(clock, dropped) -> None:
    store = _store([_row("log_synthetic_probes", "True", "bool")])
    runtime = RuntimeSettings(store)
    if dropped:  # Forgotten after a write: the old value must not come back.
        await runtime.refresh()
        runtime.invalidate_key("log_synthetic_probes")
    store.get_setting.side_effect = OSError("down")

    with pytest.raises(OSError, match="down"):
        await runtime.get_bool("log_synthetic_probes")


@pytest.mark.asyncio
async def test_a_stored_value_that_does_not_parse_is_not_a_failed_read(clock) -> None:
    store = _store([_row("user_concurrency_free", "5", "int")])
    runtime = RuntimeSettings(store)
    await runtime.refresh()
    store.get_setting.return_value = _row("user_concurrency_free", "five", "int")
    clock[0] += 31

    with pytest.raises(ValueError):
        await runtime.get_int("user_concurrency_free")


@pytest.mark.asyncio
async def test_a_value_written_during_a_failed_read_wins_over_the_older_one(clock) -> None:
    store = _store([_row("log_synthetic_probes", "True", "bool")])
    runtime = RuntimeSettings(store)
    await runtime.refresh()
    clock[0] += 31

    async def fail_after_a_write(key):
        runtime.set_cached(key, False)
        raise OSError("down")

    store.get_setting = fail_after_a_write

    assert await runtime.get_bool("log_synthetic_probes") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read", "key"),
    [
        ("get_choice", "playground_min_role"),
        *(
            ("get_float", f"user_daily_quota_{role}")
            for role in ("free", "pro", "internal", "admin")
        ),
    ],
)
async def test_a_setting_that_gates_access_or_is_copied_to_keys_still_fails_closed(
    clock, read, key
) -> None:
    store = _store()
    runtime = RuntimeSettings(store)
    await runtime.refresh()
    store.get_setting.side_effect = OSError("down")
    clock[0] += 31

    with pytest.raises(OSError, match="down"):
        await getattr(runtime, read)(key)


@pytest.mark.asyncio
async def test_listing_reads_every_setting_with_one_query() -> None:
    store = _store(
        [
            _row("user_concurrency_free", "7", "int"),
            _row("user_concurrency_pro", "five", "int"),
        ]
    )
    runtime = RuntimeSettings(store)

    values = {item["key"]: item["value"] for item in await runtime.list_all()}

    assert values.keys() == RUNTIME_SETTINGS_REGISTRY.keys()
    assert values["user_concurrency_free"] == 7
    assert values["user_concurrency_pro"] == "five"  # Unreadable: shown as stored.
    assert values["user_concurrency_admin"] == 0
    assert store.list_settings.await_count == 1
    store.get_setting.assert_not_awaited()
