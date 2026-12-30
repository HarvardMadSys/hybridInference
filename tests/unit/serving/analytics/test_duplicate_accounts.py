"""Tests for the read-only account evidence gatherer."""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from serving.analytics import duplicate_accounts as dup
from serving.analytics.duplicate_accounts import cosine_similarity, weekly_profile

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def test_weekly_profile_and_cosine_similarity() -> None:
    monday_9 = datetime(2026, 11, 16, 9, 30, tzinfo=UTC)
    profile = weekly_profile(
        [monday_9, monday_9 + timedelta(days=7), monday_9 + timedelta(hours=1)]
    )

    assert len(profile) == 168
    assert profile[9] == 2
    assert profile[10] == 1
    assert cosine_similarity([1, 0], [1, 0]) == pytest.approx(1.0)
    assert cosine_similarity([1, 0], [0, 1]) == 0.0
    assert cosine_similarity([0, 0], [1, 1]) == 0.0


class _Conn:
    def __init__(self) -> None:
        self.executed: list[str] = []

    async def execute(self, sql: str) -> None:
        self.executed.append(sql)

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        return []


async def test_each_statement_is_given_what_is_left_of_the_budget() -> None:
    conn = _Conn()

    await dup._budgeted(conn, 30.0)("SELECT 1")

    [setting] = conn.executed
    remaining_ms = int(setting.rsplit(" ", 1)[1])
    assert 29_000 < remaining_ms <= 30_000


async def test_no_statement_starts_once_the_budget_is_spent() -> None:
    conn = _Conn()

    with pytest.raises(TimeoutError):
        await dup._budgeted(conn, 0.0)("SELECT 1")

    assert conn.executed == []


async def test_the_activity_is_added_off_the_event_loop_after_the_transaction() -> None:
    in_transaction = False
    added: list[tuple[bool, bool]] = []

    class Conn(_Conn):
        @asynccontextmanager
        async def transaction(self, **_kwargs: Any) -> Any:
            nonlocal in_transaction
            in_transaction = True
            yield
            in_transaction = False

    class Example:
        def __init__(self, accounts, **evidence):
            self.candidates = set(accounts)

        def add_activity(self, **kwargs):
            added.append((in_transaction, threading.current_thread() is threading.main_thread()))

        def report(self, **kwargs):
            return kwargs

    window = await dup.gather_duplicate_scan(Conn(), now=NOW, days=7, scan_factory=Example)

    assert added == [(False, False)]
    assert window.report(min_score=1, limit=2)["days"] == 7
