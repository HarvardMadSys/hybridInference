"""The global alert snooze, and a long backlog, against the administrator-activity monitor.

``POST /admin/alerts/snooze`` needs no confirmation, takes up to a week and can
be renewed by any administrator credential, ``ADMIN_TOKEN`` included. The
monitor's two alert types report what those credentials do, snoozing too, so
the snooze must not hold them: only their own mute does, which an
administrator confirms and which ends within a day. And however long a card
waits, the run that delivers it reports everything since the last one: it lists
the last :data:`~serving.admin.admin_activity_monitor.MAX_ITEMIZED` and counts
what came before, rather than dropping it.

The admin routes run over HTTP with the real ``PostgresOperationalStore``, in a
schema of their own; :func:`~serving.admin.admin_activity_monitor.run_monitor`
reads the same tables at :07 each hour, as the scheduler runs it, and the
channel's post is patched to take every card unless a test says otherwise. Time
is simulated: ``admin_audit_log.timestamp`` defaults to a one-row clock
(``sim_now()``), and ``time.time()`` in the snooze, mute and admin-alerts
modules reads the same clock, so weeks pass in seconds.
"""

from __future__ import annotations

import json
import time
import types
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.admin import admin_activity_monitor as monitor
from serving.config.settings import get_settings
from serving.observability import alert_mutes, alert_snooze
from serving.observability.alert_config import AdminActivity
from serving.observability.alerts import (
    AlertSeverity,
    alert_slack,
    reset_dedupe_state,
    reset_transition_state,
)
from serving.servers.deps import AppServices
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import alerts as admin_alerts
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres
from tests.fixtures.console_admin import sign_in_console_admin

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

ADMIN_TOKEN = "snooze-test-synthetic-admin-token-0123456789"
TOKEN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
#: The address the token and the administrator ``root`` normally use.
HOME = "203.0.113.9"
#: An address the token never used: whoever holds a copy of it.
ATTACKER = "198.51.100.66"
WEEK = 7 * 24 * 3600
#: Midnight of day 0 of the simulation.
DAY0 = datetime(2026, 11, 2, tzinfo=UTC)


def at(day: int, hour: int, minute: int) -> datetime:
    return DAY0 + timedelta(days=day, hours=hour, minutes=minute)


class SimClock:
    """One clock for ``now()`` on audit rows and for ``time.time()`` in the alert modules."""

    def __init__(self, pool: Any, schema: str) -> None:
        self.pool = pool
        self.schema = schema
        self.at = DAY0

    async def set(self, when: datetime) -> None:
        self.at = when
        async with self.pool.acquire() as conn:
            await conn.execute(f'UPDATE "{self.schema}".sim_clock SET t = $1', when)

    def time(self) -> float:
        return self.at.timestamp()


@dataclass
class Env:
    pool: Any
    store: PostgresOperationalStore
    clock: SimClock
    post: AsyncMock

    def app(self) -> FastAPI:
        app = FastAPI()
        install_exception_handlers(app)
        app.state.services = AppServices(router=MagicMock(), operational_store=self.store)
        app.include_router(admin_router.router)
        return app

    def client(self, ip: str, app: FastAPI | None = None) -> AsyncClient:
        transport = ASGITransport(app=app or self.app(), client=(ip, 50123))
        return AsyncClient(transport=transport, base_url="http://gateway.test")

    async def run(self, when: datetime) -> dict[str, int] | None:
        """One scheduled monitor run at *when*."""
        await self.clock.set(when)
        return await monitor.run_monitor(self.pool, AdminActivity(), now=when)

    def cards(self) -> list[str]:
        """Every message the channel was handed, in order, delivered or not."""
        return [call.args[1] for call in self.post.await_args_list]

    async def token_call(self, method: str, path: str, **kwargs: Any) -> None:
        """One request with the admin token from the attacker's address; it must succeed."""
        async with self.client(ATTACKER) as attacker:
            response = await attacker.request(method, path, headers=TOKEN, **kwargs)
        assert response.status_code == 200, response.text

    async def admin_action(self, when: datetime, actor: str, ip: str, action: str) -> None:
        """An audited action by an administrator's console session (the control events)."""
        async with self.pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO admin_audit_log "
                "(timestamp, admin_ip, actor_type, actor_id, source_ip, action, success) "
                "VALUES ($1, $3, 'admin', $2, $3, $4, true)",
                when,
                actor,
                ip,
                action,
            )

    async def attack_rows(self) -> list[dict]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT timestamp, action FROM admin_audit_log "
                "WHERE actor_type = 'admin_token' AND source_ip = $1 ORDER BY timestamp, id",
                ATTACKER,
            )
        return [dict(row) for row in rows]

    async def delivered_windows(self) -> list[tuple[str, datetime, datetime]]:
        """What each delivered card covered, from the monitor's own records."""
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT target_id, details FROM admin_audit_log "
                "WHERE action = 'admin_activity.alerted' ORDER BY id"
            )
        windows = []
        for row in rows:
            details = json.loads(row["details"])
            windows.append(
                (
                    row["target_id"],
                    datetime.fromisoformat(details["since"]),
                    datetime.fromisoformat(details["through"]),
                )
            )
        return windows


def hourly(after: datetime, through: datetime):
    """The monitor's scheduled runs (minute :07) in ``(after, through]``."""
    run = after.replace(minute=monitor.RUN_MINUTE, second=0, microsecond=0)
    if run <= after:
        run += timedelta(hours=1)
    while run <= through:
        yield run
        run += timedelta(hours=1)


def never_covered(rows: list[dict], windows, alert_type: str) -> list[str]:
    """The audit *rows* no delivered card of *alert_type* covered, as 'action@time'."""
    return [
        f"{row['action']}@{row['timestamp'].isoformat()}"
        for row in rows
        if not any(
            kind == alert_type and since < row["timestamp"] <= through
            for kind, since, through in windows
        )
    ]


async def _seed(db) -> None:
    await db.executemany(
        "INSERT INTO users (id, email, password_hash, role, status) "
        "VALUES ($1, $2, 'fixture', $3, 'active')",
        [("root", "root@example.org", "admin"), ("u1", "u1@example.org", "free")],
    )
    await db.executemany(
        "INSERT INTO login_events (created_at, user_id, email, outcome, ip, user_agent) "
        "VALUES ($1, $2, $3, 'success', $4, 'Mozilla/5.0')",
        [
            (DAY0 - timedelta(days=10), "root", "root@example.org", HOME),
            (DAY0 - timedelta(days=2), "u1", "u1@example.org", "192.0.2.99"),
        ],
    )
    # The token's usual address, ten days before day 0.
    await db.execute(
        "INSERT INTO admin_audit_log "
        "(timestamp, admin_ip, actor_type, source_ip, action, success) "
        "VALUES ($1, $2, 'admin_token', $2, 'approve_user', true)",
        DAY0 - timedelta(days=10),
        HOME,
    )


@pytest_asyncio.fixture
async def env(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setenv("JWT_SECRET_KEY", "unit-test-jwt-secret-at-least-32-characters")
    # The test peers use documentation addresses (RFC 5737), which the resolver
    # records as a client only when the deployment accepts them as direct
    # clients; a real attacker's routable address is recorded without this.
    monkeypatch.setenv("TRUSTED_DIRECT_CLIENT_NETWORKS", "198.51.100.0/24,203.0.113.0/24")
    monkeypatch.setenv(
        "SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/services/TS/BS/snooze-test"
    )
    get_settings.cache_clear()
    monkeypatch.setattr(monitor, "_SCANNED_THROUGH", {})
    post = AsyncMock(return_value=True)  # a channel that takes every card
    monkeypatch.setattr("serving.observability.alerts._post_to_slack", post)
    reset_dedupe_state()
    reset_transition_state()

    schema = "admin_snooze_" + uuid.uuid4().hex
    conn = await postgres.connect()
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    pool = await postgres.create_pool(
        min_size=1, max_size=4, server_settings={"search_path": schema}
    )
    try:
        async with pool.acquire() as db:
            for table in ("users", "login_events", "admin_audit_log", "site_settings"):
                await db.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")
            await db.execute("CREATE TABLE sim_clock (t timestamptz NOT NULL)")
            await db.execute("INSERT INTO sim_clock VALUES ($1)", DAY0)
            await db.execute(
                f'CREATE FUNCTION "{schema}".sim_now() RETURNS timestamptz '
                f'LANGUAGE sql STABLE AS $$ SELECT t FROM "{schema}".sim_clock $$'
            )
            await db.execute(
                f'ALTER TABLE admin_audit_log ALTER COLUMN "timestamp" '
                f'SET DEFAULT "{schema}".sim_now()'
            )
            await _seed(db)
        store = PostgresOperationalStore(pool, fence_secret=postgres.FENCE_SECRET)
        alert_snooze.init_alert_snooze(store)
        alert_mutes.init_alert_mutes(store)
        clock = SimClock(pool, schema)
        shim = types.SimpleNamespace(time=clock.time, monotonic=time.monotonic)
        for module in (alert_snooze, alert_mutes, admin_alerts):
            monkeypatch.setattr(module, "time", shim)
        yield Env(pool=pool, store=store, clock=clock, post=post)
    finally:
        alert_snooze.init_alert_snooze(None)
        alert_mutes.init_alert_mutes(None)
        await pool.close()
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()
        reset_dedupe_state()
        reset_transition_state()


async def _normal_operation(env: Env) -> None:
    """Before anything else: the monitor reports a dangerous action, and the channel takes it."""
    await env.admin_action(at(0, 8, 58), "root", HOME, "config.backup")
    assert await env.run(at(0, 9, 7)) == {"admin_new_address": 0, "admin_dangerous_action": 1}
    assert len(env.cards()) == 1
    assert "root@example.org downloaded a configuration backup" in env.cards()[0]


async def test_without_a_snooze_the_tokens_actions_are_reported_within_the_hour(env):
    """The control: the token's address and actions are seen, and reported at the next run."""
    await _normal_operation(env)
    await env.clock.set(at(0, 10, 10))
    await env.token_call("POST", "/admin/auth-blocks/clear", json={"ip": "192.0.2.123"})
    await env.clock.set(at(0, 10, 12))
    await env.token_call("DELETE", "/admin/login-events", params={"user_id": "u1"})

    assert await env.run(at(0, 11, 7)) == {"admin_new_address": 1, "admin_dangerous_action": 2}
    new_address, dangerous = env.cards()[1:]
    assert f"ADMIN_TOKEN from {ATTACKER}: 2 actions" in new_address
    assert "ADMIN_TOKEN lifted an auth-failure block" in dangerous
    assert "ADMIN_TOKEN purged sign-in records" in dangerous


async def test_a_weeks_snooze_by_the_admin_token_does_not_hold_the_monitor(env):
    await _normal_operation(env)

    # 10:08 on day 0, a minute after the 10:07 run, from an address the token never used.
    t0 = at(0, 10, 8)
    await env.clock.set(t0)
    async with env.client(ATTACKER) as attacker:
        # The monitor's own mute: refused to the token, and capped.
        mute = await attacker.put(
            "/admin/alerts/mutes/admin_dangerous_action",
            json={"duration_seconds": 3600},
            headers=TOKEN,
        )
        assert mute.status_code == 403, mute.text
        long_mute = await attacker.put(
            "/admin/alerts/mutes/admin_new_address", json={"duration_seconds": WEEK}, headers=TOKEN
        )
        assert long_mute.status_code == 400, long_mute.text
        # The snooze itself is still the token's to set, for the other alerts.
        snooze = await attacker.post(
            "/admin/alerts/snooze", json={"duration_seconds": WEEK}, headers=TOKEN
        )
        assert snooze.status_code == 200, snooze.text
        assert snooze.json()["seconds_remaining"] == WEEK
    await env.clock.set(t0 + timedelta(minutes=2))
    await env.token_call("POST", "/admin/auth-blocks/clear", json={"ip": "192.0.2.123"})
    await env.clock.set(t0 + timedelta(minutes=4))
    await env.token_call("DELETE", "/admin/login-events", params={"user_id": "u1"})

    # Every other alert is held by the snooze...
    assert await alert_slack(AlertSeverity.ERROR, "Provider down", {}, dedupe_key="x:y") is False
    assert len(env.cards()) == 1
    # ...but the next hourly run delivers the monitor's cards, the refused mute and
    # the snooze in them.
    assert await env.run(at(0, 11, 7)) == {"admin_new_address": 1, "admin_dangerous_action": 4}
    new_address, dangerous = env.cards()[1:]
    assert f"ADMIN_TOKEN from {ATTACKER}: 4 actions" in new_address
    assert "alerts.snooze" in new_address
    for text in (
        "ADMIN_TOKEN tried a guarded change: Muting dangerous administrator actions, refused, from",
        "ADMIN_TOKEN snoozed all alerts",
        "ADMIN_TOKEN lifted an auth-failure block",
        "ADMIN_TOKEN purged sign-in records",
    ):
        assert text in dangerous

    # The rest of the week, nothing new happens and nothing is sent twice.
    for run in hourly(at(0, 11, 7), t0 + timedelta(seconds=WEEK, hours=2)):
        assert await env.run(run) == {"admin_new_address": 0, "admin_dangerous_action": 0}
    assert len(env.cards()) == 3
    attack = await env.attack_rows()
    windows = await env.delivered_windows()
    assert [row["action"] for row in attack] == [
        "confirmation.refused",
        "alerts.snooze",
        "auth_blocks.clear",
        "login_events.purge",
    ]
    assert never_covered(attack, windows, monitor.DANGEROUS_ACTION_ALERT) == []
    assert never_covered(attack, windows, monitor.NEW_ADDRESS_ALERT) == []


async def test_renewed_snoozes_never_keep_the_monitor_quiet(env):
    await _normal_operation(env)

    def snooze():
        return env.token_call("POST", "/admin/alerts/snooze", json={"duration_seconds": WEEK})

    def clear_block():
        return env.token_call("POST", "/admin/auth-blocks/clear", json={"ip": "192.0.2.123"})

    def purge():
        return env.token_call("DELETE", "/admin/login-events", params={"user_id": "u1"})

    def legit_backup():
        return env.admin_action(env.clock.at, "root", HOME, "config.backup")

    script = [
        (at(0, 10, 8), snooze, "snoozed all alerts"),  # until day 7 10:08
        (at(0, 10, 10), clear_block, "lifted an auth-failure block"),
        (at(0, 10, 12), purge, "purged sign-in records"),
        (at(3, 15, 30), clear_block, "lifted an auth-failure block"),
        (at(7, 10, 3), snooze, "snoozed all alerts"),  # renewed before it ends
        (at(14, 9, 58), snooze, "snoozed all alerts"),  # and again
        (at(20, 12, 0), legit_backup, "downloaded a configuration backup"),
    ]
    pending = list(script)
    quiet_runs = 0
    for run in hourly(at(0, 9, 7), at(21, 12, 0)):
        done = []
        while pending and pending[0][0] <= run:
            when, step, description = pending.pop(0)
            await env.clock.set(when)
            await step()
            done.append(description)
        cards_before = len(env.cards())
        result = await env.run(run)
        if not done:
            assert result == {"admin_new_address": 0, "admin_dangerous_action": 0}
            quiet_runs += 1
            continue
        # Whatever happened since the last run is in this run's dangerous card.
        assert result["admin_dangerous_action"] == len(done), (run, result)
        dangerous = env.cards()[-1]
        assert len(env.cards()) > cards_before
        for description in done:
            assert description in dangerous, (run, description)
    assert not pending

    attack = await env.attack_rows()
    windows = await env.delivered_windows()
    assert len(attack) == 6
    assert never_covered(attack, windows, monitor.DANGEROUS_ACTION_ALERT) == []
    # Every renewal was reported within the hour, not after the snooze ran out.
    snoozes = [row["timestamp"] for row in attack if row["action"] == "alerts.snooze"]
    reported = [since for kind, since, _ in windows if kind == monitor.DANGEROUS_ACTION_ALERT]
    for when in snoozes:
        assert any(when - timedelta(hours=1) <= since < when for since in reported), when
    assert quiet_runs > 0


async def test_a_console_sessions_snooze_needs_no_confirmation_and_holds_no_card(env, monkeypatch):
    app = env.app()
    sign_in_console_admin(app, env.store, monkeypatch)
    await env.clock.set(at(0, 10, 8))
    async with env.client(ATTACKER, app) as session:
        asked = await session.put(
            "/admin/alerts/mutes/admin_dangerous_action", json={"duration_seconds": 3600}
        )
        assert asked.status_code == 403, asked.text
        assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"

        snoozed = await session.post("/admin/alerts/snooze", json={"duration_seconds": WEEK})
        assert snoozed.status_code == 200, snoozed.text
    assert await alert_snooze.is_snoozed() is True

    result = await env.run(at(0, 11, 7))

    assert result is not None and result["admin_dangerous_action"] == 1
    assert "u-admin snoozed all alerts" in env.cards()[-1]


async def test_a_backlog_longer_than_what_a_card_lists_is_counted_not_dropped(env):
    """A channel that refused cards for a week: the first card it takes skips nothing.

    The longest hold is the boundary: a week, ending just after a run. The run
    after it starts where the last delivered card ended, lists the last
    ``MAX_ITEMIZED`` and counts the actions before that.
    """
    await _normal_operation(env)
    env.post.return_value = False  # the channel refuses from here on
    await env.clock.set(at(0, 10, 8))
    await env.token_call("POST", "/admin/auth-blocks/clear", json={"ip": "192.0.2.123"})
    await env.clock.set(at(0, 10, 12))
    await env.token_call("DELETE", "/admin/login-events", params={"user_id": "u1"})
    await env.admin_action(at(3, 15, 30), "root", HOME, "config.backup")
    refused_until = at(7, 10, 8)  # a week after the first held action, just after a run
    # The run at 10:07 found nothing; every run after it has a card the channel refuses.
    scanned = at(0, 10, 6)
    for run in hourly(at(0, 9, 7), refused_until):
        assert await env.run(run) == {"admin_new_address": 0, "admin_dangerous_action": 0}
    held = len(env.cards())

    env.post.return_value = True
    first = next(hourly(refused_until, refused_until + timedelta(hours=1)))
    result = await env.run(first)

    # The dangerous card: two actions too old to list, counted, then the one it
    # lists. The new-address card has only the count: what it lists is known.
    assert result == {"admin_new_address": 1, "admin_dangerous_action": 2}
    new_address, dangerous = env.cards()[held:]
    cut = first - monitor.SETTLE - monitor.MAX_ITEMIZED
    assert (
        f"Not itemized: 2 administrator actions from {scanned:%Y-%m-%d %H:%M} UTC to "
        f"{cut:%Y-%m-%d %H:%M} UTC, before the last 7 days, which this card lists; "
        "see the admin audit log"
    ) in dangerous
    assert "root@example.org downloaded a configuration backup" in dangerous
    assert "lifted an auth-failure block" not in dangerous
    assert f"Not itemized: 2 administrator actions from {scanned:%Y-%m-%d %H:%M} UTC" in new_address
    assert "see the sign-in records and the admin audit log" in new_address
    # The cards cover everything since the last delivered one, held actions included.
    windows = await env.delivered_windows()
    assert {since for _, since, _ in windows[-2:]} == {scanned}
    attack = await env.attack_rows()
    assert never_covered(attack, windows, monitor.DANGEROUS_ACTION_ALERT) == []
    assert never_covered(attack, windows, monitor.NEW_ADDRESS_ALERT) == []
