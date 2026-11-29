"""The daily alert report against real tables.

Seeds alert history in a schema of its own, shaped like what the backend
writes, and runs :func:`serving.admin.daily_alert_report.run_report` with the
channel's post patched: what the card says, which records it counts and which
it leaves out, the ``daily_alert_report.sent`` audit row that records the
window, and that a window is reported once and again after an undelivered card.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from serving.admin import daily_alert_report as report
from serving.observability.alert_config import DailyReport
from serving.observability.alerts import reset_dedupe_state, reset_transition_state
from tests.fixtures import postgres

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

NOW = datetime.now(UTC).replace(microsecond=0)
DEPLOYMENT = "test-deployment"
ENVIRONMENT = "production"


def ago(**delta: float) -> datetime:
    return NOW - timedelta(**delta)


def _event(
    kind: str,
    key: str,
    at: datetime,
    *,
    episode: str | None = None,
    reason: str | None = None,
    count: int | None = None,
    outcome: str | None = None,
    notification: str | None = "firing",
    environment: str = ENVIRONMENT,
    origin: str = "live",
) -> tuple[Any, ...]:
    alert_type = key.split(":", 1)[0]
    endpoint = key.split(":", 1)[1] if alert_type in ("circuit_open", "upstream_auth") else None
    facts = {"notification": notification} if notification else {}
    return (
        uuid.uuid4(),
        uuid.uuid4().hex,
        DEPLOYMENT,
        environment,
        at,
        kind,
        origin,
        alert_type,
        key,
        endpoint,
        episode,
        reason,
        count,
        at if kind == "suppression_summary" else None,
        outcome,
        json.dumps(facts),
    )


def _history() -> list[tuple[Any, ...]]:
    balance = "circuit_open:glm-5.3-flash:zai-api"
    busy = "circuit_open:standard:staging-api"
    flaky = "circuit_open:qwen3.6-35b:local-8001"
    auth = "upstream_auth:qwen3.6-35b:staging-api"
    return [
        # A dry account: one episode, its first held firing then a bucket of 40.
        _event("condition_triggered", balance, ago(hours=6), episode="ep_a", notification=None),
        _event(
            "notification_decision",
            balance,
            ago(hours=6),
            episode="ep_a",
            reason="report_only_credential",
        ),
        _event(
            "suppression_summary",
            balance,
            ago(hours=5),
            episode="ep_a",
            reason="report_only_credential",
            count=40,
            notification=None,
        ),
        # The same key, a second episode later in the day.
        _event("condition_triggered", balance, ago(hours=2), episode="ep_b", notification=None),
        _event(
            "notification_decision",
            balance,
            ago(hours=2),
            episode="ep_b",
            reason="report_only_credential",
        ),
        # A concurrency limit and a rejected key.
        _event("condition_triggered", busy, ago(hours=4), episode="ep_c", notification=None),
        _event(
            "notification_decision",
            busy,
            ago(hours=4),
            episode="ep_c",
            reason="report_only_concurrency",
        ),
        _event("condition_triggered", auth, ago(hours=3), episode="ep_d", notification=None),
        _event(
            "notification_decision",
            auth,
            ago(hours=3),
            episode="ep_d",
            reason="report_only_credential",
        ),
        # A circuit that pages: paged once, one repeat in its cooldown (not counted),
        # a recovery card (not counted) and one firing held by a mute.
        _event("condition_triggered", flaky, ago(hours=1), episode="ep_e", notification=None),
        _event("delivery_result", flaky, ago(hours=1), episode="ep_e", outcome="accepted"),
        _event("notification_decision", flaky, ago(minutes=50), episode="ep_e", reason="cooldown"),
        _event(
            "notification_decision", flaky, ago(minutes=45), episode="ep_e", reason="type_muted"
        ),
        _event(
            "delivery_result",
            flaky,
            ago(minutes=30),
            episode="ep_e",
            outcome="accepted",
            notification="resolution",
        ),
        # A 5xx burst whose page was refused by the channel.
        _event(
            "condition_triggered", "fivexx_rate", ago(hours=7), episode="ep_f", notification=None
        ),
        _event("delivery_result", "fivexx_rate", ago(hours=7), episode="ep_f", outcome="rejected"),
        # Left out: before the window, another environment, an admin test send.
        _event(
            "notification_decision",
            balance,
            ago(days=3),
            episode="ep_old",
            reason="report_only_credential",
        ),
        _event(
            "notification_decision",
            balance,
            ago(hours=1),
            episode="ep_stg",
            reason="report_only_credential",
            environment="staging",
        ),
        _event("delivery_result", "fivexx_rate", ago(hours=1), outcome="accepted", origin="test"),
    ]


async def _seed(db, rows: list[tuple[Any, ...]]) -> None:
    await db.executemany(
        "INSERT INTO alert_history_events "
        "(record_id, source, source_namespace, origin_record_id, payload_digest, schema_version, "
        " deployment_id, target_environment, occurred_at, kind, origin, alert_type, alert_key, "
        " endpoint_id, episode_id, decision_reason, count, bucket_start, outcome, facts) "
        "VALUES ($1, 'backend', $3, $2, 'digest', 1, $3, $4, $5, $6, $7, $8, $9, $10, $11, "
        " $12, $13, $14, $15, $16::jsonb)",
        rows,
    )


@pytest_asyncio.fixture
async def pool(monkeypatch):
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
    monkeypatch.setattr(report, "_history_scope", lambda: (DEPLOYMENT, ENVIRONMENT))
    reset_dedupe_state()
    reset_transition_state()
    schema = "daily_alert_report_" + uuid.uuid4().hex
    conn = await postgres.connect()
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    pool = await postgres.create_pool(
        min_size=1, max_size=2, server_settings={"search_path": schema}
    )
    try:
        async with pool.acquire() as db:
            for table in ("alert_history_events", "admin_audit_log"):
                await db.execute(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING ALL)")
            await _seed(db, _history())
        yield pool
    finally:
        await pool.close()
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await conn.close()
        reset_dedupe_state()
        reset_transition_state()


async def _sent_rows(pool) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT actor_type, target_type, target_id, details FROM admin_audit_log "
            "WHERE action = 'daily_alert_report.sent' ORDER BY timestamp"
        )
    return [{**dict(row), "details": json.loads(row["details"])} for row in rows]


def _report_message(post: AsyncMock) -> str:
    messages = [call.args[1] for call in post.await_args_list if report.TITLE in call.args[1]]
    assert len(messages) == 1, messages
    return messages[0]


async def test_a_report_counts_the_held_alerts_and_every_other_type(pool):
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        counts = await report.run_report(pool, DailyReport(), now=NOW)

    assert counts == {"held": 44, "other_types": 2}
    message = _report_message(post)
    assert "Credential (Held):* 43 firings held across 2 alerts" in message
    assert "circuit_open:glm-5.3-flash:zai-api: 2 incidents, 42 firings" in message
    assert "upstream_auth:qwen3.6-35b:staging-api: 1 incident, 1 firing" in message
    assert "Concurrency (Held):* 1 firing held across 1 alert" in message
    assert "circuit_open:standard:staging-api: 1 incident, 1 firing" in message
    # Held incidents are not counted again as circuit_open incidents.
    assert "circuit_open: 1 incident, 1 paged, 1 not paged (muted, snoozed or held back)" in message
    assert "fivexx_rate: 1 incident, 0 paged, 1 not delivered" in message
    assert "upstream_auth:" not in message.split("Other Alerts")[1]
    # Only one card: the report closes without a recovery message.
    assert len(post.await_args_list) == 1

    [row] = await _sent_rows(pool)
    assert (row["actor_type"], row["target_type"], row["target_id"]) == (
        "system",
        "alert_type",
        "daily_alert_report",
    )
    assert row["details"]["delivered"] is True
    assert datetime.fromisoformat(row["details"]["through"]) == NOW
    assert datetime.fromisoformat(row["details"]["since"]) == NOW - report.FIRST_WINDOW


async def test_a_window_is_reported_once_and_the_next_report_starts_where_it_ended(pool):
    with patch("serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)):
        assert await report.run_report(pool, DailyReport(), now=NOW) is not None
        assert await report.run_report(pool, DailyReport(), now=NOW + timedelta(hours=1)) is None
    later = NOW + timedelta(days=1)
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        counts = await report.run_report(pool, DailyReport(), now=later)
    assert counts == {"held": 0, "other_types": 0}
    message = _report_message(post)
    assert "nothing held" in message
    rows = await _sent_rows(pool)
    assert [datetime.fromisoformat(r["details"]["since"]) for r in rows] == [
        NOW - report.FIRST_WINDOW,
        NOW,
    ]


async def test_an_undelivered_report_is_sent_again_with_the_next_one(pool):
    with patch("serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=False)):
        assert await report.run_report(pool, DailyReport(), now=NOW) == {}
    assert await _sent_rows(pool) == []
    reset_dedupe_state()
    reset_transition_state()
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        counts = await report.run_report(pool, DailyReport(), now=NOW + timedelta(minutes=5))
    assert counts == {"held": 44, "other_types": 2}
    _report_message(post)


async def test_a_muted_report_is_recorded_without_a_card(pool, monkeypatch):
    monkeypatch.setattr(report, "_type_muted", AsyncMock(return_value=True))
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        assert await report.run_report(pool, DailyReport(), now=NOW) == {
            "held": 44,
            "other_types": 2,
        }
    post.assert_not_awaited()
    [row] = await _sent_rows(pool)
    assert row["details"]["delivered"] is False
