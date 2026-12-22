"""The admin request list's ``start_time`` / ``end_time``: one Request volume bar.

Clicking a bar lists the requests it counted, so the list takes the bar's
half-open stretch. A stretch older than the lookback widens the lookback to
reach it -- a month card's bar is older than the list's default week -- but
never past the 90 days the lookback is bounded by.
"""

from __future__ import annotations

import pytest

from serving.servers.routers.admin import metrics
from tests.fixtures.admin_requests import _app, _client, _Pool, _row

START = "2026-10-01T10:00:00Z"
END = "2026-10-01T11:00:00Z"


@pytest.fixture(autouse=True)
def _isolate_count_cache():
    metrics._RECENT_REQUESTS_COUNT_CACHE.clear()
    yield
    metrics._RECENT_REQUESTS_COUNT_CACHE.clear()


async def test_each_stretch_is_counted_apart():
    pool = _Pool([_row()])
    async with _client(_app(pool)) as client:
        for end in (END, "2026-10-01T12:00:00Z", END):
            resp = await client.get(f"/admin/recent-requests?start_time={START}&end_time={end}")
            assert resp.status_code == 200, resp.text

    # The third reuses the first's total; the wider stretch is its own.
    assert len(pool.counts) == 2


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("start_time=2026-10-01T10:00:00", "start_time must be timezone-aware"),
        ("end_time=2026-10-01T10:00:00", "end_time must be timezone-aware"),
        (f"start_time={END}&end_time={START}", "end_time must be after start_time"),
        (f"start_time={START}&end_time={START}", "end_time must be after start_time"),
    ],
)
async def test_a_naive_or_inverted_stretch_is_refused_before_anything_runs(query, message):
    pool = _Pool([_row()])
    async with _client(_app(pool)) as client:
        resp = await client.get(f"/admin/recent-requests?{query}")

    assert resp.status_code == 422, resp.text
    assert message in resp.text
    assert pool.statements() == []
