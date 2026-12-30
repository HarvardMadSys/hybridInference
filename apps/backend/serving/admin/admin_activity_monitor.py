"""Hourly watch on administrator accounts, reported through the alert channel.

Every hour one replica reads what administrators did since the last report and
sends up to two cards to the configured Slack or WeCom channel
(:func:`serving.observability.alerts.alert_slack`):

* **Administrator access from a new address** (alert type ``admin_new_address``).
  An administrator signed in, or failed to sign in, from an address the
  account had not used in the previous ``lookback_days`` (neither signed in
  from nor acted from), or an administrator's session acted from such an
  address, on an admin route or on its own account's routes, or the shared
  ``ADMIN_TOKEN`` acted from an address it had not acted from in that time. An
  address is an IPv4 address or an IPv6 /64
  (:func:`serving.utils.client_addresses.address_key`), so a host's
  rotating IPv6 privacy addresses are one address. Only accounts with the
  admin role are watched: an internal account cannot reach the admin routes.
* **Dangerous administrator actions** (``admin_dangerous_action``): an audited
  action in :data:`DANGEROUS_ACTIONS`, an account given the admin or internal
  role it did not have, an administrator's role taken away or an
  administrator suspended, an account with the admin or internal role
  reactivated, resumed or approved, a change to a setting that needs the
  administrator's confirmation, a model created or removed or a route
  pointed at a new target, or an experiment started or widened, or
  experiments turned on or their limits raised, by an administrator or the
  admin token. Refused attempts count too, and so does any refused
  confirmation. So does ``ADMIN_EMAILS`` giving an account the admin role,
  which no administrator did: the gateway records it as the system
  (:data:`~serving.storage.base.ADMIN_EMAILS_PROMOTION`), and a card names it
  ``ADMIN_EMAILS``, with no address.

**Each finding is reported once.** A run holds an advisory lock, so replicas
take turns, and starts where the last report ended: once a card is delivered,
an ``admin_activity.alerted`` audit row (actor ``system``) records how far it
covered. A card the channel did not take is not recorded, so the next run
reports it again with whatever followed. A muted alert type is treated the same
way: its findings are held, not recorded, and reported once the mute ends. The
global alert snooze does not hold these types (``alert_slack`` sends them
through it), and the admin API mutes them only for a bounded time and only for
a signed-in administrator who confirms (``ADMIN_ACTIVITY_MAX_MUTE_SECONDS``),
so the credential they watch can at most delay them, never silence them.

**Nothing is skipped.** A run starts where the last report ended however long
ago that was. It lists the findings of the last :data:`MAX_ITEMIZED` of its
window; a longer backlog (cards refused for more than a week, the monitor off
or without a channel) has its earlier part counted instead: the card's first
line says how many administrator actions were not itemized, and from when to
when, and also how many sign-ins (for new addresses) or grants of the admin
role by ``ADMIN_EMAILS`` (for dangerous actions). The first run ever covers
the last hour, and records that it started there (an
``admin_activity.started`` row), so every later run in any process starts
from a recorded point.

The monitor reads nothing while no alert channel is configured, and is off
when the alert rules set ``admin_activity.enabled: false``. It needs the
gateway to know client addresses (see the trusted-proxy settings): an event
whose address was not recorded is never new.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from serving.admin.daily_alert_report import _moment, _plural
from serving.audit import AuditActor, AuditTarget, audit_columns
from serving.config import app_config
from serving.config.runtime_settings import (
    RUNTIME_SETTINGS_REGISTRY,
    runtime_setting_security_relevant,
)
from serving.observability.alert_config import AdminActivity
from serving.observability.alerts import AlertSeverity, alert_on_transition, configured_sink
from serving.storage.audit_schema import insert_audit_row
from serving.storage.base import ADMIN_EMAILS_PROMOTION
from serving.utils.client_addresses import address_key
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    import asyncpg

logger = get_logger(__name__)

#: The two alert types (registered in :mod:`serving.observability.alert_types`).
NEW_ADDRESS_ALERT = "admin_new_address"
DANGEROUS_ACTION_ALERT = "admin_dangerous_action"
ALERT_TITLES = {
    NEW_ADDRESS_ALERT: "Administrator access from a new address",
    DANGEROUS_ACTION_ALERT: "Dangerous administrator actions",
}

#: The minute past each hour the monitor runs, clear of the hourly rollups
#: (minutes 5, 10, 15, ...) and the user-tag detector (2, 12, 22, ...).
RUN_MINUTE = 7
#: Rows younger than this are left to the next run, so that a write still
#: committing when a run reads is not passed over.
SETTLE = timedelta(minutes=1)
#: What the very first run covers.
FIRST_WINDOW = timedelta(hours=1)
#: The most of a run's window it reads row by row and lists. Anything before
#: that in a longer backlog is counted on the card, not dropped.
MAX_ITEMIZED = timedelta(days=7)
#: Findings one card lists; the rest are counted.
MAX_LISTED = 20

#: The audit actions that record what a card covered, and where monitoring
#: started for an alert type that has had no card yet.
ALERTED_ACTION = "admin_activity.alerted"
STARTED_ACTION = "admin_activity.started"
#: How findings name the shared admin token, which belongs to no account.
TOKEN_LABEL = "ADMIN_TOKEN"
_TOKEN = "token"
#: How findings name ``ADMIN_EMAILS`` giving an account the admin role: the
#: only row by the system that a card reports.
ADMIN_EMAILS_LABEL = "ADMIN_EMAILS"

#: Audited actions that are dangerous whatever their details: they grant or
#: remove access, change how an administrator's own account signs in, expose
#: users' data or the gateway's secrets, change where traffic goes, or silence
#: the monitoring and the record of it.
DANGEROUS_ACTIONS: dict[str, str] = {
    "hard_delete_user": "permanently deleted an account",
    "delete_user": "deleted an account",
    "two_factor.reset": "removed an account's authenticator",
    "unlink_sso_identity": "disconnected an account's single sign-on identity",
    "unbind_phone": "removed an account's mobile number",
    # An administrator's own sign-in, changed on its own account's routes.
    "two_factor.enable": "set up an authenticator",
    "two_factor.disable": "removed an authenticator",
    "two_factor.recovery_codes": "made new recovery codes",
    "link_sso_identity": "connected a single sign-on identity",
    "bind_phone": "bound a mobile number",
    "bind_email": "changed its sign-in email",
    "create_service_account": "created a service account",
    "rotate_service_account_key": "rotated a service account's API key",
    "reveal_key": "revealed an API key",
    "export_requests": "exported request logs",
    "batch.requests.read": "read a batch's prompts and answers",
    "batch.files.download": "downloaded a batch file",
    "batch.results.read": "read a batch's results",
    "batch.results.download": "downloaded a batch's results",
    "config.backup": "downloaded a configuration backup",
    "config.restore": "restored a configuration backup",
    "add_provider_key": "added a provider key",
    "delete_provider_key": "deleted a provider key",
    "remove_provider_env_key": "removed a provider key set in the environment",
    "set_provider_key_min_role": "changed which roles a provider key serves",
    "set_provider_env_key_min_role": "changed which roles a provider key serves",
    "provider_definition.create": "added a provider definition",
    "provider_definition.update": "changed a provider definition",
    "provider_definition.delete": "deleted a provider definition",
    # Where a model's requests, and the provider's keys with them, are sent.
    "routing.provider_routes.candidate.create": "added a route to a model",
    # With its overrides, its required role among them.
    "routing.provider_routes.model.delete": "removed a model",
    # Whose sign-ups are approved without an administrator.
    "signup_domain.add": "added a domain to the signup allowlist",
    "signup_domain.remove": "removed a domain from the signup allowlist",
    "join_code.create": "created a sign-up join code",
    "alerts.mute": "muted an alert type",
    "alerts.snooze": "snoozed all alerts",
    "login_events.purge": "purged sign-in records",
    "auth_blocks.clear": "lifted an auth-failure block",
    "system.restart": "restarted the gateway",
    # By the system: ADMIN_EMAILS raised an account (serving.auth.admin_emails).
    ADMIN_EMAILS_PROMOTION: "gave an account the admin role",
}

#: A guarded change whose confirmation was refused; its details name the change
#: (``serving.servers.routers.admin.reauthentication``).
_CONFIRMATION_REFUSED = "confirmation.refused"

#: Route saves that are dangerous when they send a model's requests somewhere:
#: a new model's first route, and an edit that changed a route's target (a
#: runtime route's audit row says ``verified``, as the save checked the new
#: target first; a catalog route's says ``target_changed``).
_MODEL_CREATE = "routing.provider_routes.model.create"
_ROUTE_EDIT = "routing.provider_routes.candidate.update"
_CATALOG_ROUTE_EDIT = "routing.provider_routes.update"
#: The check such a save makes of its new target. A refused confirmation of the
#: save is audited as the check it did not make (``confirmation_refused``).
_ROUTE_CHECK = "routing.provider_routes.verify"
#: The Nimbus saves that can do the same, by what each one points elsewhere.
#: Their audit rows say ``target_changed`` too, by the rule that decides
#: whether the save is confirmed.
_NIMBUS_EDITS = {
    "nimbus.model.update": "pointed a model's Nimbus routes at a new target",
    "nimbus.edit": "pointed a Nimbus engine's KV event feed at a new address",
}

#: Experiment saves and global setting changes, dangerous when they run more of
#: users' requests in shadow (``serving.servers.routers.admin.experiments``).
_EXPERIMENT_SAVES = frozenset({"experiments.create", "experiments.update"})
_EXPERIMENT_SETTINGS = "experiments.settings"

#: Roles whose grant is dangerous, and so is giving back an account that has one.
RAISED_ROLES = frozenset({"admin", "internal"})

#: What giving an account back reads as, by action.
_RESTORED = {"resume_user": "resumed a deleted account", "approve_user": "approved an account"}

#: Actions that change a setting, and how a finding words each.
_SETTING_VERBS = {"config.update": "changed", "config.reset": "reset", "settings.update": "changed"}

#: One run at a time across every replica: a session advisory lock on the run's
#: connection, released when it ends.
_LOCK_KEY = "hashtextextended('hybridinference:admin-activity-monitor', 0)"
_LOCK_SQL = f"SELECT pg_try_advisory_lock({_LOCK_KEY})"
_UNLOCK_SQL = f"SELECT pg_advisory_unlock({_LOCK_KEY})"

#: How far each alert type has been scanned with nothing to report, in this
#: process. A run with no findings writes no audit row, so this saves the next
#: run from reading that stretch again; another process, or this one after a
#: restart, starts from the last audit row instead and simply finds nothing.
_SCANNED_THROUGH: dict[str, datetime] = {}


# --- findings ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Finding:
    """One line of a card, with the moment it happened."""

    at: datetime
    text: str


@dataclass(slots=True)
class _Use:
    """One account's (or the token's) use of one new address in the window."""

    first_at: datetime
    address: str
    sign_ins: int = 0
    failures: int = 0
    actions: list[str] = field(default_factory=list)
    client: str | None = None


def _clip(text: str, limit: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def new_address_findings(
    sign_ins: Iterable[Mapping[str, Any]],
    actions: Iterable[Mapping[str, Any]],
    known: Mapping[str, set[str]],
) -> list[Finding]:
    """The uses of a new address in the window, one finding per account and address.

    *sign_ins* rows have ``who``, ``label``, ``ip``, ``at``, ``outcome`` and
    ``user_agent``; *actions* rows have ``who``, ``label``, ``ip``, ``at`` and
    ``action``. ``who`` is ``user:<id>`` for an account and ``token`` for the
    admin token. *known* maps each ``who`` to the address keys it used in the
    lookback. An event whose address has no key (it was not recorded) is
    never new. Findings come in the order of their first event, but failed
    attempts after everything that got in.
    """
    events = [(row["at"], True, row) for row in sign_ins]
    events += [(row["at"], False, row) for row in actions]
    events.sort(key=lambda event: event[0])
    uses: dict[tuple[str, str], _Use] = {}
    labels: dict[str, str] = {}
    for at, is_sign_in, row in events:
        key = address_key(row["ip"])
        who = row["who"]
        if key is None or key in known.get(who, ()):
            continue
        labels[who] = row["label"]
        use = uses.get((who, key))
        if use is None:
            use = uses[(who, key)] = _Use(first_at=at, address=str(row["ip"]).strip())
        if not is_sign_in:
            use.actions.append(row["action"])
        elif row["outcome"] == "success":
            use.sign_ins += 1
        else:
            use.failures += 1
        if is_sign_in and use.client is None and row.get("user_agent"):
            use.client = row["user_agent"]
    # Failed attempts last: a card lists the first MAX_LISTED, and they must not
    # take the place of a sign-in or an action.
    ordered = sorted(
        (not (use.sign_ins or use.actions), use.first_at, _describe_use(labels[who], who, key, use))
        for (who, key), use in uses.items()
    )
    return [Finding(at, text) for _, at, text in ordered]


def _describe_use(label: str, who: str, key: str, use: _Use) -> str:
    parts = []
    if use.sign_ins:
        parts.append(_plural(use.sign_ins, "sign-in"))
    if use.failures:
        parts.append(_plural(use.failures, "failed sign-in attempt"))
    if use.actions:
        names = sorted(set(use.actions))
        shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
        parts.append(f"{_plural(len(use.actions), 'action')} ({shown})")
    where = use.address if use.address == key else f"{use.address} ({key})"
    text = f"{label} from {where}: {', '.join(parts)}; first at {_moment(use.first_at)}"
    if who != _TOKEN and not use.sign_ins and not use.failures:
        text += "; no sign-in from this address"
    if use.client:
        text += f"; {_clip(use.client)}"
    return text


def _needs_confirming(key: str) -> bool:
    """Whether the setting *key* (upper-case) changes only once an administrator confirms.

    Decided by the rules the settings routes themselves ask by, so that a card
    leaves out no setting they guard.
    """
    if key.lower() in RUNTIME_SETTINGS_REGISTRY:
        return runtime_setting_security_relevant(key.lower())
    return app_config.security_relevant(key)


def dangerous_description(action: str, details: Mapping[str, Any] | None) -> str | None:
    """What an audited action did, when it is dangerous; None when it is not."""
    if action in DANGEROUS_ACTIONS:
        return DANGEROUS_ACTIONS[action]
    details = details or {}
    # The role the account has once the action is done (``role``): recorded on
    # a status change (with the role the same request sets, if it sets one), a
    # resume and an approval; absent from older rows.
    held = details.get("role")
    if action == _CONFIRMATION_REFUSED:
        return f"tried a guarded change: {_clip(str(details.get('action')))}"
    if action == "update_user":
        values = details.get("values")
        values = values if isinstance(values, dict) else {}
        role = values.get("role")
        previous = details.get("previous_role")
        if previous == "admin" and role is not None and role != "admin":
            return "took the admin role from an account"
        # A row from before ``previous_role`` was recorded cannot tell a grant
        # from a save that resent the role, so it is reported.
        if role in RAISED_ROLES and previous != role:
            return f"gave an account the {role} role"
        status = values.get("status")
        if status == "suspended" and held == "admin":
            return "suspended an administrator account"
        if status == "active" and held in RAISED_ROLES:
            return f"reactivated an account with the {held} role"
        return None
    if action in _RESTORED:
        return f"{_RESTORED[action]} with the {held} role" if held in RAISED_ROLES else None
    if action == _MODEL_CREATE:
        # A model reserved for an application (``reserved_for``) serves its
        # users whatever its role.
        if details.get("required_role", "admin") != "admin" or details.get("reserved_for"):
            return "created a model that accounts other than administrators may use"
        return "created a model with a route to its target"
    if (action == _ROUTE_EDIT and details.get("verified") is True) or (
        action == _ROUTE_CHECK and details.get("confirmation_refused") is True
    ):
        return "pointed a route at a new target"
    # A row from before ``target_changed`` was recorded cannot tell a limit
    # edit from a new target, so it is reported.
    if action == _CATALOG_ROUTE_EDIT and details.get("target_changed") is not False:
        return "pointed a catalog route at a new target"
    if action in _NIMBUS_EDITS and details.get("target_changed") is not False:
        return _NIMBUS_EDITS[action]
    if action in _EXPERIMENT_SAVES:
        # A save that runs more of users' requests in shadow, or runs something
        # new; one that narrows an experiment, or edits a stopped one, is routine.
        widened = details.get("widened")
        if not isinstance(widened, list) or not widened:
            return None
        if "start" in widened:
            return "started an experiment, which runs users' requests again in shadow"
        return "widened what an experiment runs"
    if action == _EXPERIMENT_SETTINGS and details.get("widened") is True:
        if details.get("key") == "experiments_enabled":
            return "turned experiments on"
        return f"raised the experiment setting {details.get('key')}"
    if action in _SETTING_VERBS:
        key = str(details.get("key") or "").upper()
        secret = details.get("changed") is True or details.get("marked_secret") is True
        if key and (secret or _needs_confirming(key)):
            return f"{_SETTING_VERBS[action]} the setting {key}"
    return None


def dangerous_findings(rows: Iterable[Mapping[str, Any]]) -> list[Finding]:
    """One finding per dangerous action among audit *rows*, oldest first.

    Each row has ``at``, ``action``, ``actor_label``, ``ip``, ``target_label``
    (may be empty), ``success`` and ``details`` (a mapping or None), and may
    have ``actor_type``: a row by the ``system`` came from no client, so its
    finding names no address.
    """
    findings = []
    for row in rows:
        description = dangerous_description(row["action"], row["details"])
        if description is None:
            continue
        label = row.get("target_label")
        if label and row["action"] == _CONFIRMATION_REFUSED and label in description:
            label = None  # A refused confirmation names its account in its own words.
        target = f" ({label})" if label else ""
        refused = ", refused," if row["success"] is False else ""
        where = (
            ""
            if row.get("actor_type") == "system"
            else f" from {row['ip'] or 'an unrecorded address'}"
        )
        findings.append(
            Finding(
                row["at"],
                f"{row['actor_label']} {description}{target}{refused}{where} "
                f"at {_moment(row['at'])}",
            )
        )
    findings.sort(key=lambda finding: (finding.at, finding.text))
    return findings


def card(
    findings: list[Finding], *, since: datetime, until: datetime, lookback_days: int | None = None
) -> dict[str, str]:
    """The alert context for *findings*: the window, then one line each."""
    context = {"window": f"{_moment(since)} to {_moment(until)}"}
    if lookback_days is not None:
        context["new"] = f"an address the account had not used in the {lookback_days} days before"
    for index, finding in enumerate(findings[:MAX_LISTED], 1):
        context[str(index)] = finding.text
    if len(findings) > MAX_LISTED:
        context["more"] = (
            f"{len(findings) - MAX_LISTED} more: see the admin audit log and sign-in records"
        )
    return context


# --- reading the database ----------------------------------------------------

#: How far the last card of an alert type covered, or where monitoring started.
_WATERMARK_SQL = """
    SELECT max((details->>'through')::timestamptz)
    FROM admin_audit_log
    WHERE action IN ('admin_activity.alerted', 'admin_activity.started')
      AND target_type = 'alert_type'
      AND target_id = $1
"""

#: Administrators' sign-ins in the window, successful or not.
_SIGN_INS_SQL = """
    SELECT e.user_id, e.ip, e.created_at AS at, e.outcome, e.user_agent,
           COALESCE(u.email, u.login_name, u.phone, u.id) AS label
    FROM login_events e
    JOIN users u ON u.id = e.user_id
    WHERE u.role = 'admin'
      AND e.created_at > $1 AND e.created_at <= $2
"""

#: Which audited actions the cards read, as conditions on ``admin_audit_log a``
#: beside the acting account (``actor``). The read and the count of a backlog
#: share them, so that the two cannot drift apart. An administrator's
#: session's -- on an admin route (``admin``) or on its own account's routes
#: (``user``) -- and the token's, which both cards read ...
_BY_ADMINISTRATORS = (
    "(a.actor_type IN ('admin', 'admin_token') OR (a.actor_type = 'user' AND actor.role = 'admin'))"
)
#: ... and ``ADMIN_EMAILS`` giving an account the admin role (by the
#: ``system``), which only the dangerous-action card reports: it came from no
#: address, so it is never new.
_BY_ADMIN_EMAILS = f"(a.actor_type = 'system' AND a.action = '{ADMIN_EMAILS_PROMOTION}')"

#: The audited actions in the window that the cards read.
_ACTIONS_SQL = f"""
    SELECT a.timestamp AS at, a.action, a.actor_type, a.actor_id, a.source_ip AS ip,
           a.success, a.details, a.target_type, a.target_id,
           COALESCE(actor.email, actor.login_name, actor.phone, a.actor_id) AS actor_label,
           COALESCE(target.email, target.login_name, target.phone, a.target_user_id)
               AS target_user_label
    FROM admin_audit_log a
    LEFT JOIN users actor ON actor.id = a.actor_id
    LEFT JOIN users target ON target.id = a.target_user_id
    WHERE a.timestamp > $1 AND a.timestamp <= $2
      AND ({_BY_ADMINISTRATORS} OR {_BY_ADMIN_EMAILS})
"""

#: The addresses each administrator, and the token, used in the lookback:
#: successful sign-ins and audited actions.
_KNOWN_SQL = """
    SELECT 'user:' || user_id AS who, ip
    FROM login_events
    WHERE outcome = 'success' AND user_id = ANY($1::text[])
      AND created_at > $2 AND created_at <= $3 AND ip IS NOT NULL
    GROUP BY 1, 2
    UNION
    SELECT CASE WHEN actor_type = 'admin_token' THEN 'token' ELSE 'user:' || actor_id END,
           source_ip
    FROM admin_audit_log
    WHERE timestamp > $2 AND timestamp <= $3 AND source_ip IS NOT NULL
      AND (actor_type = 'admin_token'
           OR (actor_type IN ('admin', 'user') AND actor_id = ANY($1::text[])))
    GROUP BY 1, 2
"""

#: How many of the actions :data:`_ACTIONS_SQL` reads fell in a stretch the
#: run does not itemize, each kind apart, and how many of the sign-ins
#: :data:`_SIGN_INS_SQL` reads.
_ACTIONS_COUNT_SQL = f"""
    SELECT count(*) FILTER (WHERE {_BY_ADMINISTRATORS}) AS administrators,
           count(*) FILTER (WHERE {_BY_ADMIN_EMAILS}) AS admin_emails
    FROM admin_audit_log a
    LEFT JOIN users actor ON actor.id = a.actor_id
    WHERE a.timestamp > $1 AND a.timestamp <= $2
      AND ({_BY_ADMINISTRATORS} OR {_BY_ADMIN_EMAILS})
"""
_SIGN_INS_COUNT_SQL = """
    SELECT count(*)
    FROM login_events e
    JOIN users u ON u.id = e.user_id
    WHERE u.role = 'admin'
      AND e.created_at > $1 AND e.created_at <= $2
"""


def _details(raw: Any) -> dict[str, Any] | None:
    """An audit row's details as a mapping; asyncpg hands JSONB back as text."""
    if raw is None or isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _who(actor_type: str, actor_id: str | None) -> str:
    return _TOKEN if actor_type == "admin_token" else f"user:{actor_id}"


def _actor_label(row: Mapping[str, Any]) -> str:
    if row["actor_type"] == "admin_token":
        return TOKEN_LABEL
    if row["actor_type"] == "system" and row["action"] == ADMIN_EMAILS_PROMOTION:
        return ADMIN_EMAILS_LABEL
    return row["actor_label"]


async def _new_address(
    conn: asyncpg.Connection,
    since: datetime,
    until: datetime,
    lookback: timedelta,
    action_rows: Iterable[Mapping[str, Any]],
) -> list[Finding]:
    """The new-address findings in the window; *action_rows* are its audited actions."""
    sign_ins = [
        {
            "who": f"user:{row['user_id']}",
            "label": row["label"],
            "ip": row["ip"],
            "at": row["at"],
            "outcome": row["outcome"],
            "user_agent": row["user_agent"],
        }
        for row in await conn.fetch(_SIGN_INS_SQL, since, until)
    ]
    actions = [
        {
            "who": _who(row["actor_type"], row["actor_id"]),
            "label": _actor_label(row),
            "ip": row["ip"],
            "at": row["at"],
            "action": row["action"],
        }
        for row in action_rows
        if row["actor_type"] == "admin_token" or row["actor_id"]
    ]
    if not sign_ins and not actions:
        return []
    user_ids = sorted(
        {row["who"].removeprefix("user:") for row in (*sign_ins, *actions) if row["who"] != _TOKEN}
    )
    known: dict[str, set[str]] = {}
    for row in await conn.fetch(_KNOWN_SQL, user_ids, since - lookback, since):
        key = address_key(row["ip"])
        if key is not None:
            known.setdefault(row["who"], set()).add(key)
    return new_address_findings(sign_ins, actions, known)


def _dangerous(action_rows: Iterable[Mapping[str, Any]]) -> list[Finding]:
    """The dangerous-action findings among the window's audited actions."""
    rows = []
    for row in action_rows:
        target = row["target_user_label"] or (
            f"{row['target_type']} {row['target_id']}"
            if row["target_type"] and row["target_id"]
            else ""
        )
        rows.append(
            {
                "at": row["at"],
                "action": row["action"],
                "actor_type": row["actor_type"],
                "actor_label": _actor_label(row),
                "ip": row["ip"],
                "target_label": target,
                "success": row["success"],
                "details": _details(row["details"]),
            }
        )
    return dangerous_findings(rows)


async def _unitemized(
    conn: asyncpg.Connection, alert_type: str, since: datetime, until: datetime
) -> Finding | None:
    """The line that counts what a run did not itemize, from *since* to *until*.

    What the card reads there: the administrators' and the token's audited
    actions; for dangerous actions, also ``ADMIN_EMAILS`` giving an account
    the admin role, counted apart, as no administrator did it; for new
    addresses, also the administrators' sign-ins. None when there were none.
    """
    actions = await conn.fetchrow(_ACTIONS_COUNT_SQL, since, until)
    promotions = actions["admin_emails"] if alert_type == DANGEROUS_ACTION_ALERT else 0
    sign_ins = 0
    where = "the admin audit log"
    if alert_type == NEW_ADDRESS_ALERT:
        sign_ins = await conn.fetchval(_SIGN_INS_COUNT_SQL, since, until)
        where = "the sign-in records and the admin audit log"
    granted = f"the admin role by {ADMIN_EMAILS_LABEL}"
    counted = [
        _plural(count, one, many)
        for count, one, many in (
            (sign_ins, "administrator sign-in", None),
            (actions["administrators"], "administrator action", None),
            (promotions, f"grant of {granted}", f"grants of {granted}"),
        )
        if count
    ]
    if not counted:
        return None
    return Finding(
        since,
        f"Not itemized: {' and '.join(counted)} from {_moment(since)} to {_moment(until)}, "
        f"before the last {MAX_ITEMIZED.days} days, which this card lists; see {where}",
    )


async def _start(conn: asyncpg.Connection, alert_type: str, until: datetime) -> datetime:
    """Where a run of *alert_type* starts: right after the last card, however long ago.

    The first run ever records where monitoring started, an hour back, so that
    every later run, in any process, starts from a recorded point: a first
    card that is not delivered is then reported by whichever run comes next.
    """
    reported = await conn.fetchval(_WATERMARK_SQL, alert_type)
    if reported is None:
        reported = until - FIRST_WINDOW
        await _write(conn, STARTED_ACTION, alert_type, {"through": reported.isoformat()})
    scanned = _SCANNED_THROUGH.get(alert_type)
    return max(reported, scanned) if scanned is not None else reported


async def _record(
    conn: asyncpg.Connection,
    alert_type: str,
    *,
    since: datetime,
    until: datetime,
    findings: int,
) -> None:
    """Write the audit row that says a delivered card of *alert_type* covered through *until*."""
    details: dict[str, Any] = {
        "since": since.isoformat(),
        "through": until.isoformat(),
        "findings": findings,
        "delivered": True,
    }
    await _write(conn, ALERTED_ACTION, alert_type, details)


async def _write(
    conn: asyncpg.Connection, action: str, alert_type: str, details: dict[str, Any]
) -> None:
    """One of the monitor's own audit rows, by the system, about *alert_type*."""
    await insert_audit_row(
        conn,
        columns=audit_columns(
            actor=AuditActor.system(),
            target=AuditTarget("alert_type", alert_type),
        ),
        action=action,
        details={"alert_type": alert_type, **details},
        success=True,
    )


async def _type_muted(alert_type: str) -> bool:
    """Whether an administrator muted *alert_type*; fails open, like the sink's own check."""
    try:
        from serving.observability.alert_mutes import is_alert_type_muted

        return await is_alert_type_muted(alert_type)
    except Exception:
        logger.debug("admin_activity_monitor: mute check failed; sending", exc_info=True)
        return False


async def _send(alert_type: str, stamp: str, context: dict[str, str]) -> bool:
    """Post one card, then close its incident without a word.

    A card reports events, not a condition that later recovers, so it opens
    and closes in one go; nothing would ever observe it again otherwise. The
    keys are spelled out per type, so that the alert-type catalog's guard can
    read them.
    """
    title = ALERT_TITLES[alert_type]
    sent = False
    for breached in (True, False):
        if alert_type == NEW_ADDRESS_ALERT:
            result = await alert_on_transition(
                key=f"admin_new_address:{stamp}",
                breached=breached,
                severity=AlertSeverity.WARN,
                title=title,
                context=lambda: context,
                cooldown_sec=0,
                kind="state",
                announce_resolution=False,
            )
        else:
            result = await alert_on_transition(
                key=f"admin_dangerous_action:{stamp}",
                breached=breached,
                severity=AlertSeverity.WARN,
                title=title,
                context=lambda: context,
                cooldown_sec=0,
                kind="state",
                announce_resolution=False,
            )
        if breached:
            sent = result
    return sent


async def run_monitor(
    pool: Any, config: AdminActivity | None = None, *, now: datetime | None = None
) -> dict[str, int] | None:
    """Report what administrators did since the last report; return the findings per type.

    ``None`` when another replica's run holds the lock; ``{}`` when the
    monitor is off or no alert channel is configured. A type maps to 0 when
    it had nothing to report or its card was not delivered; the line counting
    what a long backlog did not itemize is one finding. Raises what the
    database raises; :func:`monitor_job` is the scheduler's wrapper that never
    does.
    """
    config = config or AdminActivity()
    if not config.enabled or configured_sink() is None:
        return {}
    lookback = timedelta(days=config.lookback_days)
    async with pool.acquire() as conn:
        if not await conn.fetchval(_LOCK_SQL):
            return None
        try:
            until = (now or await conn.fetchval("SELECT now()")) - SETTLE
            starts = {
                alert_type: await _start(conn, alert_type, until) for alert_type in ALERT_TITLES
            }
            reported = dict.fromkeys(starts, 0)
            due = {alert_type: since for alert_type, since in starts.items() if since < until}
            if not due:
                return reported
            # Each type lists the last MAX_ITEMIZED of its window at most; the
            # rest of a longer backlog is counted, in one line before the rest.
            itemized = {
                alert_type: max(since, until - MAX_ITEMIZED) for alert_type, since in due.items()
            }
            # One read of the audited actions for both types, from the earlier
            # start; each type takes the part after its own.
            actions = await conn.fetch(_ACTIONS_SQL, min(itemized.values()), until)
            for alert_type, since in due.items():
                start = itemized[alert_type]
                window = [row for row in actions if row["at"] > start]
                if alert_type == NEW_ADDRESS_ALERT:
                    findings = await _new_address(conn, start, until, lookback, window)
                else:
                    findings = _dangerous(window)
                if start > since:
                    earlier = await _unitemized(conn, alert_type, since, start)
                    if earlier is not None:
                        findings.insert(0, earlier)
                reported[alert_type] = await _report(
                    conn, alert_type, findings, since=since, until=until, config=config
                )
            return reported
        finally:
            # The connection goes back to the pool: the lock must not go with it.
            await conn.execute(_UNLOCK_SQL)


async def _report(
    conn: asyncpg.Connection,
    alert_type: str,
    findings: list[Finding],
    *,
    since: datetime,
    until: datetime,
    config: AdminActivity,
) -> int:
    """Send the card for *findings*, and record it once it is delivered.

    While *alert_type* is muted the findings are held like an undelivered
    card's: nothing is recorded, so the first run after the mute ends reports
    them with whatever followed.
    """
    if not findings:
        _SCANNED_THROUGH[alert_type] = until
        return 0
    if await _type_muted(alert_type):
        logger.info(
            "admin_activity_monitor: %s is muted; its %d finding(s) are reported when the "
            "mute ends",
            alert_type,
            len(findings),
        )
        return 0
    lookback_days = config.lookback_days if alert_type == NEW_ADDRESS_ALERT else None
    context = card(findings, since=since, until=until, lookback_days=lookback_days)
    if not await _send(alert_type, until.isoformat(), context):
        logger.warning(
            "admin_activity_monitor: %s card for %d finding(s) not delivered; "
            "the next run reports them again",
            alert_type,
            len(findings),
        )
        return 0
    try:
        await _record(conn, alert_type, since=since, until=until, findings=len(findings))
    except Exception:
        # Delivered, but not recorded: the next run starts where the last
        # record ends, so it sends these findings again rather than lose them.
        logger.exception(
            "admin_activity_monitor: %s card delivered but not recorded; "
            "the next run sends its %d finding(s) again",
            alert_type,
            len(findings),
        )
        raise
    _SCANNED_THROUGH[alert_type] = until
    return len(findings)


async def monitor_job(pool: Any, config: AdminActivity | None = None) -> None:
    """The scheduled run, for the scheduler: never raises."""
    started_at = time.monotonic()
    outcome = "error"
    reported: dict[str, int] | None = None
    try:
        reported = await run_monitor(pool, config)
        outcome = "skipped" if reported is None else "ok"
    except Exception:
        logger.exception("admin_activity_monitor failed")
    finally:
        logger.info(
            "admin_activity_monitor: outcome=%s reported=%s duration_ms=%d",
            outcome,
            reported or {},
            int((time.monotonic() - started_at) * 1000),
            extra={"event": "admin_activity_monitor", "outcome": outcome},
        )


def load_config() -> AdminActivity:
    """The ``admin_activity`` section of the alert rules in force; defaults when unreadable."""
    try:
        from serving.config.documents import get as get_document
        from serving.observability.alert_config import alert_config_from_data

        return alert_config_from_data(get_document("alerts")).admin_activity
    except Exception:
        logger.warning(
            "admin_activity_monitor: alert rules unreadable; using defaults", exc_info=True
        )
        return AdminActivity()


def register_monitor_job(scheduler: Any, pool: Any, config: AdminActivity | None = None) -> None:
    """Register the monitor on the running AsyncIOScheduler, hourly at :data:`RUN_MINUTE`."""
    from apscheduler.triggers.cron import CronTrigger

    config = config or load_config()
    if not config.enabled:
        logger.info("admin_activity_monitor: off (alert rules set admin_activity.enabled: false)")
        return
    scheduler.add_job(
        monitor_job,
        trigger=CronTrigger(minute=RUN_MINUTE, timezone=UTC),
        args=[pool, config],
        id="admin_activity_monitor",
        replace_existing=True,
        misfire_grace_time=1800,
        coalesce=True,
        max_instances=1,
    )
    logger.info(
        "admin_activity_monitor: registered (hourly at :%02d, lookback %d days)",
        RUN_MINUTE,
        config.lookback_days,
    )
