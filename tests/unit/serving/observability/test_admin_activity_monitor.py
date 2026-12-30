"""Unit tests for the hourly administrator-activity monitor's pure parts.

What counts as a new address, which audited actions are dangerous, how a card
reads, and that a card posts once and closes without a recovery message. The
SQL, the watermark and the exactly-once reporting are covered by
``tests/integration/serving/admin/test_admin_activity_monitor_postgres.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from serving.admin import admin_activity_monitor as monitor
from serving.admin.admin_activity_monitor import (
    Finding,
    card,
    dangerous_description,
    dangerous_findings,
    new_address_findings,
)
from serving.config import app_config
from serving.config.app_config_registry import static_entries
from serving.config.runtime_settings import (
    RUNTIME_SETTINGS_REGISTRY,
    runtime_setting_security_relevant,
)
from serving.observability.alert_config import AdminActivity, alert_config_from_data
from serving.observability.alerts import (
    _STATE_TRANSITIONS,
    reset_dedupe_state,
    reset_transition_state,
)
from serving.storage.base import ADMIN_EMAILS_PROMOTION
from tests.fixtures.app_config_store import FakeAppConfigStore

AT = datetime(2026, 11, 28, 13, 5, tzinfo=UTC)
ROOT = "user:root"


@pytest.fixture(autouse=True)
def _clean_alert_state(monkeypatch):
    for variable in ("SLACK_ALERTS_WEBHOOK_URL", "SLACK_WEBHOOK_URL", "WECOM_ALERTS_WEBHOOK_URL"):
        monkeypatch.delenv(variable, raising=False)
    reset_dedupe_state()
    reset_transition_state()
    yield
    reset_dedupe_state()
    reset_transition_state()


def _sign_in(ip: str, *, minutes: int = 0, outcome: str = "success", **row: Any) -> dict:
    return {
        "who": ROOT,
        "label": "root@example.org",
        "ip": ip,
        "at": AT + timedelta(minutes=minutes),
        "outcome": outcome,
        "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5)",
        **row,
    }


def _action(ip: str | None, action: str, *, minutes: int = 0, **row: Any) -> dict:
    return {
        "who": ROOT,
        "label": "root@example.org",
        "ip": ip,
        "at": AT + timedelta(minutes=minutes),
        "action": action,
        **row,
    }


# --- new addresses --------------------------------------------------------------


def test_a_sign_in_from_an_address_the_account_used_is_not_new() -> None:
    assert new_address_findings([_sign_in("203.0.113.9")], [], {ROOT: {"203.0.113.9"}}) == []


def test_a_sign_in_from_a_new_address_is_one_finding_with_its_attempts() -> None:
    findings = new_address_findings(
        [
            _sign_in("198.51.100.20", minutes=2),
            _sign_in("198.51.100.20", outcome="failure"),
            _sign_in("203.0.113.9", minutes=1),
        ],
        [],
        {ROOT: {"203.0.113.9"}},
    )

    assert findings == [
        Finding(
            AT,
            "root@example.org from 198.51.100.20: 1 sign-in, 1 failed sign-in attempt; "
            "first at 2026-11-28 13:05 UTC; Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5)",
        )
    ]


def test_a_hosts_rotating_ipv6_addresses_are_one_address() -> None:
    known = {ROOT: {"2a00:1450:4001:81c::/64"}}

    assert new_address_findings([_sign_in("2a00:1450:4001:81c::beef")], [], known) == []
    [finding] = new_address_findings([_sign_in("2a00:1450:4001:999::1")], [], known)
    assert finding.text.startswith(
        "root@example.org from 2a00:1450:4001:999::1 (2a00:1450:4001:999::/64): 1 sign-in;"
    )


def test_a_session_acting_from_an_address_with_no_sign_in_is_reported() -> None:
    [finding] = new_address_findings(
        [],
        [
            _action("192.0.2.60", "system.restart", minutes=4),
            _action("192.0.2.60", "config.update"),
            _action("192.0.2.60", "config.update", minutes=1),
        ],
        {ROOT: {"203.0.113.9"}},
    )

    assert finding.text == (
        "root@example.org from 192.0.2.60: 3 actions (config.update, system.restart); "
        "first at 2026-11-28 13:05 UTC; no sign-in from this address"
    )


def test_the_admin_token_from_a_new_address_is_reported() -> None:
    token = {"who": "token", "label": "ADMIN_TOKEN"}
    [finding] = new_address_findings(
        [],
        [_action("192.0.2.77", "config.restore", **token), _action("192.0.2.1", "x", **token)],
        {"token": {"192.0.2.1"}},
    )

    assert finding.text == (
        "ADMIN_TOKEN from 192.0.2.77: 1 action (config.restore); first at 2026-11-28 13:05 UTC"
    )


def test_an_unrecorded_address_is_never_new() -> None:
    assert new_address_findings([_sign_in("unknown")], [_action(None, "delete_user")], {}) == []


def test_each_account_and_address_is_its_own_finding() -> None:
    ops = {"who": "user:ops", "label": "ops@example.org"}
    findings = new_address_findings(
        [_sign_in("192.0.2.50", minutes=1), _sign_in("192.0.2.50", **ops)],
        [_action("192.0.2.51", "delete_user", minutes=2)],
        {},
    )

    assert [finding.text.split(":")[0] for finding in findings] == [
        "ops@example.org from 192.0.2.50",
        "root@example.org from 192.0.2.50",
        "root@example.org from 192.0.2.51",
    ]


def test_sign_ins_and_actions_are_listed_before_failed_attempts() -> None:
    findings = new_address_findings(
        [
            _sign_in("192.0.2.50", outcome="failure"),
            _sign_in("192.0.2.51", outcome="failure", minutes=1),
            _sign_in("192.0.2.53", minutes=3),
        ],
        [_action("192.0.2.52", "delete_user", minutes=2)],
        {},
    )

    assert [finding.text.split(":")[0] for finding in findings] == [
        "root@example.org from 192.0.2.52",
        "root@example.org from 192.0.2.53",
        "root@example.org from 192.0.2.50",
        "root@example.org from 192.0.2.51",
    ]


# --- dangerous actions ----------------------------------------------------------


@pytest.mark.parametrize(
    ("details", "description"),
    [
        ({"values": {"role": "admin"}}, "gave an account the admin role"),
        ({"values": {"role": "internal"}}, "gave an account the internal role"),
        # A save that sent the role the account already had grants nothing.
        ({"values": {"role": "admin"}, "previous_role": "admin"}, None),
        ({"values": {"role": "pro"}}, None),
        (None, None),
    ],
)
def test_granting_a_privileged_role_is_dangerous(details, description) -> None:
    assert dangerous_description("update_user", details) == description


@pytest.mark.parametrize(
    ("details", "description"),
    [
        (
            {"values": {"role": "pro"}, "previous_role": "admin"},
            "took the admin role from an account",
        ),
        (
            {"values": {"status": "suspended"}, "role": "admin"},
            "suspended an administrator account",
        ),
        (
            {"values": {"status": "active", "admin_note": "back"}, "role": "admin"},
            "reactivated an account with the admin role",
        ),
        (
            {"values": {"status": "active"}, "role": "internal"},
            "reactivated an account with the internal role",
        ),
        # Lowering a role that was not admin, suspending or reactivating any
        # other account: routine. So is a row from before the role was recorded.
        ({"values": {"role": "free"}, "previous_role": "internal"}, None),
        ({"values": {"status": "suspended"}, "role": "internal"}, None),
        ({"values": {"status": "active"}, "role": "pro"}, None),
        # Reactivated with the lower role the same request sets: ``role`` is
        # the one it comes back with.
        (
            {
                "values": {"status": "active", "role": "free"},
                "previous_role": "internal",
                "role": "free",
            },
            None,
        ),
    ],
)
def test_taking_an_administrator_away_or_giving_a_privileged_account_back_is_dangerous(
    details, description
) -> None:
    assert dangerous_description("update_user", details) == description


@pytest.mark.parametrize(
    ("action", "details", "description"),
    [
        ("resume_user", {"role": "admin"}, "resumed a deleted account with the admin role"),
        (
            "approve_user",
            {"role": "admin", "note": None},
            "approved an account with the admin role",
        ),
        ("resume_user", {"role": "free"}, None),
        # Rows from before the role was recorded.
        ("resume_user", {"reason": None}, None),
        ("approve_user", None, None),
    ],
)
def test_giving_back_an_account_with_a_privileged_role_is_dangerous(
    action, details, description
) -> None:
    assert dangerous_description(action, details) == description


@pytest.mark.parametrize(
    ("action", "details", "description"),
    [
        ("config.update", {"key": "SLACK_WEBHOOK_URL"}, "changed the setting SLACK_WEBHOOK_URL"),
        ("settings.update", {"key": "signup_enabled"}, "changed the setting SIGNUP_ENABLED"),
        ("config.reset", {"key": "trusted_proxies"}, "reset the setting TRUSTED_PROXIES"),
        (
            "config.update",
            {"key": "API_KEY_PEPPER", "changed": True},
            "changed the setting API_KEY_PEPPER",
        ),
        # Where a model's requests, and the provider's keys with them, are sent.
        ("config.update", {"key": "MODEL_CATALOG"}, "changed the setting MODEL_CATALOG"),
        ("config.reset", {"key": "MINIMAX_BASE_URL"}, "reset the setting MINIMAX_BASE_URL"),
        ("config.update", {"key": "LOG_LEVEL", "old_value": 1, "new_value": 2}, None),
        ("settings.update", {"key": "auto_mode_enabled"}, None),
    ],
)
async def test_changing_a_sensitive_or_secret_setting_is_dangerous(
    action, details, description
) -> None:
    await app_config.load(FakeAppConfigStore())

    assert dangerous_description(action, details) == description


async def test_a_change_of_a_setting_is_dangerous_when_it_needs_confirming() -> None:
    """One rule decides both, so no setting is guarded and yet left out of the card."""
    await app_config.load(FakeAppConfigStore())

    for entry in static_entries():
        reported = dangerous_description("config.update", {"key": entry.key}) is not None
        assert reported == app_config.security_relevant(entry.key), entry.key
    for key in RUNTIME_SETTINGS_REGISTRY:
        reported = dangerous_description("settings.update", {"key": key}) is not None
        assert reported == runtime_setting_security_relevant(key), key


@pytest.mark.parametrize(
    ("action", "description"),
    [
        ("batch.files.download", "downloaded a batch file"),
        ("batch.results.read", "read a batch's results"),
        ("batch.results.download", "downloaded a batch's results"),
        ("set_provider_key_min_role", "changed which roles a provider key serves"),
        ("set_provider_env_key_min_role", "changed which roles a provider key serves"),
        ("signup_domain.add", "added a domain to the signup allowlist"),
        ("signup_domain.remove", "removed a domain from the signup allowlist"),
        ("join_code.create", "created a sign-up join code"),
    ],
)
def test_batch_data_key_roles_and_the_signup_allowlist_are_on_the_card(action, description) -> None:
    assert dangerous_description(action, {}) == description


@pytest.mark.parametrize(
    ("action", "details", "description"),
    [
        (
            "experiments.create",
            {"widened": ["start"]},
            "started an experiment, which runs users' requests again in shadow",
        ),
        (
            "experiments.update",
            {"widened": ["rate", "text"]},
            "widened what an experiment runs",
        ),
        # Creating a stopped experiment, narrowing a running one: routine.
        ("experiments.create", {"widened": []}, None),
        ("experiments.update", None, None),
        ("experiments.stop", {"widened": ["start"]}, None),
        (
            "experiments.settings",
            {"key": "experiments_enabled", "new_value": True, "widened": True},
            "turned experiments on",
        ),
        (
            "experiments.settings",
            {"key": "experiments_retention_days", "new_value": 90, "widened": True},
            "raised the experiment setting experiments_retention_days",
        ),
        (
            "experiments.settings",
            {"key": "experiments_enabled", "new_value": False, "widened": False},
            None,
        ),
    ],
)
def test_running_more_of_users_requests_in_shadow_is_dangerous(
    action, details, description
) -> None:
    assert dangerous_description(action, details) == description


@pytest.mark.parametrize(
    ("action", "details", "description"),
    [
        (
            "routing.provider_routes.update",
            {"model_id": "m", "new_endpoint_id": "m:mirror-api", "target_changed": True},
            "pointed a catalog route at a new target",
        ),
        # A row from before the save recorded whether it moved the route.
        ("routing.provider_routes.update", None, "pointed a catalog route at a new target"),
        (
            "routing.provider_routes.candidate.create",
            {"model_id": "m", "endpoint_id": "m:mirror-api"},
            "added a route to a model",
        ),
        (
            "routing.provider_routes.candidate.update",
            {"model_id": "m", "verified": True},
            "pointed a route at a new target",
        ),
        # A weight, limit or deployment edit keeps where the route sends requests.
        ("routing.provider_routes.candidate.update", {"model_id": "m", "verified": False}, None),
        (
            "routing.provider_routes.update",
            {"model_id": "m", "new_endpoint_id": "m:featherless-api", "target_changed": False},
            None,
        ),
        (
            "nimbus.model.update",
            {"target_changed": True},
            "pointed a model's Nimbus routes at a new target",
        ),
        # A row from before ``target_changed`` cannot tell a timing edit from a new target.
        (
            "nimbus.model.update",
            {"route_ids": ["nimbus-1"]},
            "pointed a model's Nimbus routes at a new target",
        ),
        ("nimbus.model.update", {"target_changed": False}, None),
        (
            "nimbus.edit",
            {"target_changed": True},
            "pointed a Nimbus engine's KV event feed at a new address",
        ),
        ("nimbus.edit", {"target_changed": False}, None),
    ],
)
def test_sending_a_models_requests_somewhere_new_is_dangerous(action, details, description) -> None:
    assert dangerous_description(action, details) == description


@pytest.mark.parametrize(
    ("action", "details", "description"),
    [
        (
            "routing.provider_routes.model.create",
            {"model_id": "m", "required_role": "free"},
            "created a model that accounts other than administrators may use",
        ),
        # A model reserved for an application serves its users whatever its role.
        (
            "routing.provider_routes.model.create",
            {"model_id": "m", "required_role": "admin", "reserved_for": ["agent.example.org"]},
            "created a model that accounts other than administrators may use",
        ),
        (
            "routing.provider_routes.model.create",
            {"model_id": "m", "required_role": "admin", "reserved_for": []},
            "created a model with a route to its target",
        ),
        # Removing a model drops its overrides, the required role among them.
        (
            "routing.provider_routes.model.delete",
            {"model_id": "m", "route_id": "m:local-8010", "source": "config"},
            "removed a model",
        ),
    ],
)
def test_changing_who_may_use_a_model_is_dangerous(action, details, description) -> None:
    assert dangerous_description(action, details) == description


@pytest.mark.parametrize(
    ("action", "details", "description"),
    [
        (
            "confirmation.refused",
            {"action": "Exporting secret values", "status": 400},
            "tried a guarded change: Exporting secret values",
        ),
        # A route save audits its refused confirmation as the check it did not make.
        (
            "routing.provider_routes.verify",
            {"model_id": "m", "confirmation_refused": True},
            "pointed a route at a new target",
        ),
        ("routing.provider_routes.verify", {"model_id": "m", "error": "Provider said no"}, None),
    ],
)
def test_a_refused_confirmation_is_dangerous(action, details, description) -> None:
    assert dangerous_description(action, details) == description


@pytest.mark.parametrize("action", ["approve_user", "create_key"])
def test_routine_actions_are_not_dangerous(action) -> None:
    assert dangerous_description(action, {"values": {"role": "admin"}}) is None


def test_dangerous_findings_read_as_who_did_what_from_where() -> None:
    rows = [
        {
            "at": AT + timedelta(minutes=10),
            "action": "approve_user",
            "actor_label": "root@example.org",
            "ip": "203.0.113.9",
            "target_label": "u1@example.org",
            "success": True,
            "details": None,
        },
        {
            "at": AT + timedelta(minutes=5),
            "action": "hard_delete_user",
            "actor_label": "root@example.org",
            "ip": "203.0.113.9",
            "target_label": "u1@example.org",
            "success": True,
            "details": None,
        },
        {
            "at": AT,
            "action": "alerts.mute",
            "actor_label": "ADMIN_TOKEN",
            "ip": None,
            "target_label": "alert_type admin_new_address",
            "success": False,
            "details": None,
        },
    ]

    assert [finding.text for finding in dangerous_findings(rows)] == [
        "ADMIN_TOKEN muted an alert type (alert_type admin_new_address), refused, "
        "from an unrecorded address at 2026-11-28 13:05 UTC",
        "root@example.org permanently deleted an account (u1@example.org) "
        "from 203.0.113.9 at 2026-11-28 13:10 UTC",
    ]


def test_a_refused_confirmation_names_its_account_once() -> None:
    [finding] = dangerous_findings(
        [
            {
                "at": AT,
                "action": "confirmation.refused",
                "actor_label": "root@example.org",
                "ip": "203.0.113.9",
                "target_label": "u1@example.org",
                "success": False,
                "details": {"action": "Giving u1@example.org the admin role", "status": 400},
            }
        ]
    )

    assert finding.text == (
        "root@example.org tried a guarded change: Giving u1@example.org the admin role, refused, "
        "from 203.0.113.9 at 2026-11-28 13:05 UTC"
    )


def test_a_finding_names_an_account_whose_name_is_a_word_of_it() -> None:
    [finding] = dangerous_findings(
        [
            {
                "at": AT,
                "action": "update_user",
                "actor_label": "root@example.org",
                "ip": "203.0.113.9",
                "target_label": "admin",
                "success": True,
                "details": {"values": {"status": "suspended"}, "role": "admin"},
            }
        ]
    )

    assert finding.text == (
        "root@example.org suspended an administrator account (admin) "
        "from 203.0.113.9 at 2026-11-28 13:05 UTC"
    )


def test_admin_emails_giving_an_account_the_admin_role_is_named_without_an_address() -> None:
    # The audit row as the store writes it and the card's query reads it: by
    # the system, which acted for no client, so no address is named.
    row = {
        "at": AT,
        "action": ADMIN_EMAILS_PROMOTION,
        "actor_type": "system",
        "actor_id": None,
        "actor_label": None,
        "ip": None,
        "success": True,
        "details": '{"email": "owner@example.org", "trigger": "sign_in"}',
        "target_type": "user",
        "target_id": "u-owner",
        "target_user_label": "owner@example.org",
    }

    assert [finding.text for finding in monitor._dangerous([row])] == [
        "ADMIN_EMAILS gave an account the admin role (owner@example.org) at 2026-11-28 13:05 UTC"
    ]


# --- the card ---------------------------------------------------------------------


def test_a_card_lists_its_window_and_findings() -> None:
    findings = [Finding(AT, "first"), Finding(AT, "second")]

    assert card(findings, since=AT, until=AT + timedelta(hours=1), lookback_days=30) == {
        "window": "2026-11-28 13:05 UTC to 2026-11-28 14:05 UTC",
        "new": "an address the account had not used in the 30 days before",
        "1": "first",
        "2": "second",
    }


def test_a_long_card_counts_what_it_does_not_list() -> None:
    findings = [Finding(AT, f"line {i}") for i in range(monitor.MAX_LISTED + 3)]

    context = card(findings, since=AT, until=AT)

    assert str(monitor.MAX_LISTED) in context
    assert str(monitor.MAX_LISTED + 1) not in context
    assert context["more"] == "3 more: see the admin audit log and sign-in records"
    assert "new" not in context


@pytest.mark.parametrize("alert_type", [monitor.NEW_ADDRESS_ALERT, monitor.DANGEROUS_ACTION_ALERT])
async def test_a_card_posts_once_and_closes_without_a_recovery(monkeypatch, alert_type) -> None:
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
    stamp = "2026-11-28T14:06:00+00:00"
    with patch(
        "serving.observability.alerts._post_to_slack", new=AsyncMock(return_value=True)
    ) as post:
        sent = await monitor._send(alert_type, stamp, {"1": "root@example.org from 192.0.2.50"})

    assert sent is True
    post.assert_awaited_once()
    message = post.await_args.args[1]
    assert monitor.ALERT_TITLES[alert_type] in message
    assert "192.0.2.50" in message
    assert "Recovered" not in message
    assert not _STATE_TRANSITIONS.is_firing(f"{alert_type}:{stamp}")


# --- running and scheduling -------------------------------------------------------


async def test_an_off_or_channel_less_monitor_reads_nothing(monkeypatch) -> None:
    pool = MagicMock()
    pool.acquire.side_effect = AssertionError("the monitor must not read the database")

    assert await monitor.run_monitor(pool, AdminActivity(enabled=False)) == {}
    assert await monitor.run_monitor(pool, AdminActivity()) == {}  # no channel configured
    monkeypatch.setenv("SLACK_ALERTS_WEBHOOK_URL", "https://hooks.slack.com/x")
    assert await monitor.run_monitor(pool, AdminActivity(enabled=False)) == {}


def test_the_job_runs_hourly_unless_the_rules_turn_it_off() -> None:
    scheduler = MagicMock()

    monitor.register_monitor_job(scheduler, "pool", AdminActivity(lookback_days=7))
    monitor.register_monitor_job(scheduler, "pool", AdminActivity(enabled=False))

    scheduler.add_job.assert_called_once()
    call = scheduler.add_job.call_args
    assert call.args[0] is monitor.monitor_job
    assert call.kwargs["args"] == ["pool", AdminActivity(lookback_days=7)]
    assert call.kwargs["id"] == "admin_activity_monitor"
    assert str(call.kwargs["trigger"].fields[6]) == str(monitor.RUN_MINUTE)  # minute field


def test_the_rules_document_configures_the_monitor() -> None:
    assert alert_config_from_data({}).admin_activity == AdminActivity()
    configured = alert_config_from_data({"admin_activity": {"lookback_days": 7}})
    assert configured.admin_activity == AdminActivity(enabled=True, lookback_days=7)
    with patch("serving.config.documents.get", return_value={"admin_activity": {"enabled": False}}):
        assert monitor.load_config() == AdminActivity(enabled=False)
    with patch("serving.config.documents.get", side_effect=RuntimeError("no document")):
        assert monitor.load_config() == AdminActivity()


async def test_the_scheduled_run_never_raises(monkeypatch) -> None:
    monkeypatch.setattr(monitor, "run_monitor", AsyncMock(side_effect=RuntimeError("db down")))

    await monitor.monitor_job("pool", AdminActivity())
