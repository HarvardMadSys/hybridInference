"""When an account is active: its requests by weekday and hour of the day.

The user dashboard (``/user/usage/active-hours``) and the user detail of
Admin → Users (``/admin/users/{user_id}/active-hours``) show the same figure:
the account's requests over the last 7, 30 or 90 days (:data:`PERIOD_DAYS`),
counted by the weekday and the hour of the day they were made on, in a time
zone the caller names (the viewer's own, normally), so that the hours read as
the viewer's clock reads them. The days are whole local dates, today the last:
the window starts at local midnight, so it never spans more dates than it
names, nor more clock hours than ``window_hours`` says.

The window's start is computed in the database, in the same time zone, so
that a zone the database does not know is noticed even for an account with no
rows. One statement then reads the figures from ``api_logs``: the account's rows in the window,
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

import math
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import asyncpg

from serving.utils.logging import get_logger
from serving.utils.timezone_links import canonical_timezone

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

logger = get_logger(__name__)

#: The periods the active hours are read for: how many local dates, today the last.
PERIOD_DAYS = {"7d": 7, "30d": 30, "90d": 90}

#: How long the statement may run, in seconds: as long as the dashboard
#: activity's breakdown may (``user_activity.BREAKDOWN_STATEMENT_TIMEOUT_SEC``).
STATEMENT_TIMEOUT_SEC = 5.0

#: The time zone the hours are counted in when the caller names none, or one
#: the database does not know.
DEFAULT_TIMEZONE = "UTC"

# A time zone's name as the IANA database spells one: "America/New_York",
# "Etc/GMT+5", or a single word such as "UTC", "GMT" or "Japan". Nothing else
# reaches the database: PostgreSQL would also read POSIX strings such as "+5"
# or "EST5EDT", whose offsets have the opposite sign to ISO 8601's. A single
# word has no digit, so it cannot be one of those.
_TIMEZONE_NAME = re.compile(r"[A-Za-z][A-Za-z_]*(?:/[A-Za-z0-9_+\-]+){0,2}")

_READ_SETTINGS = (
    f"SET LOCAL statement_timeout = '{int(STATEMENT_TIMEOUT_SEC * 1000)}ms'; SET LOCAL jit = off"
)

#: The instant that starts the window: the local midnight of time zone ``$2``
#: that starts the date ``$3 - 1`` dates before the one ``$1`` falls on. Raises
#: ``InvalidParameterValueError`` for a zone the database does not know.
WINDOW_START_SQL = """
SELECT (date_trunc('day', $1::timestamptz AT TIME ZONE $2) - make_interval(days => $3 - 1))
       AT TIME ZONE $2
"""

#: ``$1``'s requests in ``[$2, $3)`` by the clock hour of time zone ``$4`` they fall in.
ACTIVE_HOURS_SQL = """
SELECT date_trunc('hour', timestamp AT TIME ZONE $4) AS hour, COUNT(*) AS requests
FROM api_logs
WHERE user_id = $1 AND timestamp >= $2 AND timestamp < $3
GROUP BY 1
"""


def is_timezone_name(name: str) -> bool:
    """Whether *name* is spelled as an IANA time zone name.

    Says nothing of whether the database knows it. :func:`fetch_active_hours`
    counts in :data:`DEFAULT_TIMEZONE` for a name that fails this, or that the
    database does not know.
    """
    return len(name) <= 64 and _TIMEZONE_NAME.fullmatch(name) is not None


def resolve_timezone(name: str) -> str:
    """The zone the hours are counted in for a caller that names *name*.

    :data:`DEFAULT_TIMEZONE` when *name* is not spelled as a zone
    (:func:`is_timezone_name`); otherwise the zone it names, a link such as
    ``Asia/Calcutta`` (which browsers on ICU report) turned into its zone,
    ``Asia/Kolkata`` (:func:`~serving.utils.timezone_links.canonical_timezone`).
    The database's time zone files may lack the links, and would refuse it.
    """
    if not is_timezone_name(name):
        return DEFAULT_TIMEZONE
    return canonical_timezone(name)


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


def window_hours(start: datetime, end: datetime) -> int:
    """How many clock hours ``[start, end)`` touches when *start* begins one.

    The most active hours the window can have: every local clock hour begins
    on a whole UTC hour or, in a zone with a part-hour offset, the same minute
    of every hour, so whole hours from *start* line up with the clock's.
    """
    return max(0, math.ceil((end - start).total_seconds() / 3600))


async def _read(
    conn: asyncpg.Connection, user_id: str, end: datetime, days: int, timezone: str
) -> tuple[datetime, list[Any] | None]:
    """The window's start and its hourly rows; None for the rows when their read was stopped."""
    async with conn.transaction(readonly=True):
        await conn.execute(_READ_SETTINGS)
        # No table is read here: this computes a constant, in no time.
        start = await conn.fetchval(WINDOW_START_SQL, end, timezone, days)
        try:
            # A savepoint: a stopped read leaves the transaction usable.
            async with conn.transaction():
                rows = await conn.fetch(ACTIVE_HOURS_SQL, user_id, start, end, timezone)
        except asyncpg.QueryCanceledError:
            logger.info(
                "active hours read stopped after %gs for user_id=%s; answered without them",
                STATEMENT_TIMEOUT_SEC,
                user_id,
            )
            return start, None
    return start, rows


def _figures_unread() -> dict[str, Any]:
    return {"requests": None, "active_hours": None, "active_days": None, "cells": None}


async def fetch_active_hours(
    conn: asyncpg.Connection,
    user_id: str,
    days: int,
    timezone: str = DEFAULT_TIMEZONE,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """*user_id*'s requests of the last *days* local dates by weekday and hour, in *timezone*.

    The window runs from the local midnight that starts the date *days* - 1
    dates before *now*'s, up to *now*. The answer has ``days``, ``timezone``
    (the zone the hours were counted in: the zone *timezone* names, a link
    turned into its zone (:func:`resolve_timezone`), or
    :data:`DEFAULT_TIMEZONE` when it is not spelled as a zone or the database
    does not know it), ``start``, ``end``, ``window_hours``
    (:func:`window_hours`), and the figures of :func:`active_hours_of`; those
    are None when a read ran past :data:`STATEMENT_TIMEOUT_SEC` and was
    stopped. ``active_days`` never exceeds ``days`` nor ``active_hours``
    ``window_hours``.
    """
    end = now or datetime.now(UTC)
    timezone = resolve_timezone(timezone)
    answer: dict[str, Any] = {"days": days, "timezone": timezone, "end": end}
    try:
        start, rows = await _read(conn, user_id, end, days, timezone)
    except asyncpg.InvalidParameterValueError:
        # A name the database's time zone files lack: count in UTC, and say so.
        logger.info("unknown time zone %r for active hours; counted in UTC", timezone)
        answer["timezone"] = DEFAULT_TIMEZONE
        start, rows = await _read(conn, user_id, end, days, DEFAULT_TIMEZONE)
    return {
        **answer,
        "start": start,
        "window_hours": window_hours(start, end),
        **(_figures_unread() if rows is None else active_hours_of(rows)),
    }
