"""Authenticating a sandbox's model traffic with its inference grant.

This was ``model_auth.py`` in the agent package until the cloud agent moved to
its own repository; ``git log --follow`` has the rest. Everything that resolved
the old per-attempt worker token against a job fence went with it — the fence
lives in the control plane now, and this gateway holds no attempt state to
check one against. MCP went too, registry and proxy and all: a grant authorizes
models, and the cloud agent's own relay serves tools.


The sandbox needs to call models, which normally means an API key. Issuing one
would put a second credential inside the sandbox and create something that has
to be explicitly revoked — and a revocation that is forgotten, or that races a
cached auth lookup, silently reopens the hole.

Instead the sandbox holds an ``agr`` grant: a short-lived capability row the
control plane mints through ``/internal/agent-grants`` and renews while the
attempt runs. This module resolves that token into the identity its model
calls run as. Two properties come from the grant row rather than from
bookkeeping:

- **A grant dies on its own.** ``grants.is_live`` requires the row to be
  unrevoked and unexpired, and the TTL is minutes: the control plane renews a
  running attempt's grant and revokes it when the attempt settles, but a
  revoke that is forgotten or lost is a token that stops working at its next
  expiry — not a standing credential.
- **Spend is metered as the owner.** A grant carries no budget of its own.
  The account's daily and monthly quotas — the ceilings the direct path
  enforces — are checked on every call, and spend is measured from the billing ledger, not
  from anything the agent reports about itself.

Requests bill the grant's *owner*, so a job's usage shows up in that user's
account exactly like any other traffic, attributed via
``api_logs.agent_job_id``.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from serving import grants, organizations, quota
from serving.accounting import get_accounting_policy, money_decimal
from serving.model_access import PROJECT_ALLOWED_MODELS_KEY, disabled_models_of
from serving.spend_ledger import SPEND_CHECK_KEY, SpendCheck, ledger_for
from serving.user_tags import tag_context
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = get_logger(__name__)


class AgentModelAuthError(Exception):
    """Raised when a grant token may not be used for model traffic.

    ``status_code`` mirrors what the HTTP layer should return: 401 for a token
    that is invalid, revoked or expired; 403 for a subject that may not call
    (suspended account, no applicable spending limit); 429 when the owner's
    daily quota is exhausted; 503 when the answer cannot be determined — a
    grant that cannot be verified refuses rather than proceeding unmetered.
    """

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class AgentQuotaExceeded(AgentModelAuthError):
    """The account behind a grant has spent its daily or monthly quota.

    Distinct from the base error because the HTTP layer must answer with the
    *same* body and ``X-RateLimit-*`` headers the direct path returns — a
    client should not be able to tell which door it came through — and that
    needs the numbers, not a rendered message.
    """

    def __init__(
        self,
        *,
        quota_usd: float,
        spent_usd: float,
        window: quota.Window = "day",
        refusal: quota.BudgetRefusal | None = None,
    ) -> None:
        super().__init__(
            "Daily cost quota exceeded" if window == "day" else "Monthly cost quota exceeded",
            status_code=429,
        )
        self.quota_usd = quota_usd
        self.spent_usd = spent_usd
        self.window = window
        # The refusal itself, so the HTTP layer answers with its exact native
        # amounts on a non-USD ledger rather than re-deriving them from USD.
        self.refusal = refusal or quota.BudgetRefusal("account", window, quota_usd, spent_usd)


class AgentOrganizationSuspended(AgentModelAuthError):
    """The grant's owner is a member of a suspended organization.

    ``organization`` is the organization, as
    :func:`serving.organizations.suspended_in` gives it, and ``user_id`` and
    ``role`` are the owner's. The route answers with the refusal a request
    with an API key of the same account gets, and records it for that account.
    """

    def __init__(
        self, organization: Mapping[str, Any], *, user_id: str, role: str | None = None
    ) -> None:
        """Record the organization that refuses the account, and the account."""
        super().__init__(organizations.suspended_message(organization), status_code=403)
        self.organization = dict(organization)
        self.user_id = user_id
        self.role = role


async def _resolve_grant(
    api_key: str,
    *,
    op_store: Any | None,
) -> dict[str, Any]:
    """Load and validate the grant behind an ``agr`` token.

    Token shape, row lookup and liveness only; the subject and quota checks
    belong to the caller. ``authenticate_grant_model_call`` is the sole
    consumer since MCP moved out with the cloud agent — the seam stays in
    case a second grant-authorized capability ever returns.

    Raises:
        AgentModelAuthError: For any unusable token or grant.
    """
    if op_store is None:
        raise AgentModelAuthError("Inference grants require a configured database.")

    try:
        grant_id = grants.parse_grant_token(api_key)
    except grants.InvalidGrantToken as exc:
        raise AgentModelAuthError(f"Invalid inference grant: {exc}") from exc

    try:
        row = await op_store.get_agent_grant(grant_id)
    except Exception as exc:
        # A store read that errors must refuse the call rather than let it
        # proceed unmetered. This is the one place where a permissive default
        # is unbounded spend.
        logger.warning(
            "agent_grant_lookup_failed",
            exc_info=True,
            extra={"event": "agent_grant_lookup_failed", "grant_id": grant_id},
        )
        raise AgentModelAuthError(
            "Inference grants cannot be verified right now.", status_code=503
        ) from exc

    # Unknown, revoked and expired get one answer: a sandbox learns nothing
    # about a job's state from a rejection.
    if row is None or not grants.is_live(row):
        raise AgentModelAuthError("This inference grant is no longer valid.")
    return row


async def _quota_check(
    op_store: Any, user_id: str, context: dict[str, Any] | None = None
) -> SpendCheck | None:
    """Read the account quotas a grant's next call is checked against.

    The limits are the account's, stored on each of its API keys, and the
    spend is the user's, so this is two reads (three with a monthly limit)
    that the direct path gets in one — a grant carries no key to join through.
    A grant uses the account's Default project, without per-key limits.
    The check (:meth:`SpendCheck.refusal`) counts the spend ledger's requests
    in flight and costs not yet written on top of what was read, as the
    direct path's does, and the request's admission reserves against it.

    A non-USD ledger compares the native limits and the native counters, as
    the direct path does (:func:`serving.quota.first_refusal_amount`).

    Raises:
        AgentModelAuthError: If the account has no active key, if the store
            returns more than its one quota row, or if either read fails.
            Every branch refuses; none defaults to "no ceiling".
    """
    # Before the first read of a spend counter (see SpendCheck.read_at): the
    # quota row carries what the Default project and the organization have
    # spent, so a cost that lands while that row is read must still count.
    read_at = time.monotonic()
    try:
        keys = await op_store.get_quota_context_for_user(user_id)
    except Exception as exc:
        logger.warning(
            "agent_grant_quota_lookup_failed",
            exc_info=True,
            extra={"event": "agent_grant_quota_lookup_failed", "user_id": user_id},
        )
        raise AgentModelAuthError(
            "Spending limits cannot be verified right now.", status_code=503
        ) from exc

    if not keys:
        # No key means no configured limit, and absence of a limit must never
        # be read as absence of a ceiling.
        raise AgentModelAuthError(
            "This account has no active API key, so its spending limit cannot be applied.",
            status_code=403,
        )
    if len(keys) > 1:
        # The store answers with one row per account however many keys it
        # holds (they share the account's quota). More means that contract is
        # broken; picking a winner would settle a spending question by papering
        # over the failure.
        logger.error(
            "agent_grant_duplicate_active_keys",
            extra={
                "event": "agent_grant_duplicate_active_keys",
                "user_id": user_id,
                "count": len(keys),
            },
        )
        raise AgentModelAuthError(
            "This account's spending limit is ambiguous and cannot be applied.",
            status_code=403,
        )

    if context is not None:
        context.update(keys[0])
    if get_accounting_policy().native:
        return await _native_quota_check(op_store, user_id, keys[0], read_at)
    monthly = keys[0].get("quota_monthly_cost_usd")
    try:
        spent = await op_store.get_user_cost_today(user_id)
        spent_month = (
            await op_store.get_user_cost_period(user_id, "month") if monthly is not None else 0.0
        )
    except Exception as exc:
        logger.warning(
            "agent_grant_spend_lookup_failed",
            exc_info=True,
            extra={"event": "agent_grant_spend_lookup_failed", "user_id": user_id},
        )
        raise AgentModelAuthError(
            "Spending cannot be measured right now.", status_code=503
        ) from exc

    return SpendCheck(
        ledger=ledger_for(op_store),
        user_id=user_id,
        key_id=None,
        read_at=read_at,
        account_quota_usd=quota.resolve_quota(keys[0].get("quota_daily_cost_usd")),
        account_spent_usd=float(spent or 0.0),
        account_quota_monthly_usd=None if monthly is None else float(monthly),
        account_spent_month_usd=float(spent_month or 0.0),
        project_budget_daily_usd=keys[0].get("project_budget_daily_usd"),
        project_budget_monthly_usd=keys[0].get("project_budget_monthly_usd"),
        project_spent_today_usd=float(keys[0].get("project_spent_today_usd") or 0.0),
        project_spent_month_usd=float(keys[0].get("project_spent_month_usd") or 0.0),
        project_id=keys[0].get("project_id"),
        project_name=keys[0].get("project_name"),
        **quota.organization_fields(keys[0], native=False),
    )


async def _native_quota_check(
    op_store: Any, user_id: str, key: Mapping[str, Any], read_at: float
) -> SpendCheck:
    """The account's and its Default project's limits, read in the native ledger.

    The same reads and the same ledger as the USD check, from the native
    columns and counters as exact decimals (see :class:`SpendCheck`). Reads
    fail closed exactly like the USD reads: an unmeasurable spend refuses with
    503 rather than letting the call through unmetered. *read_at* is from
    before *key* was read: it carries spend counters too.
    """
    monthly = quota.native_limit(key, "quota_monthly_cost_amount", "quota_monthly_cost_usd")
    try:
        limit_amount, spent_amount = await quota.daily_amounts(op_store, user_id, key)
        spent_month = (
            await op_store.get_user_cost_month_amount(user_id)
            if monthly is not None
            else Decimal(0)
        )
    except Exception as exc:
        logger.warning(
            "agent_grant_spend_lookup_failed",
            exc_info=True,
            extra={"event": "agent_grant_spend_lookup_failed", "user_id": user_id},
        )
        raise AgentModelAuthError(
            "Spending cannot be measured right now.", status_code=503
        ) from exc
    return SpendCheck(
        ledger=ledger_for(op_store),
        user_id=user_id,
        key_id=None,
        read_at=read_at,
        account_quota_usd=limit_amount,
        account_spent_usd=spent_amount,
        account_quota_monthly_usd=monthly,
        account_spent_month_usd=money_decimal(spent_month),
        project_budget_daily_usd=quota.native_limit(
            key, "project_budget_daily_amount", "project_budget_daily_usd"
        ),
        project_budget_monthly_usd=quota.native_limit(
            key, "project_budget_monthly_amount", "project_budget_monthly_usd"
        ),
        project_spent_today_usd=money_decimal(key.get("project_spent_today_amount") or 0),
        project_spent_month_usd=money_decimal(key.get("project_spent_month_amount") or 0),
        project_id=key.get("project_id"),
        project_name=key.get("project_name"),
        **quota.organization_fields(key, native=True),
    )


async def authenticate_grant_model_call(
    api_key: str,
    *,
    op_store: Any | None,
) -> dict[str, Any]:
    """Resolve an inference grant into a user context for a model request.

    This is where the per-task budget went. A grant says *what* may be called;
    the account's daily and monthly quotas — the ones the direct path
    enforces — say how much. Before grants existed, an agent token returned from
    ``verify_api_key`` above the quota gate and reached inference having been
    authenticated and never metered; that bypass closes here.

    Raises:
        AgentModelAuthError: For an unusable grant or an exhausted quota, and
            (:class:`AgentOrganizationSuspended`) for an owner whose
            organization is suspended.
    """
    row = await _resolve_grant(api_key, op_store=op_store)

    user = await _active_subject(op_store, row["user_id"])
    scope: dict[str, Any] = {}
    check = await _quota_check(op_store, row["user_id"], scope)
    # The grant lookup reads no organization. The quota context of the account
    # does, uncached, so a suspension refuses the next call of a grant that
    # was minted before it.
    organization = organizations.suspended_in(scope)
    if organization is not None:
        raise AgentOrganizationSuspended(
            organization, user_id=row["user_id"], role=user.get("role")
        )
    refusal = check.refusal() if check is not None else None
    if refusal is not None:
        raise AgentQuotaExceeded(
            quota_usd=refusal.limit_usd,
            spent_usd=refusal.spent_usd,
            window=refusal.window,
            refusal=refusal,
        )

    context: dict[str, Any] = {
        "user_id": row["user_id"],
        # The owner's role: a grant's models were already clamped to it at mint
        # time, so this only has to agree with that decision.
        "role": user.get("role") or "free",
        "authenticated": True,
        "is_admin": False,
        # The same two the direct path puts here. A grant is the owner calling
        # through a sandbox, so anything the owner set for themselves has to
        # apply: without these, disabling a model in the dashboard or capping
        # an account's concurrency stopped applying the moment the call arrived
        # from an agent — a per-user control with a hole in it, and one nobody
        # would think to test for.
        "disabled_models": disabled_models_of(user),
        "max_concurrent_requests": user.get("max_concurrent_requests"),
        # Attribution, unchanged: api_logs.agent_job_id is what the owner's
        # cost report reads, and it keeps working across the token change.
        "agent_job_id": row["external_job_id"],
        "agent_grant_id": row["grant_id"],
        "agent_allowed_models": row.get("allowed_models") or [],
        "project_id": scope.get("project_id"),
        "project_name": scope.get("project_name"),
        "project_max_concurrent_requests": scope.get("project_max_concurrent_requests"),
        PROJECT_ALLOWED_MODELS_KEY: scope.get("project_allowed_models"),
        # The owner's user tags, for the same reason as the two above: the
        # concurrency cap and model allowlist a tag sets hold the owner on
        # every door. Their quotas are already the check's (the quota lookup
        # folds them in).
        **tag_context(user),
    }
    if check is not None:
        # The request's admission reserves against it (SpendCheck.admit).
        context[SPEND_CHECK_KEY] = check
    return context


async def _active_subject(op_store: Any, user_id: str) -> dict[str, Any]:
    """Load the grant's owner, refusing anyone who may no longer sign in.

    Checked on every call, not only at mint: a grant lives minutes, and a
    suspension inside that window has to take effect immediately.

    Raises:
        AgentModelAuthError: If the account is unknown or not active.
    """
    try:
        user = await op_store.get_user_by_id(user_id)
    except Exception as exc:
        raise AgentModelAuthError(
            "This account cannot be verified right now.", status_code=503
        ) from exc
    if user is None or user.get("status") != "active":
        raise AgentModelAuthError("This account may not call models.", status_code=403)
    return user


#: Version of the ledger attribution written into ``api_logs.metadata`` for a
#: grant-authenticated request. Bumped if the meaning of a key changes, so a
#: window query can tell rows written under an older convention apart from
#: rows that carry none.
LEDGER_ATTRIBUTION_VERSION = 1

#: ``agent_job_id`` stays a column: the cost report and its partial index key
#: on it. The rest is read back from ``metadata`` by the usage window query.
METADATA_GRANT_ID = "agent_grant_id"
METADATA_REQUEST_STARTED_AT = "request_started_at"
METADATA_ATTRIBUTION_VERSION = "attribution_version"


def ledger_attribution(user_ctx: Mapping[str, Any] | None, *, started_at: float) -> dict[str, Any]:
    """Return the metadata keys that tie an ``api_logs`` row to one grant.

    Empty for anything but a grant-authenticated request, so ordinary traffic
    gains no keys. ``started_at`` is the handler's own wall-clock start
    (``time.time()``): ``api_logs.timestamp`` is the insert time of a write
    scheduled after the response completed, and a window keyed on it would
    misplace every request that was still running when the window closed.
    """
    if not user_ctx:
        return {}
    grant_id = user_ctx.get("agent_grant_id")
    if not grant_id:
        return {}
    attribution: dict[str, Any] = {
        METADATA_GRANT_ID: grant_id,
        METADATA_REQUEST_STARTED_AT: datetime.fromtimestamp(started_at, tz=UTC).isoformat(),
        METADATA_ATTRIBUTION_VERSION: LEDGER_ATTRIBUTION_VERSION,
    }
    if user_ctx.get("agent_job_id"):
        attribution["agent_job_id"] = user_ctx["agent_job_id"]
    return attribution
