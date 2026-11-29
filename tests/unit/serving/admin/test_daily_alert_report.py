"""Unit tests for the daily alert report's pure parts and its guards.

How a card reads, which rows become lines, and when a run does nothing. The SQL,
the watermark and the once-a-day reporting are covered by
``tests/integration/serving/admin/test_daily_alert_report_postgres.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from serving.admin import daily_alert_report as report
from serving.admin.daily_alert_report import HeldLine, OtherLine, card, held_lines, other_lines
from serving.observability.alert_config import DailyReport

UNTIL = datetime(2026, 11, 29, 13, 23, tzinfo=UTC)
SINCE = UNTIL - timedelta(days=1)


def _held_row(reason: str, key: str, held: int, incidents: int = 1) -> dict[str, Any]:
    return {
        "reason": reason,
        "alert_type": key.split(":", 1)[0],
        "alert_key": key,
        "held": held,
        "incidents": incidents,
        "first_at": SINCE + timedelta(hours=2),
        "last_at": SINCE + timedelta(hours=5),
    }


def test_held_rows_become_lines_under_their_category() -> None:
    lines = held_lines(
        [
            _held_row("report_only_credential", "circuit_open:glm-5.3-flash:zai-api", 84, 2),
            _held_row("report_only_concurrency", "circuit_open:standard:staging-api", 3),
            _held_row("type_muted", "circuit_open:other:api", 9),
        ]
    )
    assert [(line.category, line.alert_key, line.held) for line in lines] == [
        ("credential", "circuit_open:glm-5.3-flash:zai-api", 84),
        ("concurrency", "circuit_open:standard:staging-api", 3),
    ]


def test_other_rows_keep_only_types_that_did_something_most_paged_first() -> None:
    rows = [
        {"alert_type": "fivexx_rate", "incidents": 3, "paged": 3, "failed": 0, "held_back": 0},
        {"alert_type": "upstream_auth", "incidents": 0, "paged": 0, "failed": 0, "held_back": 0},
        {"alert_type": "circuit_open", "incidents": 9, "paged": 12, "failed": 1, "held_back": 4},
    ]
    assert [line.alert_type for line in other_lines(rows)] == ["circuit_open", "fivexx_rate"]


def test_a_card_lists_each_category_then_the_other_types() -> None:
    held = [
        HeldLine(
            "credential",
            "circuit_open",
            "circuit_open:glm-5.3-flash:zai-api",
            84,
            2,
            SINCE + timedelta(hours=2),
            SINCE + timedelta(hours=5),
        ),
        HeldLine(
            "credential",
            "upstream_auth",
            "upstream_auth:qwen3.6-35b:staging-api",
            7,
            1,
            SINCE,
            SINCE,
        ),
    ]
    others = [OtherLine("circuit_open", 9, 12, 1, 4), OtherLine("fivexx_rate", 3, 3, 0, 0)]
    context = card(held, others, since=SINCE, until=UNTIL, categories=["concurrency", "credential"])
    assert context["window"] == "2026-11-28 13:23 UTC to 2026-11-29 13:23 UTC"
    assert context["concurrency (held)"] == "nothing held"
    assert context["credential (held)"] == "91 firings held across 2 alerts"
    assert context["credential 1"] == (
        "circuit_open:glm-5.3-flash:zai-api: 2 incidents, 84 firings, "
        "2026-11-28 15:23 UTC to 2026-11-28 18:23 UTC"
    )
    assert context["credential 2"] == (
        "upstream_auth:qwen3.6-35b:staging-api: 1 incident, 7 firings, at 2026-11-28 13:23 UTC"
    )
    assert context["other alerts"] == "2 types, 15 paged"
    assert context["other 1"] == (
        "circuit_open: 9 incidents, 12 paged, 1 not delivered, 4 not paged (muted, snoozed or held back)"
    )
    assert context["other 2"] == "fivexx_rate: 3 incidents, 3 paged"
    assert "best effort" in context["note"]


def test_a_quiet_day_still_makes_a_card() -> None:
    context = card([], [], since=SINCE, until=UNTIL, categories=["credential"])
    assert context["credential (held)"] == "nothing held"
    assert context["other alerts"] == "none"
    assert "concurrency (held)" not in context


def test_long_sections_are_cut_and_counted() -> None:
    held = [
        HeldLine("concurrency", "circuit_open", f"circuit_open:m{i}:api", 1, 1, None, None)
        for i in range(report.MAX_LISTED + 3)
    ]
    context = card(held, [], since=SINCE, until=UNTIL, categories=["concurrency"])
    assert f"concurrency {report.MAX_LISTED}" in context
    assert f"concurrency {report.MAX_LISTED + 1}" not in context
    assert context["concurrency more"].startswith("3 more")


async def test_a_run_does_nothing_without_a_channel_or_history(monkeypatch) -> None:
    pool = MagicMock()
    monkeypatch.setattr(report, "configured_sink", lambda: None)
    assert await report.run_report(pool, DailyReport()) == {}
    monkeypatch.setattr(report, "configured_sink", lambda: object())
    monkeypatch.setattr(report, "_history_scope", lambda: None)
    assert await report.run_report(pool, DailyReport()) == {}
    assert await report.run_report(pool, DailyReport(enabled=False)) == {}
    pool.acquire.assert_not_called()


class _Conn:
    def __init__(self, *, locked: bool, last: datetime | None = None) -> None:
        self.locked = locked
        self.last = last
        self.executed: list[str] = []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "pg_try_advisory_lock" in sql:
            return self.locked
        if "admin_audit_log" in sql:
            return self.last
        raise AssertionError(sql)

    async def fetch(self, sql: str, *args: Any) -> list:
        raise AssertionError("nothing is read")

    async def execute(self, sql: str, *args: Any) -> None:
        self.executed.append(sql)


class _Pool:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Acquire:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Acquire()


@pytest.mark.parametrize(
    "conn",
    [
        pytest.param(_Conn(locked=False), id="another-replica-holds-the-lock"),
        pytest.param(_Conn(locked=True, last=UNTIL - timedelta(hours=3)), id="sent-recently"),
    ],
)
async def test_a_run_skips_when_another_replica_has_it(monkeypatch, conn) -> None:
    monkeypatch.setattr(report, "configured_sink", lambda: object())
    monkeypatch.setattr(report, "_history_scope", lambda: ("dep", "production"))
    assert await report.run_report(_Pool(conn), DailyReport(), now=UNTIL) is None
    if conn.locked:
        assert any("pg_advisory_unlock" in sql for sql in conn.executed)


def test_the_job_is_registered_daily_at_the_configured_hour() -> None:
    scheduler = MagicMock()
    report.register_report_job(scheduler, MagicMock(), DailyReport(hour_utc=6))
    trigger = scheduler.add_job.call_args.kwargs["trigger"]
    assert str(trigger.fields[trigger.FIELD_NAMES.index("hour")]) == "6"
    assert str(trigger.fields[trigger.FIELD_NAMES.index("minute")]) == str(report.RUN_MINUTE)
    scheduler = MagicMock()
    report.register_report_job(scheduler, MagicMock(), DailyReport(enabled=False))
    scheduler.add_job.assert_not_called()
