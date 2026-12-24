"""Admin user management and audit-log endpoints."""

from __future__ import annotations

import json as _json
import logging
import re
import secrets
from decimal import Decimal
from typing import Any, Literal

import asyncpg
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request

from serving import organizations
from serving.accounting import get_accounting_policy
from serving.accounting_api import native_quota_updates, primary_amounts
from serving.analytics import duplicate_accounts
from serving.audit import AuditActor, AuditTarget
from serving.auth import sso_accounts
from serving.auth.two_factor import admin_two_factor_required, has_authenticator
from serving.config.provider_labels import provider_display_names
from serving.config.settings import ROLE_RANK, get_settings, is_admin_email
from serving.exceptions import (
    AccountKeysExpiredError,
    AccountKeysSuspendedError,
    AmbiguousAPIKeyError,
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
    RemoveUserPhoneRequest,
    RemoveUserPhoneResponse,
    ResetUserTwoFactorRequest,
    ResetUserTwoFactorResponse,
    ResumeUserRequest,
    ResumeUserResponse,
    RoleCounts,
    RotateServiceAccountKeyRequest,
    RotateServiceAccountKeyResponse,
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
from serving.schemas_auth import ActiveHoursResponse, normalize_login_name
from serving.schemas_organization import AccountOrganization
from serving.servers.auth import generate_api_key, hash_api_key, log_admin_action
from serving.servers.deps import (
    AppServices,
    get_admin_audit_actor,
    get_admin_user_id,
    get_batch_store,
    get_log_store,
    get_operational_store,
    get_response_store,
    get_router,
    get_services,
    verify_admin_access,
)
from serving.servers.routers.admin._common import _serialize_for_audit, clamp_page
from serving.servers.routers.admin.providers import _enumerate_routable_providers
from serving.servers.routers.admin.reauthentication import (
    ask_then_confirm_administrator,
    confirm_administrator,
)
from serving.servers.routers.admin.user_tags import tag_memberships_payload
from serving.storage import phone_auth as phone_store, sso as sso_store, user_active_hours
from serving.utils import password as password_utils
from serving.utils.jwt import generate_ulid

router = APIRouter(prefix="/admin")
logger = logging.getLogger(__name__)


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


def _is_administrator(user_row: dict) -> bool:
    """Whether the account holds the admin role."""
    return (user_row.get("role") or "free") == "admin"


async def _confirm_against_administrator(
    request: Request, op_store: Any, user_row: dict, password: str | None, *, action: str
) -> None:
    """Ask the signed-in administrator to confirm *action*, when *user_row* is an administrator.

    Taking the admin role from another account, suspending, deleting,
    permanently deleting or rejecting it, decide who administers the
    deployment, as raising a role does: neither ``ADMIN_TOKEN`` (403) nor a
    session alone may do it. Asked as :func:`ask_then_confirm_administrator`
    asks, so a console request sent without ``password`` gets 403
    ``ADMIN_CONFIRMATION_REQUIRED`` and spends no sign-in attempt. Called last,
    once every other check has passed. Nothing is asked about an account that
    is not an administrator. Giving an account back is
    :func:`_confirm_restoring`'s.
    """
    if _is_administrator(user_row):
        await ask_then_confirm_administrator(
            request, op_store, password, action=action, target=AuditTarget.user(user_row["id"])
        )


def _role_given_back(user_row: dict, role: str | None = None) -> str:
    """The role an account has once it is active again: *role*, else its own.

    But ``admin`` for an address in ``ADMIN_EMAILS`` at ``free``: the gateway
    makes such an account an administrator at its next sign-in, at the next
    token it is issued and at its own next start.
    """
    given = role or user_row.get("role") or "free"
    if given == "free" and is_admin_email(user_row.get("email")):
        return "admin"
    return given


def _raised_again_by_admin_emails(user_row: dict, role: str | None) -> bool:
    """Whether giving *user_row* *role* leaves it for ``ADMIN_EMAILS`` to raise again.

    ``ADMIN_EMAILS`` makes an account with a listed address an administrator
    while it is at ``free`` (:mod:`serving.auth.admin_emails`): at its next
    sign-in, the next token it is issued and the gateway's next start, once its
    address is verified and, where administrators need one, it has an
    authenticator. Lowered to ``free``, such an account would hold that role
    only until then, so :func:`update_user` refuses it. Any other role stays,
    and so does ``free`` sent for an account that already has it.
    """
    return (
        role == "free"
        and (user_row.get("role") or "free") != "free"
        and is_admin_email(user_row.get("email"))
    )


def _raised_again_refusal(user_row: dict) -> str:
    """The 409 that refuses to lower *user_row* to ``free`` (:func:`_raised_again_by_admin_emails`).

    The account is raised only once it qualifies: an unverified address, or no
    authenticator where administrators need one, holds the role back until
    then. ``ADMIN_EMAILS`` is a setting administrators change in Admin (stored
    in the database once set: the environment only seeds it), so that is where
    the address goes first, and every backend process takes up the change
    within about ten seconds: lowered sooner, the account could be raised by
    a refresh another process serves. An active account can be suspended
    instead, which contains it at once: it keeps the role but loses every
    session and key.
    """
    back = " back" if _is_administrator(user_row) else ""
    contain = (
        " To contain the account now, suspend it, which revokes its sessions and API keys."
        if user_row.get("status") == "active"
        else ""
    )
    return (
        f"{_user_label(user_row)} is in ADMIN_EMAILS, which would give the account the "
        f"admin role{back} once it qualifies. Remove the address from ADMIN_EMAILS "
        "(Admin → Settings → Sign-in & security), then wait about ten seconds for that to "
        f"apply before changing the role.{contain} A role other than free stays."
    )


def _restoring(verb: str, user_row: dict, role: str | None = None) -> str | None:
    """What making *user_row* active again gives it, as the start of a sentence.

    None when it comes back with no role above ``free``. Approving, reactivating
    or resuming an account gives it its role again (:func:`_role_given_back`;
    *role* when the request sets one), which is giving it that role: as raising
    an account's role, any role above ``free`` needs the signed-in
    administrator's confirmation. Otherwise the admin token, which cannot give
    a role, could bring back an account it controls (a pending, suspended or
    deleted one) with the role it held: the admin role, or the models,
    provider keys and limits of ``internal`` or ``pro``.
    """
    given = _role_given_back(user_row, role)
    if ROLE_RANK.get(given, 0) <= ROLE_RANK["free"]:
        return None
    label = _user_label(user_row)
    if given != "admin":
        return f"{verb} {label} with the {given} role"
    if (role or user_row.get("role")) == "admin":
        return f"{verb} the administrator {label}"
    return f"{verb} {label} as an administrator (ADMIN_EMAILS)"


def restoring_needs_confirmation(user_row: Any) -> bool:
    """Whether :func:`_confirm_restoring` would ask before making *user_row* active again.

    For a route that cannot ask: it refuses such an account and leaves it to
    the ones here.
    """
    return _restoring("Restoring", user_row) is not None


async def _confirm_restoring(
    request: Request, op_store: Any, user_row: dict, password: str | None, *, verb: str
) -> None:
    """Ask the signed-in administrator to confirm making *user_row* active, when it gives a role.

    See :func:`_restoring`. Asked as :func:`_confirm_against_administrator`
    asks: 403 for the admin token, 403 ``ADMIN_CONFIRMATION_REQUIRED`` for a
    console request without ``password``. Called last, once every other check
    has passed. Nothing is asked about an account that comes back ``free``.
    """
    action = _restoring(verb, user_row)
    if action is not None:
        await ask_then_confirm_administrator(
            request, op_store, password, action=action, target=AuditTarget.user(user_row["id"])
        )


async def _refuse_restoring_without_authenticator(op_store: Any, user_row: dict) -> None:
    """409 before an administrator account without an authenticator is made active again.

    Where administrators need a second factor (``ADMIN_TWO_FACTOR_REQUIRED``),
    an account is given the admin role only once it has one (see
    :func:`update_user`). Approving, reactivating or resuming an account that
    holds the role already must not skip that: the role would be waiting for
    whoever signs in to the account and adds a device first.
    """
    if (
        _is_administrator(user_row)
        and admin_two_factor_required()
        and not has_authenticator(await op_store.get_two_factor(user_row["id"]))
    ):
        raise HTTPException(
            409,
            f"{_user_label(user_row)} has the admin role but no authenticator app, which "
            "administrators need here. Take the admin role away first; give it back once "
            "they have added an authenticator app.",
        )


def _membership_ref(membership: Any) -> AccountOrganization | None:
    """The organization of an account, from its membership; None for none."""
    if not membership:
        return None
    return AccountOrganization(
        id=membership["organization_id"],
        name=membership["organization_name"],
        role=membership["role"],
        status=membership["organization_status"],
    )


def _organization_of(row: Any) -> AccountOrganization | None:
    """The organization of an account, from a row that carries its membership; None for none."""
    if not row or not row.get("organization_id"):
        return None
    return AccountOrganization(
        id=row["organization_id"],
        name=row["organization_name"],
        role=row["organization_role"],
        status=row["organization_status"],
    )


@router.get("/users", response_model=ListUsersResponse)
async def list_users(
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
      key prefix. Matched literally, without surrounding whitespace
    - sort_by: Sort order
      (created|cost_today|cost_month|cost_alltime|last_login|requests|tokens).
      ``requests`` / ``tokens`` sort by the user's all-time request count and
      total token usage, respectively.
    - include_usage_totals: Set false to fetch lifetime request/token metrics separately.
      Metrics needed for sorting are still computed; others return null. The
      metrics are the request count, the token total, and the input, output and
      cache-read token sums (``usage_alltime_prompt_tokens``,
      ``usage_alltime_completion_tokens``, ``usage_alltime_cache_read_tokens``).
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
                usage_alltime_prompt_tokens=row.get("usage_alltime_prompt_tokens"),
                usage_alltime_completion_tokens=row.get("usage_alltime_completion_tokens"),
                usage_alltime_cache_read_tokens=row.get("usage_alltime_cache_read_tokens"),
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
    display_names = await provider_display_names(services)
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
    """Fetch lifetime request/token metrics for at most 200 users.

    Each user's request count and token total, and its input, output and
    cache-read token sums, whose ratio approximates its prompt-cache hit ratio.
    """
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


@router.post(
    "/service-accounts/{user_id}/rotate-key", response_model=RotateServiceAccountKeyResponse
)
async def rotate_service_account_key(
    request: Request,
    user_id: str,
    payload: RotateServiceAccountKeyRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> RotateServiceAccountKeyResponse:
    """Give one of a service account's active API keys a new secret.

    A service account cannot sign in, so nobody but an administrator can
    rotate its key. It stays the same key (``rotate_key``): its name, limits,
    quota, expiry, spend and request history carry on, and the old secret
    stops authenticating at once. Like creation, minting the new credential
    needs the signed-in administrator to confirm it
    (:func:`confirm_administrator`: 400 when missing or wrong, 403 for the
    admin token).

    ``key_prefix`` names the key; without it the account's only active key is
    rotated. 404 when there is no such account, or no such active key; 409
    when the account is not a service account (a person rotates their own
    keys), is not active, holds several active keys and none was named, or
    has its keys suspended or past their expiry (resume or extend them first,
    as for a new key).

    Returns the plaintext API key ONLY ONCE. Save it immediately.

    Requires: Admin authentication (JWT)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    # Settled before the administrator is asked to confirm, so a wrong target
    # does not spend a password attempt or a single sign-on confirmation.
    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(404, "User not found")
    label = _user_label(user_row)
    if not user_row.get("is_service_account"):
        raise HTTPException(
            409,
            f"{label} is not a service account; its owner regenerates its keys in the console.",
        )
    if user_row.get("status") != "active":
        raise HTTPException(
            409,
            f"Service account {label} is {user_row.get('status')}; its keys are revoked.",
        )

    await confirm_administrator(
        request,
        op_store,
        payload.password,
        action=f"Rotating the API key of service account {label}",
        target=AuditTarget.user(user_id),
    )

    plaintext_key = generate_api_key()
    new_key_prefix = plaintext_key[:12]
    try:
        # Service accounts keep no ciphertext of their key, as at creation:
        # nobody signs in to reveal it.
        rotated = await op_store.rotate_key(
            user_id,
            payload.key_prefix,
            new_key_hash=hash_api_key(plaintext_key),
            new_key_prefix=new_key_prefix,
            api_key_encrypted=None,
        )
    except AmbiguousAPIKeyError as exc:
        raise HTTPException(
            409, f"Service account {label} has several active API keys; name one by its prefix."
        ) from exc
    except (AccountKeysSuspendedError, AccountKeysExpiredError) as exc:
        raise HTTPException(409, exc.MESSAGE) from exc
    if not rotated:
        raise HTTPException(404, "No such active API key")

    await log_admin_action(
        op_store,
        action="rotate_service_account_key",
        details={
            "login_name": user_row.get("login_name"),
            "old_key_prefix": rotated["old_key_prefix"],
            "new_key_prefix": new_key_prefix,
        },
        actor=actor,
        target=AuditTarget.user(user_id),
    )
    return RotateServiceAccountKeyResponse(
        user_id=user_id,
        api_key=plaintext_key,
        key_prefix=new_key_prefix,
        old_key_prefix=rotated["old_key_prefix"],
    )


#: Another decision landed between this one's check and its write.
DECIDED_MEANWHILE = "User is no longer pending approval"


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
    An account approved with a role above ``free`` (a single sign-on provider's
    default role, or ``admin``, which ``ADMIN_EMAILS`` gives before approval)
    needs the signed-in administrator's confirmation, as giving it that role
    does (:func:`_confirm_restoring`).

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

    await _refuse_restoring_without_authenticator(op_store, user_row)
    await _confirm_restoring(
        request, op_store, user_row, payload.password if payload else None, verb="Approving"
    )

    if not await op_store.approve_user(user_id, admin_id=admin_id, note=note):
        raise HTTPException(409, DECIDED_MEANWHILE)

    await log_admin_action(
        op_store,
        action="approve_user",
        # The role the account was approved with, for the admin-activity alerts.
        details={"email": user_row["email"], "note": note, "role": user_row.get("role")},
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
    acted never overrides that decision. So is one that approving would give a
    role above ``free``, an address in ``ADMIN_EMAILS`` included
    (``needs_confirmation``): it is approved on its own, which asks the
    signed-in administrator to confirm (:func:`_confirm_restoring`). Up to
    ``BATCH_APPROVE_MAX_USERS`` IDs per request; a repeated ID counts once.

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
        if not current:
            reason = "not_found"
        elif current["status"] == "pending_approval" and _restoring("Approving", current):
            # The store's update leaves it pending, as this reads it.
            reason = "needs_confirmation"
        else:
            reason = "not_pending"
        skipped.append(
            BatchApproveSkippedUser(
                user_id=user_id,
                reason=reason,
                status=current["status"] if current else None,
            )
        )

    for user in approved:
        await log_admin_action(
            op_store,
            action="approve_user",
            details={
                "email": user.email,
                "note": note,
                "batch_size": len(approved),
                "role": approved_rows[user.user_id].get("role"),
            },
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
    confirmed_alone = sum(1 for user in skipped if user.reason == "needs_confirmation")
    if len(skipped) > confirmed_alone:
        message += (
            f" {len(skipped) - confirmed_alone} not approved: no longer pending or not found."
        )
    if confirmed_alone:
        message += (
            f" {confirmed_alone} not approved: an account approved with a role above free is "
            "approved on its own, which asks you to confirm."
        )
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
    with the provided reason. Rejecting an account that holds the admin role
    (``ADMIN_EMAILS`` gives it before approval) needs the signed-in
    administrator's confirmation, as every action that takes administrator
    access away does (:func:`_confirm_against_administrator`): a rejected
    account is never approved.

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

    await _confirm_against_administrator(
        request,
        op_store,
        user_row,
        payload.password,
        action=f"Rejecting the administrator {_user_label(user_row)}",
    )

    if not await op_store.reject_user(user_id, admin_id=admin_id, reason=payload.reason):
        raise HTTPException(409, DECIDED_MEANWHILE)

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


@router.get("/users/{user_id}/active-hours", response_model=ActiveHoursResponse)
async def admin_get_user_active_hours(
    user_id: str,
    days: int = 30,
    tz: str = user_active_hours.DEFAULT_TIMEZONE,
    admin_id: str = Depends(verify_admin_access),
    log_store=Depends(get_log_store),
) -> ActiveHoursResponse:
    """When a user is active: their requests by weekday and hour of the day (1..90 days).

    The figure the user's own dashboard shows (``/user/usage/active-hours``),
    over the last *days* local dates, today included, in time zone *tz* (an
    IANA name, normally the administrator's browser's); ``timezone`` says the
    zone the hours were counted in, UTC for a *tz* it could not use. Only the requests'
    times are read. A user with no requests in the window gets zeros and no
    cells; the figures are null when they could not be read in time.
    """
    if not log_store:
        raise HTTPException(500, "Log store not configured")
    if days < 1 or days > 90:
        raise HTTPException(422, "days must be between 1 and 90")
    hours = await log_store.get_user_active_hours(user_id, days, tz)
    return ActiveHoursResponse.model_validate(hours)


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
    models_used_capped = False
    last_request_at = None
    avg_turns: float | None = None
    avg_user_turns: float | None = None
    ask_question_fraction: float | None = None

    # api_logs records usage by user_id, with or without an active key: the
    # console's Chat needs no key, and past requests outlive a revoked one. So
    # these figures don't depend on ``has_key``, as on the users list.
    if log_store:
        detail = await log_store.get_user_detail_usage(
            user_id, include_activity_stats=include_activity_stats
        )
        native_detail.update(primary_amounts(detail))
        usage_today_usd = detail.get("usage_today_usd", 0.0)
        usage_today_req = detail.get("usage_today_requests", 0)
        usage_month_usd = detail.get("usage_month_usd", 0.0)
        usage_month_req = detail.get("usage_month_requests", 0)
        models_used = detail.get("models_used", [])
        models_used_capped = bool(detail.get("models_used_capped", False))
        last_request_at = detail.get("last_request_at")
        avg_turns = detail.get("avg_turns")
        avg_user_turns = detail.get("avg_user_turns")
        ask_question_fraction = detail.get("ask_question_fraction")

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
        models_used_capped=models_used_capped,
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
        target=AuditTarget.user(user_id),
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


async def _lift_batch_pauses(batch_store: Any, user_id: str, reasons: list[str]) -> None:
    """Let the user's batches paused for one of *reasons* be claimed again now.

    For a pause whose limit an administrator just changed: the worker tries
    one item, and pauses the batches again if the limit still stands, so a
    lowered limit loses nothing. Best effort, after the change is stored: a
    pause left in place is checked again on its own, within the hour for a
    quota and within minutes for a role.
    """
    if batch_store is None:
        return
    for reason in reasons:
        try:
            lifted = await batch_store.clear_user_batch_pauses([user_id], reason)
        except Exception:
            logger.warning(
                "could not lift the %s pause of the batches of user %s",
                reason,
                user_id,
                exc_info=True,
            )
            continue
        if lifted:
            logger.info(
                "lifted the %s pause of %d batch(es) of user %s",
                reason,
                lifted,
                user_id,
                extra={"event": "batch_pause_lifted", "user_id": user_id, "reason": reason},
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
    batch_store=Depends(get_batch_store),
) -> UpdateUserResponse:
    """Update user account status or API key settings (quota).

    Raising an account's role needs the signed-in administrator's ``password``
    (400 when it is missing or wrong, 403 for the admin token): a role grants
    what no session should hand out on its own, and an administrator role is
    administrator access that outlives the session that granted it. So does
    lowering the role of an administrator or suspending one
    (:func:`_confirm_against_administrator`): who administers the deployment
    is not the admin token's to change, nor a session's alone. And so does
    reactivating an account that comes back with a role above ``free``
    (:func:`_confirm_restoring`), which gives it that role.

    An account above ``free`` whose address is in ``ADMIN_EMAILS`` is not
    lowered to ``free`` at all (409, before any confirmation is checked or
    anything written, so a suspension sent with it is refused too):
    ``ADMIN_EMAILS`` would make it an administrator once it qualifies
    (:func:`_raised_again_by_admin_emails`). The address comes out of the
    setting first, and the role changes once that has applied; a suspension
    sent on its own contains such an account at once.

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
    current_role = user_row.get("role") or "free"
    new_role: str | None = None
    if "role" in payload_dict:
        new_role = payload_dict["role"]
        if user_id == get_admin_user_id(request) and new_role != "admin":
            raise HTTPException(409, "Cannot demote your own admin role.")
        # Before any confirmation is asked for or checked: ADMIN_EMAILS would
        # make the account an administrator once it qualifies, so no
        # confirmation could make this change hold, and a demotion that seemed
        # to would leave a compromised administrator its access. The whole
        # request is refused, a suspension sent with it included.
        if _raised_again_by_admin_emails(user_row, new_role):
            raise HTTPException(409, _raised_again_refusal(user_row))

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
    label = _user_label(user_row)
    # What else only an administrator asked to confirm may do: take an
    # administrator's access away, or make an account active again with a role
    # above free, which gives it that role. The admin role is the highest, so a
    # request that raises a role never targets an administrator, and each
    # request is confirmed once.
    confirming: str | None = None
    if current_role == "admin" and new_role is not None and new_role != "admin":
        confirming = f"Taking the admin role from {label}"
    elif current_role == "admin" and new_status == "suspended":
        confirming = f"Suspending the administrator {label}"
    elif new_status == "active":
        # The role it comes back with: the one this request sets, else its own.
        confirming = _restoring("Reactivating", user_row, new_role)
        # An administrator's role comes back with the account, so it needs
        # what a grant needs.
        await _refuse_restoring_without_authenticator(op_store, user_row)
    if new_role is not None and ROLE_RANK.get(new_role, 0) > ROLE_RANK.get(current_role, 0):
        await confirm_administrator(
            request,
            op_store,
            payload.password,
            action=f"Giving {label} the {new_role} role",
            target=AuditTarget.user(user_id),
        )
    elif confirming is not None:
        await ask_then_confirm_administrator(
            request,
            op_store,
            payload.password,
            action=confirming,
            target=AuditTarget.user(user_id),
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
        fields = {k: v for k, v in user_table_updates.items() if k != "status"}
        await op_store.suspend_user(user_id, **fields)
    elif user_table_updates:
        await op_store.update_user_fields(user_id, **user_table_updates)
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
        # The console sends the whole stored list back. A denied model missing
        # just now (a catalog entry not loaded) must still be denied when it
        # returns.
        known_model_ids.update(get_disabled_models_from_preferences(user_row.get("preferences")))
        normalized_disabled_models = normalize_disabled_models(payload_dict["disabled_models"])
        disabled_models = [
            model_id for model_id in normalized_disabled_models if model_id in known_model_ids
        ]
        # One key, written in the database: the user's own preferences (their
        # language, their prober layout) may change while this request runs.
        await op_store.set_user_preference(user_id, DISABLED_MODELS_PREFERENCE_KEY, disabled_models)
        payload_dict["disabled_models"] = disabled_models
        updated.append("disabled_models")

    # Batches paused for a limit this request changed are tried again now
    # rather than at their next check; one still refused is paused again.
    lifted_pauses: list[str] = []
    if key_fields:
        lifted_pauses += ["quota", "monthly_quota"]
    if new_role is not None and new_role != current_role:
        lifted_pauses.append("role")
    await _lift_batch_pauses(batch_store, user_id, lifted_pauses)

    audit_details: dict[str, object] = {"updated_fields": updated, "values": payload_dict}
    if new_role is not None:
        # The role before this write, so a reader can tell a grant from a save
        # that sent the role it already had (the admin-activity alerts do).
        audit_details["previous_role"] = current_role
    if new_status is not None:
        # The role of the account suspended or reactivated, as this request
        # leaves it: the alerts report an administrator's suspension and a
        # privileged account's return.
        audit_details["role"] = new_role if new_role is not None else current_role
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
        target=AuditTarget.user(user_id),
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


@router.post("/users/{user_id}/phone/remove", response_model=RemoveUserPhoneResponse)
async def remove_user_phone(
    request: Request,
    user_id: str,
    payload: RemoveUserPhoneRequest | None = None,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> RemoveUserPhoneResponse:
    """Remove another account's phone number, which signs it in with a code alone.

    For a number the owner lost, one that was given to someone else, or one
    bound from a session that was not the owner's. Only the number goes: the
    account's sessions and API keys are untouched, so this is not how access
    is cut off (suspend the account for that). An account whose only way in
    was the number has none until it is given another.

    Asks the administrator to confirm (a recent code, or the password of an
    account without an authenticator), like the other changes to how an
    account signs in, and is refused for the admin token. Your own number is
    removed from Settings: 409 here.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    if user_id == get_admin_user_id(request):
        raise HTTPException(409, "Remove your own phone number from Settings.")
    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(404, f"User '{user_id}' not found")
    phone = user_row.get("phone")
    if not phone:
        raise HTTPException(404, "This account has no phone number")

    await confirm_administrator(
        request,
        op_store,
        payload.password if payload else None,
        action=f"Removing the phone number of {_user_label(user_row)}",
        target=AuditTarget.user(user_id),
    )
    outcome = await op_store.unbind_user_phone(user_id, phone, keep_last_sign_in=False)
    if outcome != phone_store.PHONE_UNBOUND:
        # Removed or replaced by another request since the lookup above: this
        # one did nothing, so it records nothing and does not say it did.
        raise HTTPException(404, "This account has no phone number")
    await log_admin_action(
        op_store,
        action="unbind_phone",
        # Said, as the owner's own removal says how many it signed out: the
        # row is the only trace that the account's sessions stayed.
        details={"phone": phone, "sessions_revoked": 0},
        actor=actor,
        target=AuditTarget.user(user_id),
    )
    return RemoveUserPhoneResponse(
        user_id=user_id,
        message=f"Phone number removed from {_user_label(user_row)}.",
    )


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
    - limit: Max results (default: 50, at most 1000)
    - offset: Pagination offset

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    limit, offset = clamp_page(limit, offset)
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

    Only active or suspended users can be deleted. Deleting an administrator
    needs the signed-in administrator's confirmation
    (:func:`_confirm_against_administrator`).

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

    await _confirm_against_administrator(
        request,
        op_store,
        user_row,
        payload.password,
        action=f"Deleting the administrator {_user_label(user_row)}",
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
    request: Request,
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

    Resuming an account with a role above ``free`` gives it that role back, so
    it needs the signed-in administrator's confirmation
    (:func:`_confirm_restoring`), and an administrator an authenticator on the
    account where administrators need one.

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

    if log_store is not None and await log_store.account_has_erasure_fence(user_id):
        raise HTTPException(
            409,
            "This account has been permanently hard-deleted and cannot "
            "be resumed. Create a new account instead.",
        )

    await _refuse_restoring_without_authenticator(op_store, user_row)
    await _confirm_restoring(request, op_store, user_row, payload.password, verb="Resuming")

    try:
        await op_store.resume_user(
            user_id,
            admin_id=admin_id,
            reason=payload.reason,
            email=user_row["email"],
            actor=actor,
        )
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
    request: Request,
    user_id: str,
    payload: HardDeleteUserRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    log_store=Depends(get_log_store),
    response_store=Depends(get_response_store),
    batch_store=Depends(get_batch_store),
) -> HardDeleteUserResponse:
    """Permanently delete a user and all linked rows.

    Two-step gate: only allowed when the user is already soft-deleted
    (status='deleted').  Wipes the user row, all api_keys, sessions/tokens,
    user_daily_cost, prior admin_audit_log entries (but for who gave the
    account the admin role or took it away, reduced to that), (via the
    LogStore) api_logs, experiment_results and email_broadcast_recipients, and
    the user's stored Responses API rows and batches.  A fresh
    ``hard_delete_user`` audit row is recorded. An account that holds the
    admin role needs the signed-in administrator's confirmation
    (:func:`_confirm_against_administrator`).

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
    - LogStore wipe fails before its fence is committed: nothing is deleted
      and operational state and audit log are untouched; the claim is
      released when this request still owns it, the user remains soft-deleted
      (``status='deleted'``), and the admin can retry or resume the account.
    - LogStore wipe fails after that: the fence and what was deleted stay, so
      the account can no longer be resumed; the claim is kept and the admin
      retries, which goes on where the failed attempt stopped. A retry takes
      ownership with a fresh token, so an older in-flight attempt cannot
      release or complete the newer claim.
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
    await _confirm_against_administrator(
        request,
        op_store,
        user_row,
        payload.password,
        action=f"Permanently deleting the administrator {label}",
    )

    try:
        claim_token = await op_store.begin_hard_delete_user(user_id)
    except HardDeleteStateChanged:
        raise HTTPException(
            409,
            "Account state changed before hard-delete could begin. "
            "Retry if the account is still soft-deleted.",
        ) from None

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
        if log_store is not None:
            await log_store.hard_delete_user_data(user_id)
            fence_established = True

        # Purge stored Responses API rows (openai_responses). After the fence,
        # and the cost counters (op_store, below) after it too: a stream still
        # running saves its turn and records its cost when it ends. Those
        # writes check the tombstone under its lock (ResponseStore.save,
        # increment_user_costs), so one either committed before the fence and
        # is purged here, or starts after it and writes nothing.
        if response_store is not None:
            await response_store.delete_user_responses(user_id)

        # Purge the user's batches, with the requests and results they hold.
        if batch_store is not None:
            await batch_store.delete_user_batches(user_id)

        # Wipe operational rows + write the new hard-delete audit row,
        # atomically.
        await op_store.hard_delete_user(
            user_id,
            claim_token=claim_token,
            admin_id=admin_id,
            reason=payload.reason,
            email=email,
            actor=actor,
        )
    except Exception:
        if claim_token and not fence_established:
            # The LogStore commits its fence before it deletes anything, so
            # what failed may be either side of it. Check explicitly: a claim
            # that protects a fenced account must not be cleared.
            if log_store is not None:
                try:
                    fence_established = await log_store.account_has_erasure_fence(user_id)
                except Exception:
                    # A failed check is fail-closed: retain the claim rather
                    # than risk allowing resume without knowing fence state.
                    logger.exception(
                        "Could not verify erasure fence after hard-delete failure for %s; "
                        "retaining claim",
                        user_id,
                    )
                    fence_established = True
            if not fence_established:
                try:
                    await op_store.release_hard_delete_user_claim(user_id, claim_token)
                except Exception:
                    # Keep the original failure. A retained claim is safe and
                    # the admin can retry once the operational store recovers.
                    logger.exception(
                        "Could not release pre-fence hard-delete claim for %s",
                        user_id,
                    )
        raise

    return HardDeleteUserResponse(
        user_id=user_id,
        email=email,
        phone=user_row.get("phone"),
        message=f"User {label} has been permanently deleted.",
    )
