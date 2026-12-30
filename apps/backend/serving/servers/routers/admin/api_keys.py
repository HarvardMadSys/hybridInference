"""Admin API key management endpoints."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from serving.accounting import get_accounting_policy
from serving.accounting_api import native_amount, native_quota_updates, primary_amounts
from serving.audit import AuditActor, AuditTarget
from serving.exceptions import (
    AccountKeysExpiredError,
    KeyOwnerSuspendedError,
    ProjectNotFoundError,
)
from serving.quota import resolve_quota
from serving.schemas_admin import (
    APIKeyDetailResponse,
    APIKeyDetailUsage,
    APIKeyListItem,
    CreateAPIKeyRequest,
    CreateAPIKeyResponse,
    ListAPIKeysResponse,
    RevokeAPIKeyResponse,
    UpdateAPIKeyRequest,
    UpdateAPIKeyResponse,
)
from serving.servers.auth import (
    generate_api_key,
    hash_api_key,
    log_admin_action,
)
from serving.servers.deps import (
    get_admin_audit_actor,
    get_admin_user_id,
    get_log_store,
    get_operational_store,
    verify_admin_access,
)
from serving.servers.routers.admin._common import _serialize_for_audit, clamp_page
from serving.servers.routers.admin.reauthentication import confirm_administrator

router = APIRouter(prefix="/admin")


@router.post("/api-keys", response_model=CreateAPIKeyResponse, status_code=201)
async def create_api_key(
    request: Request,
    payload: CreateAPIKeyRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> CreateAPIKeyResponse:
    """Create a new API key for a user.

    Returns the plaintext API key ONLY ONCE. Save it immediately.

    A key for an account other than the caller's own is a credential that
    acts as that account, kept by whoever minted it and lasting past any
    session, so minting one needs the signed-in administrator's ``password``:
    400 when it is missing or wrong, 403 for the admin token, which has no
    account of its own.

    The status and expiry set on the account's keys (``PATCH``) are the
    account's: 409 while they are suspended or once that expiry has passed,
    and the key expires no later than they do. ``expires_at`` in the answer is
    the expiry the key got.

    Requires: Admin authentication (JWT)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    if payload.user_id != get_admin_user_id(request):
        await confirm_administrator(
            request,
            op_store,
            payload.password,
            action=f"Creating an API key for {payload.user_id}",
            target=AuditTarget.user(payload.user_id),
        )

    # A key row's target is the user who owns the key, so filtering by that
    # user and erasing them both keep reaching these rows.
    if await op_store.check_active_key_exists(payload.user_id):
        await log_admin_action(
            op_store,
            action="create_key",
            details={"error": "user_id already exists"},
            success=False,
            actor=actor,
            target=AuditTarget.user(payload.user_id),
        )
        raise HTTPException(
            status_code=409,
            detail=f"User '{payload.user_id}' already has an active API key. "
            "Revoke it first, then create a new one.",
        )

    project_id = payload.project_id
    project_name = None
    if project_id is not None:
        project = await op_store.get_project(payload.user_id, project_id)
        if project is None:
            raise HTTPException(
                status_code=404, detail=f"Project '{project_id}' not found for this user"
            )
        project_name = project["name"]
    else:
        project = await op_store.get_default_project(payload.user_id)
        if project is not None:
            project_id = project["id"]
            project_name = project["name"]

    plaintext_key = generate_api_key()
    key_hash = hash_api_key(plaintext_key)
    key_prefix = plaintext_key[:12]

    try:
        row = await op_store.create_key(
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=payload.user_id,
            user_name=payload.user_name,
            quota_daily_cost_usd=payload.quota_daily_cost_usd,
            quota_monthly_cost_usd=payload.quota_monthly_cost_usd,
            expires_at=payload.expires_at,
            notes=payload.notes,
            metadata=payload.metadata,
            project_id=project_id,
            **native_quota_updates(payload),
        )
    except ProjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Project not found") from exc
    except (KeyOwnerSuspendedError, AccountKeysExpiredError) as exc:
        # A suspension revokes every key of the account. A key made after it
        # would be live on an account that nothing else admits. Make the
        # account active first. Suspended keys (AccountKeysSuspendedError) are
        # not active ones, so the check above let this through: a new key would
        # undo their suspension. Resume or revoke them first. An expiry of the
        # account's keys that has passed (AccountKeysExpiredError, on a key
        # made since the check above) would be the new key's: extend it first.
        raise HTTPException(status_code=409, detail=exc.MESSAGE) from exc

    await log_admin_action(
        op_store,
        action="create_key",
        details={
            "quota_daily_usd": float(payload.quota_daily_cost_usd),
            "key_prefix": key_prefix,
        },
        actor=actor,
        target=AuditTarget.user(payload.user_id),
    )

    return CreateAPIKeyResponse(
        api_key=plaintext_key,
        user_id=payload.user_id,
        key_prefix=key_prefix,
        quota_daily_cost_usd=payload.quota_daily_cost_usd,
        quota_monthly_cost_usd=payload.quota_monthly_cost_usd,
        # The account's keys may expire sooner than the payload asked.
        expires_at=row.get("expires_at", payload.expires_at),
        created_at=row["created_at"],
        project_id=project_id,
        project_name=project_name,
        **{
            key.removesuffix("_amount"): value
            for key, value in native_quota_updates(payload).items()
        },
    )


@router.get("/api-keys", response_model=ListAPIKeysResponse)
async def list_api_keys(
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListAPIKeysResponse:
    """List all API keys with optional filtering.

    Query Parameters:
    - status: Filter by status (active|suspended|revoked)
    - limit: Max results (default: 100, at most 1000)
    - offset: Pagination offset

    Requires: Authorization: Bearer {ADMIN_TOKEN}
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    limit, offset = clamp_page(limit, offset)
    total, rows = await op_store.list_keys(status=status, limit=limit, offset=offset)

    if not rows:
        return ListAPIKeysResponse(total=total, keys=[])

    # Batch-fetch usage from operational store counter table
    user_ids = [row["user_id"] for row in rows]
    usage_today_map: dict[str, Any] = {}
    usage_month_map: dict[str, Any] = {}
    usage_today_amounts: dict[str, Decimal] = {}
    usage_month_amounts: dict[str, Decimal] = {}
    if user_ids:
        usage_today_map = await op_store.get_batch_usage(user_ids, period="today")
        usage_month_map = await op_store.get_batch_usage(user_ids, period="month")
        if get_accounting_policy().native:
            usage_today_amounts = await op_store.get_batch_usage_amount(user_ids, period="today")
            usage_month_amounts = await op_store.get_batch_usage_amount(user_ids, period="month")

    keys = []
    for row in rows:
        uid = row["user_id"]
        amounts = primary_amounts(row)
        if get_accounting_policy().native:
            amounts.update(
                usage_today=usage_today_amounts.get(uid, Decimal(0)),
                usage_month=usage_month_amounts.get(uid, Decimal(0)),
            )
        keys.append(
            APIKeyListItem(
                user_id=uid,
                user_name=row["user_name"],
                key_prefix=row["key_prefix"],
                status=row["status"],
                quota_daily_cost_usd=row["quota_daily_cost_usd"],
                quota_monthly_cost_usd=row["quota_monthly_cost_usd"],
                created_at=row["created_at"],
                last_used_at=row["last_used_at"],
                expires_at=row["expires_at"],
                usage_today_usd=Decimal(str(usage_today_map.get(uid, 0))),
                usage_month_usd=Decimal(str(usage_month_map.get(uid, 0))),
                notes=row["notes"],
                project_id=row.get("project_id"),
                project_name=row.get("project_name"),
                **amounts,
            )
        )

    return ListAPIKeysResponse(total=total, keys=keys)


@router.get("/api-keys/{user_id}", response_model=APIKeyDetailResponse)
async def get_api_key_detail(
    user_id: str,
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
) -> APIKeyDetailResponse:
    """Get detailed information about a specific API key including usage analytics.

    Requires: Authorization: Bearer {ADMIN_TOKEN}
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    row = await op_store.get_key_detail(user_id)
    if not row:
        raise HTTPException(404, f"User '{user_id}' not found")

    # Fetch usage from log store
    cost_today = 0.0
    cost_month = 0.0
    key_usage: dict[str, Any] = {}
    requests_today = 0
    requests_month = 0
    models_used: list[str] = []
    models_used_capped = False
    last_request_at = None

    if log_store:
        key_usage = await log_store.get_key_detail_usage(user_id)
        cost_today = key_usage.get("today", {}).get("cost_usd", 0.0)
        cost_month = key_usage.get("this_month", {}).get("cost_usd", 0.0)
        requests_today = key_usage.get("today", {}).get("requests", 0)
        requests_month = key_usage.get("this_month", {}).get("requests", 0)
        models_used = key_usage.get("models_used", [])
        models_used_capped = bool(key_usage.get("models_used_capped", False))
        last_request_at = key_usage.get("last_request_at")

    # As enforcement reads them: only NULL is unset, and a quota of 0 refuses
    # everything. The default therefore comes from the same ``resolve_quota``
    # the auth gate uses, not a second copy of the number.
    quota_daily = resolve_quota(row["quota_daily_cost_usd"])
    quota_monthly = (
        float(row["quota_monthly_cost_usd"]) if row["quota_monthly_cost_usd"] is not None else None
    )
    daily_amount = row.get("quota_daily_cost_amount")
    if daily_amount is None:
        daily_amount = native_amount(quota_daily)
    monthly_amount = row.get("quota_monthly_cost_amount")
    if monthly_amount is None:
        monthly_amount = native_amount(quota_monthly)
    today_amount = key_usage.get("today", {}).get("cost_amount")
    if today_amount is None:
        today_amount = native_amount(cost_today)
    month_amount = key_usage.get("this_month", {}).get("cost_amount")
    if month_amount is None:
        month_amount = native_amount(cost_month)

    usage = APIKeyDetailUsage(
        today={
            "cost_usd": cost_today,
            "cost": today_amount,
            "requests": requests_today,
            "quota_remaining_usd": max(0, quota_daily - cost_today),
            "quota_remaining": max(Decimal(0), daily_amount - today_amount),
        },
        this_month={
            "cost_usd": cost_month,
            "cost": month_amount,
            "requests": requests_month,
            "quota_remaining_usd": (
                max(0, quota_monthly - cost_month) if quota_monthly is not None else None
            ),
            "quota_remaining": (
                max(Decimal(0), monthly_amount - month_amount)
                if monthly_amount is not None
                else None
            ),
        },
        models_used=models_used,
        models_used_capped=models_used_capped,
        last_request_at=last_request_at,
    )

    return APIKeyDetailResponse(
        user_id=row["user_id"],
        user_name=row["user_name"],
        key_prefix=row["key_prefix"],
        status=row["status"],
        quota_daily_cost_usd=row["quota_daily_cost_usd"],
        quota_monthly_cost_usd=row["quota_monthly_cost_usd"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        expires_at=row["expires_at"],
        notes=row["notes"],
        metadata=row["metadata"],
        usage=usage,
        account_keys_suspended=row.get("account_keys_suspended", False),
        account_keys_expire_at=row.get("account_keys_expire_at"),
        **primary_amounts(row),
    )


@router.patch("/api-keys/{user_id}", response_model=UpdateAPIKeyResponse)
async def update_api_key(
    user_id: str,
    payload: UpdateAPIKeyRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> UpdateAPIKeyResponse:
    """Update an existing API key's settings.

    All fields are optional - only provided fields will be updated.

    The fields describe the account and are written to every unrevoked key it
    holds. ``status`` and ``expires_at`` also bind the keys it gets later:
    while its keys are suspended it gets none and its owner revokes none of
    them, and a new or regenerated key expires no later than they do. Once
    that expiry has passed it gets none at all, as the key would be expired
    from the start: a new key (``POST /user/api-keys``, ``POST /admin/api-keys``)
    and a new secret for one (the owner's regenerate routes,
    ``POST /admin/service-accounts/{user_id}/rotate-key``) are refused with
    409, and API key authorization refuses the account with 403
    (``keys_expired`` when the consent page asks for a code, ``access_denied``
    at the exchange and for an application account). Its owner can still
    rename the keys and change their limits. ``status: active`` lifts a
    suspension, and an ``expires_at`` still ahead, or ``expires_at: null``, an
    expiry. Both are recorded for the account, so revoking its keys lifts
    neither, whether its owner revokes them, or archives their project, or its
    organization does. Only an administrator does, here or with ``DELETE``. The
    two fields, alone, are therefore also accepted for an account whose keys are
    all revoked while it is under either; anything else there is 409.

    Requires: Authorization: Bearer {ADMIN_TOKEN}
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    payload_dict = payload.model_dump(exclude_unset=True)
    payload_dict.update(native_quota_updates(payload))
    if not payload_dict:
        raise HTTPException(422, "No fields to update")

    existing = await op_store.get_key_detail(user_id)
    if not existing:
        raise HTTPException(404, f"User '{user_id}' not found")
    # ``get_key_detail`` prefers a live key, so a revoked row means the user has
    # none -- and ``update_key`` never writes a revoked row. Answering 200 and
    # auditing the change would report an update that did not happen. A
    # suspension or expiry the account still carries is no key's: with every key
    # revoked, this is where it is lifted or changed.
    held = existing.get("account_keys_suspended") or existing.get("account_keys_expire_at")
    terms_only = payload_dict.keys() <= {"status", "expires_at"}
    if existing.get("status") == "revoked" and not (held and terms_only):
        raise HTTPException(409, f"API key for user '{user_id}' is revoked; nothing to update")

    await op_store.update_key(user_id, **payload_dict)

    await log_admin_action(
        op_store,
        action="update_key",
        details=_serialize_for_audit(
            {"updated_fields": list(payload_dict), "new_values": payload_dict}
        ),
        actor=actor,
        target=AuditTarget.user(user_id),
    )

    return UpdateAPIKeyResponse(
        user_id=user_id,
        updated_fields=list(payload_dict),
        new_values=payload_dict,
    )


@router.delete("/api-keys/{user_id}", response_model=RevokeAPIKeyResponse)
async def revoke_api_key(
    user_id: str,
    hard_delete: bool = False,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> RevokeAPIKeyResponse:
    """Revoke or delete an API key.

    Releases the account as well: a suspension or expiry set on its keys
    (``PATCH``) is lifted with them, also when its keys were all revoked before.

    Query Parameters:
    - hard_delete: If true, permanently delete from database (irreversible)
                   If false (default), set status='revoked' (soft delete)

    Requires: Authorization: Bearer {ADMIN_TOKEN}
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    existing = await op_store.get_key_detail(user_id)
    if not existing:
        raise HTTPException(404, f"User '{user_id}' not found")

    await op_store.revoke_key(user_id, hard_delete=hard_delete)

    if hard_delete:
        action_type = "hard_delete_key"
        response_action = "deleted"
        message = f"API key for user '{user_id}' has been permanently deleted."
    else:
        action_type = "revoke_key"
        response_action = "revoked"
        # The suspension and expiry of the account's keys went with them
        # (``revoke_key``): the account may make a new key, unless it is
        # suspended itself.
        message = (
            f"API key for user '{user_id}' has been revoked. The user can still create "
            "a new key unless the account is suspended."
        )

    await log_admin_action(
        op_store,
        action=action_type,
        details={"hard_delete": hard_delete},
        actor=actor,
        target=AuditTarget.user(user_id),
    )

    return RevokeAPIKeyResponse(user_id=user_id, action=response_action, message=message)
