"""Admin alert controls and test notification delivery."""

from __future__ import annotations

import logging
import math
import re
import time
import uuid
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request

from serving.audit import AuditActor, AuditTarget
from serving.config import app_config
from serving.observability.alert_history import hooks as alert_history
from serving.observability.alert_history.capture import DeliveryOutcome
from serving.observability.alert_mutes import (
    AlertMute,
    list_mutes,
    mute_alert_type,
    unmute_alert_type,
)
from serving.observability.alert_snooze import (
    clear_snooze,
    get_snooze_until,
    set_snooze_until,
)
from serving.observability.alert_types import (
    ADMIN_ACTIVITY_ALERT_TYPES,
    ADMIN_ACTIVITY_MAX_MUTE_SECONDS,
    ALERT_TYPES,
    AlertType,
    get_alert_type,
)
from serving.observability.alerts import AlertSeverity, SlackSink, WeComSink
from serving.schemas_admin import (
    AlertMuteListResponse,
    AlertSnoozeStatus,
    AlertTypeMuteStatus,
    MuteAlertTypeRequest,
    SnoozeAlertsRequest,
    TestAlertRequest,
    TestAlertResponse,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import get_admin_audit_actor, get_operational_store, verify_admin_access
from serving.servers.routers.admin.reauthentication import ask_then_confirm_administrator

router = APIRouter(prefix="/admin")
logger = logging.getLogger(__name__)
_TEST_SEND_INTERVAL_SECONDS = 10.0
#: Earliest next test per administrator, on the monotonic clock.
#:
#: Keyed by administrator because the limit is about one person double-clicking
#: or retrying, not about a deployment-wide budget: two operators testing their
#: own channels should not block each other. It is an in-process guard, so with
#: N workers one administrator can still send once per interval to each — the
#: database is not consulted to make the window global, because a test that
#: costs a write is worse than the handful of extra messages it would prevent.
_test_send_not_before: dict[str, float] = {}


def _release_test_slot(admin_id: str, previous_deadline: float) -> None:
    """Give back a reservation for a test that was never sent.

    Restores the administrator's previous deadline rather than clearing it, so
    a request rejected for a bad URL cannot reset a window that was already
    running. A deadline in the past is dropped, which also keeps the map from
    growing with every administrator who ever pressed the button.
    """
    if previous_deadline > time.monotonic():
        _test_send_not_before[admin_id] = previous_deadline
    else:
        _test_send_not_before.pop(admin_id, None)


def _webhook_shape_ok(webhook_url: str) -> bool:
    """Whether ``webhook_url`` is an HTTPS URL this server may post to.

    Only the transport shape: length bound, no whitespace or control characters
    (which a request line would split or smuggle), an ``https`` scheme and no
    fragment. Host and path are checked separately, and only for a URL the
    administrator typed now.
    """
    if not webhook_url or len(webhook_url) > 4096 or "#" in webhook_url:
        return False
    if any(char.isspace() or ord(char) < 32 for char in webhook_url):
        return False
    parts = urlsplit(webhook_url)
    return parts.scheme == "https" and bool(parts.netloc)


def _official_webhook_ok(channel: str, webhook_url: str) -> bool:
    """Whether ``webhook_url`` is the platform's own documented endpoint."""
    parts = urlsplit(webhook_url)
    try:
        query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        # A malformed query string is not an official endpoint.
        return False
    if channel == "slack":
        return bool(
            parts.netloc.lower() in {"hooks.slack.com", "hooks.slack-gov.com"}
            and re.fullmatch(r"/services/[\w-]+/[\w-]+/[\w-]+/?", parts.path, re.ASCII)
        )
    keys = [value for name, value in query if name == "key"]
    return bool(
        parts.netloc.lower() == "qyapi.weixin.qq.com"
        and parts.path in {"/cgi-bin/webhook/send", "/cgi-bin/webhook/send/"}
        and len(keys) == 1
        and re.fullmatch(r"[\w-]+", keys[0], re.ASCII)
    )


def _test_webhook(payload: TestAlertRequest) -> str:
    """Resolve and validate the destination without including it in errors.

    A URL supplied with the request is a draft the administrator just typed, so
    it must be the platform's official HTTPS endpoint: that check exists to stop
    an admin session from being used to make the server request an arbitrary
    address. A saved value is not held to the host whitelist — normal delivery
    already posts to it, and Slack-compatible destinations (Mattermost,
    Rocket.Chat, an egress proxy) are legitimate. It still has to be an HTTPS
    URL, because the test sends the same request the real alert would.
    """
    if payload.webhook_url is not None:
        webhook_url = payload.webhook_url.get_secret_value()
        draft = True
    else:
        draft = False
        if payload.channel == "slack":
            webhook_url = app_config.configured_value("SLACK_ALERTS_WEBHOOK_URL", "") or (
                app_config.configured_value("SLACK_WEBHOOK_URL", "")
            )
        else:
            webhook_url = app_config.configured_value("WECOM_ALERTS_WEBHOOK_URL", "")
    # A saved value may have been written by something other than the console
    # (the config CLI, SQL), which does not trim; surrounding whitespace is not
    # part of the address. A draft is left exactly as typed, so a stray newline
    # is a rejection rather than something this endpoint silently cleans up.
    if not draft:
        webhook_url = webhook_url.strip()
    if not webhook_url:
        raise HTTPException(400, "Enter a webhook URL or save one for the selected channel first")
    label = "Slack" if payload.channel == "slack" else "WeCom"
    if not _webhook_shape_ok(webhook_url):
        raise HTTPException(400, f"Enter a valid {label} incoming webhook URL")
    if draft and not _official_webhook_ok(payload.channel, webhook_url):
        raise HTTPException(400, f"Enter a valid {label} incoming webhook URL")
    return webhook_url


@router.post("/alerts/test", response_model=TestAlertResponse)
async def test_alert_endpoint(
    payload: TestAlertRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> TestAlertResponse:
    """Send a marked test directly, bypassing incident suppression and state.

    A supplied URL tests an unsaved draft. Otherwise use the latest saved
    channel configuration, even when normal delivery is awaiting a restart.
    """
    now = time.monotonic()
    deadline = _test_send_not_before.get(admin_id, 0.0)
    if now < deadline:
        raise HTTPException(
            429,
            "Wait a few seconds before sending another test notification",
            headers={"Retry-After": str(math.ceil(deadline - now))},
        )
    # Reserve before any await so throttled requests cannot refresh the DB or
    # race another test that is still resolving its saved destination. A test
    # that never leaves this process — an unreadable config, a rejected URL —
    # gives the slot back below, so a typo does not make the administrator wait
    # out the interval.
    previous_deadline = deadline
    _test_send_not_before[admin_id] = now + _TEST_SEND_INTERVAL_SECONDS
    try:
        if payload.webhook_url is None:
            try:
                # The save may have reached a different worker. Do not test this
                # worker's cached credential while its periodic refresh is pending.
                await app_config.refresh()
            except Exception:
                logger.warning(
                    "alert test configuration refresh failed: channel=%s", payload.channel
                )
                raise HTTPException(
                    503, "Could not read the saved webhook; retry the test"
                ) from None
        webhook_url = _test_webhook(payload)
    except HTTPException:
        _release_test_slot(admin_id, previous_deadline)
        raise
    test_id = f"alert-test-{uuid.uuid4().hex[:12]}"
    sink = SlackSink(webhook_url) if payload.channel == "slack" else WeComSink(webhook_url)
    sent = False
    attempt = None
    test_context = {
        "test_id": test_id,
        "message": "Sent from Admin Configuration. No alert incident was created.",
    }
    try:
        message = "[TEST]\n" + sink.render(AlertSeverity.INFO, "Test notification", test_context)
        # One capture path only: the test is recorded here, as origin=test and
        # joined to the audit row by its test id, and never as an incident.
        attempt = alert_history.attempt_begin(
            test_id,
            episode_id=None,
            resolution=False,
            sink=sink,
            severity=AlertSeverity.INFO,
            title="Test notification",
            context=test_context,
            status="firing",
            sent_message=message,
            origin="test",
            audit_ref=test_id,
            prefix="[TEST]\n",
        )
        outcome = await sink.post_detailed(message, dedupe_key=test_id)
        sent = outcome.accepted
        alert_history.attempt_end(attempt, outcome)
        attempt = None
    except Exception:
        # Adapter exceptions may contain the credential; retain only safe context.
        logger.warning("alert test failed: channel=%s test_id=%s", payload.channel, test_id)
        alert_history.attempt_end(attempt, DeliveryOutcome(False, "unknown", "exception"))
    try:
        await log_admin_action(
            op_store,
            action="alerts.test",
            details={"channel": payload.channel, "test_id": test_id, "sent": sent},
            success=sent,
            actor=actor,
        )
    except Exception:
        # A delivered message cannot be undone; report its result even if audit is down.
        logger.warning("alert test audit failed: channel=%s test_id=%s", payload.channel, test_id)
    if not sent:
        raise HTTPException(502, "Test notification could not be delivered; check the webhook")
    return TestAlertResponse(channel=payload.channel, test_id=test_id)


def _status(snooze_until: float) -> AlertSnoozeStatus:
    """Build a status payload from a snooze deadline (epoch seconds)."""
    now = time.time()
    snoozed = snooze_until > now
    return AlertSnoozeStatus(
        snoozed=snoozed,
        snooze_until=snooze_until if snoozed else None,
        seconds_remaining=int(snooze_until - now) if snoozed else 0,
    )


@router.get("/alerts/snooze", response_model=AlertSnoozeStatus)
async def get_alert_snooze_endpoint(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> AlertSnoozeStatus:
    """Return whether alerts are currently snoozed and for how long.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    return _status(await get_snooze_until())


@router.post("/alerts/snooze", response_model=AlertSnoozeStatus)
async def snooze_alerts_endpoint(
    payload: SnoozeAlertsRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> AlertSnoozeStatus:
    """Suppress every alert but the administrator-activity ones for ``duration_seconds``.

    The administrator-activity types (:data:`ADMIN_ACTIVITY_ALERT_TYPES`) report
    what administrator credentials do, this snooze included, so it does not
    hold them; only their own mute does, which needs the signed-in
    administrator's confirmation and ends within
    :data:`ADMIN_ACTIVITY_MAX_MUTE_SECONDS`.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    snooze_until = time.time() + payload.duration_seconds
    await set_snooze_until(snooze_until, admin_id)

    await log_admin_action(
        op_store,
        action="alerts.snooze",
        details={"duration_seconds": payload.duration_seconds, "snooze_until": snooze_until},
        actor=actor,
    )

    return _status(snooze_until)


@router.delete("/alerts/snooze", response_model=AlertSnoozeStatus)
async def clear_alert_snooze_endpoint(
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> AlertSnoozeStatus:
    """Resume alerting immediately by clearing any active snooze.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    await clear_snooze(admin_id)

    await log_admin_action(op_store, action="alerts.snooze_clear", details={}, actor=actor)

    return _status(0.0)


def _mute_status(alert_type: AlertType, mute: AlertMute | None, now: float) -> AlertTypeMuteStatus:
    """Describe one alert type and the mute on it, if that mute is still active."""
    active = mute if mute is not None and mute.is_active(now) else None
    admin_activity = alert_type.id in ADMIN_ACTIVITY_ALERT_TYPES
    return AlertTypeMuteStatus(
        alert_type=alert_type.id,
        label=alert_type.label,
        description=alert_type.description,
        group=alert_type.group,
        key_pattern=alert_type.key_pattern,
        muted=active is not None,
        muted_until=active.until if active else None,
        muted_by=active.muted_by if active else None,
        muted_at=active.muted_at if active else None,
        max_mute_seconds=ADMIN_ACTIVITY_MAX_MUTE_SECONDS if admin_activity else None,
        mute_needs_confirmation=admin_activity,
    )


def _catalog_entry(alert_type: str) -> AlertType:
    """Resolve a path parameter to its catalog entry, or 404.

    Only catalogued types can be muted: the mute is matched against the prefix
    of a dedupe key, so a typo stored here would silence nothing while reading
    as though it did.
    """
    entry = get_alert_type(alert_type)
    if entry is None:
        raise HTTPException(404, f"Unknown alert type: {alert_type}")
    return entry


@router.get("/alerts/mutes", response_model=AlertMuteListResponse)
async def list_alert_mutes_endpoint(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> AlertMuteListResponse:
    """List every alert type the gateway sends, and which of them are muted.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    mutes = await list_mutes()
    now = time.time()
    return AlertMuteListResponse(
        types=[_mute_status(entry, mutes.get(entry.id), now) for entry in ALERT_TYPES]
    )


@router.put("/alerts/mutes/{alert_type}", response_model=AlertTypeMuteStatus)
async def mute_alert_type_endpoint(
    request: Request,
    alert_type: str,
    payload: MuteAlertTypeRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> AlertTypeMuteStatus:
    """Mute one alert type for ``duration_seconds``, or until unmuted when null.

    Replaces any mute already on the type. Other types, and the global snooze,
    are unaffected.

    The administrator-activity types (:data:`ADMIN_ACTIVITY_ALERT_TYPES`) report
    what administrator credentials do, so muting one takes a duration of at
    most :data:`ADMIN_ACTIVITY_MAX_MUTE_SECONDS` and the signed-in
    administrator's confirmation (asked for with 403
    ``ADMIN_CONFIRMATION_REQUIRED``; ``ADMIN_TOKEN`` cannot confirm). The
    monitor holds their findings while muted and reports them when the mute
    ends.

    Requires: Admin authentication (JWT or ADMIN_TOKEN); a signed-in
    administrator who confirms, for an administrator-activity type.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    entry = _catalog_entry(alert_type)
    if entry.id in ADMIN_ACTIVITY_ALERT_TYPES:
        if (
            payload.duration_seconds is None
            or payload.duration_seconds > ADMIN_ACTIVITY_MAX_MUTE_SECONDS
        ):
            raise HTTPException(
                400,
                f"{entry.label} can be muted for at most "
                f"{ADMIN_ACTIVITY_MAX_MUTE_SECONDS // 3600} hours, and not until unmuted.",
            )
        await ask_then_confirm_administrator(
            request, op_store, payload.password, action=f"Muting {entry.label.lower()}"
        )

    now = time.time()
    until = now + payload.duration_seconds if payload.duration_seconds is not None else None
    mute = await mute_alert_type(entry.id, until, admin_id)

    await log_admin_action(
        op_store,
        action="alerts.mute",
        actor=actor,
        target=AuditTarget("alert_type", entry.id),
        details={
            "alert_type": entry.id,
            "duration_seconds": payload.duration_seconds,
            "muted_until": until,
        },
    )

    return _mute_status(entry, mute, now)


@router.delete("/alerts/mutes/{alert_type}", response_model=AlertTypeMuteStatus)
async def unmute_alert_type_endpoint(
    alert_type: str,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> AlertTypeMuteStatus:
    """Lift the mute on one alert type. A no-op for a type that is not muted.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    entry = _catalog_entry(alert_type)

    removed = await unmute_alert_type(entry.id)

    await log_admin_action(
        op_store,
        action="alerts.unmute",
        details={"alert_type": entry.id, "removed": removed},
        actor=actor,
        target=AuditTarget("alert_type", entry.id),
    )

    return _mute_status(entry, None, time.time())
