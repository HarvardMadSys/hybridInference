"""When an account is active: its requests by weekday and hour of the day.

The user dashboard (``/user/usage/active-hours``) and the user detail of
Admin → Users (``/admin/users/{user_id}/active-hours``) show the same figure:
the account's requests over the last 7, 30 or 90 days (:data:`PERIOD_DAYS`),
counted by the weekday and the hour of the day they were made on, in a time
zone the caller names (the viewer's own, normally), so that the hours read as
the viewer's clock reads them.

One statement reads it from ``api_logs``: the account's rows in the window,
through the account's ``(user_id, timestamp)`` indexes, grouped by the local
clock hour they fall in. That is at most ``days * 24`` groups (a few more
across a change from summer time), whatever the account's volume; the weekday
cells, the active hours and the active days are added up from them here. A
read still running at :data:`STATEMENT_TIMEOUT_SEC` is stopped, and the answer
says the figures could not be read (None) rather than hold a connection.

Only a request's time is read: no model, key, prompt or response.

An *active hour* is a clock hour of the window in which the account made at
least one request, the measure of the user portraits (``active_hours`` in
:mod:`serving.admin.user_portraits`) and of the automatic user tags. Where
summer time ends, the repeated local hour counts once.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

logger = get_logger(__name__)

#: The periods the active hours are read for: how many days back from now.
PERIOD_DAYS = {"7d": 7, "30d": 30, "90d": 90}

#: How long the statement may run, in seconds: as long as the dashboard
#: activity's breakdown may (``user_activity.BREAKDOWN_STATEMENT_TIMEOUT_SEC``).
STATEMENT_TIMEOUT_SEC = 5.0

#: The time zone the hours are counted in when the caller names none, or one
#: the database does not know.
DEFAULT_TIMEZONE = "UTC"

# A time zone's name as the IANA database spells one ("America/New_York",
# "Etc/GMT+5"), or UTC. Nothing else reaches the database: PostgreSQL would
# also read POSIX strings such as "+5" or "EST5EDT", with offsets of the
# opposite sign to ISO 8601's, which no browser sends.
_TIMEZONE_NAME = re.compile(r"UTC|[A-Za-z][A-Za-z_]*(?:/[A-Za-z0-9_+\-]+){1,2}")

_READ_SETTINGS = (
    f"SET LOCAL statement_timeout = '{int(STATEMENT_TIMEOUT_SEC * 1000)}ms'; SET LOCAL jit = off"
)

#: ``$1``'s requests in ``[$2, $3)`` by the clock hour of time zone ``$4`` they fall in.
ACTIVE_HOURS_SQL = """
SELECT date_trunc('hour', timestamp AT TIME ZONE $4) AS hour, COUNT(*) AS requests
FROM api_logs
WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3
GROUP BY 1
"""


def is_timezone_name(name: str) -> bool:
    """Whether *name* is spelled as an IANA time zone name (or is UTC).

    Says nothing of whether the database knows it: :func:`fetch_active_hours`
    falls back to :data:`DEFAULT_TIMEZONE` when it does not.
    """
    return len(name) <= 64 and _TIMEZONE_NAME.fullmatch(name) is not None


def active_hours_of(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The figures of the rows of :data:`ACTIVE_HOURS_SQL`.

    ``cells`` has one entry per weekday (``weekday``, 0 for Monday to 6 for
    Sunday) and hour of the day (``hour``, 0 to 23) that had requests, in that
    order: its ``requests``, and its ``active_hours``, how many of the window's
    clock hours at that time of the week had any (so, how many of the weeks).
    ``requests`` totals them, ``active_hours`` counts the clock hours with
    requests and ``active_days`` the local dates.
    """
    cells: dict[tuple[int, int], dict[str, int]] = {}
    days = set()
    requests = 0
    active_hours = 0
    for row in rows:
        hour: datetime = row["hour"]
        count = int(row["requests"])
        cell = cells.setdefault((hour.weekday(), hour.hour), {"requests": 0, "active_hours": 0})
        cell["requests"] += count
        cell["active_hours"] += 1
        days.add(hour.date())
        requests += count
        active_hours += 1
    return {
        "requests": requests,
        "active_hours": active_hours,
        "active_days": len(days),
        "cells": [
            {"weekday": weekday, "hour": hour, **cells[(weekday, hour)]}
            for weekday, hour in sorted(cells)
        ],
    }


async def _read(
    conn: asyncpg.Connection, user_id: str, start: datetime, end: datetime, timezone: str
) -> list[Any]:
    async with conn.transaction(readonly=True):
        await conn.execute(_READ_SETTINGS)
        return await conn.fetch(ACTIVE_HOURS_SQL, user_id, start, end, timezone)


async def fetch_active_hours(
    conn: asyncpg.Connection,
    user_id: str,
    days: int,
    timezone: str = DEFAULT_TIMEZONE,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """*user_id*'s requests of the last *days* days by weekday and hour, in *timezone*.

    The window is the *days* times 24 hours up to *now*. The answer has
    ``days``, ``timezone`` (the zone the hours were counted in: *timezone*, or
    :data:`DEFAULT_TIMEZONE` when the database does not know it), ``start``
    and ``end``, and the figures of :func:`active_hours_of`; those are None
    when the read ran past :data:`STATEMENT_TIMEOUT_SEC` and was stopped.
    """
    end = now or datetime.now(UTC)
    start = end - timedelta(days=days)
    if not is_timezone_name(timezone):
        timezone = DEFAULT_TIMEZONE
    answer: dict[str, Any] = {"days": days, "timezone": timezone, "start": start, "end": end}
    try:
        try:
            rows = await _read(conn, user_id, start, end, timezone)
        except asyncpg.InvalidParameterValueError:
            # A name the database's time zone files lack: count in UTC, and say so.
            logger.info("unknown time zone %r for active hours; counted in UTC", timezone)
            answer["timezone"] = DEFAULT_TIMEZONE
            rows = await _read(conn, user_id, start, end, DEFAULT_TIMEZONE)
    except asyncpg.QueryCanceledError:
        logger.info(
            "active hours read stopped after %gs for user_id=%s; answered without them",
            STATEMENT_TIMEOUT_SEC,
            user_id,
        )
        return {
            **answer,
            "requests": None,
            "active_hours": None,
            "active_days": None,
            "cells": None,
        }
    return {**answer, **active_hours_of(rows)}
