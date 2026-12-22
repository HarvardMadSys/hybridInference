"""Active hours: the figures from the hourly rows, the time zone guard, and both routes.

``/user/usage/active-hours`` (the dashboard) and
``/admin/users/{user_id}/active-hours`` (Admin → Users) answer the same figure
from ``LogStore.get_user_active_hours``. The read itself is held to PostgreSQL in
``tests/integration/serving/storage/test_user_active_hours_postgres.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from serving.servers.deps import get_current_user, get_log_store, verify_admin_access
from serving.servers.routers import user_routes
from serving.servers.routers.admin import users as admin_users
from serving.storage import user_active_hours


def _row(hour: datetime, requests: int) -> dict:
    return {"hour": hour, "requests": requests}


# ---------------------------------------------------------------------------
# The figures
# ---------------------------------------------------------------------------


def test_no_rows_are_zeros_and_no_cells():
    assert user_active_hours.active_hours_of([]) == {
        "requests": 0,
        "active_hours": 0,
        "active_days": 0,
        "cells": [],
    }


def test_clock_hours_add_up_by_weekday_and_hour():
    rows = [
        # Monday 7 December 2026, 09:00 and 10:00.
        _row(datetime(2026, 12, 7, 9), 3),
        _row(datetime(2026, 12, 7, 10), 1),
        # The next Monday at 09:00: the same cell, a second week.
        _row(datetime(2026, 12, 14, 9), 2),
        # Sunday 13 December, 23:00.
        _row(datetime(2026, 12, 13, 23), 5),
    ]

    figures = user_active_hours.active_hours_of(rows)

    assert figures["requests"] == 11
    assert figures["active_hours"] == 4
    assert figures["active_days"] == 3
    assert figures["cells"] == [
        {"weekday": 0, "hour": 9, "requests": 5, "active_hours": 2},
        {"weekday": 0, "hour": 10, "requests": 1, "active_hours": 1},
        {"weekday": 6, "hour": 23, "requests": 5, "active_hours": 1},
    ]


@pytest.mark.parametrize(
    "name",
    [
        "UTC",
        "utc",
        "GMT",
        "Japan",
        "Europe/Paris",
        "America/New_York",
        "America/Argentina/Buenos_Aires",
        "Etc/GMT+5",
    ],
)
def test_iana_names_are_time_zones(name):
    assert user_active_hours.is_timezone_name(name)


@pytest.mark.parametrize(
    "name",
    ["", "+5", "EST5EDT", "UTC+3", "-03:00", "Europe/Paris'; --", "a/b/c/d", "Europe/" + "x" * 64],
)
def test_posix_strings_offsets_and_junk_are_not(name):
    assert not user_active_hours.is_timezone_name(name)


@pytest.mark.asyncio
async def test_an_unspelled_zone_is_counted_in_utc_without_asking_the_database():
    conn = AsyncMock()
    conn.transaction = lambda **_: _NoTransaction()
    start = datetime(2026, 12, 6, tzinfo=UTC)
    conn.fetchval.return_value = start
    conn.fetch.return_value = []
    now = datetime(2026, 12, 12, 12, tzinfo=UTC)

    hours = await user_active_hours.fetch_active_hours(conn, "u1", 7, "+5", now=now)

    assert hours["timezone"] == "UTC"
    assert (hours["start"], hours["end"], hours["window_hours"]) == (start, now, 6 * 24 + 12)
    assert conn.fetchval.await_args.args[1:] == (now, "UTC", 7)
    assert conn.fetch.await_args.args[1:] == ("u1", start, now, "UTC")


@pytest.mark.parametrize(
    "name, zone",
    [
        ("Asia/Calcutta", "Asia/Kolkata"),
        ("Asia/Saigon", "Asia/Ho_Chi_Minh"),
        ("Europe/Kiev", "Europe/Kyiv"),
        ("Asia/Rangoon", "Asia/Yangon"),
        ("Asia/Katmandu", "Asia/Kathmandu"),
        ("America/Buenos_Aires", "America/Argentina/Buenos_Aires"),
        ("US/Eastern", "America/New_York"),
        ("Europe/Paris", "Europe/Paris"),
        ("Asia/Kolkata", "Asia/Kolkata"),
        ("Mars/Olympus", "Mars/Olympus"),
        ("+5", "UTC"),
        ("EST5EDT", "UTC"),
    ],
)
def test_a_name_resolves_to_the_zone_it_names(name, zone):
    assert user_active_hours.resolve_timezone(name) == zone


@pytest.mark.asyncio
async def test_a_link_is_sent_to_the_database_as_its_zone():
    """``Asia/Saigon``, as Chrome reports it, reaches the database as ``Asia/Ho_Chi_Minh``."""
    conn = AsyncMock()
    conn.transaction = lambda **_: _NoTransaction()
    start = datetime(2026, 12, 5, 17, tzinfo=UTC)
    conn.fetchval.return_value = start
    conn.fetch.return_value = []
    now = datetime(2026, 12, 12, 12, tzinfo=UTC)

    hours = await user_active_hours.fetch_active_hours(conn, "u1", 7, "Asia/Saigon", now=now)

    assert hours["timezone"] == "Asia/Ho_Chi_Minh"
    assert conn.fetchval.await_args.args[1:] == (now, "Asia/Ho_Chi_Minh", 7)
    assert conn.fetch.await_args.args[1:] == ("u1", start, now, "Asia/Ho_Chi_Minh")


def test_the_window_hours_count_a_started_hour():
    start = datetime(2026, 12, 6, tzinfo=UTC)
    assert user_active_hours.window_hours(start, start) == 0
    assert user_active_hours.window_hours(start, datetime(2026, 12, 6, 0, 1, tzinfo=UTC)) == 1
    assert user_active_hours.window_hours(start, datetime(2026, 12, 7, tzinfo=UTC)) == 24


class _NoTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------


def _answer(days: int = 30, timezone: str = "UTC") -> dict:
    return {
        "days": days,
        "timezone": timezone,
        "start": datetime(2026, 11, 13, tzinfo=UTC),
        "end": datetime(2026, 12, 12, tzinfo=UTC),
        "window_hours": 29 * 24,
        "requests": 4,
        "active_hours": 2,
        "active_days": 1,
        "cells": [
            {"weekday": 2, "hour": 14, "requests": 3, "active_hours": 1},
            {"weekday": 2, "hour": 15, "requests": 1, "active_hours": 1},
        ],
    }


def _store() -> AsyncMock:
    store = AsyncMock()

    async def answer(user_id, days, timezone="UTC"):
        return _answer(days, timezone)

    store.get_user_active_hours.side_effect = answer
    return store


def _app(store) -> FastAPI:
    app = FastAPI()
    app.include_router(user_routes.router)
    app.include_router(admin_users.router)
    app.dependency_overrides[get_log_store] = lambda: store
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "u1"}
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    return app


@pytest.mark.asyncio
async def test_the_dashboard_route_reads_the_users_own_hours():
    store = _store()

    async with AsyncClient(transport=ASGITransport(app=_app(store)), base_url="http://t") as client:
        default = await client.get("/user/usage/active-hours")
        week = await client.get("/user/usage/active-hours?period=7d&tz=Europe/Paris")
        quarter = await client.get("/user/usage/active-hours?period=90d")
        bad_period = await client.get("/user/usage/active-hours?period=year")
        # The store counts a zone it cannot use in UTC: the route passes it on.
        posix = await client.get("/user/usage/active-hours?tz=%2B5")

    assert default.status_code == 200
    body = default.json()
    assert (body["days"], body["timezone"], body["requests"]) == (30, "UTC", 4)
    assert body["cells"][0] == {"weekday": 2, "hour": 14, "requests": 3, "active_hours": 1}
    assert week.json()["timezone"] == "Europe/Paris"
    assert quarter.status_code == 200
    assert body["window_hours"] == 29 * 24
    assert bad_period.status_code == 422
    assert posix.status_code == 200
    assert [call.args for call in store.get_user_active_hours.await_args_list] == [
        ("u1", 30, "UTC"),
        ("u1", 7, "Europe/Paris"),
        ("u1", 90, "UTC"),
        ("u1", 30, "+5"),
    ]


@pytest.mark.asyncio
async def test_figures_that_could_not_be_read_are_null():
    store = AsyncMock()
    store.get_user_active_hours.return_value = {
        **_answer(),
        "requests": None,
        "active_hours": None,
        "active_days": None,
        "cells": None,
    }

    async with AsyncClient(transport=ASGITransport(app=_app(store)), base_url="http://t") as client:
        resp = await client.get("/user/usage/active-hours")

    assert resp.status_code == 200
    assert resp.json()["cells"] is None
    assert resp.json()["active_hours"] is None


@pytest.mark.asyncio
async def test_the_admin_route_reads_the_named_users_hours():
    store = _store()

    async with AsyncClient(transport=ASGITransport(app=_app(store)), base_url="http://t") as client:
        default = await client.get("/admin/users/u-42/active-hours")
        named = await client.get("/admin/users/u-42/active-hours?days=7&tz=Asia/Shanghai")
        too_long = await client.get("/admin/users/u-42/active-hours?days=91")
        posix = await client.get("/admin/users/u-42/active-hours?tz=EST5EDT")

    assert default.status_code == 200
    assert default.json()["active_hours"] == 2
    assert named.json()["timezone"] == "Asia/Shanghai"
    assert too_long.status_code == 422
    assert posix.status_code == 200
    assert [call.args for call in store.get_user_active_hours.await_args_list] == [
        ("u-42", 30, "UTC"),
        ("u-42", 7, "Asia/Shanghai"),
        ("u-42", 30, "EST5EDT"),
    ]


@pytest.mark.asyncio
async def test_both_routes_need_the_log_store():
    with pytest.raises(HTTPException) as user_refused:
        await user_routes.get_usage_active_hours(
            period="30d", tz="UTC", current_user={"user_id": "u1"}, log_store=None
        )
    with pytest.raises(HTTPException) as admin_refused:
        await admin_users.admin_get_user_active_hours(
            "u1", days=30, tz="UTC", admin_id="a", log_store=None
        )
    assert user_refused.value.status_code == 500
    assert admin_refused.value.status_code == 500
