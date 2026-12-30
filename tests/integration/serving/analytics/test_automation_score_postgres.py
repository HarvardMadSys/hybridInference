"""The activity features of an account against a real PostgreSQL instance."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from serving.analytics.automation_score import aggregate_user_activity
from tests.fixtures import postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


@pytest.mark.asyncio
async def test_the_hour_histogram_is_in_utc_whatever_the_session_time_zone() -> None:
    conn = await postgres.connect()
    try:
        await conn.execute("TRUNCATE TABLE api_logs")
        await conn.execute("SET TIME ZONE 'Asia/Kolkata'")
        sent = (datetime.now(UTC) - timedelta(days=1)).replace(hour=6, minute=10)
        await conn.execute(
            "INSERT INTO api_logs (timestamp, request_id, model_id, provider, user_id)"
            " VALUES ($1, 'r1', 'm', 'p', 'u1')",
            sent,
        )

        [record] = await aggregate_user_activity(conn, days=7)
    finally:
        await conn.close()

    hours = record["stats"]["hour_hist"]
    assert [hour for hour, count in enumerate(hours) if count] == [6]
