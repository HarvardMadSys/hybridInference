"""Admin user management and audit-log endpoints."""

from __future__ import annotations

import asyncio
import json as _json
import logging
import re
import secrets
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

import asyncpg
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request

from serving import organizations
from serving.accounting import get_accounting_policy
from serving.accounting_api import native_quota_updates, primary_amounts
from serving.analytics import duplicate_accounts
from serving.audit import AuditActor, AuditTarget
from serving.auth import sso_accounts
from serving.auth.two_factor import admin_two_factor_required, has_authenticator
from serving.config.provider_labels import resolve_display_names
from serving.config.settings import ROLE_RANK, get_settings
from serving.exceptions import (
    HardDeleteRecoveryAvailable,
    HardDeleteStateChanged,
    LoginNameTakenError,
)
from serving.model_access import (
    DISABLED_MODELS_PREFERENCE_KEY,
    get_disabled_models_from_preferences,
    normalize_disabled_models,
)
from serving.schemas_admin import (
    ApproveUserRequest,
    ApproveUserResponse,
    AuditLogEntry,
    AutomationSignal,
    BatchApprovedUser,
    BatchApproveSkippedUser,
    BatchApproveUsersRequest,
    BatchApproveUsersResponse,
    BulkUserAskQuestionFractionsResponse,
    BulkUserAutomationScoresResponse,
    BulkUserCostHistoryResponse,
    BulkUserTurnAveragesResponse,
    BulkUserUsageTotalsResponse,
    CreateServiceAccountRequest,
    CreateServiceAccountResponse,
    DeleteUserRequest,
    DeleteUserResponse,
    DuplicateAccountScanResponse,
    HardDeleteUserRequest,
    HardDeleteUserResponse,
    ListAuditActionsResponse,
    ListAuditLogResponse,
    ListUserFilterProvidersResponse,
    ListUsersResponse,
    RejectUserRequest,
    RejectUserResponse,
    ResetUserTwoFactorRequest,
    ResetUserTwoFactorResponse,
    ResumeUserRequest,
    ResumeUserResponse,
    RoleCounts,
    StatusCounts,
    SummaryCard,
    SummaryUserItem,
    UnlinkSsoIdentityRequest,
    UnlinkSsoIdentityResponse,
    UpdateUserRequest,
    UpdateUserResponse,
    UserAskQuestionFraction,
    UserAutomationScore,
    UserCostHistoryPoint,
    UserCostHistoryResponse,
    UserDetailResponse,
    UserFilterProvider,
    UserListItem,
    UsersSummaryResponse,
    UserTurnAverages,
)
from serving.schemas_auth import normalize_login_name
from serving.schemas_organization import OrganizationRef
from serving.servers.auth import generate_api_key, hash_api_key, log_admin_action
from serving.servers.deps import (
    AppServices,
    get_admin_audit_actor,
    get_admin_user_id,
    get_batch_store_for_purge,
    get_log_store,
    get_operational_store,
    get_response_store,
    get_router,
    get_services,
    verify_admin_access,
)
from serving.servers.routers.admin._common import _serialize_for_audit
from serving.servers.routers.admin.providers import _enumerate_routable_providers
from serving.servers.routers.admin.reauthentication import confirm_administrator
from serving.servers.routers.admin.user_tags import tag_memberships_payload
from serving.storage import sso as sso_store
from serving.storage.base import HardDeleteClaim, HardDeleteRecoveryMode
from serving.utils import password as password_utils
from serving.utils.jwt import generate_ulid

router = APIRouter(prefix="/admin")
logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Awaitable

# The claim lease has no wall-clock expiry in the DB; recovery grace is an
# operator decision. Heartbeat every 300s so a long purge cannot look
# abandoned to a concurrent recovery caller.
_HARD_DELETE_CLAIM_HEARTBEAT_INTERVAL_SECONDS = 300.0
# Retry transient renewal failures until 45min into the grace window so a
# failover does not strand the claim for a full operator wait.
_HARD_DELETE_CLAIM_RENEW_UNTIL_SECONDS = 60.0 * 45.0
_HARD_DELETE_CLAIM_HEARTBEAT_RETRY_SECONDS = 1.0


async def _run_hard_delete_stage_with_heartbeat(
    stage: Awaitable[Any],
    *,
    op_store,
    user_id: str,
    claim_token: str,
) -> Any:
    """Run one destructive stage while retaining its hard-delete claim.

    A stage may live in a different database, so it cannot share the claim
    transaction. The heartbeat keeps a slow healthy purge from looking
    abandoned; an authoritative mismatch cancels the stage immediately.
    Stage completion is authoritative (the final operational purge deletes
    the row the heartbeat would renew), so a simultaneous heartbeat mismatch
    never masks the stage result or masks a 409 raised by the state machine.
    """
    renew = getattr(op_store, "renew_hard_delete_user_claim", None)
    # Stores without lease support (tests with fakes) run the stage directly.
    if renew is None:
        return await stage

    async def _heartbeat() -> None:
        while True:
            await asyncio.sleep(_HARD_DELETE_CLAIM_HEARTBEAT_INTERVAL_SECONDS)
            give_up_at = asyncio.get_running_loop().time() + _HARD_DELETE_CLAIM_RENEW_UNTIL_SECONDS
            while True:
                try:
                    await renew(user_id, claim_token)
                except HardDeleteStateChanged:
                    raise
                except Exception as exc:
                    if asyncio.get_running_loop().time() >= give_up_at:
                        raise RuntimeError("hard-delete claim renewal failed") from exc
                    await asyncio.sleep(_HARD_DELETE_CLAIM_HEARTBEAT_RETRY_SECONDS)
                else:
                    break

    stage_task = asyncio.create_task(stage)
    heartbeat_task = asyncio.create_task(_heartbeat())
    try:
        done, _ = await asyncio.wait(
            (stage_task, heartbeat_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if stage_task in done:
            return await stage_task
        heartbeat_task.result()
        raise RuntimeError("hard-delete claim heartbeat stopped unexpectedly")
    except BaseException:
        if not stage_task.done():
            stage_task.cancel()
        await asyncio.gather(stage_task, return_exceptions=True)
        raise
    finally:
        if not heartbeat_task.done():
            heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)


def _hard_delete_conflict(*, code: str, recovery_available: bool, message: str) -> HTTPException:
    """A 409 for a hard-delete claim that was refused or lost.

    The ``code`` and ``recovery_available`` flag tell the console whether
    retrying cannot help until the grace period ends, or whether the operator
    may offer the stale-claim recovery confirmation.
    """
    return HTTPException(
        409,
        detail={
            "code": code,
            "recovery_available": recovery_available,
            "message": message,
        },
    )


async def _release_unfenced_new_claim(
    *,
    op_store,
    log_store,
    user_id: str,
    claim: HardDeleteClaim,
    fence_established: bool,
) -> None:
    """Clear a claim this request created, but only if nothing was erased.

    A recovered claim is never released: the worker it was taken from may
    still be unwinding, so the marker stays until an operator decides again.
    After the erasure fence, the claim is what protects the erased account from
    being resumed, so it stays too. The fence is re-read after a failure
    because a LogStore transaction normally rolls its fence back before
    raising, but a post-commit failure is ambiguous.
    """
    if not claim.newly_acquired or fence_established:
        return
    if log_store is not None:
        try:
            if await log_store.account_has_erasure_fence(user_id):
                return
        except Exception:
            # A failed check is fail-closed: retain the claim rather than risk
            # allowing resume without knowing the fence state.
            logger.exception(
                "Could not verify erasure fence after hard-delete failure for %s; retaining claim",
                user_id,
            )
            return
    try:
        await op_store.release_hard_delete_user_claim(user_id, claim.token)
    except Exception:
        # Keep the original failure. A retained claim is safe and the admin can
        # retry once the operational store recovers.
        logger.exception("Could not release pre-fence hard-delete claim for %s", user_id)


def _user_label(user_row: dict) -> str:
    """Name a user in a message: the email, else the login name, else the id.

    The first-run setup administrator has no email address.
    """
    return (
        user_row.get("email")
        or user_row.get("login_name")
        or user_row.get("phone")
        or user_row["id"]
    )


def _membership_ref(membership: Any) -> OrganizationRef | None:
    """The organization of an account, from its membership; None for none."""
    if not membership:
        return None
    return OrganizationRef(
        id=membership["organization_id"],
        name=membership["organization_name"],
        role=membership["role"],
    )


def _organization_of(row: Any) -> OrganizationRef | None:
    """The organization of an account, from a row that carries its membership; None for none."""
    if not row or not row.get("organization_id"):
        return None
    return OrganizationRef(
        id=row["organization_id"],
        name=row["organization_name"],
        role=row["organization_role"],
    )


@router.get("/users", response_model=ListUsersResponse)
async def list_users(
    request: Request,
    status: str | None = None,
    search: str | None = None,
    sort_by: Literal[
        "created",
        "cost_today",
        "cost_month",
        "cost_alltime",
        "last_login",
        "requests",
        "tokens",
    ] = "created",
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    # Phase 1 admin Users redesign — new filters
    min_cost_today: Decimal | None = Query(None, ge=0),
    min_cost_month: Decimal | None = Query(None, ge=0),
    currency: Literal["USD", "CNY"] | None = None,
    quota_state: Literal["near", "over", "custom", "default"] | None = None,
    provider: str | None = None,
    active_within_hours: int | None = Query(None, ge=1),
    anomaly: bool | None = None,
    include_usage_totals: bool = True,
    organization_id: str | None = Query(None, max_length=64),
    tag: str | None = Query(None, max_length=32),
    role: Literal["free", "pro", "internal", "admin"] | None = None,
    service_account: bool | None = None,
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListUsersResponse:
    """List registered users with optional status filter, search, and sort.

    Query Parameters:
    - status: Filter by status (pending_approval|active|suspended|rejected|deleted)
    - search: Search by email, login name, user_name, user id prefix, or active
      key prefix
    - sort_by: Sort order
      (created|cost_today|cost_month|cost_alltime|last_login|requests|tokens).
      ``requests`` / ``tokens`` sort by the user's all-time request count and
      total token usage, respectively.
    - include_usage_totals: Set false to fetch lifetime request/token metrics separately.
      Metrics needed for sorting are still computed; others return null.
    - limit: Max results (default: 100)
    - offset: Pagination offset
    - min_cost_today / min_cost_month: filter to users whose today/month spend
      meets the threshold, in ``currency`` when given and USD otherwise.
    - currency: the unit the console read the thresholds in. Only a request
      with a threshold is refused (409) when it differs from the ledger's: the
      rest of the list does not depend on it, so a console loaded before the
      ledger's currency changed can still open it.
    - quota_state: ``default`` / ``custom`` filter on whether the user's active
      key has a quota override; ``near`` / ``over`` use today's spend vs quota.
    - provider: keep only users who hit ``provider`` in api_logs in the last
      30 days.
    - active_within_hours: ``last_login_at`` must be within the window.
    - anomaly: when ``true``, keep only users whose today's spend is
      anomalously high vs. their prior 7-day average (today >= $1, history
      >= 3 days, today >= 5x avg).
    - organization_id: keep the members of one organization, or with ``none``
      the accounts in no organization. Each row has ``organization``, its
      id, name and the role of the account there, or null.
    - tag: keep only users a user tag applies to (``unattended``, say).
    - role: keep only accounts in that tier (``free``, ``pro``, ``internal``,
      ``admin``). ``role_counts`` still counts every tier, unfiltered.
    - service_account: ``true`` keeps only service accounts, ``false`` only
      the rest. ``service_account_count`` counts them, unfiltered.

    Each user carries ``tags``, the user tags that apply to it.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    if currency is not None and (min_cost_today is not None or min_cost_month is not None):
        policy = get_accounting_policy()
        if currency != policy.currency:
            raise HTTPException(409, "Accounting currency changed; reload the filters")
        min_cost_today = None if min_cost_today is None else policy.to_usd(min_cost_today)
        min_cost_month = None if min_cost_month is None else policy.to_usd(min_cost_month)

    total, rows, sc = await op_store.list_users(
        status=status,
        search=search,
        sort_by=sort_by,
        limit=limit,
        offset=offset,
        min_cost_today=min_cost_today,
        min_cost_month=min_cost_month,
        quota_state=quota_state,
        provider=provider,
        active_within_hours=active_within_hours,
        anomaly=anomaly,
        include_usage_totals=include_usage_totals,
        organization_id=organization_id,
        tag=tag,
        role=role,
        service_account=service_account,
    )

    status_counts = StatusCounts(
        all=sc.get("all", 0),
        pending_approval=sc.get("pending_approval", 0),
        active=sc.get("active", 0),
        suspended=sc.get("suspended", 0),
        rejected=sc.get("rejected", 0),
        deleted=sc.get("deleted", 0),
    )
    roles = sc.get("roles") or {}
    role_counts = RoleCounts.model_validate(
        {name: int(roles.get(name) or 0) for name in RoleCounts.model_fields}
    )
    service_account_count = int(sc.get("service_accounts") or 0)

    if not rows:
        return ListUsersResponse(
            total=total,
            users=[],
            status_counts=status_counts,
            role_counts=role_counts,
            service_account_count=service_account_count,
        )

    tags_by_user = await op_store.get_tags_for_users([row["id"] for row in rows])
    users = []
    for row in rows:
        users.append(
            UserListItem(
                id=row["id"],
                email=row["email"],
                login_name=row.get("login_name"),
                phone=row.get("phone"),
                phone_verified=row.get("phone_verified", False),
                user_name=row["user_name"],
                role=row["role"] or "free",
                status=row["status"],
                email_verified=row["email_verified"],
                approval_note=row.get("approval_note"),
                reviewed_at=row.get("reviewed_at"),
                reviewed_by=row.get("reviewed_by"),
                signup_reason=row.get("signup_reason"),
                is_service_account=bool(row.get("is_service_account", False)),
                admin_note=row.get("admin_note"),
                created_at=row["created_at"],
                last_login_at=row.get("last_login_at"),
                has_key=row.get("key_prefix") is not None,
                key_prefix=row.get("key_prefix"),
                key_status=row.get("key_status"),
                organization=_organization_of(row),
                usage_today_usd=Decimal(str(row.get("usage_today", 0))),
                usage_month_usd=Decimal(str(row.get("usage_month", 0))),
                usage_alltime_usd=Decimal(str(row.get("usage_alltime", 0))),
                usage_alltime_requests=row.get("usage_alltime_requests", 0),
                usage_alltime_tokens=row.get("usage_alltime_tokens", 0),
                tags=tags_by_user.get(row["id"], []),
                **primary_amounts(row),
            )
        )

    return ListUsersResponse(
        total=total,
        users=users,
        status_counts=status_counts,
        role_counts=role_counts,
        service_account_count=service_account_count,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Phase 1: Cost history + summary endpoints
#
# IMPORTANT: these static-path routes must be registered BEFORE any
# parameterized route whose path could shadow them (e.g. PATCH /users/{id}).
# FastAPI/Starlette matches the first route whose path pattern matches; if a
# parameterized route is registered first, /users/summary matches it and
# Starlette returns 405 because the method doesn't match.
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/users/providers", response_model=ListUserFilterProvidersResponse)
async def list_user_filter_providers(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
    services: AppServices = Depends(get_services),
) -> ListUserFilterProvidersResponse:
    """List the providers the Users tab's provider filter can select.

    ``GET /admin/users?provider=`` matches ``api_logs.provider`` over the last
    30 days, so the choices are every provider seen there in that window — one
    the routing table has since dropped or renamed stays selectable for as long
    as its traffic is in the log — unioned with the live routing table, whose
    providers may not have served a request yet.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    logged = set(await op_store.list_user_activity_providers(days=30))
    routable = set(_enumerate_routable_providers(services.router))
    display_names = resolve_display_names(services.router)
    return ListUserFilterProvidersResponse(
        providers=[
            UserFilterProvider(
                provider=provider,
                display_name=display_names.get(provider, provider),
                in_logs=provider in logged,
                routable=provider in routable,
            )
            for provider in sorted(logged | routable)
        ]
    )


@router.get("/users/cost-history", response_model=BulkUserCostHistoryResponse)
async def admin_get_bulk_user_cost_history(
    user_ids: str = "",  # comma-separated
    days: int = 7,
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> BulkUserCostHistoryResponse:
    """Bulk daily cost history for many users (one round-trip per page).

    Query params:
    - ``user_ids``: comma-separated user IDs (max 200)
    - ``days``: 1..90 inclusive (default 7)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    if days < 1 or days > 90:
        raise HTTPException(422, "days must be between 1 and 90")

    ids = [s.strip() for s in user_ids.split(",") if s.strip()]
    if not ids:
        return BulkUserCostHistoryResponse(days=days, histories={})
    if len(ids) > 200:
        raise HTTPException(422, "Maximum 200 user_ids per request")

    raw = await op_store.get_bulk_user_cost_history(ids, days=days)
    histories = {
        uid: [
            UserCostHistoryPoint(
                day=p["day"],
                cost_usd=Decimal(str(p["cost_usd"])),
                requests=p["requests"],
                **primary_amounts(p),
            )
            for p in points
        ]
        for uid, points in raw.items()
    }
    return BulkUserCostHistoryResponse(days=days, histories=histories)


@router.get("/users/usage-totals", response_model=BulkUserUsageTotalsResponse)
async def admin_get_bulk_user_usage_totals(
    user_ids: str = "",
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> BulkUserUsageTotalsResponse:
    """Fetch lifetime request/token metrics for at most 200 users."""
    if not op_store:
        raise HTTPException(500, "Database not configured")
    ids = [s.strip() for s in user_ids.split(",") if s.strip()]
    if len(ids) > 200:
        raise HTTPException(422, "Maximum 200 user_ids per request")
    if not ids:
        return BulkUserUsageTotalsResponse(totals={})
    return BulkUserUsageTotalsResponse(totals=await op_store.get_bulk_user_usage_totals(ids))


@router.get("/users/turn-averages", response_model=BulkUserTurnAveragesResponse)
async def admin_get_bulk_user_turn_averages(
    user_ids: str = "",  # comma-separated
    admin_id: str = Depends(verify_admin_access),
    log_store=Depends(get_log_store),
) -> BulkUserTurnAveragesResponse:
    """Bulk all-time average turn counts for many users (one round-trip per page).

    Query params:
    - ``user_ids``: comma-separated user IDs (max 200)

    Returns a map of user_id → {avg_turns, avg_user_turns}. Users with no
    chat-style requests are omitted by the store; the frontend renders ``—``.
    """
    if not log_store:
        raise HTTPException(500, "Log store not configured")

    ids = [s.strip() for s in user_ids.split(",") if s.strip()]
    if not ids:
        return BulkUserTurnAveragesResponse(averages={})
    if len(ids) > 200:
        raise HTTPException(422, "Maximum 200 user_ids per request")

    raw = await log_store.get_bulk_user_turn_averages(ids)
    averages = {
        uid: UserTurnAverages(
            avg_turns=vals.get("avg_turns"),
            avg_user_turns=vals.get("avg_user_turns"),
        )
        for uid, vals in raw.items()
    }
    return BulkUserTurnAveragesResponse(averages=averages)


@router.get(
    "/users/ask-question-fractions",
    response_model=BulkUserAskQuestionFractionsResponse,
)
async def admin_get_bulk_user_ask_question_fractions(
    user_ids: str = "",  # comma-separated
    admin_id: str = Depends(verify_admin_access),
    log_store=Depends(get_log_store),
) -> BulkUserAskQuestionFractionsResponse:
    """Bulk ask-question tool fractions for many users (one round-trip).

    For each user, the share of their early-conversation requests (first few
    turns) whose available ``tools`` offer an ask-the-user clarifying tool.
    Cheap and page-bounded, so the admin UI auto-loads it alongside the visible
    page.

    Query params:
    - ``user_ids``: comma-separated user IDs (max 200)

    Returns a map of user_id → {ask_question_fraction, n_requests,
    n_ask_requests}. Users with no early-conversation requests are omitted by
    the store; the frontend renders ``—``.
    """
    if not log_store:
        raise HTTPException(500, "Log store not configured")

    ids = [s.strip() for s in user_ids.split(",") if s.strip()]
    if not ids:
        return BulkUserAskQuestionFractionsResponse(fractions={})
    if len(ids) > 200:
        raise HTTPException(422, "Maximum 200 user_ids per request")

    raw = await log_store.get_bulk_user_ask_question_fractions(ids)
    fractions = {
        uid: UserAskQuestionFraction(
            ask_question_fraction=vals.get("ask_question_fraction"),
            n_requests=vals.get("n_requests", 0),
            n_ask_requests=vals.get("n_ask_requests", 0),
        )
        for uid, vals in raw.items()
    }
    return BulkUserAskQuestionFractionsResponse(fractions=fractions)


def _automation_score_item(rec: dict) -> UserAutomationScore:
    """Map a stored automation-score record to its response schema."""
    return UserAutomationScore(
        user_id=rec["user_id"],
        days=rec["days"],
        score=rec["score"],
        confidence=rec["confidence"],
        band=rec["band"],
        insufficient_data=rec["insufficient_data"],
        n_req=rec["n_req"],
        agent_share=rec["agent_share"],
        signals={name: AutomationSignal(**sig) for name, sig in rec["signals"].items()},
        detail=dict(rec["detail"]),
    )


@router.get("/users/automation-scores", response_model=BulkUserAutomationScoresResponse)
async def admin_get_bulk_user_automation_scores(
    user_ids: str = "",  # comma-separated
    days: int = 30,
    admin_id: str = Depends(verify_admin_access),
    log_store=Depends(get_log_store),
) -> BulkUserAutomationScoresResponse:
    """Bulk human-vs-script automation scores for many users (one round-trip).

    Computing the score per user is comparatively expensive (per-user hour
    histograms, inter-arrival gaps, and user-agent breakdowns), so the admin UI
    triggers this on demand from a button rather than auto-loading it.

    Query params:
    - ``user_ids``: comma-separated user IDs (max 200)
    - ``days``: 1..90 inclusive (default 30)
    """
    if not log_store:
        raise HTTPException(500, "Log store not configured")
    if days < 1 or days > 90:
        raise HTTPException(422, "days must be between 1 and 90")

    ids = [s.strip() for s in user_ids.split(",") if s.strip()]
    if not ids:
        return BulkUserAutomationScoresResponse(days=days, scores={})
    if len(ids) > 200:
        raise HTTPException(422, "Maximum 200 user_ids per request")

    raw = await log_store.get_bulk_user_automation_scores(ids, days=days)
    return BulkUserAutomationScoresResponse(
        days=days,
        scores={uid: _automation_score_item(rec) for uid, rec in raw.items()},
    )


@router.get("/users/duplicate-accounts", response_model=DuplicateAccountScanResponse)
async def admin_scan_duplicate_accounts(
    days: int = duplicate_accounts.DEFAULT_DAYS,
    min_score: int = duplicate_accounts.MERGE_THRESHOLD,
    limit: int = duplicate_accounts.DEFAULT_LIMIT,
    admin_id: str = Depends(verify_admin_access),
    log_store=Depends(get_log_store),
) -> DuplicateAccountScanResponse:
    """Groups of accounts that may belong to one person, with the evidence for each.

    A read-only sweep of the last ``days`` days of registrations, sign-ins and
    requests, plus the console's multi-account browsers and email aliases
    (:mod:`serving.analytics.duplicate_accounts`). It reads the whole window's
    request log, so the admin UI runs it on demand from a button.

    Query params:
    - ``days``: 1..90 inclusive (default 14)
    - ``min_score``: leave out groups scoring below it (default 5, the merge
      threshold; 1..100)
    - ``limit``: list at most this many groups, highest score first (1..500,
      default 100); ``total_groups`` says how many there were
    """
    if not log_store:
        raise HTTPException(500, "Log store not configured")
    if days < 1 or days > duplicate_accounts.MAX_DAYS:
        raise HTTPException(422, f"days must be between 1 and {duplicate_accounts.MAX_DAYS}")
    if min_score < 1 or min_score > 100:
        raise HTTPException(422, "min_score must be between 1 and 100")
    if limit < 1 or limit > duplicate_accounts.MAX_LIMIT:
        raise HTTPException(422, f"limit must be between 1 and {duplicate_accounts.MAX_LIMIT}")

    try:
        report = await log_store.scan_duplicate_accounts(
            days=days, min_score=min_score, limit=limit
        )
    except (TimeoutError, asyncpg.QueryCanceledError) as exc:
        # A statement ran past the pool's timeout: the window holds too many
        # requests to sweep in one go.
        raise HTTPException(504, "The scan did not finish in time. Try a shorter window.") from exc
    return DuplicateAccountScanResponse.model_validate(report)


@router.get("/users/summary", response_model=UsersSummaryResponse)
async def admin_get_users_summary(
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> UsersSummaryResponse:
    """Aggregated summary stats for the 4 dashboard cards."""
    if not op_store:
        raise HTTPException(500, "Database not configured")

    raw = await op_store.get_users_summary()

    def _card(card_raw: dict) -> SummaryCard:
        return SummaryCard(
            count=card_raw["count"],
            top=[
                SummaryUserItem(
                    id=u["id"],
                    email=u.get("email"),
                    login_name=u.get("login_name"),
                    phone=u.get("phone"),
                    user_name=u.get("user_name"),
                    role=u.get("role", "free"),
                    today_cost_usd=Decimal(str(u.get("today_cost_usd", 0))),
                    avg_prior_7d_usd=Decimal(str(u.get("avg_prior_7d_usd", 0))),
                    quota_daily_usd=u.get("quota_daily_usd"),
                    multiplier=u.get("multiplier"),
                    **primary_amounts(u),
                )
                for u in card_raw["top"]
            ],
        )

    return UsersSummaryResponse(
        pending=_card(raw["pending"]),
        top_spenders_today=_card(raw["top_spenders_today"]),
        anomalies=_card(raw["anomalies"]),
        near_quota=_card(raw["near_quota"]),
    )


@router.get("/users/{user_id}/cost-history", response_model=UserCostHistoryResponse)
async def admin_get_user_cost_history(
    user_id: str,
    days: int = 7,
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> UserCostHistoryResponse:
    """Daily cost history for a single user (1..90 days, default 7)."""
    if not op_store:
        raise HTTPException(500, "Database not configured")
    if days < 1 or days > 90:
        raise HTTPException(422, "days must be between 1 and 90")

    raw = await op_store.get_user_cost_history(user_id, days=days)
    return UserCostHistoryResponse(
        user_id=user_id,
        days=days,
        points=[
            UserCostHistoryPoint(
                day=p["day"],
                cost_usd=Decimal(str(p["cost_usd"])),
                requests=p["requests"],
                **primary_amounts(p),
            )
            for p in raw
        ],
    )


#: What a login name derived from a one- or two-character display name is
#: padded with to reach the three-character minimum ("CI" becomes "ci-svc").
_DERIVED_LOGIN_NAME_SUFFIX = "-svc"
#: The longest login name :func:`normalize_login_name` accepts.
_LOGIN_NAME_MAX_LENGTH = 32


def derive_service_login_name(name: str) -> str | None:
    """A valid login name made from display name *name*, or None when it has nothing to use.

    Runs of anything but ASCII letters and digits become one ``-``; the result
    is cut to the 32-character maximum and, below the 3-character minimum,
    padded with :data:`_DERIVED_LOGIN_NAME_SUFFIX`. None for a name with no
    ASCII letter or digit at all (the caller asks for a login name then).
    """
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    slug = slug[:_LOGIN_NAME_MAX_LENGTH].rstrip("-")
    if not slug:
        return None
    if len(slug) < 3:
        slug += _DERIVED_LOGIN_NAME_SUFFIX
    return normalize_login_name(slug)


@router.post("/service-accounts", response_model=CreateServiceAccountResponse, status_code=201)
async def create_service_account(
    request: Request,
    payload: CreateServiceAccountRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> CreateServiceAccountResponse:
    """Create a service account and issue its first API key.

    A service account is a user row with no email and an unknowable random
    password, flagged ``is_service_account``: browser sign-in refuses it and
    it acts only through its API keys. Minting a lasting credential for a
    new account needs the signed-in administrator to confirm it
    (:func:`confirm_administrator`: a ``password``, an authenticator code or a
    fresh single sign-on; 400 when missing or wrong, 403 for the admin token,
    as for key creation).

    ``login_name`` is checked like every login name (422); without one it is
    derived from ``name``. 409 when another account holds it, including one
    created concurrently. The account and its key are written together or
    not at all.

    Returns the plaintext API key ONLY ONCE. Save it immediately.

    Requires: Admin authentication (JWT)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    # Settled before the administrator is asked to confirm, so a bad or taken
    # name does not spend a password attempt or a single sign-on confirmation.
    # The schema has already checked a given login name (normalize_login_name).
    login_name = payload.login_name or derive_service_login_name(payload.name)
    if login_name is None:
        raise HTTPException(
            422,
            f"The name '{payload.name.strip()}' has no letters or digits to make a login name "
            "from; enter a login name (3-32 letters, digits, '.', '_' or '-').",
        )
    if await op_store.get_user_by_login_name(login_name):
        raise HTTPException(409, f"Login name '{login_name}' is already in use")

    await confirm_administrator(
        request,
        op_store,
        payload.password,
        action=f"Creating service account {payload.name}",
    )

    user_id = generate_ulid()
    # Nobody knows this password: it exists only so the row satisfies the
    # same shape as a person's, and sign-in refuses service accounts anyway.
    password_hash = await password_utils.hash_password_async(secrets.token_urlsafe(32))
    plaintext_key = generate_api_key()
    # The account, its role, its Default project and its key in one
    # transaction: a failure leaves nothing to block a retry, and of two
    # concurrent creates of one name the unique index lets one through.
    try:
        await op_store.create_service_account(
            user_id=user_id,
            login_name=login_name,
            password_hash=password_hash,
            user_name=payload.name.strip(),
            role=payload.role,
            key_hash=hash_api_key(plaintext_key),
            key_prefix=plaintext_key[:12],
            quota_daily_cost_usd=payload.quota_daily_cost_usd,
            quota_monthly_cost_usd=payload.quota_monthly_cost_usd,
            expires_at=payload.expires_at,
            notes=payload.notes,
            **native_quota_updates(payload),
        )
    except LoginNameTakenError as exc:
        raise HTTPException(409, f"Login name '{login_name}' is already in use") from exc

    await log_admin_action(
        op_store,
        action="create_service_account",
        details={"login_name": login_name, "role": payload.role, "key_prefix": plaintext_key[:12]},
        actor=actor,
        target=AuditTarget.user(user_id),
    )
    return CreateServiceAccountResponse(
        user_id=user_id,
        login_name=login_name,
        name=payload.name.strip(),
        role=payload.role,
        api_key=plaintext_key,
        key_prefix=plaintext_key[:12],
    )


@router.post("/users/{user_id}/approve", response_model=ApproveUserResponse)
async def approve_user(
    request: Request,
    user_id: str,
    background_tasks: BackgroundTasks,
    payload: ApproveUserRequest | None = None,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> ApproveUserResponse:
    """Approve a pending user registration.

    Changes user status from pending_approval to active and notifies the user.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    user_row = await op_store.get_user_by_id(user_id)

    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")

    if user_row["status"] != "pending_approval":
        raise HTTPException(
            409,
            f"User is not pending approval (current status: {user_row['status']})",
        )

    note = payload.note if payload else None

    try:
        await op_store.approve_user(
            user_id, admin_id=admin_id, note=note, expected_status=user_row["status"]
        )
    except HardDeleteStateChanged:
        raise HTTPException(
            409,
            "Account state changed before approval. Refresh and retry "
            "if the account is still pending approval.",
        ) from None

    await log_admin_action(
        op_store,
        action="approve_user",
        details={"email": user_row["email"], "note": note},
        actor=actor,
        target=AuditTarget.user(user_id),
    )

    from serving.utils.email import is_email_enabled, send_approval_email

    if is_email_enabled() and user_row["email"]:
        # The send is blocking I/O (SMTP, or a provider's HTTP API), so it runs
        # in the threadpool once the response is out, as the other account
        # notices do, rather than holding up the event loop for its duration.
        background_tasks.add_task(send_approval_email, user_row["email"])

    return ApproveUserResponse(
        user_id=user_id,
        email=user_row["email"],
        phone=user_row.get("phone"),
        status="active",
        message=f"User {_user_label(user_row)} has been approved.",
    )


@router.post("/users/batch-approve", response_model=BatchApproveUsersResponse)
async def batch_approve_users(
    payload: BatchApproveUsersRequest,
    background_tasks: BackgroundTasks,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> BatchApproveUsersResponse:
    """Approve several pending user registrations at once.

    One guarded update activates every listed user still in
    ``pending_approval``. Each one approved gets its own ``approve_user``
    audit entry and approval email, as a single approval does. A listed user
    that does not exist or is no longer pending is left unchanged and
    reported under ``skipped``, so a selection made before another admin
    acted never overrides that decision. Up to ``BATCH_APPROVE_MAX_USERS``
    IDs per request; a repeated ID counts once.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    user_ids = payload.user_ids
    note = payload.note
    approved_rows = {
        row["id"]: row
        for row in await op_store.approve_users(user_ids, admin_id=admin_id, note=note)
    }

    approved: list[BatchApprovedUser] = []
    skipped: list[BatchApproveSkippedUser] = []
    for user_id in user_ids:
        row = approved_rows.get(user_id)
        if row is not None:
            approved.append(
                BatchApprovedUser(user_id=user_id, email=row["email"], phone=row.get("phone"))
            )
            continue
        current = await op_store.get_user_by_id(user_id)
        skipped.append(
            BatchApproveSkippedUser(
                user_id=user_id,
                reason="not_pending" if current else "not_found",
                status=current["status"] if current else None,
            )
        )

    for user in approved:
        await log_admin_action(
            op_store,
            action="approve_user",
            details={"email": user.email, "note": note, "batch_size": len(approved)},
            actor=actor,
            target=AuditTarget.user(user.user_id),
        )

    from serving.utils.email import is_email_enabled, send_approval_email

    if is_email_enabled():
        for user in approved:
            if user.email:
                # Off the event loop, as in approve_user above.
                background_tasks.add_task(send_approval_email, user.email)

    count = len(approved)
    message = f"Approved {count} user{'' if count == 1 else 's'}."
    if skipped:
        message += f" {len(skipped)} not approved: no longer pending or not found."
    return BatchApproveUsersResponse(approved=approved, skipped=skipped, message=message)


@router.post("/users/{user_id}/reject", response_model=RejectUserResponse)
async def reject_user(
    request: Request,
    user_id: str,
    payload: RejectUserRequest,
    background_tasks: BackgroundTasks,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> RejectUserResponse:
    """Reject a pending user registration.

    Changes user status from pending_approval to rejected and notifies the user
    with the provided reason.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    user_row = await op_store.get_user_by_id(user_id)

    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")

    if user_row["status"] != "pending_approval":
        raise HTTPException(
            409,
            f"User is not pending approval (current status: {user_row['status']})",
        )

    try:
        await op_store.reject_user(
            user_id, admin_id=admin_id, reason=payload.reason, expected_status=user_row["status"]
        )
    except HardDeleteStateChanged:
        raise HTTPException(
            409,
            "Account state changed before rejection. Refresh and retry "
            "if the account is still pending approval.",
        ) from None

    await log_admin_action(
        op_store,
        action="reject_user",
        details={"email": user_row["email"], "reason": payload.reason},
        actor=actor,
        target=AuditTarget.user(user_id),
    )

    from serving.utils.email import is_email_enabled, send_rejection_email

    if is_email_enabled() and user_row["email"]:
        # Off the event loop, as in approve_user above.
        background_tasks.add_task(send_rejection_email, user_row["email"], payload.reason)

    return RejectUserResponse(
        user_id=user_id,
        email=user_row["email"],
        phone=user_row.get("phone"),
        status="rejected",
        message=f"User {_user_label(user_row)} has been rejected.",
    )


@router.get("/users/{user_id}/automation-score", response_model=UserAutomationScore)
async def admin_get_user_automation_score(
    user_id: str,
    days: int = 30,
    admin_id: str = Depends(verify_admin_access),
    log_store=Depends(get_log_store),
) -> UserAutomationScore:
    """Human-vs-script automation score for a single user (1..90 days, default 30).

    HIGH (→1) means the user's traffic looks script/batch/cron-driven, LOW (→0)
    interactive-human. A user with no requests in the window returns a neutral,
    ``insufficient_data`` score rather than a 404.
    """
    if not log_store:
        raise HTTPException(500, "Log store not configured")
    if days < 1 or days > 90:
        raise HTTPException(422, "days must be between 1 and 90")

    rec = await log_store.get_user_automation_score(user_id, days=days)
    if rec is None:
        # No traffic in the window — report a neutral, low-confidence verdict so
        # the dashboard renders "insufficient data" instead of erroring.
        return UserAutomationScore(
            user_id=user_id,
            days=days,
            score=0.5,
            confidence=0.0,
            band="mixed_or_uncertain",
            insufficient_data=True,
            n_req=0,
            agent_share=0.0,
            signals={},
            detail={},
        )
    return _automation_score_item(rec)


@router.get("/users/{user_id}/detail", response_model=UserDetailResponse)
async def get_user_detail(
    user_id: str,
    include_activity_stats: bool = Query(
        False,
        description=(
            "Compute all-time activity stats (avg turns, avg user turns, "
            "ask-question share). These require full-history scans of the "
            "user's logs, so they are skipped by default to keep the detail "
            "panel fast; the admin UI requests them on demand behind a button."
        ),
    ),
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
) -> UserDetailResponse:
    """Get detailed user info including usage analytics.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)

    The all-time activity stats are gated behind ``include_activity_stats`` (see
    that parameter); by default ``avg_turns``, ``avg_user_turns`` and
    ``ask_question_fraction`` are ``None``.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")

    key_row = await op_store.get_active_key_by_account(user_id)
    has_key = key_row is not None

    native_detail = {}
    usage_today_usd = 0.0
    usage_today_req = 0
    usage_month_usd = 0.0
    usage_month_req = 0
    models_used: list[str] = []
    last_request_at = None
    avg_turns: float | None = None
    avg_user_turns: float | None = None
    ask_question_fraction: float | None = None

    # Usage detail is keyed by user_id in api_logs, so historical stats survive
    # key revocation (suspended / soft-deleted users). Read it whenever the log
    # store exists. Cost/usage fields stay gated on an active key to preserve
    # existing detail-panel behavior; the turn averages are always surfaced so
    # they stay consistent with the bulk list endpoint.
    if log_store:
        detail = await log_store.get_user_detail_usage(
            user_id, include_activity_stats=include_activity_stats
        )
        avg_turns = detail.get("avg_turns")
        avg_user_turns = detail.get("avg_user_turns")
        ask_question_fraction = detail.get("ask_question_fraction")
        if has_key:
            native_detail.update(primary_amounts(detail))
            usage_today_usd = detail.get("usage_today_usd", 0.0)
            usage_today_req = detail.get("usage_today_requests", 0)
            usage_month_usd = detail.get("usage_month_usd", 0.0)
            usage_month_req = detail.get("usage_month_requests", 0)
            models_used = detail.get("models_used", [])
            last_request_at = detail.get("last_request_at")

    if key_row:
        for field in ("daily", "monthly"):
            value = key_row.get(f"quota_{field}_cost_amount")
            if value is not None:
                native_detail[f"quota_{field}"] = value

    tag_memberships, tag_limits = tag_memberships_payload(
        await op_store.get_user_tag_memberships(user_id)
    )

    return UserDetailResponse(
        id=user_row["id"],
        email=user_row["email"],
        login_name=user_row.get("login_name"),
        phone=user_row.get("phone"),
        phone_verified=user_row.get("phone_verified", False),
        user_name=user_row["user_name"],
        role=user_row["role"] or "free",
        status=user_row["status"],
        email_verified=user_row["email_verified"],
        created_at=user_row["created_at"],
        last_login_at=user_row.get("last_login_at"),
        two_factor_enabled=has_authenticator(await op_store.get_two_factor(user_id)),
        has_key=has_key,
        key_prefix=key_row["key_prefix"] if key_row else None,
        # ``is not None``: a quota of 0 is a limit, not an unset one.
        quota_daily_usd=float(key_row["quota_daily_cost_usd"])
        if key_row and key_row.get("quota_daily_cost_usd") is not None
        else None,
        quota_monthly_usd=float(key_row["quota_monthly_cost_usd"])
        if key_row and key_row.get("quota_monthly_cost_usd") is not None
        else None,
        usage_today_usd=usage_today_usd,
        usage_today_requests=usage_today_req,
        usage_month_usd=usage_month_usd,
        usage_month_requests=usage_month_req,
        models_used=models_used,
        disabled_models=get_disabled_models_from_preferences(user_row.get("preferences")),
        last_request_at=last_request_at,
        max_concurrent_requests=user_row.get("max_concurrent_requests"),
        admin_note=user_row.get("admin_note"),
        suspension_message=user_row.get("suspension_message"),
        sso_identities=await sso_accounts.identity_summaries(op_store, user_id),
        organization=_membership_ref(await organizations.membership_of(op_store, user_id)),
        tag_memberships=tag_memberships,
        tag_limits=tag_limits,
        avg_turns=avg_turns,
        avg_user_turns=avg_user_turns,
        ask_question_fraction=ask_question_fraction,
        **native_detail,
    )


@router.post(
    "/users/{user_id}/sso-identities/{identity_id}/unlink",
    response_model=UnlinkSsoIdentityResponse,
)
async def unlink_user_sso_identity(
    request: Request,
    user_id: str,
    identity_id: str,
    payload: UnlinkSsoIdentityRequest | None = None,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> UnlinkSsoIdentityResponse:
    """Remove a single sign-on identity from a user's account.

    For an identity linked to the wrong account, or one that blocks the
    account from linking its replacement. Only the link goes: the account's
    sessions and API keys are untouched, so this is not how access is cut
    off (suspend the account for that). An account left with no password
    has no way in until it resets its password or links again.

    Asks the administrator to confirm (a recent code, or the password of an
    account without an authenticator), like the other changes to how an
    account signs in. There is no endpoint that links an identity for a user:
    a link is only ever made by the account's owner signing in at the provider.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")
    held = {row["id"]: row for row in await op_store.list_user_identities(user_id)}
    identity = held.get(identity_id)
    if identity is None:
        raise HTTPException(404, "No such single sign-on on this account")

    await confirm_administrator(
        request,
        op_store,
        payload.password if payload else None,
        action=f"Unlinking single sign-on from {_user_label(user_row)}",
    )
    outcome = await op_store.unlink_user_identity(
        identity_id=identity_id, user_id=user_id, keep_last_sign_in=False
    )
    if outcome != sso_store.UNLINKED:
        # Removed by another request since the lookup above: this one did
        # nothing, so it records nothing and does not say it did.
        raise HTTPException(404, "No such single sign-on on this account")
    await log_admin_action(
        op_store,
        action="unlink_sso_identity",
        details={
            "email": identity.get("email"),
            "sso_provider": identity["provider_id"],
            "issuer": identity["issuer"],
        },
        actor=actor,
        target=AuditTarget.user(user_id),
    )
    return UnlinkSsoIdentityResponse(
        user_id=user_id,
        message=f"Single sign-on unlinked from {_user_label(user_row)}.",
    )


@router.patch("/users/{user_id}", response_model=UpdateUserResponse)
async def update_user(
    request: Request,
    user_id: str,
    payload: UpdateUserRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    router_exec=Depends(get_router),
) -> UpdateUserResponse:
    """Update user account status or API key settings (quota).

    Raising an account's role needs the signed-in administrator's ``password``
    (400 when it is missing or wrong, 403 for the admin token): a role grants
    what no session should hand out on its own, and an administrator role is
    administrator access that outlives the session that granted it.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    # The password confirms this request; it is no field of the account.
    payload_dict = payload.model_dump(exclude_unset=True, exclude={"password"})
    if not payload_dict:
        raise HTTPException(422, "No fields to update")

    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")

    updated: list[str] = []
    current_status = user_row["status"]

    # --- Validate all fields first, then write atomically ---

    # Validate role. Compare account ids: the admin identity string is an
    # email, a login name or (for ADMIN_TOKEN) an IP, none of which is a
    # reliable key for "this is my own account".
    new_role: str | None = None
    if "role" in payload_dict:
        new_role = payload_dict["role"]
        if user_id == get_admin_user_id(request) and new_role != "admin":
            raise HTTPException(409, "Cannot demote your own admin role.")

    # Validate status transition
    new_status: str | None = None
    if "status" in payload_dict:
        new_status = payload_dict["status"]
        valid_transitions = {
            ("active", "suspended"),
            ("suspended", "active"),
        }
        if (current_status, new_status) not in valid_transitions:
            raise HTTPException(
                409,
                f"Cannot transition from '{current_status}' to '{new_status}'. "
                f"Use the approve/reject endpoints for pending users.",
            )
        # The lockout the role check above prevents: a suspended account loses
        # its sessions and its admin access, and only an admin can resume it.
        if new_status == "suspended" and user_id == get_admin_user_id(request):
            raise HTTPException(409, "Cannot suspend your own account.")

    # Validate key-level fields: the quota is written to the active key, so
    # with no key -- or with the suspension below revoking it -- nothing of
    # this request may be written either.
    key_fields = {
        k: v
        for k, v in payload_dict.items()
        if k in ("quota_daily_cost_usd", "quota_monthly_cost_usd")
    }
    # Native quota writes travel alongside their USD compatibility columns; the
    # database trigger keeps the pair consistent and stores both.
    key_fields.update(native_quota_updates(payload))
    if key_fields:
        if new_status == "suspended":
            raise HTTPException(
                409, "Suspending a user revokes their API key; change its quota separately"
            )
        if not await op_store.get_active_key_by_account(user_id):
            raise HTTPException(409, "User has no active API key to update")

    # Last of the checks, so a request refused for another reason spends no
    # sign-in attempt. A higher role reaches more models, reserved provider
    # keys and, as admin, everything: an account whose password a caller knows,
    # raised by a stolen session or the admin token, would otherwise keep it.
    current_role = user_row.get("role") or "free"
    # Administrator access here needs a second factor, so an account is given
    # the role only once it has one: otherwise the role would be waiting for
    # whoever signs in to that account and adds a device first.
    if (
        new_role == "admin"
        and current_role != "admin"
        and admin_two_factor_required()
        and not has_authenticator(await op_store.get_two_factor(user_id))
    ):
        raise HTTPException(
            409,
            f"{_user_label(user_row)} has not set up two-factor authentication, which "
            "administrators need here. Ask them to add an authenticator app first, on the "
            "console page /dashboard/settings#two-factor.",
        )
    if new_role is not None and ROLE_RANK.get(new_role, 0) > ROLE_RANK.get(current_role, 0):
        await confirm_administrator(
            request,
            op_store,
            payload.password,
            action=f"Giving {_user_label(user_row)} the {new_role} role",
        )

    # Collect all users-table fields for a single round-trip
    user_table_updates: dict[str, object] = {}
    if new_role is not None:
        user_table_updates["role"] = new_role
        updated.append("role")
    if new_status is not None:
        user_table_updates["status"] = new_status
        updated.append("status")
    if "max_concurrent_requests" in payload_dict:
        user_table_updates["max_concurrent_requests"] = payload_dict["max_concurrent_requests"]
        updated.append("max_concurrent_requests")
    if "admin_note" in payload_dict:
        note = payload_dict["admin_note"]
        # Normalize blank/whitespace-only notes to NULL so "clear the note"
        # works regardless of whether the client sends "" or null.
        if isinstance(note, str):
            note = note.strip() or None
        user_table_updates["admin_note"] = note
        payload_dict["admin_note"] = note
        updated.append("admin_note")
    if "suspension_message" in payload_dict:
        msg = payload_dict["suspension_message"]
        # Normalize blank/whitespace-only messages to NULL so "clear the
        # message" works whether the client sends "" or null.
        if isinstance(msg, str):
            msg = msg.strip() or None
        user_table_updates["suspension_message"] = msg
        payload_dict["suspension_message"] = msg
        updated.append("suspension_message")
    if new_status == "suspended":
        # The status, the key and every signed-in session go together, as a
        # soft delete does: each gate also checks the account's status, but a
        # suspension should not depend on every one of them remembering to.
        # One transaction, because a suspension that committed its status alone
        # could not be retried (suspended -> suspended is refused) and its
        # sessions would come back on resume. Resuming does not restore them.
        # ``expected_status`` makes the write a compare-and-swap on the status
        # read above: a concurrent delete/resume/claim that moved the account
        # fails closed with 409 instead of resurrecting it.
        fields = {k: v for k, v in user_table_updates.items() if k != "status"}
        try:
            await op_store.suspend_user(user_id, expected_status=current_status, **fields)
        except HardDeleteStateChanged:
            raise HTTPException(
                409,
                "Account state changed before the update. Refresh and retry.",
            ) from None
    elif user_table_updates:
        try:
            if new_status is not None:
                await op_store.update_user_fields(
                    user_id, expected_status=current_status, **user_table_updates
                )
            else:
                await op_store.update_user_fields(user_id, **user_table_updates)
        except HardDeleteStateChanged:
            raise HTTPException(
                409,
                "Account state changed before the update. Refresh and retry.",
            ) from None
        if new_status == "active" or user_table_updates.get("suspension_message"):
            # Made active here, by the platform: if an organization had
            # removed this member, that removal is over, and the account's
            # next suspension is not the organization's to undo. The same when
            # the platform writes why the account is suspended: an account
            # cannot be suspended twice, so this is how the platform takes a
            # removal over, and the organization's restore would otherwise
            # make the account active and erase the reason.
            await organizations.forget_removal(op_store, user_id)

    # Update key-level fields. ``key_fields`` (with the native amounts added by
    # ``native_quota_updates`` above) was validated before any write, so a
    # suspended account or a user without an active key is refused here.
    if key_fields:
        await op_store.update_key(user_id, **key_fields)
        updated.extend(key_fields)

    if "disabled_models" in payload_dict:
        # Embedding models are gated by the same denylist (the embeddings
        # surface reads it through model_access_denial) and listed by the
        # model visibility catalog the admin UI picks from, so their
        # canonical ids are as known as the chat routes'.
        known_model_ids = {
            adapter.config.id
            for routes in (router_exec.routes, getattr(router_exec, "embedding_routes", {}))
            for route in routes.values()
            for adapter, _weight in route.adapters
            if getattr(adapter, "config", None) is not None
        }
        normalized_disabled_models = normalize_disabled_models(payload_dict["disabled_models"])
        disabled_models = [
            model_id for model_id in normalized_disabled_models if model_id in known_model_ids
        ]
        # One key, written in the database: the user's own preferences (their
        # language, their prober layout) may change while this request runs.
        await op_store.set_user_preference(user_id, DISABLED_MODELS_PREFERENCE_KEY, disabled_models)
        payload_dict["disabled_models"] = disabled_models
        updated.append("disabled_models")

    audit_details: dict[str, object] = {"updated_fields": updated, "values": payload_dict}
    if new_role is not None:
        # The role before this write, so a reader can tell a grant from a save
        # that sent the role it already had (the admin-activity alerts do).
        audit_details["previous_role"] = current_role
    await log_admin_action(
        op_store,
        action="update_user",
        details=_serialize_for_audit(audit_details),
        actor=actor,
        target=AuditTarget.user(user_id),
    )

    return UpdateUserResponse(
        user_id=user_id,
        updated_fields=updated,
        message=f"Updated {', '.join(updated)} for user {user_id}.",
    )


@router.post("/users/{user_id}/two-factor/reset", response_model=ResetUserTwoFactorResponse)
async def reset_user_two_factor(
    request: Request,
    user_id: str,
    payload: ResetUserTwoFactorRequest | None = None,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> ResetUserTwoFactorResponse:
    """Remove another account's authenticator and recovery codes, for an owner who lost both.

    The account signs in with its password and adds a device again; until
    then, where the deployment requires a second factor of administrators, an
    administrator account has no administrator access. Taking away somebody's
    second factor is how an attacker would get past it, so this asks the
    administrator doing it to confirm (a recent code, or the password of an
    account without an authenticator) and is refused for the admin token.

    Your own authenticator is changed from Settings, with a code from it: 409
    here.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    if user_id == get_admin_user_id(request):
        raise HTTPException(
            409, "Change your own authenticator from Settings, with a code from it."
        )
    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")

    await confirm_administrator(
        request,
        op_store,
        payload.password if payload else None,
        action=f"Removing the authenticator of {_user_label(user_row)}",
    )
    removed = await op_store.delete_two_factor(user_id)
    await log_admin_action(
        op_store,
        action="two_factor.reset",
        details={"removed": removed},
        actor=actor,
        target=AuditTarget.user(user_id),
    )
    return ResetUserTwoFactorResponse(user_id=user_id, removed=removed)


@router.get("/audit-log/actions", response_model=ListAuditActionsResponse)
async def list_audit_actions(
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListAuditActionsResponse:
    """List every distinct action recorded in the audit log, for the action filter.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    return ListAuditActionsResponse(actions=await op_store.list_audit_actions())


@router.get("/audit-log", response_model=ListAuditLogResponse)
async def list_audit_log(
    action: str | None = None,
    target_user_id: str | None = None,
    organization_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListAuditLogResponse:
    """List admin audit log entries with optional filtering.

    Each entry carries its actor (``actor_type`` / ``actor_id``), the
    trusted ``source_ip`` and its typed target (``target_type`` /
    ``target_id``), all null for a row written before they were recorded;
    ``admin_ip`` and ``target_user_id`` are returned as stored.

    Query Parameters:
    - action: Filter by action type (e.g. approve_user, reject_user)
    - target_user_id: Filter by affected user (matches ``target_user_id``)
    - organization_id: Only the rows that belong to this organization
    - limit: Max results (default: 50)
    - offset: Pagination offset

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    scope = {"organization_id": organization_id} if organization_id else {}
    total, rows = await op_store.list_audit_log(
        action=action, target_user_id=target_user_id, limit=limit, offset=offset, **scope
    )

    entries = []
    for row in rows:
        details = row["details"]
        # asyncpg may return JSONB as a string — parse if needed
        if isinstance(details, str):
            try:
                details = _json.loads(details)
            except (ValueError, TypeError):
                details = {"raw": details}
        entries.append(
            AuditLogEntry(
                id=row["id"],
                timestamp=row["timestamp"],
                admin_ip=row["admin_ip"],
                action=row["action"],
                target_user_id=row["target_user_id"],
                details=details,
                success=row["success"],
                actor_type=row.get("actor_type"),
                actor_id=row.get("actor_id"),
                source_ip=row.get("source_ip"),
                target_type=row.get("target_type"),
                target_id=row.get("target_id"),
                organization_id=row.get("organization_id"),
            )
        )

    return ListAuditLogResponse(total=total, entries=entries)


@router.post("/users/{user_id}/delete", response_model=DeleteUserResponse)
async def delete_user(
    request: Request,
    user_id: str,
    payload: DeleteUserRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> DeleteUserResponse:
    """Soft-delete a user account.

    Sets user status to 'deleted', revokes all API keys, purges sessions and
    tokens. Preserves api_logs and admin_audit_log for compliance.

    Only active or suspended users can be deleted.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    user_row = await op_store.get_user_by_id(user_id)

    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")

    if user_id == get_admin_user_id(request):
        # As with demoting or suspending oneself: it signs the admin out for
        # good, and nothing but another admin could undo it.
        raise HTTPException(409, "Cannot delete your own account.")

    if user_row["status"] not in ("active", "suspended"):
        raise HTTPException(
            409,
            f"Cannot delete user with status '{user_row['status']}'. "
            "Only active or suspended users can be deleted.",
        )

    # Atomic: sets status='deleted', revokes keys, purges sessions/tokens,
    # and inserts audit log — all in a single transaction.
    await op_store.delete_user(
        user_id,
        admin_id=admin_id,
        reason=payload.reason,
        email=user_row["email"],
        actor=actor,
    )

    return DeleteUserResponse(
        user_id=user_id,
        email=user_row["email"],
        phone=user_row.get("phone"),
        status="deleted",
        message=f"User {_user_label(user_row)} has been deleted.",
    )


@router.post("/users/{user_id}/resume", response_model=ResumeUserResponse)
async def resume_user(
    user_id: str,
    payload: ResumeUserRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
) -> ResumeUserResponse:
    """Resume a soft-deleted user — flip status='deleted' → 'active'.

    API keys remain ``revoked`` — the user must re-create one through the
    normal flow.  Only soft-deleted users may be resumed.

    Erasure fence (issue #1421): a hard-deleted account has a permanent
    erasure fence in the LogStore. Resuming such an account is refused
    because the hard-delete already purged its logs and the fence prevents
    new identifying rows from being created — reactivating it would produce
    an active account whose logs silently disappear.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")

    if user_row["status"] != "deleted":
        raise HTTPException(
            409,
            f"Cannot resume user with status '{user_row['status']}'. "
            "Only soft-deleted users can be resumed.",
        )

    if payload.recover_stale_claim and log_store is None:
        raise HTTPException(
            503,
            "Stale-claim recovery is unavailable until a LogStore can verify the erasure fence.",
        )

    if log_store is not None and await log_store.account_has_erasure_fence(user_id):
        raise HTTPException(
            409,
            "This account has been permanently hard-deleted and cannot "
            "be resumed. Create a new account instead.",
        )

    try:
        await op_store.resume_user(
            user_id,
            admin_id=admin_id,
            reason=payload.reason,
            email=user_row["email"],
            recover_stale_claim=payload.recover_stale_claim,
            actor=actor,
        )
    except HardDeleteRecoveryAvailable:
        # The claim's lease outlived the grace period, so an operator may take
        # it over — but only by confirming that the worker holding it is gone.
        # No fence exists (checked above), so the account was never erased.
        raise _hard_delete_conflict(
            code="hard_delete_resume_recovery_available",
            recovery_available=True,
            message=(
                "The hard-delete claim is stale and no erasure fence exists. Confirm "
                "that all prior deletion workers are stopped before restoring this "
                "account."
            ),
        ) from None
    except HardDeleteStateChanged:
        raise HTTPException(
            409,
            "This account has a hard-delete in progress and cannot be "
            "resumed. Retry after the hard-delete completes or fails.",
        ) from None

    return ResumeUserResponse(
        user_id=user_id,
        email=user_row["email"],
        phone=user_row.get("phone"),
        status="active",
        message=f"User {_user_label(user_row)} has been resumed.",
    )


@router.post("/users/{user_id}/hard-delete", response_model=HardDeleteUserResponse)
async def hard_delete_user(
    user_id: str,
    payload: HardDeleteUserRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
    response_store=Depends(get_response_store),
    batch_store=Depends(get_batch_store_for_purge),
) -> HardDeleteUserResponse:
    """Permanently delete a user and all linked rows.

    Two-step gate: only allowed when the user is already soft-deleted
    (status='deleted').  Wipes the user row, all api_keys, sessions/tokens,
    user_daily_cost, prior admin_audit_log entries, (via the LogStore)
    api_logs and email_broadcast_recipients, and the user's stored Responses
    API rows and batches.  A fresh ``hard_delete_user`` audit row is recorded.

    The operational store and log store acquire connections from the pool
    independently (and may be configured against different databases/engines),
    so a true single-transaction guarantee across both is not possible.  We
    purge LogStore-owned rows FIRST, then run the operational-store wipe.

    Erasure fence (issue #1421): ``hard_delete_user_data`` establishes a
    durable tombstone in ``erasure_fence`` *before* the api_logs DELETE,
    so once the endpoint returns, no already-running, queued, delayed, or
    subsequently scheduled log write may create an ``api_logs`` row
    identifying the deleted account. The fence is a non-reversible HMAC
    digest of the user_id, so it does not reintroduce the identity being
    erased.

    Failure modes:
    - LogStore wipe fails: operational state and audit log are untouched;
      the pre-fence claim is released when this request still owns it, the
      user remains soft-deleted (``status='deleted'``), and the admin can
      retry the hard-delete. The fence is NOT established (the whole
      LogStore transaction is rolled back), so a retry can re-attempt both
      the fence and the purge. A retry takes ownership with a fresh token,
      so an older in-flight attempt cannot release or complete the newer
      claim.
    - LogStore wipe succeeds but op_store wipe fails: log rows are gone and
      the fence is established, but the user row + prior audit entries
      remain — the user is still soft-deleted, so the admin can retry
      hard-delete (which will re-attempt and succeed since the user is still
      in ``status='deleted'``). The fence is already established, so the
      retry's ``INSERT ... ON CONFLICT DO NOTHING`` is a no-op.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    if not get_settings().erasure_fence_protocol_ready:
        raise HTTPException(
            503,
            "Hard delete is unavailable until every api_logs writer has been "
            "upgraded to the erasure-fence protocol and rollout readiness is enabled.",
        )

    if not payload.confirm:
        raise HTTPException(400, "confirm=True is required to hard-delete a user")

    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")

    if user_row["status"] != "deleted":
        raise HTTPException(
            409,
            "Hard delete only allowed on soft-deleted users. Soft delete first.",
        )

    email = user_row["email"]
    label = _user_label(user_row)

    claim: HardDeleteClaim | None = None
    try:
        claim = await op_store.begin_hard_delete_user(user_id)
    except HardDeleteStateChanged as claim_error:
        # A pending claim belongs to the worker that made it. It may be taken
        # over only when its lease outlived the recovery grace period, and only
        # through an explicit path: the operator's stale-claim confirmation for
        # a pre-fence claim, or a durable erasure fence that makes an abandoned
        # post-fence deletion safely retryable.
        fence_exists = log_store is not None and await log_store.account_has_erasure_fence(user_id)
        if not fence_exists and payload.recover_stale_claim:
            if log_store is None:
                raise HTTPException(
                    503,
                    "Stale-claim recovery is unavailable until a LogStore can "
                    "verify the erasure fence.",
                ) from None
            try:
                claim = await op_store.begin_hard_delete_user(
                    user_id,
                    recovery_mode=HardDeleteRecoveryMode.PRE_FENCE_OPERATOR,
                )
            except HardDeleteStateChanged:
                raise _hard_delete_conflict(
                    code="hard_delete_recovery_not_ready",
                    recovery_available=False,
                    message=(
                        "The claim is active or has not reached the one-hour recovery grace period."
                    ),
                ) from None
        elif not fence_exists:
            recovery_available = isinstance(claim_error, HardDeleteRecoveryAvailable)
            raise _hard_delete_conflict(
                code=(
                    "hard_delete_pre_fence_recovery_available"
                    if recovery_available
                    else "hard_delete_recovery_not_ready"
                ),
                recovery_available=recovery_available,
                message=(
                    "The previous pre-fence claim passed its recovery grace period. "
                    "Confirm recovery to take over and continue the permanent deletion."
                    if recovery_available
                    else "A pre-fence hard-delete claim is still active or has not reached "
                    "its one-hour recovery grace period."
                ),
            ) from None
        else:
            try:
                claim = await op_store.begin_hard_delete_user(
                    user_id,
                    recovery_mode=HardDeleteRecoveryMode.POST_FENCE,
                )
            except HardDeleteStateChanged:
                raise _hard_delete_conflict(
                    code="hard_delete_recovery_not_ready",
                    recovery_available=False,
                    message=(
                        "An active claim or recovery grace period must expire before the "
                        "fenced deletion can continue."
                    ),
                ) from None

    assert claim is not None
    claim_token = claim.token

    # Purge LogStore-owned rows FIRST (api_logs + email_broadcast_recipients).
    # Lives in a separate transaction from the operational store. Running
    # this first means if it fails, the user row + audit are untouched and
    # the admin can retry.
    #
    # Erasure fence (issue #1421): hard_delete_user_data revalidates that
    # the account is still soft-deleted *under the exclusive advisory lock*.
    # If a concurrent resume won first and reactivated the user, it raises
    # HardDeleteStateChanged. We catch that here and abort the entire
    # hard-delete workflow — none of response_store, batch_store or op_store
    # is touched.
    fence_established = False
    try:
        # Renew immediately before every destructive store stage. The token is
        # a fencing generation: a worker whose claim was recovered after its
        # lease expired must learn that here, before it touches the next store,
        # rather than at the final purge.
        if log_store is not None:
            # A renewal commits before the LogStore opens its transaction, so
            # a worker stalled between the two had no lock. When both stores
            # share one pool, guard the stage on a single connection that holds
            # the claim's row lock and the fence lock throughout: a takeover
            # cannot slip in, and a resume's fence check cannot slip through.
            op_pool = getattr(op_store, "pool", None)
            fence_secret = getattr(log_store, "fence_secret", None)
            guard = (
                op_store.hard_delete_claim_guard(user_id, claim_token, fence_secret=fence_secret)
                if op_pool is not None
                and fence_secret
                and getattr(log_store, "pool", None) is op_pool
                else None
            )
            if guard is not None:
                # No heartbeat here: the held row lock already makes a renewal
                # impossible and a separate one would wait on our own lock.
                async with guard as guarded_pool:
                    await log_store.hard_delete_user_data(user_id, pool=guarded_pool)
            else:
                # Different databases: keep the independent-transaction path,
                # whose fence and heartbeat are the best available fence.
                await op_store.renew_hard_delete_user_claim(user_id, claim_token)
                await _run_hard_delete_stage_with_heartbeat(
                    log_store.hard_delete_user_data(user_id),
                    op_store=op_store,
                    user_id=user_id,
                    claim_token=claim_token,
                )
            fence_established = True

        # Purge stored Responses API rows (openai_responses). After the fence,
        # and the cost counters (op_store, below) after it too: a stream still
        # running saves its turn and records its cost when it ends. Those
        # writes check the tombstone under its lock (ResponseStore.save,
        # increment_user_costs), so one either committed before the fence and
        # is purged here, or starts after it and writes nothing.
        if response_store is not None:
            await op_store.renew_hard_delete_user_claim(user_id, claim_token)
            await _run_hard_delete_stage_with_heartbeat(
                response_store.delete_user_responses(user_id),
                op_store=op_store,
                user_id=user_id,
                claim_token=claim_token,
            )

        # Purge the user's batches, with the requests and results they hold
        # (also while the batch schema migration is still pending at boot).
        # The heartbeat is the batch lease: a multi-minute purge renews the
        # claim instead of letting a concurrent recovery take over mid-delete.
        if batch_store is not None:
            await op_store.renew_hard_delete_user_claim(user_id, claim_token)
            await _run_hard_delete_stage_with_heartbeat(
                batch_store.delete_user_batches(user_id),
                op_store=op_store,
                user_id=user_id,
                claim_token=claim_token,
            )

        # Wipe operational rows + write the new hard-delete audit row,
        # atomically. The purge re-checks the claim token under the row lock,
        # so a superseded worker writes nothing. It runs *without* the
        # heartbeat: it deletes the very row a renewal would renew, and a
        # renewal that lands after the commit must not cancel its post-commit
        # cache invalidation and pool reset or turn a finished deletion into a
        # 409. The explicit renewal above still fences this stage's entry.
        await op_store.renew_hard_delete_user_claim(user_id, claim_token)
        await op_store.hard_delete_user(
            user_id,
            claim_token=claim_token,
            admin_id=admin_id,
            reason=payload.reason,
            email=email,
            actor=actor,
        )
    except HardDeleteStateChanged as exc:
        await _release_unfenced_new_claim(
            op_store=op_store,
            log_store=log_store,
            user_id=user_id,
            claim=claim,
            fence_established=fence_established,
        )
        raise _hard_delete_conflict(
            code="hard_delete_claim_lost",
            recovery_available=False,
            message=(
                "Another hard-delete operation took over this account's claim. "
                "Refresh to see whether the account was deleted."
            ),
        ) from exc
    except BaseException:
        await _release_unfenced_new_claim(
            op_store=op_store,
            log_store=log_store,
            user_id=user_id,
            claim=claim,
            fence_established=fence_established,
        )
        raise

    return HardDeleteUserResponse(
        user_id=user_id,
        email=email,
        phone=user_row.get("phone"),
        message=f"User {label} has been permanently deleted.",
    )
