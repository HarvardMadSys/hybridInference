"""An account's past month of portraits: its numbers and the model-written summary.

The SQL runs against PostgreSQL in
``tests/integration/serving/admin/test_user_portrait_summaries_postgres.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.admin import user_portrait_summaries as ups, user_portraits as up
from serving.servers.routers.admin import usage_insights

TODAY = date(2026, 12, 3)
WRITTEN = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _row(day: date, status: str = "ok", **kw) -> dict:
    row = {
        "day": day,
        "status": status,
        "stats": {"requests": 10, "cost_usd": 1.5},
        "portrait": "A student." if status == "ok" else None,
        "summary": "- fixed a parser" if status == "ok" else None,
        "topics": [],
        "labels": [],
        "risk": "none" if status == "ok" else None,
        "concerns": None,
        "generated_at": datetime(day.year, day.month, day.day, 23, tzinfo=UTC),
    }
    row.update(kw)
    return row


def _conn(rows, *, spend=None, summary=None, api_key: str | None = "sk-x") -> MagicMock:
    """A connection that answers the module's queries by the table they read."""

    async def _fetch(sql, *args):
        if "site_settings" in sql:
            return [{"key": "usage_insights_api_key", "value": api_key}] if api_key else []
        return rows

    async def _fetchrow(sql, *args):
        if "user_daily_cost" in sql:
            return spend
        if "user_portrait_summaries" in sql:
            return summary
        raise AssertionError(sql)

    conn = MagicMock()
    conn.fetch = AsyncMock(side_effect=_fetch)
    conn.fetchrow = AsyncMock(side_effect=_fetchrow)
    conn.execute = AsyncMock()
    return conn


def test_the_period_is_the_latest_thirty_days_today_included():
    start, end = ups.period(TODAY)
    assert (start, end) == (date(2026, 11, 4), TODAY)
    assert (end - start).days + 1 == ups.PERIOD_DAYS


class TestPeriodStats:
    def test_every_day_from_the_spend_counter_and_the_rest_from_the_portraits(self):
        rows = [
            _row(date(2026, 11, 30), risk="high", topics=["rust", "ci"]),
            _row(
                date(2026, 12, 1),
                risk="low",
                topics=["rust", "rust"],
                # The driver may hand JSONB over as text.
                stats=json.dumps({"models": [{"model": "glm-5.1", "requests": 7}]}),
            ),
            _row(
                date(2026, 12, 2),
                "no_content",
                topics=["ci"],
                stats={
                    "models": [
                        {"model": "glm-5.1", "requests": 3},
                        {"model": "kimi-k2", "requests": 20},
                    ]
                },
            ),
        ]
        stats = ups.period_stats(rows, {"active_days": 18, "cost_usd": 85.2, "requests": 23_400})
        assert stats == {
            "active_days": 18,
            "cost_usd": 85.2,
            "requests": 23_400,
            "portrayed_days": 3,
            # Only portraits with content carry a risk.
            "risk_days": {"none": 0, "low": 1, "medium": 0, "high": 1},
            # A topic counts once a day; ties go by name.
            "topics": [{"topic": "ci", "days": 2}, {"topic": "rust", "days": 2}],
            "models": [
                {"model": "kimi-k2", "requests": 20},
                {"model": "glm-5.1", "requests": 10},
            ],
        }

    def test_no_activity_is_all_zero(self):
        stats = ups.period_stats([], None)
        assert stats["active_days"] == stats["requests"] == stats["portrayed_days"] == 0
        assert stats["cost_usd"] == 0.0
        assert stats["topics"] == stats["models"] == []


class TestBuildContent:
    def test_the_content_carries_the_numbers_the_latest_portrait_and_every_day(self):
        rows = [
            _row(date(2026, 11, 30), portrait="An early guess.", labels=["student"]),
            _row(
                date(2026, 12, 1),
                risk="medium",
                topics=["scraping"],
                concerns="Scrapes a site.",
                portrait="A data engineer.",
                labels=["data engineer", "batch pipeline"],
                stats={"requests": 412, "cost_usd": 3.5, "prompt_tokens": 1000, "active_hours": 7},
            ),
            _row(date(2026, 12, 2), "no_content"),
            _row(date(2026, 12, 3), "error"),
        ]
        start, end = ups.period(TODAY)
        content = ups.build_content(
            start, end, ups.period_stats(rows, {"active_days": 5, "cost_usd": 9.0}), rows
        )
        assert "Period (UTC): 2026-11-04 to 2026-12-03 (30 days)" in content
        assert '"active_days": 5' in content
        assert "Days with a portrait: 4" in content
        # The latest portrait with content, and its labels.
        assert "Latest portrait (2026-12-01): A data engineer." in content
        assert "Current labels: data engineer, batch pipeline" in content
        assert (
            "### 2026-12-01 · risk: medium · 412 requests · $3.50 · 1000 tokens · 7h active"
            in content
        )
        assert "Topics: scraping\nConcerns: Scrapes a site.\n- fixed a parser" in content
        assert "### 2026-12-02 · stats only (no stored prompts)" in content
        assert "### 2026-12-03 · analysis failed (stats only)" in content
        # Oldest first.
        assert content.index("### 2026-11-30") < content.index("### 2026-12-03")

    def test_the_oldest_summaries_are_left_out_first_when_it_is_too_long(self, monkeypatch):
        monkeypatch.setattr(ups, "MAX_CONTENT_CHARS", 3_000)
        rows = [
            _row(TODAY - timedelta(days=i), summary=f"day {i} " + "x" * 5_000)
            for i in range(5, -1, -1)
        ]
        start, end = ups.period(TODAY)
        content = ups.build_content(start, end, ups.period_stats(rows, None), rows)
        assert len(content) <= 3_000
        # Each day's summary is cut, and the oldest ones give way.
        assert "day 5 " not in content
        assert "(summary left out for length)" in content
        assert "day 0 " + "x" * 10 in content
        # Every day keeps its header.
        for i in range(6):
            assert f"### {(TODAY - timedelta(days=i)).isoformat()}" in content

    def test_a_long_day_summary_is_cut(self):
        rows = [_row(TODAY, summary="y" * 5_000)]
        start, end = ups.period(TODAY)
        content = ups.build_content(start, end, ups.period_stats(rows, None), rows)
        assert "y" * ups.MAX_DAY_SUMMARY_CHARS + " …" in content
        assert "y" * (ups.MAX_DAY_SUMMARY_CHARS + 1) not in content


class TestParseSummary:
    def test_reads_a_fenced_answer_and_bounds_it(self):
        text = "```json\n" + json.dumps(
            {
                "overview": "  A student building a Rust CLI. ",
                "summary": ["Parser work 2026-11-30 to 2026-12-02", 3, "Quiet since"],
                "risk": "SEVERE",
                "concerns": "  ",
            }
        )
        text += "\n```"
        assert ups.parse_summary(text) == {
            "overview": "A student building a Rust CLI.",
            "summary": "- Parser work 2026-11-30 to 2026-12-02\n- Quiet since",
            "risk": "none",
            "concerns": None,
        }

    def test_keeps_a_known_risk_and_its_concerns(self):
        result = ups.parse_summary(
            '{"overview": "x", "summary": "- a", "risk": "High", "concerns": "Resells."}'
        )
        assert (result["risk"], result["concerns"], result["summary"]) == (
            "high",
            "Resells.",
            "- a",
        )

    @pytest.mark.parametrize("text", ["no json here", '{"summary": "- a"}', '{"overview": " "}'])
    def test_an_unusable_answer_is_refused(self, text):
        with pytest.raises(ValueError):
            ups.parse_summary(text)


class TestMonthView:
    @pytest.mark.asyncio
    async def test_counts_the_portraits_written_after_the_summary(self):
        summary = {
            "period_start": date(2026, 11, 3),
            "period_end": date(2026, 12, 2),
            "days": 2,
            "overview": "A student.",
            "summary": None,
            "risk": "none",
            "concerns": None,
            "model": "glm-5.1",
            "generated_by": "admin-1",
            "generated_at": WRITTEN,
        }
        rows = [_row(date(2026, 12, 1)), _row(date(2026, 12, 2)), _row(TODAY)]
        conn = _conn(rows, spend={"active_days": 3}, summary=summary)
        view = await ups.month_view(conn, "u-1", TODAY)
        assert view["period_start"] == date(2026, 11, 4)
        assert view["period_end"] == TODAY
        assert view["summary"] == summary
        # 12-02 and 12-03 were written after noon on 12-02.
        assert view["newer_days"] == 2
        assert view["stats"]["active_days"] == 3
        portraits_sql, user_id, start, end = conn.fetch.await_args.args
        assert "FROM user_portraits" in portraits_sql
        assert (user_id, start, end) == ("u-1", date(2026, 11, 4), TODAY)
        # user_daily_cost keeps the day as ISO text.
        spend_args = conn.fetchrow.await_args_list[0].args
        assert spend_args[1:] == ("u-1", "2026-11-04", "2026-12-03")

    @pytest.mark.asyncio
    async def test_no_summary_yet(self):
        view = await ups.month_view(_conn([_row(TODAY)]), "u-1", TODAY)
        assert (view["summary"], view["newer_days"]) == (None, 0)


class TestWriteSummary:
    @pytest.mark.asyncio
    async def test_nothing_is_sent_without_a_key_or_a_portrait_with_content(self):
        with pytest.raises(up.PortraitsUnavailable):
            await ups.prepare_summary(_conn([_row(TODAY)], api_key=None), "u-1", TODAY)
        with pytest.raises(ups.NothingToSummarize):
            await ups.prepare_summary(
                _conn([_row(TODAY, "no_content"), _row(TODAY, "error")]), "u-1", TODAY
            )

    @pytest.mark.asyncio
    async def test_the_answer_is_stored_as_the_accounts_summary(self, monkeypatch):
        calls = []

        async def _fake(api_key, model, content, **kwargs):
            calls.append((api_key, model, content, kwargs))
            return json.dumps({"overview": "A student.", "summary": "- a", "risk": "low"})

        monkeypatch.setattr(usage_insights, "_call_analysis_model", _fake)
        rows = [_row(date(2026, 12, 1)), _row(TODAY, "no_content")]
        request = await ups.prepare_summary(_conn(rows), "u-1", TODAY)
        assert (request.days, request.period_end, request.engine.api_key) == (2, TODAY, "sk-x")

        store = _conn([])
        pool = MagicMock()
        pool.acquire.return_value.__aenter__ = AsyncMock(return_value=store)
        pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
        await ups.write_summary(pool, request, generated_by="admin-1")

        (api_key, model, content, kwargs) = calls[0]
        assert (api_key, model) == ("sk-x", usage_insights._DEFAULT_MODEL)
        assert content == request.content
        assert kwargs["system_prompt"] == ups.SYSTEM_PROMPT
        # An administrator waits: the interactive timeout, not the sweep's.
        assert kwargs["timeout_sec"] == usage_insights._ANALYSIS_TIMEOUT_SEC
        sql, *args = store.execute.await_args.args
        assert "INSERT INTO user_portrait_summaries" in sql
        assert args == [
            "u-1",
            date(2026, 11, 4),
            TODAY,
            2,
            "A student.",
            "- a",
            "low",
            None,
            usage_insights._DEFAULT_MODEL,
            "admin-1",
        ]

    @pytest.mark.asyncio
    async def test_an_unusable_answer_keeps_the_earlier_summary(self, monkeypatch):
        async def _fake(*args, **kwargs):
            return "I cannot help with that."

        monkeypatch.setattr(usage_insights, "_call_analysis_model", _fake)
        request = await ups.prepare_summary(_conn([_row(TODAY)]), "u-1", TODAY)
        pool = MagicMock()
        with pytest.raises(ValueError):
            await ups.write_summary(pool, request, generated_by="admin-1")
        pool.acquire.assert_not_called()
