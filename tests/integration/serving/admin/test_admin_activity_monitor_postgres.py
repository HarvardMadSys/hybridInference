"""The administrator-activity monitor against real tables.

Seeds administrators' sign-ins and audited actions in a schema of their own
and runs :func:`serving.admin.admin_activity_monitor.run_monitor` with the
channel's post patched: what each card says, the ``admin_activity.alerted``
audit rows that record what was reported, and that each finding is reported
once, again after an undelivered card, and after its type's mute ends rather
than never. ``ADMIN_EMAILS`` giving an account the admin role is written by
the store itself (``PostgresOperationalStore.promote_listed_account``), so the
card reads the row that write leaves, and counts it when a backlog is longer
than the card lists.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from serving.admin import admin_activity_monitor as monitor
from serving.observability.alert_config import AdminActivity
from serving.observability.alerts import reset_dedupe_state, reset_transition_state
from serving.storage.base import ADMIN_EMAILS_PROMOTION
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

NOW = datetime.now(UTC).replace(microsecond=0)
HOME = "203.0.113.9"
NEW = "198.51.100.20"


def ago(**delta: float) -> datetime:
    return NOW - timedelta(**delta)


async def _seed(db) -> None:
    await db.executemany(
        "INSERT INTO users (id, email, password_hash, role, status) "
        "VALUES ($1, $2, 'fixture', $3, 'active')",
        [
            ("root", "root@example.org", "admin"),
            ("ops", "ops@example.org", "admin"),
            ("u1", "u1@example.org", "free"),
        ],
    )
    await db.executemany(
        "INSERT INTO login_events (created_at, user_id, email, outcome, ip, user_agent) "
        "VALUES ($1, $2, $3, $4, $5, 'Mozilla/5.0')",
        [
            # root's usual address, in the lookback and in the window again.
            (ago(days=15), "root", "root@example.org", "success", HOME),
            (ago(minutes=30), "root", "root@example.org", "success", HOME),
            # root from a new address, after a failed attempt.
            (ago(minutes=22), "root", "root@example.org", "failure", NEW),
            (ago(minutes=20), "root", "root@example.org", "success", NEW),
            # Someone trying ops's password from an address ops never used.
            *[(ago(minutes=10), "ops", "ops@example.org", "failure", "192.0.2.50")] * 3,
            # Not an administrator: never reported.
            (ago(minutes=10), "u1", "u1@example.org", "success", "192.0.2.99"),
            # Long before the lookback: does not make NEW known.
            (ago(days=45), "root", "root@example.org", "success", NEW),
        ],
    )
    audit = [
        # The token's usual address, ten days ago.
        (ago(days=10), "admin_token", None, "192.0.2.1", "approve_user", None, True, None),
        # In the window.
        (ago(minutes=15), "admin", "root", NEW, "hard_delete_user", "u1", True, None),
        (
            ago(minutes=14),
            "admin",
            "root",
            NEW,
            "update_user",
            "u1",
            True,
            {"updated_fields": ["role"], "values": {"role": "admin"}},
        ),
        (
            ago(minutes=13),
            "admin",
            "root",
            HOME,
            "settings.update",
            None,
            True,
            {"key": "slack_webhook_url", "old_value": "a", "new_value": "b"},
        ),
        (ago(minutes=12), "admin", "root", HOME, "approve_user", "u1", True, None),
        (ago(minutes=11), "admin_token", None, "192.0.2.77", "config.restore", None, False, None),
        (ago(minutes=5), "admin", "ops", "192.0.2.60", "export_requests", None, True, None),
        # root's session on its own account's routes, from an address with no
        # sign-in: a revealed key.
        (ago(minutes=8), "user", "root", "192.0.2.61", "reveal_key", "root", True, None),
        # A save that resent the role root already had: no grant.
        (
            ago(minutes=7),
            "admin",
            "root",
            HOME,
            "update_user",
            "ops",
            True,
            {"updated_fields": ["role"], "values": {"role": "admin"}, "previous_role": "admin"},
        ),
        # Not an administrator's session: never reported.
        (ago(minutes=6), "user", "u1", "192.0.2.98", "reveal_key", "u1", True, None),
        # Not an administrator's action: never reported.
        (ago(minutes=4), "anonymous", None, "192.0.2.99", "create_user", "u1", True, None),
        (ago(minutes=3), "system", None, None, "hard_delete_user", "u1", True, None),
    ]
    await _insert_audit(db, audit)


async def _insert_audit(db, rows) -> None:
    """Write audit *rows*: (at, actor type, actor id, address, action, target, success, details)."""
    await db.executemany(
        "INSERT INTO admin_audit_log "
        "(timestamp, admin_ip, actor_type, actor_id, source_ip, action, target_user_id, "
        " target_type, target_id, success, details) "
        "VALUES ($1, COALESCE($4, 'unknown'), $2, $3, $4, $5, $6, "
        " CASE WHEN $6::text IS NULL THEN NULL ELSE 'user' END, $6, $7, $8::jsonb)",
        [
            (at, actor_type, actor_id, ip, action, target, success, json.dumps(details))
            for at, actor_type, actor_id, ip, action, target, success, details in rows
        ],
    )


@pytest_asyncio.fixture
async def pool(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
    monkeypatch.setattr(monitor, "_SCANNED_THROUGH", {})
    reset_dedupe_state()
    reset_transition_state()
    schema = "admin_activity_" + uuid.uuid4().hex
    conn = await postgres.connect()
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    pool = await postgres.create_pool(
        min_size=1, max_size=2, server_settings={"search_path": schema}
    )
    try:
        async with pool.acquire() as db:
            for table in ("users", "login_events", "admin_audit_log", "user_two_factor"):
                await db.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")
            await _seed(db)
        yield pool
    finally:
        await pool.close()
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()
        reset_dedupe_state()
        reset_transition_state()


@pytest_asyncio.fixture
async def quiet(pool):
    """The same administrators, with no sign-in or audited action yet."""
    async with pool.acquire() as db:
        await db.execute("DELETE FROM login_events")
        await db.execute("DELETE FROM admin_audit_log")
    return pool


def _posted(post: AsyncMock) -> dict[str, str]:
    """The messages posted, keyed by the alert's title."""
    messages = {}
    for call in post.await_args_list:
        message = call.args[1]
        for title in monitor.ALERT_TITLES.values():
            if title in message:
                messages[title] = message
    return messages


async def _alerted_rows(pool, action: str = "admin_activity.alerted") -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT actor_type, target_type, target_id, details FROM admin_audit_log "
            "WHERE action = $1 ORDER BY target_id",
            action,
        )
    return [{**dict(row), "details": json.loads(row["details"])} for row in rows]


async def test_a_run_reports_new_addresses_and_dangerous_actions(pool):
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        reported = await monitor.run_monitor(pool, AdminActivity(), now=NOW)

    assert reported == {"admin_new_address": 5, "admin_dangerous_action": 6}
    messages = _posted(post)
    access = messages["Administrator access from a new address"]
    assert f"root@example.org from {NEW}: 1 sign-in, 1 failed sign-in attempt, 2 actions" in access
    assert "ops@example.org from 192.0.2.50: 3 failed sign-in attempts" in access
    assert "ops@example.org from 192.0.2.60: 1 action (export_requests)" in access
    assert "no sign-in from this address" in access
    assert "ADMIN_TOKEN from 192.0.2.77: 1 action (config.restore)" in access
    assert "root@example.org from 192.0.2.61: 1 action (reveal_key)" in access
    assert "192.0.2.98" not in access
    assert HOME not in access
    assert "u1@example.org" not in access

    actions = messages["Dangerous administrator actions"]
    assert f"root@example.org permanently deleted an account (u1@example.org) from {NEW}" in actions
    assert "root@example.org gave an account the admin role (u1@example.org)" in actions
    assert "root@example.org changed the setting SLACK_WEBHOOK_URL" in actions
    assert "ADMIN_TOKEN restored a configuration backup, refused, from 192.0.2.77" in actions
    assert "ops@example.org exported request logs from 192.0.2.60" in actions
    assert "approve_user" not in actions
    assert "root@example.org revealed an API key (root@example.org) from 192.0.2.61" in actions
    assert "u1@example.org revealed" not in actions
    assert actions.count("gave an account the admin role") == 1  # not the resent role
    assert actions.count("permanently deleted") == 1  # the system's own row is not reported

    rows = await _alerted_rows(pool)
    assert [(row["actor_type"], row["target_type"], row["target_id"]) for row in rows] == [
        ("system", "alert_type", "admin_dangerous_action"),
        ("system", "alert_type", "admin_new_address"),
    ]
    through = (NOW - monitor.SETTLE).isoformat()
    assert {row["details"]["through"] for row in rows} == {through}
    assert {row["details"]["delivered"] for row in rows} == {True}
    assert [row["details"]["findings"] for row in rows] == [6, 5]
    # The first run ever records where monitoring started, an hour back.
    started = await _alerted_rows(pool, "admin_activity.started")
    assert [row["target_id"] for row in started] == ["admin_dangerous_action", "admin_new_address"]
    assert {row["details"]["through"] for row in started} == {
        (NOW - monitor.SETTLE - monitor.FIRST_WINDOW).isoformat()
    }


async def test_each_finding_is_reported_once_across_runs_and_processes(pool):
    with patch("serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)):
        await monitor.run_monitor(pool, AdminActivity(), now=NOW)

    # Another process (no local state) an hour later: the audit rows say where
    # the last report ended, and nothing new happened since.
    monitor._SCANNED_THROUGH.clear()
    reset_transition_state()
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        reported = await monitor.run_monitor(pool, AdminActivity(), now=NOW + timedelta(hours=1))

    assert reported == {"admin_new_address": 0, "admin_dangerous_action": 0}
    post.assert_not_awaited()
    assert len(await _alerted_rows(pool)) == 2


async def test_an_undelivered_card_is_reported_by_the_next_run(pool):
    with patch("serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=False)):
        first = await monitor.run_monitor(pool, AdminActivity(), now=NOW)

    assert first == {"admin_new_address": 0, "admin_dangerous_action": 0}
    assert await _alerted_rows(pool) == []

    # The next run lands on another process, which knows only the audit rows.
    monitor._SCANNED_THROUGH.clear()
    reset_dedupe_state()
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        second = await monitor.run_monitor(pool, AdminActivity(), now=NOW + timedelta(hours=1))

    assert second == {"admin_new_address": 5, "admin_dangerous_action": 6}
    assert post.await_count == 2
    rows = await _alerted_rows(pool)
    # The second run covered both hours: it started where the first one did.
    assert {row["details"]["since"] for row in rows} == {
        (NOW - monitor.SETTLE - monitor.FIRST_WINDOW).isoformat()
    }


async def test_a_muted_type_is_held_and_reported_when_the_mute_ends(pool, monkeypatch):
    muted_types = {monitor.DANGEROUS_ACTION_ALERT}

    async def muted(alert_type: str) -> bool:
        return alert_type in muted_types

    monkeypatch.setattr(monitor, "_type_muted", muted)
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        reported = await monitor.run_monitor(pool, AdminActivity(), now=NOW)

    assert reported == {"admin_new_address": 5, "admin_dangerous_action": 0}
    assert list(_posted(post)) == ["Administrator access from a new address"]
    # Nothing records the muted type's findings as handled.
    rows = {row["target_id"]: row["details"] for row in await _alerted_rows(pool)}
    assert "admin_dangerous_action" not in rows

    # The mute ends; the next run, in another process, reports what it held.
    muted_types.clear()
    monitor._SCANNED_THROUGH.clear()
    reset_dedupe_state()
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        second = await monitor.run_monitor(pool, AdminActivity(), now=NOW + timedelta(hours=1))

    assert second == {"admin_new_address": 0, "admin_dangerous_action": 6}
    assert list(_posted(post)) == ["Dangerous administrator actions"]
    rows = {row["target_id"]: row["details"] for row in await _alerted_rows(pool)}
    assert rows["admin_dangerous_action"]["delivered"] is True
    assert rows["admin_dangerous_action"]["findings"] == 6
    assert (
        rows["admin_dangerous_action"]["since"]
        == (NOW - monitor.SETTLE - monitor.FIRST_WINDOW).isoformat()
    )


async def test_a_shorter_lookback_forgets_old_addresses(pool):
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        await monitor.run_monitor(pool, AdminActivity(lookback_days=7), now=NOW)

    access = _posted(post)["Administrator access from a new address"]
    # root's usual address was last used 15 days before the window, outside a
    # week's lookback; the sign-in 30 minutes ago from it is new again.
    assert f"root@example.org from {HOME}: 1 sign-in" in access
    assert "an address the account had not used in the 7 days before" in access


async def test_a_second_replica_waits_for_the_lock(pool):
    async with pool.acquire() as holder:
        await holder.fetchval(monitor._LOCK_SQL)
        try:
            assert await monitor.run_monitor(pool, AdminActivity(), now=NOW) is None
        finally:
            await holder.execute(monitor._UNLOCK_SQL)


async def test_a_delivered_card_that_is_not_recorded_is_sent_again(pool, monkeypatch, caplog):
    record = monitor._record
    failed = False

    async def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("audit write failed")
        await record(*args, **kwargs)

    monkeypatch.setattr(monitor, "_record", fail_once)
    with (
        patch(
            "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
        ) as post,
        pytest.raises(RuntimeError, match="audit write failed"),
    ):
        await monitor.run_monitor(pool, AdminActivity(), now=NOW)

    # The first card went out; writing its record failed, which ended the run.
    assert list(_posted(post)) == ["Administrator access from a new address"]
    assert await _alerted_rows(pool) == []
    assert "admin_new_address card delivered but not recorded" in caplog.text

    # The next hourly run, in the same process, sends that card again.
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        again = await monitor.run_monitor(pool, AdminActivity(), now=NOW + timedelta(hours=1))

    assert again == {"admin_new_address": 5, "admin_dangerous_action": 6}
    assert sorted(_posted(post)) == sorted(monitor.ALERT_TITLES.values())
    assert len(await _alerted_rows(pool)) == 2


async def test_admin_emails_giving_an_account_the_admin_role_is_reported(pool):
    # A listed account the gateway raised at its sign-in, two minutes ago: the
    # store's own write, then moved into the window this run reads.
    async with pool.acquire() as db:
        await db.execute(
            "INSERT INTO users (id, email, password_hash, role, status, email_verified) "
            "VALUES ('owner', 'owner@example.org', 'fixture', 'free', 'active', TRUE)"
        )
    store = PostgresOperationalStore(pool)
    assert await store.promote_listed_account(
        "owner", email="owner@example.org", require_authenticator=False, trigger="sign_in"
    )
    async with pool.acquire() as db:
        await db.execute(
            "UPDATE admin_audit_log SET timestamp = $1 WHERE action = $2",
            ago(minutes=2),
            ADMIN_EMAILS_PROMOTION,
        )

    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        reported = await monitor.run_monitor(pool, AdminActivity(), now=NOW)

    assert reported == {"admin_new_address": 5, "admin_dangerous_action": 7}
    actions = _posted(post)["Dangerous administrator actions"]
    moment = ago(minutes=2).strftime("%Y-%m-%d %H:%M UTC")
    # By the system, which acted for no client: no address is named.
    assert f"ADMIN_EMAILS gave an account the admin role (owner@example.org) at {moment}" in actions
    # The system's other rows are still not reported.
    assert actions.count("permanently deleted") == 1


@pytest.mark.parametrize(
    ("grants", "counted"),
    [
        (["admin_emails"], "1 grant of the admin role by ADMIN_EMAILS"),
        (["an_administrator"], "1 administrator action"),
        (
            ["admin_emails", "an_administrator"],
            "1 administrator action and 1 grant of the admin role by ADMIN_EMAILS",
        ),
    ],
    ids=["admin-emails", "an-administrator", "both"],
)
async def test_a_backlog_counts_a_grant_of_the_admin_role_it_does_not_list(quiet, grants, counted):
    """No card delivered for 20 days: a grant ten days ago is counted, not dropped.

    The cards list the last ``MAX_ITEMIZED`` of their window, here a hard
    delete an hour ago, and count what came before on their first line.
    ``ADMIN_EMAILS`` giving an account the admin role is counted on the
    dangerous-action card, apart from the administrators' actions, as no
    administrator did it; never on the new-address card, which could not have
    listed it (it came from no address). An administrator's grant is an
    administrator's action on both.
    """
    pool = quiet
    last_card = ago(days=20)
    async with pool.acquire() as db:
        for alert_type in monitor.ALERT_TITLES:
            await monitor._record(db, alert_type, since=ago(days=21), until=last_card, findings=1)
    if "admin_emails" in grants:
        # The store's own write, moved ten days back.
        async with pool.acquire() as db:
            await db.execute(
                "INSERT INTO users (id, email, password_hash, role, status, email_verified) "
                "VALUES ('owner', 'owner@example.org', 'fixture', 'free', 'active', TRUE)"
            )
        store = PostgresOperationalStore(pool)
        assert await store.promote_listed_account(
            "owner", email="owner@example.org", require_authenticator=False, trigger="sign_in"
        )
        async with pool.acquire() as db:
            await db.execute(
                "UPDATE admin_audit_log SET timestamp = $1 WHERE action = $2",
                ago(days=10),
                ADMIN_EMAILS_PROMOTION,
            )
    if "an_administrator" in grants:
        grant = {"updated_fields": ["role"], "values": {"role": "admin"}, "previous_role": "free"}
        async with pool.acquire() as db:
            await _insert_audit(
                db, [(ago(days=10), "admin", "root", HOME, "update_user", "u1", True, grant)]
            )
    async with pool.acquire() as db:
        await _insert_audit(
            db, [(ago(hours=1), "admin", "root", NEW, "hard_delete_user", "u1", True, None)]
        )

    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        reported = await monitor.run_monitor(pool, AdminActivity(), now=NOW)

    cut = NOW - monitor.SETTLE - monitor.MAX_ITEMIZED
    stretch = f"from {last_card:%Y-%m-%d %H:%M} UTC to {cut:%Y-%m-%d %H:%M} UTC"
    messages = _posted(post)
    dangerous = messages["Dangerous administrator actions"]
    access = messages["Administrator access from a new address"]
    assert (
        f"Not itemized: {counted} {stretch}, before the last 7 days, which this card lists; "
        "see the admin audit log"
    ) in dangerous
    assert "gave an account the admin role" not in dangerous  # counted, not listed
    assert (
        f"root@example.org permanently deleted an account (u1@example.org) from {NEW}" in dangerous
    )
    assert f"root@example.org from {NEW}: 1 action (hard_delete_user)" in access
    if "an_administrator" in grants:
        assert f"Not itemized: 1 administrator action {stretch}, before" in access
        assert reported == {"admin_new_address": 2, "admin_dangerous_action": 2}
    else:
        assert "Not itemized" not in access
        assert reported == {"admin_new_address": 1, "admin_dangerous_action": 2}
