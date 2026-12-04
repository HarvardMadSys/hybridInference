"""The daily user portraits: the model's answer, its settings and the schedule.

The scan itself runs against PostgreSQL in
``tests/integration/serving/admin/test_user_portraits_postgres.py``.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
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
                    "labels": ["Data  Scientist", "data scientist", "x" * 50]
                    + [f"l{i}" for i in range(10)],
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
        assert result["labels"][:2] == ["data scientist", "x" * up.MAX_LABEL_CHARS]
        assert len(result["labels"]) == up.MAX_LABELS
        assert result["risk"] == "medium"
        assert result["concerns"] == "Shares a key."

    def test_text_around_the_object_is_ignored(self):
        result = up.parse_result('Here you go: {"portrait": "x", "risk": "severe"} Done.')
        assert result == {
            "portrait": "x",
            "summary": None,
            "topics": [],
            "labels": [],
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
    def test_a_sweep_covers_today_and_yesterday(self):
        now = datetime(2026, 12, 3, 0, 4, tzinfo=UTC)
        assert up.sweep_days(now) == [date(2026, 12, 3), date(2026, 12, 2)]

    @pytest.mark.asyncio
    async def test_config_falls_back_on_malformed_values(self):
        conn = MagicMock()
        conn.fetch = AsyncMock(
            return_value=[
                {"key": up.SETTING_ENABLED, "value": "TRUE"},
                {"key": up.SETTING_MIN_COST, "value": "-1"},
                {"key": up.SETTING_MAX_USERS, "value": "abc"},
                {"key": up.SETTING_MODEL, "value": "  "},
            ]
        )
        config = await up.load_config(conn)
        assert config == up.PortraitConfig(
            enabled=True,
            min_daily_cost=up.DEFAULT_MIN_DAILY_COST,
            max_users=up.DEFAULT_MAX_USERS,
            model_override=None,
        )

    @pytest.mark.asyncio
    async def test_config_reads_a_fractional_line(self):
        conn = MagicMock()
        conn.fetch = AsyncMock(return_value=[{"key": up.SETTING_MIN_COST, "value": "2.5"}])
        assert (await up.load_config(conn)).min_daily_cost == 2.5
        assert up.DEFAULT_MIN_DAILY_COST == 1.0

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
        assert "Earlier labels: none" in first
        again = up.build_content(date(2026, 12, 2), {}, "", 0, "x", ["student", "rust"])
        assert "Earlier labels: student, rust" in again


#: SQL that reads or writes any of the portrait tables.
_READS_PORTRAITS = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+user_portrait(?:s|_runs|_summaries)\b",
    re.IGNORECASE,
)


def test_only_the_admin_modules_read_portraits():
    """Portraits are for administrators: no other backend module may read their tables.

    A user-facing route, export or account page that read ``user_portraits``
    would show an account the model's portrait of it.
    """
    root = Path(__file__).resolve().parents[4] / "apps" / "backend" / "serving"
    allowed = {
        root / "admin" / "user_portraits.py",
        root / "admin" / "user_portrait_summaries.py",
        root / "servers" / "routers" / "admin" / "user_portraits.py",
    }
    readers = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if path not in allowed and _READS_PORTRAITS.search(path.read_text(encoding="utf-8"))
    )
    assert readers == []
