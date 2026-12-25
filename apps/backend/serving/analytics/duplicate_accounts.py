"""Gather account-link evidence in one bounded, read-only snapshot.

A trusted distribution supplies a scan factory. It receives registration, login,
request, browser and mailbox tuples, selects candidates, and interprets the
hourly signals. The gateway has no account-scoring or quota policy.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    import asyncpg

#: The time one whole scan may take, in seconds, below the general pool's
#: per-statement timeout: past it the database cancels the statement running.
SCAN_BUDGET_SEC = 50.0

_HOURS_PER_WEEK = 7 * 24


# --- accounts and addresses --------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccountRecord:
    """The fields of a ``users`` row the scan reads and reports."""

    user_id: str
    email: str | None = None
    login_name: str | None = None
    phone: str | None = None
    user_name: str | None = None
    role: str = "free"
    status: str = "active"
    created_at: datetime | None = None
    service_account: bool = False


class AccountScan(Protocol):
    """A per-window consumer of account evidence supplied by a distribution."""

    @property
    def candidates(self) -> set[str]:
        """Return the account IDs for which to gather hourly activity."""

    def add_activity(
        self,
        *,
        hours: Iterable[tuple[str, str | None, datetime, int]],
        clients: Iterable[tuple[str, str | None, int]],
    ) -> None:
        """Incorporate the second pass after releasing the transaction."""

    def report(self, *, days: int, since: datetime, min_score: int, limit: int) -> dict[str, Any]:
        """Render a bounded view of the previously collected signals."""


def _utc_hour(value: datetime) -> datetime:
    """*value* as a naive UTC datetime: what ``timestamp AT TIME ZONE 'UTC'`` gives."""
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value.replace(minute=0, second=0, microsecond=0)


def weekly_profile(hours: Iterable[datetime]) -> list[int]:
    """Active hours per hour of the week (Monday 00:00 UTC first), from UTC hours."""
    profile = [0] * _HOURS_PER_WEEK
    for hour in hours:
        hour = _utc_hour(hour)
        profile[hour.weekday() * 24 + hour.hour] += 1
    return profile


def cosine_similarity(a: Iterable[float], b: Iterable[float]) -> float:
    """The cosine of the angle between two vectors; 0 when either is all zeros."""
    left, right = list(a), list(b)
    dot = sum(x * y for x, y in zip(left, right, strict=True))
    norm = math.sqrt(sum(x * x for x in left)) * math.sqrt(sum(y * y for y in right))
    return dot / norm if norm else 0.0


# --- reading the database ----------------------------------------------------

#: Self-registrations in the window: email, phone and single sign-on signups
#: all audit ``create_user`` with an anonymous actor and its trusted address.
_SIGNUPS_SQL = """
    SELECT target_user_id AS user_id, source_ip AS ip, timestamp AS registered_at
    FROM admin_audit_log
    WHERE action = 'create_user'
      AND actor_type = 'anonymous'
      AND COALESCE(success, TRUE)
      AND target_user_id IS NOT NULL
      AND source_ip IS NOT NULL
      AND timestamp >= $1
"""

_LOGINS_SQL = """
    SELECT user_id, ip, count(*)::bigint AS sign_ins
    FROM login_events
    WHERE outcome = 'success'
      AND user_id IS NOT NULL
      AND ip IS NOT NULL
      AND created_at >= $1
    GROUP BY user_id, ip
"""

#: The rows a person's own traffic made: batch and cloud-agent requests leave
#: from the gateway's or the sandbox's address, and probes from the monitor's.
_OWN_TRAFFIC = """
      AND batch_job_id IS NULL
      AND agent_job_id IS NULL
      AND COALESCE(metadata->>'synthetic_probe', 'false') <> 'true'
"""

#: One pass over the window's requests, counted per account and address and
#: per account and client. ``by_client`` is 1 on the per-client rows.
_REQUESTS_SQL = f"""
    SELECT user_id,
           metadata->>'ip' AS ip,
           left(metadata->>'user_agent', 200) AS client,
           count(*)::bigint AS requests,
           GROUPING(metadata->>'ip') AS by_client
    FROM api_logs
    WHERE timestamp >= $1
      AND user_id IS NOT NULL
      {_OWN_TRAFFIC}
    GROUP BY GROUPING SETS (
        (user_id, metadata->>'ip'),
        (user_id, left(metadata->>'user_agent', 200))
    )
"""

#: The browsers holding more than one account, one of them active in the window
#: (``$1``). Not bound to the window otherwise: a row exists while the account
#: is signed in there, and goes about a day after the browser's session ended
#: (:mod:`serving.storage.session_retention`).
_BROWSERS_SQL = """
    SELECT browser_session_id, user_id, added_at
    FROM browser_session_accounts
    WHERE browser_session_id IN (
        SELECT browser_session_id
        FROM browser_session_accounts
        GROUP BY browser_session_id
        HAVING count(*) > 1 AND bool_or(user_id = ANY($1::text[]))
    )
"""

#: Accounts whose addresses reach one mailbox, one of them active in the window
#: (``$1``): everything after a ``+`` in the local part is a tag for every
#: provider, and Gmail also ignores dots.
_MAILBOXES_SQL = """
    WITH addresses AS (
        SELECT id,
               split_part(split_part(lower(email), '@', 1), '+', 1) AS local,
               split_part(lower(email), '@', 2) AS domain
        FROM users
        WHERE email LIKE '%_@_%'
    ), mailboxes AS (
        SELECT id,
               CASE WHEN domain IN ('gmail.com', 'googlemail.com')
                    THEN replace(local, '.', '') || '@gmail.com'
                    ELSE local || '@' || domain
               END AS mailbox
        FROM addresses
        WHERE local <> '' AND domain <> ''
    )
    SELECT mailbox, array_agg(id ORDER BY id) AS user_ids
    FROM mailboxes
    GROUP BY mailbox
    HAVING count(*) > 1 AND bool_or(id = ANY($1::text[]))
"""

_USERS_SQL = """
    SELECT id, email, login_name, phone, user_name, role, status, created_at,
           is_service_account
    FROM users
    WHERE id = ANY($1::text[])
"""

#: Each candidate's requests per address and UTC clock hour; bounded by
#: ``user_id``, so it rides ``idx_api_logs_user``.
_HOURS_SQL = f"""
    SELECT user_id,
           metadata->>'ip' AS ip,
           date_trunc('hour', timestamp AT TIME ZONE 'UTC') AS hour,
           count(*)::bigint AS requests
    FROM api_logs
    WHERE user_id = ANY($1::text[])
      AND timestamp >= $2
      {_OWN_TRAFFIC}
    GROUP BY 1, 2, 3
"""


@dataclass(frozen=True)
class ScannedWindow:
    """One window's scan, which reports at any ``min_score`` and ``limit``.

    Those bounds only filter what the scan found, so one scan of a window
    answers them all.
    """

    days: int
    since: datetime
    scan: AccountScan

    def report(self, *, min_score: int, limit: int) -> dict[str, Any]:
        """:meth:`AccountScan.report` for this window."""
        return self.scan.report(days=self.days, since=self.since, min_score=min_score, limit=limit)


async def gather_duplicate_scan(
    conn: asyncpg.Connection,
    *,
    scan_factory: Callable[..., AccountScan],
    days: int,
    now: datetime | None = None,
    budget_sec: float = SCAN_BUDGET_SEC,
) -> ScannedWindow:
    """Read the last *days* days and scan them for accounts that may belong to one person.

    Read-only. Reads ``admin_audit_log`` (registrations), ``login_events``,
    ``api_logs``, ``browser_session_accounts`` and ``users``. The window's
    requests are read in one pass; only the accounts a link reaches have their
    requests read again, hour by hour.

    Every statement runs in one read-only, repeatable-read transaction, so the
    scan sees one snapshot, and the whole scan is held to *budget_sec*: each
    statement may take only what is left of it. The database cancels a
    statement that runs past it (``asyncpg.QueryCanceledError``), and once it
    is spent no statement starts (``TimeoutError``).
    """
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        scan, activity = await _gather(
            _budgeted(conn, budget_sec), since=since, scan_factory=scan_factory
        )
    # Hundreds of thousands of rows can take seconds, and need the database no more.
    await asyncio.to_thread(activity)
    return ScannedWindow(days=days, since=since, scan=scan)


def _budgeted(conn: asyncpg.Connection, budget_sec: float) -> Callable[..., Any]:
    """A ``fetch`` that holds every statement to what is left of *budget_sec*.

    ``SET LOCAL`` lasts until the transaction ends, so each statement is given
    the remainder just before it runs; once nothing is left, none starts.
    """
    deadline = time.monotonic() + budget_sec

    async def fetch(sql: str, *args: Any) -> list[Any]:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms < 1:  # a timeout of 0 would be no timeout at all
            raise TimeoutError("the duplicate-account scan ran out of time")
        await conn.execute(f"SET LOCAL statement_timeout = {remaining_ms}")
        return await conn.fetch(sql, *args)

    return fetch


async def _gather(
    fetch: Callable[..., Any], *, since: datetime, scan_factory: Callable[..., AccountScan]
) -> tuple[AccountScan, Callable[[], None]]:
    """The scan with its links drawn, and the call that adds the activity read for it."""
    signups = await fetch(_SIGNUPS_SQL, since)
    logins = await fetch(_LOGINS_SQL, since)
    requests = await fetch(_REQUESTS_SQL, since)
    # A browser or a mailbox links accounts only when one of them was active
    # in the window, so only those groups are read, and only their members'
    # rows are looked up below.
    active = sorted({row["user_id"] for row in (*signups, *logins, *requests)})
    browsers = await fetch(_BROWSERS_SQL, active)
    mailboxes = await fetch(_MAILBOXES_SQL, active)

    by_address = [row for row in requests if not row["by_client"]]
    by_client = [row for row in requests if row["by_client"]]
    user_ids = set(active).union(row["user_id"] for row in browsers)
    user_ids.update(user_id for row in mailboxes for user_id in row["user_ids"])
    rows = await fetch(_USERS_SQL, sorted(user_ids)) if user_ids else []
    accounts = {
        row["id"]: AccountRecord(
            user_id=row["id"],
            email=row["email"],
            login_name=row["login_name"],
            phone=row["phone"],
            user_name=row["user_name"],
            role=row["role"] or "free",
            status=row["status"] or "active",
            created_at=row["created_at"],
            service_account=bool(row["is_service_account"]),
        )
        for row in rows
    }

    scan = scan_factory(
        accounts,
        signups=[(r["user_id"], r["ip"], r["registered_at"]) for r in signups],
        logins=[(r["user_id"], r["ip"], r["sign_ins"]) for r in logins],
        requests=[(r["user_id"], r["ip"], r["requests"]) for r in by_address],
        browsers=[(r["browser_session_id"], r["user_id"], r["added_at"]) for r in browsers],
        mailboxes=[(r["mailbox"], list(r["user_ids"])) for r in mailboxes],
    )
    candidates = sorted(scan.candidates)
    hours = await fetch(_HOURS_SQL, candidates, since) if candidates else []

    def activity() -> None:
        scan.add_activity(
            hours=((r["user_id"], r["ip"], r["hour"], r["requests"]) for r in hours),
            clients=((r["user_id"], r["client"], r["requests"]) for r in by_client),
        )

    return scan, activity
