"""Internal endpoints called by the console's server-side route handlers.

Written originally for Nginx ``auth_request`` subrequests. Host nginx was
purged from both deployments on 2026-09-13 — the Cloudflare tunnel now routes
straight to the frontend container, and ``apps/frontend/next.config.js`` does
the path routing — so no subrequest reaches anything here any more. The one
route below outlived that because its caller did: the gate moved into a Next.js
route handler rather than disappearing. See ``verify_admin``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from serving.auth.browser_sessions import (
    email_verification_required,
    get_refresh_token_cookie,
    identity_unverified,
    resolve_browser_session,
    session_live,
)
from serving.auth.two_factor import admin_two_factor_required, require_session_two_factor
from serving.exceptions import TwoFactorRequiredError
from serving.servers.deps import get_operational_store
from serving.utils.logging import get_logger

router = APIRouter(prefix="/internal", tags=["Internal"])
logger = get_logger(__name__)


_NOT_ADMIN = "Admin access required."


async def _pgadmin_refusal(
    request: Request, op_store: Any, account: dict[str, Any], *, require_verification: bool
) -> str | None:
    """Return why *account*'s live session may not open pgAdmin, or ``None`` when it may.

    The checks the Admin API makes of a console session
    (:func:`serving.servers.deps.admit_admin_session`) once the session is live
    and the account active: the ``admin`` role, an address that needs no
    proving, and where the deployment requires a second factor of its
    administrators (``ADMIN_TWO_FACTOR_REQUIRED``), a code given in this session
    (``account["sid"]``) from the kind of client now using it. The console's
    proxy forwards the browser's User-Agent for that last check.
    """
    if (account.get("role") or "free") != "admin":
        return _NOT_ADMIN
    if identity_unverified(account, require_verification=require_verification):
        return "Email not verified. Please verify your email to continue."
    if admin_two_factor_required():
        try:
            await require_session_two_factor(
                request, op_store, account["user_id"], account.get("sid")
            )
        except TwoFactorRequiredError:
            return (
                "Give a code from your authenticator in the console, in this browser, "
                "before you open pgAdmin."
            )
    return None


@router.get("/verify-admin")
async def verify_admin(
    request: Request,
    op_store=Depends(get_operational_store),
) -> Response:
    """Verify that the caller has admin role via their session cookie.

    Gates access to pgAdmin. The caller is the console's pgAdmin proxy,
    ``apps/frontend/src/app/pgadmin/[[...path]]/route.ts``, which fetches this
    over the internal network with the browser's cookie and admits only on an
    explicit 200. It is a route handler and not a rewrite because a rewrite
    cannot authenticate, which is also why this endpoint survived the removal of
    the Nginx ``auth_request`` block that used to call it.

    With several accounts signed in on one browser, it is enough that one of
    them is an administrator whose session is live and passes the Admin API's
    own checks (:func:`_pgadmin_refusal`): pgAdmin opens in a tab of its own,
    which has no notion of the account the console is showing. The account
    that admitted the browser is logged.

    Returns 200 for admin only, 401/403 otherwise. Read-only: this answer is
    not relayed to the browser, so it never rotates the cookie.
    """
    if not get_refresh_token_cookie(request):
        raise HTTPException(status_code=401, detail="Not authenticated.")
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available.")
    browser = await resolve_browser_session(op_store, request)
    live = [account for account in browser.accounts if session_live(account)] if browser else []
    if browser is None or not live:
        raise HTTPException(status_code=401, detail="Invalid session.")
    require_verification = await email_verification_required()
    refusals = []
    for account in live:
        refusal = await _pgadmin_refusal(
            request, op_store, account, require_verification=require_verification
        )
        if refusal is None:
            logger.info("verify_admin admitted browser %s as %s", browser.id, account["user_id"])
            return Response(status_code=200)
        refusals.append(refusal)
    # An administrator's own reason says more than another account's role.
    detail = next((reason for reason in refusals if reason != _NOT_ADMIN), _NOT_ADMIN)
    raise HTTPException(status_code=403, detail=detail)
