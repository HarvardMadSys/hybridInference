"""Admin endpoints for join codes: make one for a class, see its use, revoke it.

Whoever signs up with a live code needs no approval and gets the code's user
tag (``POST /auth/signup``). Making a code therefore decides who gets in, and
the signed-in administrator confirms it as they confirm a change to the
sign-up allowlist. Revoking one only closes a door, so it asks for nothing: a
leaked code is stopped by one request.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from serving.audit import AuditTarget
from serving.auth.join_codes import generate_join_code, hash_join_code, join_codes_enabled
from serving.schemas_admin import (
    CreateJoinCodeRequest,
    CreateJoinCodeResponse,
    JoinCode,
    JoinCodeAccount,
    ListJoinCodeAccountsResponse,
    ListJoinCodesResponse,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_admin_user_id,
    get_operational_store,
    verify_admin_access,
)
from serving.servers.routers.admin.reauthentication import confirm_administrator
from serving.servers.routers.admin.signup_domains import normalize_signup_domain
from serving.utils.jwt import generate_ulid

if TYPE_CHECKING:
    from serving.audit import AuditActor


def require_join_codes() -> None:
    """Check the live policy on each request, including on already mounted routes."""
    if not join_codes_enabled():
        raise HTTPException(404, "Join codes are disabled on this deployment.")


router = APIRouter(prefix="/admin", dependencies=[Depends(require_join_codes)])

#: The longest a code may last: a class, not a standing way in.
MAX_LIFETIME = timedelta(days=366)


def _require_store(op_store: Any) -> Any:
    if not op_store:
        raise HTTPException(500, "Database not configured")
    return op_store


@router.get("/join-codes", response_model=ListJoinCodesResponse)
async def list_join_codes(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListJoinCodesResponse:
    """List every join code with its uses and status, live ones first.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    rows = await _require_store(op_store).list_join_codes()
    return ListJoinCodesResponse(join_codes=[JoinCode(**row) for row in rows])


@router.post("/join-codes", response_model=CreateJoinCodeResponse, status_code=201)
async def create_join_code(
    request: Request,
    payload: CreateJoinCodeRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> CreateJoinCodeResponse:
    """Make a join code. The answer is the only time the code itself is shown.

    What is wrong with the request is refused before the confirmation, so it
    spends no sign-in attempt. 404 when the tag does not exist.

    Requires: a signed-in administrator who confirms.
    """
    op_store = _require_store(op_store)
    label = payload.label.strip()
    if not label:
        raise HTTPException(422, "Give the code a label")
    now = datetime.now(UTC)
    if not now < payload.expires_at <= now + MAX_LIFETIME:
        raise HTTPException(422, "The expiry must be in the future and within a year")
    email_domain = None
    if (payload.email_domain or "").strip():
        domain, is_wildcard = normalize_signup_domain(payload.email_domain or "")
        email_domain = f"*.{domain}" if is_wildcard else domain
    if await op_store.get_user_tag(payload.tag) is None:
        raise HTTPException(404, f"No user tag named {payload.tag!r}")
    await confirm_administrator(
        request, op_store, payload.password, action=f"Making a join code for {label}"
    )

    code = generate_join_code()
    row = await op_store.create_join_code(
        code_id=generate_ulid(),
        code_hash=hash_join_code(code),
        label=label,
        tag=payload.tag,
        email_domain=email_domain,
        max_uses=payload.max_uses,
        expires_at=payload.expires_at,
        created_by=get_admin_user_id(request),
    )
    if row is None:
        raise HTTPException(404, f"No user tag named {payload.tag!r}")
    await log_admin_action(
        op_store,
        action="join_code.create",
        actor=actor,
        target=AuditTarget("join_code", row["id"]),
        details={
            "label": label,
            "tag": payload.tag,
            "email_domain": email_domain,
            "max_uses": payload.max_uses,
            "expires_at": payload.expires_at.isoformat(),
        },
    )
    return CreateJoinCodeResponse(**row, code=code)


@router.post("/join-codes/{code_id}/revoke", response_model=JoinCode)
async def revoke_join_code(
    code_id: str,
    request: Request,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> JoinCode:
    """Stop a join code at once. The accounts it made stay as they are.

    Revoking a revoked code changes nothing.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    op_store = _require_store(op_store)
    revoked = await op_store.revoke_join_code(code_id, revoked_by=get_admin_user_id(request))
    if revoked is None:
        raise HTTPException(404, "No such join code")
    row, changed = revoked
    if changed:
        await log_admin_action(
            op_store,
            action="join_code.revoke",
            actor=actor,
            target=AuditTarget("join_code", code_id),
            details={"label": row["label"], "uses": row["uses"]},
        )
    return JoinCode(**row)


@router.get("/join-codes/{code_id}/accounts", response_model=ListJoinCodeAccountsResponse)
async def list_join_code_accounts(
    code_id: str,
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListJoinCodeAccountsResponse:
    """List the accounts made with a join code, the latest first.

    The tag may hold others too; after a leak, this tells which came through
    this code.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    rows = await _require_store(op_store).list_join_code_accounts(code_id)
    if rows is None:
        raise HTTPException(404, "No such join code")
    return ListJoinCodeAccountsResponse(accounts=[JoinCodeAccount(**row) for row in rows])
