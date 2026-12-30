"""Admin broadcast-email endpoints."""

from __future__ import annotations

import asyncio as _asyncio
import json as _json
import uuid as _uuid
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request

from serving.audit import AuditActor, AuditTarget
from serving.schemas_admin import (
    BroadcastDetailResponse,
    BroadcastFailureReason,
    BroadcastListItem,
    BroadcastPreviewRequest,
    BroadcastPreviewResponse,
    BroadcastRecipientItem,
    CreateBroadcastRequest,
    CreateBroadcastResponse,
    ListBroadcastsResponse,
    RetryBroadcastRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_admin_user_id,
    get_db_pool,
    get_operational_store,
    verify_admin_access,
)
from serving.utils.email import deliver_email, missing_template_vars, render_broadcast_template
from serving.utils.email_scheduler import (
    RETRY_ACCOUNT_SQL,
    cancel_broadcast_job,
    schedule_broadcast,
)

if TYPE_CHECKING:
    from decimal import Decimal

router = APIRouter(prefix="/admin")

#: What the console shows of a broadcast ``b``, with its recipients by status.
_BROADCAST_COLUMNS = """
    b.id, b.subject, b.recipient_count,
    CASE b.retry_state WHEN 'scheduled' THEN 'retry_scheduled' WHEN 'sending' THEN 'retrying'
         ELSE b.status END AS status, b.scheduled_at, b.sent_at,
    b.created_by, b.created_at, c.sent_count, c.failed_count, c.pending_count
"""
_BROADCAST_COUNTS = """
    CROSS JOIN LATERAL (
        SELECT COUNT(*) FILTER (WHERE r.status = 'sent') AS sent_count,
               COUNT(*) FILTER (WHERE r.status = 'failed') AS failed_count,
               COUNT(*) FILTER (WHERE r.status = 'pending') AS pending_count
        FROM email_broadcast_recipients AS r
        WHERE r.broadcast_id = b.id
    ) AS c
"""
#: The recipients ``r`` of broadcast ``b`` that a retry mails.
_RETRYABLE = f"r.status = 'failed' AND {RETRY_ACCOUNT_SQL}"
#: How many different failure reasons the detail route lists.
_MAX_FAILURE_REASONS = 20
#: The statuses a broadcast ends in.
_ENDED = frozenset({"sent", "failed", "cancelled"})


def _recipient_where(
    target_roles: list[str],
    target_statuses: list[str],
    min_spend_today_usd: Decimal | None,
) -> tuple[str, list[Any]]:
    """Build the recipient WHERE clause and bound params for a broadcast.

    Shared by the preview COUNT and the create-time snapshot so the audience an
    admin previews can't drift from who actually gets the email. The optional
    spend gate reads today's (UTC) cost from the ``user_daily_cost`` counter
    table; users with no row today count as $0 and are filtered out. An
    account without an email address (the first-run setup administrator) is
    never a recipient.
    """
    clauses = [
        "role = ANY($1::text[])",
        "status = ANY($2::text[])",
        "email IS NOT NULL",
        "btrim(email) <> ''",
    ]
    params: list[Any] = [target_roles or [], target_statuses or []]
    if min_spend_today_usd is not None:
        # EXISTS lets Postgres treat the spend gate as a semi-join instead of a
        # correlated scalar subquery evaluated per candidate row. Equivalent to a
        # COALESCE(..., 0) > threshold check because the threshold is non-negative
        # (schema ge=0): a user with no row today — or a $0 row — never satisfies
        # cost_usd > threshold, so the absent-row case is still excluded.
        params.append(min_spend_today_usd)
        clauses.append(
            "EXISTS ("
            "  SELECT 1 FROM user_daily_cost udc "
            "  WHERE udc.user_id = users.id "
            "    AND udc.day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD') "
            f"    AND udc.cost_usd > ${len(params)}"
            ")"
        )
    return " AND ".join(clauses), params


def _render_or_422(req: BroadcastPreviewRequest) -> dict[str, str]:
    """Render template (or pass through custom content), mapping ValueError to 422."""
    try:
        return render_broadcast_template(
            req.template_key,
            req.template_vars,
            custom_subject=req.subject,
            custom_body_html=req.body_html,
            custom_body_text=req.body_text,
            custom_body_markdown=req.body_markdown,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _render_to_send(req: BroadcastPreviewRequest) -> dict[str, str]:
    """Render content that is about to be mailed: 422 for what a preview only shows."""
    rendered = _render_or_422(req)
    if not rendered["subject"] or not rendered["body_html"]:
        raise HTTPException(status_code=422, detail="subject and body_html are required")
    if req.template_key is not None:
        missing = missing_template_vars(req.template_key, req.template_vars)
        if missing:
            raise HTTPException(
                status_code=422,
                detail=f"Template {req.template_key!r} needs a value for: {', '.join(missing)}",
            )
    return rendered


@router.post("/broadcast-email/preview", response_model=BroadcastPreviewResponse)
async def preview_broadcast(
    req: BroadcastPreviewRequest,
    admin: str = Depends(verify_admin_access),
    pool=Depends(get_db_pool),
):
    """Return recipient count and rendered email preview without sending."""
    if pool is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    rendered = _render_or_422(req)

    where_sql, params = _recipient_where(
        req.target_roles, req.target_statuses, req.min_spend_today_usd
    )
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT COUNT(*) as cnt FROM users WHERE {where_sql}",
            *params,
        )
    count = row["cnt"] if row else 0

    return BroadcastPreviewResponse(
        recipient_count=count,
        rendered_subject=rendered["subject"],
        rendered_body_html=rendered["body_html"],
        rendered_body_text=rendered["body_text"],
    )


@router.post("/broadcast-email/test")
async def test_broadcast_email(
    request: Request,
    req: BroadcastPreviewRequest,
    admin: str = Depends(verify_admin_access),
    pool=Depends(get_db_pool),
):
    """Send a test email to the requesting admin's address only."""
    if pool is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    rendered = _render_to_send(req)

    # Resolve the address from the signed-in account rather than the identity
    # string, which is a login name for an admin without an email.
    admin_user_id = get_admin_user_id(request)
    row = None
    if admin_user_id is not None:
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT email FROM users WHERE id = $1", admin_user_id)
    if not row:
        raise HTTPException(
            status_code=400, detail="Admin user not found — cannot resolve email address"
        )
    admin_email = row["email"]
    if not admin_email:
        raise HTTPException(
            status_code=400,
            detail="Your account has no email address, so there is nowhere to send a test email.",
        )

    # Delivery is sync; offload to a thread so we don't block the event loop
    # while waiting on the mail server or API.
    delivery = await _asyncio.to_thread(
        deliver_email,
        admin_email,
        f"[TEST] {rendered['subject']}",
        rendered["body_html"],
        rendered["body_text"],
    )
    if not delivery.sent:
        raise HTTPException(
            status_code=502,
            detail=f"Test email not sent. {delivery.reason or 'The backend log says why.'}",
        )
    return {"message": f"Test email sent to {admin_email}"}


@router.post("/broadcast-email", response_model=CreateBroadcastResponse)
async def create_broadcast(
    req: CreateBroadcastRequest,
    admin: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    pool=Depends(get_db_pool),
    op_store=Depends(get_operational_store),
):
    """Create a broadcast, snapshot its recipients, and schedule (or fire immediately)."""
    if pool is None or op_store is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    rendered = _render_to_send(req)

    broadcast_id = str(_uuid.uuid4())
    # Serialize before opening the transaction so we hold the DB connection
    # for the minimum time. ensure_ascii=False keeps unicode (emoji, non-English
    # text) as UTF-8 in the JSONB column rather than \uXXXX escapes.
    template_vars_json = _json.dumps(req.template_vars, ensure_ascii=False)

    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            """
                INSERT INTO email_broadcasts
                    (id, subject, body_html, body_text, template_key, template_vars,
                     target_roles, target_statuses, status, scheduled_at, created_by)
                VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7,$8,$9,$10,$11)
                """,
            broadcast_id,
            rendered["subject"],
            rendered["body_html"],
            rendered["body_text"],
            req.template_key,
            template_vars_json,
            req.target_roles or [],
            req.target_statuses or [],
            "scheduled",
            req.scheduled_at,
            admin,
        )

        # Snapshot recipients at create time so the audience matches what the admin
        # previewed and can't drift between scheduling and execution.
        where_sql, params = _recipient_where(
            req.target_roles, req.target_statuses, req.min_spend_today_usd
        )
        recipients = await conn.fetch(
            f"SELECT id, email FROM users WHERE {where_sql}",
            *params,
        )
        if recipients:
            await conn.executemany(
                """
                    INSERT INTO email_broadcast_recipients (broadcast_id, user_id, email, status)
                    VALUES ($1, $2, $3, 'pending')
                    ON CONFLICT DO NOTHING
                    """,
                [(broadcast_id, r["id"], r["email"]) for r in recipients],
            )
        await conn.execute(
            "UPDATE email_broadcasts SET recipient_count = $1 WHERE id = $2",
            len(recipients),
            broadcast_id,
        )

    # If APScheduler can't accept the job we don't want a row that says
    # "scheduled" forever — mark it failed and surface a 503.
    try:
        schedule_broadcast(broadcast_id, req.scheduled_at)
    except Exception as exc:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE email_broadcasts SET status = 'failed' WHERE id = $1",
                broadcast_id,
            )
        raise HTTPException(
            status_code=503,
            detail=f"Failed to register broadcast with scheduler: {exc}",
        ) from exc

    await log_admin_action(
        op_store,
        action="broadcast_email_create",
        details={"broadcast_id": broadcast_id, "subject": rendered["subject"]},
        actor=actor,
        target=AuditTarget("broadcast", broadcast_id),
    )

    return CreateBroadcastResponse(
        id=broadcast_id,
        status="scheduled",
        recipient_count=len(recipients),
        scheduled_at=req.scheduled_at,
    )


@router.get("/broadcast-email", response_model=ListBroadcastsResponse)
async def list_broadcasts(
    limit: int = 50,
    offset: int = 0,
    admin: str = Depends(verify_admin_access),
    pool=Depends(get_db_pool),
):
    """List all broadcast campaigns, newest first."""
    if pool is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    async with pool.acquire() as conn:
        total_row = await conn.fetchrow("SELECT COUNT(*) as cnt FROM email_broadcasts")
        total = total_row["cnt"] if total_row else 0
        rows = await conn.fetch(
            f"""
            SELECT {_BROADCAST_COLUMNS}
            FROM (
                SELECT * FROM email_broadcasts ORDER BY created_at DESC LIMIT $1 OFFSET $2
            ) AS b
            {_BROADCAST_COUNTS}
            ORDER BY b.created_at DESC
            """,
            limit,
            offset,
        )

    broadcasts = [BroadcastListItem(**dict(r)) for r in rows]
    return ListBroadcastsResponse(total=total, broadcasts=broadcasts)


@router.get("/broadcast-email/{broadcast_id}", response_model=BroadcastDetailResponse)
async def get_broadcast_detail(
    broadcast_id: str,
    limit: int = 100,
    offset: int = 0,
    status: Literal["pending", "sent", "failed"] | None = None,
    admin: str = Depends(verify_admin_access),
    pool=Depends(get_db_pool),
):
    """Get broadcast details with per-recipient status (paginated, optionally one status)."""
    if pool is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    limit = max(1, min(limit, 500))
    offset = max(0, offset)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            SELECT {_BROADCAST_COLUMNS}
            FROM email_broadcasts AS b
            {_BROADCAST_COUNTS}
            WHERE b.id = $1
            """,
            broadcast_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Broadcast not found")

        recipient_rows = await conn.fetch(
            """
            SELECT user_id, email, status, error, sent_at
            FROM email_broadcast_recipients
            WHERE broadcast_id = $1 AND ($4::text IS NULL OR status = $4)
            ORDER BY id
            LIMIT $2 OFFSET $3
            """,
            broadcast_id,
            limit,
            offset,
            status,
        )

        reason_rows = []
        retryable_count = 0
        if row["failed_count"]:
            reason_rows = await conn.fetch(
                """
                SELECT COALESCE(error, 'unknown error') AS error, COUNT(*) AS count
                FROM email_broadcast_recipients
                WHERE broadcast_id = $1 AND status = 'failed'
                GROUP BY 1
                ORDER BY 2 DESC, 1
                LIMIT $2
                """,
                broadcast_id,
                _MAX_FAILURE_REASONS,
            )
            retryable_count = await conn.fetchval(
                f"""
                SELECT COUNT(*)
                FROM email_broadcast_recipients AS r
                JOIN email_broadcasts AS b ON b.id = r.broadcast_id
                WHERE r.broadcast_id = $1 AND {_RETRYABLE}
                """,
                broadcast_id,
            )

    broadcast = BroadcastListItem(**dict(row))
    counts = {name: getattr(broadcast, f"{name}_count") for name in ("sent", "failed", "pending")}
    recipients = [
        BroadcastRecipientItem(
            user_id=r["user_id"],
            email=r["email"],
            status=r["status"],
            error=r["error"],
            sent_at=r["sent_at"],
        )
        for r in recipient_rows
    ]
    return BroadcastDetailResponse(
        broadcast=broadcast,
        recipients=recipients,
        total_recipients=counts[status] if status else sum(counts.values()),
        failure_reasons=[BroadcastFailureReason(**dict(r)) for r in reason_rows],
        retryable_count=retryable_count,
    )


@router.post("/broadcast-email/{broadcast_id}/retry-failed", response_model=CreateBroadcastResponse)
async def retry_failed_deliveries(
    broadcast_id: str,
    req: RetryBroadcastRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    pool=Depends(get_db_pool),
    op_store=Depends(get_operational_store),
):
    """Send an ended broadcast again to the recipients it failed to reach, now or later.

    Only recipients recorded as ``failed`` are mailed. One still ``pending``
    from a send that was cancelled or interrupted is not: the mail may have
    gone out, or the administrator stopped it. Locking the broadcast makes a
    second click wait, then find the retry and be refused.

    A delivery whose answer was lost, such as one that timed out, is recorded
    as failed although it may have arrived; a retry mails that recipient again.
    """
    if pool is None or op_store is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT COALESCE(retry_state, status) AS status, attempt "
            "FROM email_broadcasts WHERE id = $1 FOR UPDATE",
            broadcast_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Broadcast not found")
        if row["status"] not in _ENDED:
            raise HTTPException(
                status_code=409, detail=f"Cannot retry a broadcast with status '{row['status']}'"
            )
        attempt = row["attempt"] + 1
        # The last error stays on the row until the retry replaces it.
        retried = await conn.fetchval(
            f"""
            WITH retried AS (
                UPDATE email_broadcast_recipients AS r
                SET status = 'pending', attempt = $2, address_invalid = FALSE
                FROM email_broadcasts AS b
                WHERE b.id = r.broadcast_id AND r.broadcast_id = $1 AND {_RETRYABLE}
                RETURNING r.id
            )
            SELECT COUNT(*) FROM retried
            """,
            broadcast_id,
            attempt,
        )
        if not retried:
            raise HTTPException(
                status_code=409, detail="This broadcast has no failed delivery to retry"
            )
        await conn.execute(
            "UPDATE email_broadcasts "
            "SET retry_state = 'scheduled', attempt = $2, scheduled_at = $3 WHERE id = $1",
            broadcast_id,
            attempt,
            req.scheduled_at,
        )

    try:
        schedule_broadcast(broadcast_id, req.scheduled_at, attempt)
    except Exception as exc:
        # Nothing would send it: leave it as it was, to be retried again.
        async with pool.acquire() as conn:
            await _cancel_retry(conn, broadcast_id)
        raise HTTPException(
            status_code=503, detail=f"Failed to register the retry with the scheduler: {exc}"
        ) from exc

    await log_admin_action(
        op_store,
        action="broadcast_email_retry",
        details={
            "broadcast_id": broadcast_id,
            "attempt": attempt,
            "recipient_count": retried,
            "scheduled_at": req.scheduled_at.isoformat() if req.scheduled_at else None,
        },
        actor=actor,
        target=AuditTarget("broadcast", broadcast_id),
    )
    return CreateBroadcastResponse(
        id=broadcast_id,
        status="retry_scheduled",
        recipient_count=retried,
        scheduled_at=req.scheduled_at,
    )


async def _cancel_retry(conn: Any, broadcast_id: str) -> int | None:
    """Stop a retry that waits or runs, and return its attempt; ``None`` if there is none.

    The broadcast is left as it ended before. The recipients of a retry that
    has not started are failed again, with their last error, so that they can
    be retried later; a running one does so itself once its batch is out. They
    are read after the broadcast is locked, so they are that attempt's.
    """
    async with conn.transaction():
        attempt = await conn.fetchval(
            "UPDATE email_broadcasts SET retry_state = NULL "
            "WHERE id = $1 AND retry_state = 'scheduled' RETURNING attempt",
            broadcast_id,
        )
        if attempt is not None:
            await conn.execute(
                "UPDATE email_broadcast_recipients SET status = 'failed' "
                "WHERE broadcast_id = $1 AND attempt = $2 AND status = 'pending'",
                broadcast_id,
                attempt,
            )
            return attempt
        return await conn.fetchval(
            "UPDATE email_broadcasts SET retry_state = NULL "
            "WHERE id = $1 AND retry_state = 'sending' RETURNING attempt",
            broadcast_id,
        )


@router.delete("/broadcast-email/{broadcast_id}")
async def cancel_broadcast(
    broadcast_id: str,
    actor: AuditActor = Depends(get_admin_audit_actor),
    pool=Depends(get_db_pool),
    op_store=Depends(get_operational_store),
):
    """Cancel a scheduled broadcast, or stop one that is sending. 409 once it has ended.

    One statement checks and changes the status, as the claim in
    :func:`serving.utils.email_scheduler.execute_broadcast` does, so a
    broadcast cancelled before that claim sends nothing. One cancelled while it
    sends stops before its next batch: mail already sent stays sent, and the
    batch in progress (at most ``BATCH_SIZE`` recipients) still goes out. This
    also ends a broadcast whose process was killed while it was sending.

    Cancelling a retry leaves the broadcast as it was before the retry, and
    fails again the recipients it did not reach.
    """
    if pool is None or op_store is None:
        raise HTTPException(status_code=503, detail="Database unavailable")

    async with pool.acquire() as conn:
        cancelled = await conn.fetchrow(
            "UPDATE email_broadcasts SET status = 'cancelled' "
            "WHERE id = $1 AND status IN ('scheduled', 'sending') RETURNING id",
            broadcast_id,
        )
        attempt = 0 if cancelled else await _cancel_retry(conn, broadcast_id)
        if attempt is None:
            row = await conn.fetchrow(
                "SELECT status FROM email_broadcasts WHERE id = $1", broadcast_id
            )
            if not row:
                raise HTTPException(status_code=404, detail="Broadcast not found")
            raise HTTPException(
                status_code=409,
                detail=f"Cannot cancel broadcast with status '{row['status']}'",
            )

    cancel_broadcast_job(broadcast_id, attempt)
    await log_admin_action(
        op_store,
        action="broadcast_email_cancel",
        details={"broadcast_id": broadcast_id},
        actor=actor,
        target=AuditTarget("broadcast", broadcast_id),
    )
    return {"message": "Broadcast cancelled"}
