"""The daily user portraits: the model's answer, its settings and the schedule.

The scan itself runs against PostgreSQL in
``tests/integration/serving/admin/test_user_portraits_postgres.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.admin import user_portraits as up


class TestParseResult:
    def test_reads_a_fenced_answer_and_bounds_it(self):
        text = (
            "```json\n"
            + json.dumps(
                {
                    "portrait": "  A data scientist.  ",
                    "summary": "- Cleaned a CSV",
                    "topics": ["Pandas", "pandas", " SQL ", 3, ""] + [f"t{i}" for i in range(10)],
                    "risk": "MEDIUM",
                    "concerns": "  Shares a key.  ",
                }
            )
            + "\n```"
        )
        result = up.parse_result(text)
        assert result["portrait"] == "A data scientist."
        assert result["summary"] == "- Cleaned a CSV"
        assert result["topics"][:2] == ["pandas", "sql"]
        assert len(result["topics"]) == up.MAX_TOPICS
        assert result["risk"] == "medium"
        assert result["concerns"] == "Shares a key."

    def test_text_around_the_object_is_ignored(self):
        result = up.parse_result('Here you go: {"portrait": "x", "risk": "severe"} Done.')
        assert result == {
            "portrait": "x",
            "summary": None,
            "topics": [],
            # An unknown level is not invented into one.
            "risk": "none",
            "concerns": None,
        }

    def test_a_list_summary_becomes_bullets(self):
        result = up.parse_result(json.dumps({"portrait": "x", "summary": ["a", "b"]}))
        assert result["summary"] == "- a\n- b"

    @pytest.mark.parametrize(
        "text",
        ["no json here", "{not json}", "[1, 2]", json.dumps({"summary": "no portrait"})],
    )
    def test_an_unusable_answer_is_refused(self, text):
        with pytest.raises(ValueError):
            up.parse_result(text)


class TestSchedule:
    def test_due_only_when_on_and_after_the_hour(self):
        on = up.PortraitConfig(enabled=True, hour_utc=2)
        assert up.due_day(on, datetime(2026, 12, 3, 1, 41, tzinfo=UTC)) is None
        assert up.due_day(on, datetime(2026, 12, 3, 2, 41, tzinfo=UTC)) == date(2026, 12, 2)
        assert up.due_day(on, datetime(2026, 12, 3, 23, 41, tzinfo=UTC)) == date(2026, 12, 2)
        off = up.PortraitConfig(enabled=False, hour_utc=0)
        assert up.due_day(off, datetime(2026, 12, 3, 5, tzinfo=UTC)) is None

    @pytest.mark.asyncio
    async def test_config_falls_back_on_malformed_values(self):
        conn = MagicMock()
        conn.fetch = AsyncMock(
            return_value=[
                {"key": up.SETTING_ENABLED, "value": "TRUE"},
                {"key": up.SETTING_HOUR, "value": "25"},
                {"key": up.SETTING_MAX_USERS, "value": "abc"},
                {"key": up.SETTING_MODEL, "value": "  "},
            ]
        )
        config = await up.load_config(conn)
        assert config == up.PortraitConfig(
            enabled=True,
            hour_utc=up.DEFAULT_HOUR_UTC,
            max_users=up.DEFAULT_MAX_USERS,
            model_override=None,
        )

    def test_the_content_carries_stats_sample_and_earlier_portrait(self):
        content = up.build_content(
            date(2026, 12, 2), {"requests": 7}, "### Request 1", 1, "A student."
        )
        assert "Day (UTC): 2026-12-02" in content
        assert '{"requests": 7}' in content
        assert "Earlier portrait: A student." in content
        assert "### Request 1" in content
        first = up.build_content(date(2026, 12, 2), {}, "", 0, None)
        assert "Earlier portrait: none" in first
