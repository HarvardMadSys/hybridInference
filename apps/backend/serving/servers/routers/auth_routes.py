"""Authentication routes for user signup, login, logout, and email verification."""

from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from serving import organizations
from serving.audit import AuditActor, AuditTarget
from serving.auth import research_consent, sso_accounts
from serving.auth.admin_emails import seed_admin_role
from serving.auth.browser_sessions import (
    MAX_ACCOUNTS_PER_BROWSER,
    BrowserSession,
    account_summaries,
    account_user_info,
    clear_session_cookie,
    complete_sign_in,
    delete_refresh_token_cookie,
    email_verification_required,
    get_refresh_token_cookie,
    hash_refresh_token,
    identity_unverified,
    issue_account_token,
    login_response,
    prepare_sign_in,
    repeated_session_cookie,
    resolve_browser_session,
    rotate_cookie,
    session_cookie_copies,
    session_cookie_repeated,
    session_live,
)
from serving.auth.join_codes import (
    check_join_code_submission,
    hash_join_code,
    join_code_takes_email,
)
from serving.auth.mail_links import hash_link_token, hash_opening_token, new_link_token
from serving.auth.request_origin import require_console_origin
from serving.auth.signup_policy import (
    allowlist_is_empty,
    is_domain_allowed,
    is_public_signup_enabled,
    notify_admins_of_signup,
)
from serving.config.settings import is_admin_email
from serving.exceptions import (
    WRONG_CREDENTIALS_DETAIL,
    AccountSuspendedError,
    JoinCodeUnavailableError,
    SelfDeleteRefused,
    SsoSignInRequiredError,
)
from serving.schemas_auth import (
    AccountsResponse,
    AccountSummary,
    BindEmailRequest,
    BindEmailResponse,
    ConfirmEmailBindRequest,
    DeleteAccountRequest,
    DeleteAccountResponse,
    EmailBindAccount,
    EmailBindLink,
    ForgotPasswordRequest,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    OpenAccountRequest,
    OpenAccountResponse,
    PasswordResetResponse,
    RefreshResponse,
    ResendVerificationRequest,
    ResendVerificationResponse,
    ResetPasswordRequest,
    SignupRequest,
    SignupResponse,
    SwitchAccountRequest,
    VerifyEmailRequest,
    VerifyEmailResponse,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_current_user,
    get_current_user_to_sign_out,
    get_operational_store,
    user_audit_actor,
)
from serving.servers.routers.phone_auth_routes import router as phone_auth_router
from serving.servers.routers.reauth import account_identifier, confirm_account_owner
from serving.setup_state import refresh_setup_state
from serving.utils import password as password_utils
from serving.utils.device_cookie import recognized_device, remember_device
from serving.utils.email import (
    bind_requester,
    is_email_enabled,
    send_account_deleted_email,
    send_bind_email_verification,
    send_email_changed_email,
    send_sso_sign_in_email,
    send_verification_email,
)
from serving.utils.email_blocklist import is_email_domain_blocked
from serving.utils.jwt import (
    create_access_token,
    generate_session_id,
    generate_ulid,
    get_access_token_expire_minutes,
    get_refresh_token_expire_days,
)
from serving.utils.logging import get_logger
from serving.utils.login_rate_limit import (
    check_and_record_login,
    refusal_retry_after,
    refusal_worth_recording,
)
from serving.utils.mail_rate_limit import MailKind, check_and_record_mail_request
from serving.utils.request_ip import ClientIpInfo, get_client_ip, get_client_ip_info
from serving.utils.signup_rate_limit import (
    check_and_record_join_code_signup,
    check_and_record_signup,
    join_code_guesses_exhausted,
    record_join_code_guess,
)
from serving.utils.turnstile import verify_turnstile_token

# Every request here that changes anything must come from the console, the
# phone routes included below as well: see serving.auth.request_origin.
router = APIRouter(
    prefix="/auth", tags=["Authentication"], dependencies=[Depends(require_console_origin)]
)
router.include_router(phone_auth_router)
logger = get_logger(__name__)

# How long the link a reset request, or a verification resend, mails stays good.
_RESET_LINK_LIFETIME = timedelta(hours=1)
_VERIFICATION_LINK_LIFETIME = timedelta(hours=24)

#: The answer to a sign-up with an address that is taken, or listed in ``ADMIN_EMAILS``.
_SIGNUP_CONFLICT = "Registration failed. Please try again."

#: The answer to a sign-up with a join code no account can be made with, whatever the reason.
_JOIN_CODE_REFUSED = (
    "This join code does not work: it may be mistyped, expired or used up. Check it with "
    "whoever gave it to you, or sign up without one."
)

#: The unique constraint on ``users.email``, created by the migrations.
_USERS_EMAIL_KEY = "users_email_key"


#: The answer to a bind of an address that may not be bound to the account: one
#: for an address another account holds and for an ``ADMIN_EMAILS`` address, so
#: it says nothing about which addresses are listed.
_BIND_REFUSED = "Email address cannot be bound to this account."


#: The answer to a bind link confirmed by an account other than the one that asked.
_BIND_OTHER_ACCOUNT = (
    "This link adds the address to another account. Sign in to the account that asked "
    "for it, then open the link again."
)


def _bind_link(owner: dict[str, Any], pending_email: str) -> EmailBindLink:
    """What a bind link asks, for the page it opens: the address and the account that asked.

    The account is named as the bind mail names it (:func:`bind_requester`):
    the mail already told whoever holds the link as much.
    """
    requester = bind_requester(
        email=owner.get("email"),
        login_name=owner.get("login_name"),
        phone=owner.get("phone") if owner.get("phone_verified") else None,
    )
    return EmailBindLink(
        email=pending_email,
        account=EmailBindAccount(kind=requester[0], value=requester[1]) if requester else None,
    )


def _binding_promotes(account: dict[str, Any] | None, email: str) -> bool:
    """Whether binding *email* would make *account* an administrator it is not yet.

    An ``ADMIN_EMAILS`` address promotes the account that holds it on its next
    token. A bind is asked for by the account, whose password its requester
    chose; the address's owner only follows a link. So, as single sign-on never
    creates an account for a listed address (``serving.auth.sso_accounts``), a
    listed address is bound only to an account that has the admin role already.
    """
    return is_admin_email(email) and (account is None or (account.get("role") or "free") != "admin")


async def _refuse_mail_flood(
    request: Request, kind: MailKind, email: str, *, account: str | None = None
) -> None:
    """Raise 429 when *email*, this client or *account* has asked for too much mail.

    One answer for every window, decided before any account is looked up, so
    it says nothing about whether the address has one. A client whose address
    could not be resolved is not limited per client: counting every such
    client together would let any one of them stop everyone's mail. *account*
    is the signed-in account that asks, on a route that has one; it is limited
    whatever its client.
    """
    client = get_client_ip_info(request)
    allowed, _reason = await check_and_record_mail_request(
        kind, email, client.client_ip if client.resolved else None, account=account
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again later.",
            headers={"Retry-After": "3600"},
        )


async def start_user_session(
    op_store: Any,
    response: Response,
    browser: BrowserSession | None,
    user_row: dict[str, Any],
    *,
    user_role: str,
    request: Request,
    password_hash: str | None = None,
) -> LoginResponse | None:
    """Sign *user_row* in: open a session and return the login response body.

    Shared by ``POST /auth/login``, single sign-on and first-run setup, so
    each issues the same access token and stores the same session. The
    session joins *browser*, the caller's ``prepare_sign_in`` result for
    *request*, as its active account; the accounts already signed in there
    stay signed in. *user_role* is the role the caller has settled on (login
    may just have promoted an ``ADMIN_EMAILS`` account).

    *password_hash*, for a sign-in with a password, is the hash the password
    was checked against. The session is stored only while the account still
    has it (``OperationalStore.create_session``): a reset or a change that
    committed after the check ended every session, and this one must not
    outlive it. None is returned then, with no session stored and nothing
    sent to the browser, and the caller answers as for a wrong password.

    The response also gives the browser a device cookie entry for the account,
    which exempts its later sign-ins from limits other clients' attempts can
    exhaust (:mod:`serving.utils.device_cookie`). The entries for other
    accounts that *request* carries are kept.

    Raises:
        HTTPException: 401 when the browser's cookie was rotated after
            *request* read it (:func:`~serving.auth.browser_sessions.complete_sign_in`).
    """
    session_id = generate_session_id()
    is_admin = user_role == "admin"
    access_token = create_access_token(
        user_id=user_row["id"],
        email=user_row["email"],
        session_id=session_id,
        is_admin=is_admin,
        role=user_role,
    )
    auth_session_id = generate_ulid()
    session_expires = datetime.now(UTC) + timedelta(days=get_refresh_token_expire_days())
    if not await op_store.create_session(
        session_id=auth_session_id,
        user_id=user_row["id"],
        sid=session_id,
        expires_at=session_expires,
        password_hash=password_hash,
    ):
        return None

    await complete_sign_in(
        op_store,
        response,
        browser,
        user_id=user_row["id"],
        auth_session_id=auth_session_id,
        request=request,
    )
    remember_device(response, user_row, request)

    return await login_response(op_store, user_row, access_token=access_token, role=user_role)


async def _live_join_code(
    op_store: Any, client: ClientIpInfo, raw: str | None
) -> dict[str, Any] | None:
    """The live join code a sign-up gave, or None when it gave none.

    Only a code no row has counts as a guess. A class whose code ran out is
    often behind one address, and must not be kept from the next code.

    Raises:
        HTTPException: 400 for a code no account can be made with now, 429
            once the client has sent too many unknown ones.
    """
    if raw is None or not raw.strip():
        return None
    if await join_code_guesses_exhausted(client):
        raise HTTPException(
            status_code=429,
            detail="Too many wrong join codes. Please try again later.",
            headers={"Retry-After": "3600"},
        )
    join_code = await op_store.get_join_code(hash_join_code(raw)) if op_store else None
    if join_code is None:
        await record_join_code_guess(client)
    if join_code is None or join_code["status"] != "live":
        raise HTTPException(status_code=400, detail=_JOIN_CODE_REFUSED)
    return join_code


@router.post("/signup", response_model=SignupResponse, status_code=201)
async def signup(
    request: Request,
    body: SignupRequest,
    background_tasks: BackgroundTasks,
    op_store=Depends(get_operational_store),
) -> SignupResponse:
    """Register a new user account.

    Creates a new user with email and password, its address unverified. While
    the deployment requires verification (``SIGNUP_REQUIRE_EMAIL_VERIFICATION``)
    and mail is configured, a verification link is sent, and the account signs
    in once it is followed. Without the requirement it signs in at once, and its
    address is still proven only by such a link.

    An address another account holds is refused with 409, and so is an
    ``ADMIN_EMAILS`` address, with the same answer: an administrator's account
    is made another way (``docs/operator/deployment.md``), never with a
    password whoever reached this endpoint first chose.

    A join code (``serving.auth.join_codes``) makes the account active whatever
    its domain and gives it the code's user tag. It changes nothing else: the
    address is still verified as the deployment asks, disposable domains are
    still refused, and the role is the one every sign-up gets. A code that does
    not work refuses the sign-up rather than sending it to approval.

    Per-IP signup rate limits are configurable via
    settings.signup_rate_limit_per_hour and signup_rate_limit_per_day; a
    sign-up with a join code counts against the code instead.

    Refused with 503 until first-run setup has created the administrator:
    the first account must not go to whoever reaches this endpoint first.
    """
    if await refresh_setup_state():
        raise HTTPException(status_code=503, detail="This deployment has not been set up yet.")

    if not await is_public_signup_enabled():
        raise HTTPException(
            status_code=403,
            detail="Public signup is currently disabled. Please contact administrator.",
        )

    check_join_code_submission(body.join_code)
    # Count only admitted attempts; refusals do not grow or extend a bucket.
    client_ip_info = get_client_ip_info(request)
    client_ip = client_ip_info.client_ip if client_ip_info.resolved else "unknown"
    join_code = await _live_join_code(op_store, client_ip_info, body.join_code)
    if join_code is not None:
        allowed, reason = await check_and_record_join_code_signup(
            client_ip_info, join_code["id"], join_code["max_uses"]
        )
    else:
        allowed, reason = await check_and_record_signup(client_ip_info)
    if not allowed:
        if reason == "unresolved":
            raise HTTPException(
                status_code=503,
                detail=(
                    "Signup is temporarily unavailable because client network "
                    "provenance could not be verified."
                ),
            )
        if reason in {"unresolved_hour", "unresolved_day"}:
            retry_after = "86400" if reason == "unresolved_day" else "3600"
            raise HTTPException(
                status_code=429,
                detail="Too many unresolved signup attempts. Please try again later.",
                headers={"Retry-After": retry_after},
            )
        retry_after = "3600" if reason == "hour" else "86400"
        raise HTTPException(
            status_code=429,
            detail="Too many signup attempts. Please try again later.",
            headers={"Retry-After": retry_after},
        )

    if not body.accepted_tos:
        raise HTTPException(
            status_code=400,
            detail="You must agree to the Terms of Service to create an account",
        )
    signup_consent = research_consent.signup_consent(research_consent=body.research_consent)
    if signup_consent is None:
        raise HTTPException(status_code=400, detail=research_consent.signup_refusal())

    if not await verify_turnstile_token(
        body.turnstile_token,
        client_ip if client_ip_info.resolved else None,
    ):
        raise HTTPException(status_code=400, detail="Captcha verification failed")

    if is_email_domain_blocked(body.email):
        raise HTTPException(status_code=400, detail="This email domain is not allowed")

    if join_code is not None and not join_code_takes_email(join_code["email_domain"], body.email):
        raise HTTPException(
            status_code=400,
            detail=f"This join code only takes addresses at {join_code['email_domain']}.",
        )

    # Validate password strength
    is_valid, error_msg = password_utils.validate_password_strength(body.password)
    if not is_valid:
        raise HTTPException(
            status_code=400, detail=error_msg or "Password does not meet security requirements"
        )

    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    # Check if email already exists. An ADMIN_EMAILS address gets the same
    # answer: its account becomes an administrator once the address is
    # proven, and here whoever signs up chooses its password, not the
    # address's owner, whose click on the verification link would then raise
    # it. Decided after the lookup either way, so neither the answer nor its
    # timing tells a listed address from a taken one.
    existing_user = await op_store.get_user_by_email(body.email)
    if existing_user or is_admin_email(body.email):
        raise HTTPException(status_code=409, detail=_SIGNUP_CONFLICT)

    # Determine initial status from the admin-editable signup domain
    # allowlist (replaces the legacy SIGNUP_REQUIRE_APPROVAL env var).
    # Empty allowlist = all signups auto-approve. Otherwise, only emails
    # whose domain is on the allowlist (exact or wildcard suffix) auto-
    # approve; everyone else lands in pending_approval. An administrator
    # approved whoever holds a join code when they made it.
    require_verification = await email_verification_required()
    if (
        join_code is not None
        or await allowlist_is_empty(op_store)
        or await is_domain_allowed(body.email, op_store)
    ):
        initial_status = "active"
    else:
        initial_status = "pending_approval"
    require_approval = initial_status == "pending_approval"

    # Create user. The address is unproven until its owner follows a link
    # mailed to it, whether or not the deployment asks for that before sign-in:
    # whoever signs up can type any address. Without the requirement the
    # account signs in all the same, and what trusts a proven address
    # (ADMIN_EMAILS, application keys, identity tokens, account notices)
    # waits for the link, which POST /auth/resend-verification sends. Turning
    # the requirement on later asks such an account for it at sign-in.
    user_id = generate_ulid()
    password_hash_str = await password_utils.hash_password_async(body.password)

    try:
        await op_store.create_user(
            user_id=user_id,
            email=body.email,
            password_hash=password_hash_str,
            user_name=body.user_name,
            email_verified=False,
            status=initial_status,
            signup_reason=(body.use_case or "").strip() or None,
            signup_consent=signup_consent,
            **({"join_code_id": join_code["id"]} if join_code is not None else {}),
        )
    except JoinCodeUnavailableError as exc:
        # Revoked, expired or used up by another sign-up after the lookup above.
        raise HTTPException(status_code=400, detail=_JOIN_CODE_REFUSED) from exc
    except asyncpg.UniqueViolationError as exc:
        # Another sign-up took the address after the lookup above.
        if exc.constraint_name == _USERS_EMAIL_KEY:
            raise HTTPException(status_code=409, detail=_SIGNUP_CONFLICT) from exc
        raise

    # Send verification email only when verification is required and SMTP is configured.
    # Skipping when SIGNUP_REQUIRE_EMAIL_VERIFICATION=false avoids burning SMTP quota.
    if require_verification and is_email_enabled():
        verification_token, token_hash = new_link_token()
        expires_at = datetime.now(UTC) + timedelta(hours=24)
        await op_store.create_verification_token(
            token_hash=token_hash, user_id=user_id, expires_at=expires_at
        )

        # Send email in background so signup returns even if SMTP is slow
        background_tasks.add_task(send_verification_email, body.email, verification_token)

    if require_approval:
        await notify_admins_of_signup(
            background_tasks,
            user_email=body.email,
            user_name=body.user_name,
            user_id=user_id,
            use_case=body.use_case,
        )

    logger.info(f"New user registered: {user_id} ({body.email}) [status={initial_status}]")
    # Registration is unauthenticated: the requester is anonymous, and the
    # account it created is the target.
    await log_admin_action(
        op_store,
        action="create_user",
        actor=AuditActor.anonymous(client_ip),
        target=AuditTarget.user(user_id),
        details={
            "email": body.email.lower(),
            "user_name": body.user_name,
            "status": initial_status,
            "requires_approval": require_approval,
            "use_case": body.use_case or None,
            "signup_consent": signup_consent,
            **(
                {"join_code": join_code["id"], "tag": join_code["tag"]}
                if join_code is not None
                else {}
            ),
        },
    )

    if require_approval:
        message = (
            "Account created successfully. Your registration is pending admin approval. "
            "You will receive an email once your account is approved."
        )
    elif require_verification:
        message = "Account created successfully. Please check your email to verify your account."
    else:
        message = "Account created successfully. You can now log in."

    return SignupResponse(
        message=message,
        email=body.email,
        user_id=user_id,
        requires_approval=require_approval,
    )


async def _wrong_credentials(op_store: Any, identifier: str) -> Exception:
    """The refusal of a wrong name or password, the same for every cause.

    For an address whose domain an organization's SSO connection answers for,
    it also names that connection: the accounts of that organization have no
    password, and a member who types an old one must be told where to go. It
    depends on the address alone, so it is the same for an account that does
    not exist, a wrong password and a member.
    """
    provider = await organizations.organization_provider_for(op_store, identifier)
    if provider is not None:
        return SsoSignInRequiredError(provider.display_name)
    return HTTPException(status_code=401, detail=WRONG_CREDENTIALS_DETAIL)


@router.post("/login", response_model=LoginResponse)
async def login(
    request: Request,
    response: Response,
    body: LoginRequest,
    op_store=Depends(get_operational_store),
) -> LoginResponse:
    """Login with email (or login name) and password.

    ``body.email`` is an email address or, for an account created without
    one (the first-run setup administrator), its login name; the schema has
    already told the two apart and normalized the value.

    Returns access token (15 min) and sets refresh token as HttpOnly cookie
    (30 days by default).

    Rate limits (configurable via settings.login_rate_limit_per_15min,
    settings.login_account_rate_limit_per_15min and
    settings.login_rate_limit_per_hour_per_ip):
    - 5 attempts per 15 minutes per email or login name from one client address
    - 50 attempts per 15 minutes per email or login name from all addresses
    - 20 attempts per hour per IP
    A browser presenting a device cookie entry for the identifier, from an
    earlier sign-in, is limited to 5 attempts per 15 minutes of its own instead,
    and the account's recognized browsers to 50 per 15 minutes together.
    A client whose address could not be resolved is counted per account only,
    never as one address with every other such client (see
    :mod:`serving.utils.login_rate_limit`).
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    identifier = body.email

    # Record on entry so probing varied passwords cannot bypass the limit.
    client = get_client_ip_info(request)
    client_ip = client.client_ip

    async def _record(
        outcome: str,
        *,
        failure_reason: str | None,
        user_id: str | None,
    ) -> None:
        """Best-effort write to ``login_events``; never breaks login on failure."""
        try:
            await op_store.record_login_event(
                email=identifier,
                outcome=outcome,
                failure_reason=failure_reason,
                user_id=user_id,
                ip=client_ip,
                user_agent=request.headers.get("user-agent"),
            )
        except Exception:
            # Embed outcome/reason in the message itself: extra= fields are
            # filtered to a fixed whitelist by ``JsonFormatter``, so passing
            # them via ``extra`` would silently drop them when LOG_FORMAT=json.
            # ``logger.exception`` automatically attaches the traceback.
            logger.exception(
                "login_event_write_failed (outcome=%s reason=%s)",
                outcome,
                failure_reason or "-",
            )

    # Only rate limiting differs for a recognized browser: the password is
    # checked, and every outcome answered, exactly as for any other client.
    device = recognized_device(request, identifier)
    if device is None:
        # With as many password checks waiting as may (a flood of guesses),
        # refuse before counting the attempt or looking the name up. The same
        # for every name; and a recognized browser is never refused this way.
        password_utils.ensure_password_capacity()
    allowed, reason = await check_and_record_login(identifier, client, device=device)
    if not allowed:
        # "ip" is the hourly per-IP window; "email" (this account from this
        # address), "account" (from every address) and "device" (this
        # browser) are 15-minute windows.
        retry_after, try_again = refusal_retry_after(reason)
        # One row a minute per address and window, not one per attempt: a
        # source that keeps trying past a limit costs no database write each.
        if refusal_worth_recording(client_ip, reason or ""):
            await _record("failure", failure_reason="rate_limited", user_id=None)
        raise HTTPException(
            status_code=429,
            detail=f"Too many login attempts. {try_again}",
            headers={"Retry-After": retry_after},
        )

    # A login name never contains "@", so this tells the two apart.
    if "@" in identifier:
        user_row = await op_store.get_user_by_email(identifier)
    else:
        user_row = await op_store.get_user_by_login_name(identifier)

    # Verified whether or not the account exists or has a password at all (an
    # account made by phone has none): answering an unknown name before the
    # hash a known one costs would tell from the timing who holds an account.
    password_matches = await password_utils.verify_password_async(
        body.password,
        user_row.get("password_hash") if user_row else None,
        shed=device is None,
    )

    if not user_row:
        await _record("failure", failure_reason="user_not_found", user_id=None)
        raise await _wrong_credentials(op_store, identifier)

    if not password_matches:
        await _record("failure", failure_reason="invalid_password", user_id=user_row["id"])
        raise await _wrong_credentials(op_store, identifier)

    # A member of an organization has no password: the join took it. One that
    # stayed (the account was a platform administrator then) signs nobody in,
    # and is answered as a wrong one, as for an account that never had one.
    if await organizations.signs_in_through_sso_only(op_store, user_row):
        await _record("failure", failure_reason="sso_only", user_id=user_row["id"])
        raise await _wrong_credentials(op_store, identifier)

    # Service accounts are API-key-only: even a somehow-matching password
    # never opens a browser session for one.
    if user_row.get("is_service_account"):
        await _record("failure", failure_reason="service_account", user_id=user_row["id"])
        raise HTTPException(status_code=401, detail="Invalid email or password")

    # Check account status *before* email verification. A suspended, rejected,
    # or pending account must be reported as such: otherwise an account that is
    # both non-active and unverified would be told to "verify your email" — a
    # prompt it cannot act on that masks the real reason it can't log in (e.g. a
    # suspended user shown "needs verification" instead of "suspended"). This
    # mirrors the status-before-verification ordering already used by refresh()
    # and deps.get_current_user.
    if user_row["status"] == "pending_approval":
        await _record("failure", failure_reason="account_pending_approval", user_id=user_row["id"])
        raise HTTPException(
            status_code=403,
            detail="Your registration is pending admin approval. You will receive an email once approved.",
        )

    if user_row["status"] == "rejected":
        await _record("failure", failure_reason="account_rejected", user_id=user_row["id"])
        raise HTTPException(
            status_code=403,
            detail="Your registration was not approved. Please contact support for details.",
        )

    if user_row["status"] == "suspended":
        await _record("failure", failure_reason="account_inactive", user_id=user_row["id"])
        # Typed exception → install_exception_handlers returns a 403 carrying
        # error_code "ACCOUNT_SUSPENDED", so the client can show a dedicated
        # "account suspended" message rather than a generic/unknown error.
        # Pass the admin-authored suspension_message (if any) through so the
        # login page can show it in place of the generic text.
        raise AccountSuspendedError(user_row["status"], user_row.get("suspension_message"))

    if user_row["status"] != "active":
        # Any other non-active state (e.g. "deleted"): keep a generic message.
        # ACCOUNT_SUSPENDED would mislabel it as suspended on the client.
        await _record("failure", failure_reason="account_inactive", user_id=user_row["id"])
        raise HTTPException(
            status_code=403,
            detail=f"Account is {user_row['status']}. Please contact support.",
        )

    # Check if email verification is required and if email is verified
    if identity_unverified(user_row, require_verification=await email_verification_required()):
        await _record("failure", failure_reason="email_unverified", user_id=user_row["id"])
        raise HTTPException(
            status_code=403,
            detail="Email not verified. Please check your email for the verification link.",
        )

    try:
        browser = await prepare_sign_in(op_store, request, user_row["id"])
    except HTTPException as exc:
        await _record("failure", failure_reason="browser_account_limit", user_id=user_row["id"])
        raise exc

    # Bootstrap seed: an ADMIN_EMAILS account still at the default 'free',
    # whose address is verified, is made an administrator, once it has an
    # authenticator where they need one. Only while the account still has the
    # password checked above, as for the session below: a sign-in whose
    # password was reset or changed before this write raises nothing.
    user_role = await seed_admin_role(
        op_store,
        user_id=user_row["id"],
        email=user_row["email"],
        role=user_row["role"],
        email_verified=user_row["email_verified"],
        trigger="sign_in",
        password_hash=user_row["password_hash"],
    )

    # Stored only while the account still has the password checked above. A
    # reset or a change that committed since then ended every session, and
    # one stored after it would outlive them: by now the password is a wrong
    # one, and it is answered and recorded as one.
    try:
        login_response = await start_user_session(
            op_store,
            response,
            browser,
            user_row,
            user_role=user_role,
            request=request,
            password_hash=user_row["password_hash"],
        )
    except HTTPException as exc:
        if exc.status_code == 401:
            # The browser's cookie was rotated after this request read it: the
            # sign-in added the account nowhere, so it is recorded as refused.
            await _record(
                "failure", failure_reason="browser_session_changed", user_id=user_row["id"]
            )
        raise
    if login_response is None:
        await _record("failure", failure_reason="invalid_password", user_id=user_row["id"])
        raise await _wrong_credentials(op_store, identifier)

    await _record("success", failure_reason=None, user_id=user_row["id"])

    # Update last login timestamp
    await op_store.update_user_last_login(user_row["id"])

    logger.info(f"User logged in: {user_row['id']} ({identifier})")

    return login_response


async def _sign_out_of_browser(
    op_store: Any, response: Response, browser: BrowserSession, user_id: str
) -> int:
    """Sign one account out of a browser; return how many accounts remain there.

    The cookie is retired with the browser's last account. The store retires
    the browser session itself in the detaching transaction, so a sign-in in
    another tab cannot land in between and be signed out with it.
    """
    remaining = await op_store.detach_browser_session_account(browser.id, user_id)
    if remaining == 0:
        delete_refresh_token_cookie(response)
    return remaining


@router.post("/logout", response_model=LogoutResponse)
async def logout(
    request: Request,
    response: Response,
    # Not get_current_user: a member of a suspended organization is refused on
    # every other route, and its session is still live, so it must be able to
    # end it.
    current_user=Depends(get_current_user_to_sign_out),
    op_store=Depends(get_operational_store),
) -> LogoutResponse:
    """Sign the current account out of this browser.

    Other accounts signed in on the browser stay signed in, with none of them
    active; the cookie goes with the last one. Access tokens already issued
    for the session are refused from the next request on
    (:func:`serving.servers.deps.require_live_session`).

    A cookie that names no browser is cleared. Unlike deleting an account,
    which takes it off every browser first, logout cannot tell which browser
    still holds the account when the cookie was rotated by another tab, and
    leaving it would let the account be chosen again without a password;
    signing the browser's other accounts out is the safe way to fail. So is
    a cookie the request carries more than once, whose every copy is
    cleared: one left behind, set by another host, would be the browser's
    session once the browser's own was gone.

    The session the access token was issued for (its ``sid``) is revoked
    either way. A cookie that no longer resolves may have been rotated by
    whoever copied it, and clearing it here alone would leave them signed
    in, refreshing on the stolen browser session after the owner signed out.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    browser = await resolve_browser_session(op_store, request)
    if browser is not None:
        await _sign_out_of_browser(op_store, response, browser, current_user["user_id"])
    else:
        clear_session_cookie(request, response)
    if current_user.get("sid"):
        await op_store.revoke_session_by_sid(current_user["user_id"], current_user["sid"])

    logger.info(f"User logged out: {current_user['user_id']}")

    return LogoutResponse(message="Logged out successfully")


async def _revoke_what_cookie_names(op_store: Any, secret: str) -> None:
    """Sign out the browser session a cookie value names."""
    row = await op_store.get_browser_session(hash_refresh_token(secret))
    if row is not None:
        await op_store.revoke_browser_session(row["id"])


@router.post("/logout-all", response_model=LogoutResponse)
async def logout_all(
    request: Request,
    response: Response,
    op_store=Depends(get_operational_store),
) -> LogoutResponse:
    """Sign every account out of this browser and drop its cookie.

    A cookie the request carries more than once has a copy another host set,
    and which copy is the browser's own cannot be told. Signing out acts as
    no account, so every session a copy names is signed out, and every copy
    is expired. Only so many copies are looked up
    (:func:`~serving.auth.browser_sessions.session_cookie_copies`); one
    beyond them is expired unread.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    if session_cookie_repeated(request):
        for secret in session_cookie_copies(request):
            await _revoke_what_cookie_names(op_store, secret)
        clear_session_cookie(request, response)
        return LogoutResponse(message="Logged out of all accounts")

    browser = await resolve_browser_session(op_store, request)
    if browser is not None:
        await op_store.revoke_browser_session(browser.id)
    clear_session_cookie(request, response)
    return LogoutResponse(message="Logged out of all accounts")


@router.post("/delete-account", response_model=DeleteAccountResponse)
async def delete_own_account(
    request: Request,
    response: Response,
    body: DeleteAccountRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> DeleteAccountResponse:
    """Delete the signed-in account at its owner's request.

    The same soft delete an administrator performs: the account is marked
    ``deleted``, its keys are revoked and its sessions end, while its request
    history is kept and an administrator can still resume it. The owner types
    the account's identifier and proves it is theirs the way it signs in --
    its password, or a code sent to its verified phone when it has none.
    Administrator accounts are refused, so a deployment cannot lose its last
    administrator this way.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    user_id = current_user["user_id"]
    user_row = await op_store.get_user_by_id(user_id)
    if not user_row:
        raise HTTPException(status_code=404, detail="User not found")
    if (user_row.get("role") or "free") == "admin":
        raise HTTPException(
            status_code=403,
            detail="An administrator account cannot delete itself. "
            "Ask another administrator to delete it.",
        )
    if await organizations.signs_in_through_sso_only(op_store, user_row):
        # The organization owns a member's account: leaving is its removal.
        raise HTTPException(status_code=403, detail=organizations.MEMBER_DELETE_DETAIL)

    identifier = account_identifier(user_row)
    if not identifier or body.confirm.strip().lower() != identifier.lower():
        raise HTTPException(status_code=400, detail="The confirmation does not match this account.")

    await confirm_account_owner(
        request,
        op_store,
        user_row,
        password=body.password,
        phone_code=body.phone_code,
        purpose="delete_account",
        sid=current_user.get("sid"),
    )

    browser = await resolve_browser_session(op_store, request)
    try:
        await op_store.delete_user(
            user_id,
            reason="Deleted by the account owner",
            email=user_row.get("email"),
            self_service=True,
            actor=user_audit_actor(request, current_user),
        )
    except SelfDeleteRefused:
        raise HTTPException(
            status_code=409,
            detail="This account changed while it was being deleted, so it was not deleted.",
        ) from None
    # The account is off every browser now; retire this browser's cookie if it
    # was the last account here, and leave the others signed in otherwise. A
    # cookie that names no browser is left alone: another tab may have just
    # rotated it, and clearing it would sign every other account out.
    if browser is not None:
        await _sign_out_of_browser(op_store, response, browser, user_id)

    if user_row.get("email") and is_email_enabled():
        background_tasks.add_task(send_account_deleted_email, user_row["email"])

    logger.info(f"User deleted their own account: {user_id}")
    return DeleteAccountResponse(message="Your account has been deleted.")


async def _usable_account(
    op_store: Any, browser: BrowserSession, user_id: str | None
) -> dict[str, Any]:
    """Return a browser's account that may be given a token now.

    Raises:
        HTTPException: 401 when the account is not signed in on this browser,
            is not active, is refused by its suspended organization, or its
            session has ended; 403 when its address is unverified.
    """
    account = browser.account(user_id)
    if account is None:
        raise HTTPException(
            status_code=401,
            detail="No account is signed in on this browser. Please login again.",
        )
    if account.get("status") is not None and account["status"] != "active":
        raise HTTPException(status_code=401, detail="User account is not active.")
    if (
        await organizations.suspended_organization_of(op_store, account["user_id"], fresh=True)
        is not None
    ):
        # A suspend ends no session, so this is where a live session stops
        # getting tokens. The answer for an account that is not active.
        raise HTTPException(status_code=401, detail="User account is not active.")
    if not session_live(account):
        raise HTTPException(
            status_code=401,
            detail="This account's session has ended. Please login again.",
        )
    if identity_unverified(account, require_verification=await email_verification_required()):
        raise HTTPException(
            status_code=403,
            detail="Email not verified. Please verify your email to continue.",
        )
    return account


@router.post("/refresh", response_model=RefreshResponse)
async def refresh(
    request: Request,
    response: Response,
    op_store=Depends(get_operational_store),
) -> RefreshResponse | JSONResponse:
    """Issue a new access token for the browser's active account.

    The cookie is rotated on every refresh. Returns 401 when the browser has
    no active account any more — after signing that account out, say — even
    while other accounts are signed in on it; the console then shows the
    account chooser. Also when the request carries the cookie more than
    once, whose every copy is then expired (``repeated_session_cookie``).
    """
    if session_cookie_repeated(request):
        return repeated_session_cookie(request)
    if not get_refresh_token_cookie(request):
        raise HTTPException(
            status_code=401,
            detail="Missing refresh token. Please login again.",
        )

    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    browser = await resolve_browser_session(op_store, request)
    if browser is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid refresh token. Please login again.",
        )

    account = await _usable_account(op_store, browser, browser.active_user_id)
    access_token, _role = await issue_account_token(op_store, account)
    await rotate_cookie(op_store, response, browser)

    logger.info(f"Token refreshed for user: {account['user_id']}")

    return RefreshResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in=get_access_token_expire_minutes() * 60,
    )


async def _with_sso_providers(
    op_store: Any, browser: BrowserSession | None, summaries: list[AccountSummary]
) -> list[AccountSummary]:
    """Name the provider each account without a password signs in through.

    The chooser sends such an account to its provider to sign in again,
    rather than asking for a password it does not have.
    """
    if browser is None:
        return summaries
    without_password = {
        account["user_id"] for account in browser.accounts if account.get("has_password") is False
    }
    for summary in summaries:
        if summary.id in without_password:
            summary.sso_provider = sso_accounts.provider_ref(
                await sso_accounts.account_provider(op_store, summary.id)
            )
    return summaries


@router.get("/accounts", response_model=AccountsResponse)
async def list_accounts(
    request: Request,
    op_store=Depends(get_operational_store),
) -> AccountsResponse | JSONResponse:
    """List the accounts signed in on this browser, for the account chooser.

    Authenticated by the browser's cookie alone, because the chooser is shown
    when no account is active. A browser without one answers an empty list,
    and one that sends it more than once a 401 that expires every copy.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")
    if session_cookie_repeated(request):
        return repeated_session_cookie(request)
    browser = await resolve_browser_session(op_store, request)
    return AccountsResponse(
        active_user_id=browser.active_user_id if browser else None,
        accounts=await _with_sso_providers(
            op_store,
            browser,
            account_summaries(browser, require_verification=await email_verification_required()),
        ),
        max_accounts=MAX_ACCOUNTS_PER_BROWSER,
    )


@router.post("/switch", response_model=LoginResponse)
async def switch_account(
    body: SwitchAccountRequest,
    request: Request,
    response: Response,
    op_store=Depends(get_operational_store),
) -> LoginResponse | JSONResponse:
    """Issue a token for another account already signed in on this browser.

    No password: the account signed in here earlier and its session is still
    live. With ``activate`` (the default) it becomes the browser's active
    account, and every other console tab is told to reload. Without, only the
    token is issued, which is how the consent page signs the Cloud Agent in as
    an account the console is not currently using.

    A request that carries the cookie more than once is refused, and every
    copy expired (``repeated_session_cookie``).
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")
    if session_cookie_repeated(request):
        return repeated_session_cookie(request)
    browser = await resolve_browser_session(op_store, request)
    if browser is None:
        raise HTTPException(
            status_code=401,
            detail="No account is signed in on this browser. Please login again.",
        )

    account = await _usable_account(op_store, browser, body.user_id)
    access_token, user_role = await issue_account_token(op_store, account)
    if body.activate:
        await op_store.set_browser_session_active(browser.id, account["user_id"])
        await rotate_cookie(op_store, response, browser)
        logger.info(f"Browser {browser.id} switched to user {account['user_id']}")

    return LoginResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in=get_access_token_expire_minutes() * 60,
        user=account_user_info(
            account,
            role=user_role,
            sso_only=await organizations.signs_in_through_sso_only(
                op_store, {"id": account["user_id"], "role": user_role, "email": account["email"]}
            ),
            research_consent_required=await research_consent.consent_pending(
                op_store, {"id": account["user_id"]}
            ),
        ),
    )


@router.delete("/accounts/{user_id}", response_model=AccountsResponse)
async def remove_account(
    user_id: str,
    request: Request,
    response: Response,
    op_store=Depends(get_operational_store),
) -> AccountsResponse | JSONResponse:
    """Sign one account out of this browser and drop it from the chooser.

    Works for an account whose session has already ended, so the chooser can
    forget it; the cookie goes with the last account. A request that carries
    the cookie more than once is refused, and every copy expired
    (``repeated_session_cookie``).
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")
    if session_cookie_repeated(request):
        return repeated_session_cookie(request)
    browser = await resolve_browser_session(op_store, request)
    if browser is None or browser.account(user_id) is None:
        raise HTTPException(status_code=404, detail="That account is not signed in here.")

    if await _sign_out_of_browser(op_store, response, browser, user_id):
        browser.accounts = await op_store.list_browser_session_accounts(browser.id)
        if browser.active_user_id == user_id:
            browser.active_user_id = None
        left: BrowserSession | None = browser
    else:
        left = None
    return AccountsResponse(
        active_user_id=left.active_user_id if left else None,
        accounts=await _with_sso_providers(
            op_store,
            left,
            account_summaries(left, require_verification=await email_verification_required()),
        ),
        max_accounts=MAX_ACCOUNTS_PER_BROWSER,
    )


@router.get("/verify-email", response_model=VerifyEmailResponse)
async def verify_email(
    token: str,
    op_store=Depends(get_operational_store),
) -> VerifyEmailResponse:
    """Verify user email address using token from email.

    Marks user's email as verified, allowing them to generate API keys. A
    token issued by ``POST /auth/email/bind`` carries the address it proves,
    and opening its link changes nothing: the answer names the address and the
    account that asked (``bind``), and that account adds it signed in, with
    ``POST /auth/email/bind/confirm``. A mail scanner, or anyone the address's
    owner passes the link to, opens it too, and the account that asked may not
    be theirs. A used one only reports what happened.

    The console does not call this when its page opens: it describes the link
    with ``POST /auth/verify-email/preview`` and verifies a sign-up link with
    ``POST /auth/verify-email`` when its owner asks. This stays for the
    clients that call it, and verifies as it always did.
    """
    return await _follow_verification_link(op_store, token, verify=True)


@router.post("/verify-email", response_model=VerifyEmailResponse)
async def confirm_email_verification(
    body: VerifyEmailRequest,
    op_store=Depends(get_operational_store),
) -> VerifyEmailResponse:
    """Verify the address a sign-up link was mailed to, as its owner asked.

    What the console sends when the owner presses its button, after
    ``POST /auth/verify-email/preview`` named the address: answered as
    ``GET /auth/verify-email`` answers, with the token in the body rather than
    in an address that logs keep.
    """
    return await _follow_verification_link(op_store, body.token, verify=True)


@router.post("/verify-email/preview", response_model=VerifyEmailResponse)
async def preview_email_verification(
    body: VerifyEmailRequest,
    op_store=Depends(get_operational_store),
) -> VerifyEmailResponse:
    """Say what a verification link does, changing nothing.

    The page a link opens calls this when it loads, and a mail scanner loads
    it too. A sign-up link that has not been followed comes back with the
    address it verifies (``email``) and ``email_verified`` false; the owner
    then verifies it with ``POST /auth/verify-email``, and someone who did not
    sign up with the address leaves it. A link that adds an address to an
    account (``bind``) and every refusal are answered as
    ``GET /auth/verify-email`` answers them.
    """
    return await _follow_verification_link(op_store, body.token, verify=False)


def _verification_asked(account: dict[str, Any]) -> VerifyEmailResponse:
    """The answer to a sign-up link that would verify *account*'s address."""
    return VerifyEmailResponse(
        message="Verify this address if you signed up with it.",
        email_verified=False,
        email=account.get("email"),
    )


async def _follow_verification_link(
    op_store: Any, token: str, *, verify: bool
) -> VerifyEmailResponse:
    """Answer a verification link: verify its address only when *verify* is set.

    Without *verify* nothing is written, so loading the page a link opens
    proves nothing: only its owner's request does.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    # Links are stored by the hash of their token (serving.auth.mail_links).
    token_hash = hash_link_token(token)
    token_row = await op_store.get_verification_token(token_hash)

    if not token_row:
        raise HTTPException(status_code=400, detail="Invalid verification token.")

    pending_email = token_row.get("pending_email")

    if token_row["used_at"]:
        user_row = await op_store.get_user_by_id(token_row["user_id"])
        if not user_row:
            raise HTTPException(status_code=400, detail="Invalid verification token.")

        if pending_email:
            # Re-applying a used link could put back an address the account
            # has since replaced; it only reports what already happened.
            if user_row.get("email") == pending_email and user_row.get("email_verified"):
                return VerifyEmailResponse(
                    message="Your email has already been verified. You can log in now.",
                    email_verified=True,
                )
            raise HTTPException(
                status_code=400, detail="This verification link has already been used."
            )

        if not user_row["email_verified"]:
            if token_row["expires_at"] < datetime.now(UTC):
                raise HTTPException(
                    status_code=400,
                    detail="Verification token has expired. Please request a new one.",
                )
            if not verify:
                return _verification_asked(user_row)

            await op_store.mark_user_email_verified(token_row["user_id"])
            logger.warning(
                "Repaired email_verified for user %s from already-used verification token",
                token_row["user_id"],
            )

        return VerifyEmailResponse(
            message="Your email has already been verified. You can log in now.",
            email_verified=True,
        )

    if token_row["expires_at"] < datetime.now(UTC):
        raise HTTPException(
            status_code=400,
            detail="Verification token has expired. Please request a new one.",
        )

    if pending_email:
        # Binds nothing: what the link asks, for the account that asked to confirm.
        owner = await op_store.get_user_by_id(token_row["user_id"])
        if not owner:
            raise HTTPException(status_code=400, detail="Invalid verification token.")
        return VerifyEmailResponse(
            message="Sign in to the account that asked for this address to add it.",
            email_verified=False,
            bind=_bind_link(owner, pending_email),
        )

    if not verify:
        account = await op_store.get_user_by_id(token_row["user_id"])
        if not account:
            raise HTTPException(status_code=400, detail="Invalid verification token.")
        if account.get("email_verified"):
            return VerifyEmailResponse(
                message="Your email has already been verified. You can log in now.",
                email_verified=True,
            )
        return _verification_asked(account)

    await op_store.mark_user_email_verified(token_row["user_id"])
    await op_store.mark_verification_used(token_hash)

    logger.info(f"Email verified for user: {token_row['user_id']}")

    return VerifyEmailResponse(
        message="Email verified successfully. You can now generate your API key.",
        email_verified=True,
    )


@router.post("/email/bind/confirm", response_model=BindEmailResponse)
async def confirm_email_bind(
    request: Request,
    body: ConfirmEmailBindRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> BindEmailResponse:
    """Add the address of a link ``POST /auth/email/bind`` sent to the account that asked.

    Only that account, signed in, adds it, as only an account's owner accepts
    a single sign-on identity waiting for it: the link proves the address, the
    session proves the account, and a bind needs both from one person. Whoever
    else holds the link -- the address's owner, when someone else's account
    asked for it, or a mail scanner -- adds nothing. The address then signs in
    and receives the account's password resets, reset links already sent to
    the address it replaced are retired, and that address is told. A link
    applies once.

    Decided against ``ADMIN_EMAILS`` and the account's role as they are now,
    as the request was (:func:`_binding_promotes`): the list or the role may
    have changed since the link was sent.

    Raises:
        HTTPException: 400 for an unknown, used or expired link; 409 when the
            signed-in account is not the one that asked, or the address may not
            be bound to it; 403 for a member of an organization.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    # Links are stored by the hash of their token (serving.auth.mail_links).
    token_hash = hash_link_token(body.token)
    token_row = await op_store.get_verification_token(token_hash)
    pending_email = token_row.get("pending_email") if token_row else None
    if not token_row or not pending_email:
        raise HTTPException(status_code=400, detail="Invalid verification token.")
    if token_row["user_id"] != current_user["user_id"]:
        raise HTTPException(status_code=409, detail=_BIND_OTHER_ACCOUNT)
    owner = await op_store.get_user_by_id(token_row["user_id"])
    if not owner:
        raise HTTPException(status_code=400, detail="Invalid verification token.")

    if token_row["used_at"]:
        # Applying a used link again could put back an address the account
        # has since replaced; it only reports what already happened.
        if owner.get("email") == pending_email and owner.get("email_verified"):
            return BindEmailResponse(
                message="This email address is already bound to your account.",
                email=pending_email,
                email_verified=True,
            )
        raise HTTPException(status_code=400, detail="This verification link has already been used.")
    if token_row["expires_at"] < datetime.now(UTC):
        raise HTTPException(
            status_code=400,
            detail="Verification token has expired. Please request a new one.",
        )

    if await organizations.signs_in_through_sso_only(op_store, owner):
        # Asked for before the account became a member; it cannot change now.
        raise HTTPException(status_code=403, detail=organizations.MEMBER_EMAIL_DETAIL)
    previous_email = owner.get("email")
    if _binding_promotes(owner, pending_email) or not await op_store.bind_user_email(
        owner["id"], pending_email
    ):
        raise HTTPException(status_code=409, detail=_BIND_REFUSED)
    # Reset links already sent to the replaced address go with it, as the
    # notice below tells that address.
    await op_store.delete_user_reset_tokens(owner["id"])
    if previous_email and previous_email.lower() != pending_email.lower():
        background_tasks.add_task(send_email_changed_email, previous_email, pending_email)
    await op_store.mark_verification_used(token_hash)
    await log_admin_action(
        op_store,
        action="bind_email",
        details={"email": pending_email},
        actor=user_audit_actor(request, current_user),
        target=AuditTarget.user(owner["id"]),
    )
    logger.info(f"Email bound for user: {owner['id']}")
    return BindEmailResponse(
        message="Email address added to your account.",
        email=pending_email,
        email_verified=True,
    )


@router.post("/forgot-password", response_model=PasswordResetResponse)
async def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    op_store=Depends(get_operational_store),
) -> PasswordResetResponse:
    """Request password reset email.

    Sends a password reset link to the user's email if the account exists.
    Always returns success to prevent email enumeration. Rate limited per
    address and per client (:mod:`serving.utils.mail_rate_limit`) before the
    account is looked up, so a 429 does not depend on it either. Each request
    let through mints a new link, and the links mailed before it stay good
    until they expire: only the hash of a link's token is stored, so a link
    cannot be sent again.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    await _refuse_mail_flood(request, "password_reset", body.email)

    user_row = await op_store.get_user_by_email(body.email)

    # Always return success to prevent email enumeration
    if not user_row:
        logger.info(f"Password reset requested for non-existent email: {body.email}")
        return PasswordResetResponse(
            message="If an account exists with this email, a password reset link has been sent."
        )

    # A member of an organization signs in through single sign-on and has no
    # password to reset: no link is made. The answer is the one every address
    # gets, so it does not tell who is a member.
    membership = await organizations.membership_of(op_store, user_row["id"])
    if organizations.is_sso_only(user_row, membership):
        # In place of the link, a message to the owner alone: how the account
        # is signed in to. The page still gives every address one answer.
        if is_email_enabled():
            background_tasks.add_task(
                send_sso_sign_in_email, user_row["email"], membership["organization_name"]
            )
        logger.info(f"Password reset not sent to organization member: {user_row['id']}")
        return PasswordResetResponse(
            message="If an account exists with this email, a password reset link has been sent."
        )

    # Every request let through mails a new link that works, and retires none
    # sent before it: someone asking for another person's reset only sends
    # that person working links. The mail limiter bounds how many are made.
    reset_token, token_hash = new_link_token()
    await op_store.create_reset_token(
        token_hash=token_hash,
        user_id=user_row["id"],
        expires_at=datetime.now(UTC) + _RESET_LINK_LIFETIME,
    )

    # Send reset email if SMTP is configured
    if is_email_enabled():
        from serving.utils.email import send_password_reset_email

        background_tasks.add_task(send_password_reset_email, user_row["email"], reset_token)

    logger.info(f"Password reset requested for user: {user_row['id']}")

    return PasswordResetResponse(
        message="If an account exists with this email, a password reset link has been sent."
    )


_RESET_REFUSALS = {
    "invalid": "Invalid or expired reset token.",
    "used": "This reset link has already been used.",
    "expired": "Reset link has expired. Please request a new one.",
}


_OPENING_REFUSED = (
    "This link has expired or was already used. Open your account from the application again."
)


class ResetLinkRefused(HTTPException):
    """A link that sets no password: unknown, used, expired, or not for its account."""


def _reset_refused(reason: str) -> HTTPException:
    """The 400 answering a reset link refused for *reason* (a ``ResetRedemption`` outcome)."""
    return ResetLinkRefused(status_code=400, detail=_RESET_REFUSALS[reason])


async def _redeem_link(
    op_store: Any, token_hash: str, new_password: str, *, unopened: bool = False
) -> str:
    """Spend the link stored under *token_hash* on *new_password*; the account's id.

    The link is checked twice: first on its own, so a dead link costs no
    password hash, then again where it is spent (:meth:`redeem_reset_token`),
    in the transaction that sets the password, retires every link the account
    holds and ends its sessions. Only that second check decides: of two
    requests with one link, or with two links of one account, one sets the
    password and the other is refused.
    """
    # Validate password strength
    is_valid, error_msg = password_utils.validate_password_strength(new_password)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)

    token_row = await op_store.get_reset_token(token_hash)

    if not token_row:
        raise _reset_refused("invalid")

    if token_row["used_at"]:
        raise _reset_refused("used")

    if token_row["expires_at"] < datetime.now(UTC):
        raise _reset_refused("expired")

    password_hash_str = await password_utils.hash_password_async(new_password)
    redemption = await op_store.redeem_reset_token(
        token_hash, password_hash=password_hash_str, unopened=unopened
    )
    if redemption.outcome == "sso_only":
        # The link is good; the account became a member of an organization
        # after it was sent, and has no password any more.
        raise HTTPException(status_code=403, detail=organizations.SSO_ONLY_DETAIL)
    if redemption.outcome != "reset":
        raise _reset_refused(redemption.outcome)
    return str(redemption.user_id)


@router.post("/reset-password", response_model=PasswordResetResponse)
async def reset_password(
    body: ResetPasswordRequest,
    op_store=Depends(get_operational_store),
) -> PasswordResetResponse:
    """Reset password using token from email.

    Validates the reset token and updates the user's password
    (:func:`_redeem_link`).
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    # Links are stored by the hash of their token (serving.auth.mail_links).
    user_id = await _redeem_link(op_store, hash_link_token(body.token), body.new_password)

    logger.info(f"Password reset completed for user: {user_id}")

    return PasswordResetResponse(
        message="Password has been reset successfully. Please login with your new password."
    )


@router.post("/open-account", response_model=OpenAccountResponse)
async def open_account(
    request: Request,
    body: OpenAccountRequest,
    op_store=Depends(get_operational_store),
) -> OpenAccountResponse:
    """Give an account an application made its first password.

    The link comes from ``POST /v1/auth/application-accounts/open``. The page
    then signs in with the answered name and asks to bind the user's email, as
    any account without one does. Refused once the account has a way in of its
    user's own, whatever link the application still holds.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")
    if not body.accepted_tos:
        raise HTTPException(
            status_code=400, detail="You must agree to the Terms of Service to open this account"
        )
    link_hash = hash_opening_token(body.token)
    try:
        user_id = await _redeem_link(op_store, link_hash, body.password, unopened=True)
    except ResetLinkRefused as exc:
        raise HTTPException(status_code=400, detail=_OPENING_REFUSED) from exc
    account = await op_store.get_user_by_id(user_id)
    await log_admin_action(
        op_store,
        action="open_application_account",
        details={"accepted_tos": True},
        actor=AuditActor.user(user_id, get_client_ip(request)),
        target=AuditTarget.user(user_id),
    )
    return OpenAccountResponse(login_name=account["login_name"])


@router.post("/resend-verification", response_model=ResendVerificationResponse)
async def resend_verification(
    request: Request,
    body: ResendVerificationRequest,
    background_tasks: BackgroundTasks,
    op_store=Depends(get_operational_store),
) -> ResendVerificationResponse:
    """Resend email verification link.

    Sends a verification email if the user exists and is not verified. Rate
    limited and enumeration-safe like ``POST /auth/forgot-password``, and
    likewise mints a new link for each request let through, leaving the links
    sent before it good until they expire.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    await _refuse_mail_flood(request, "verification", body.email)

    generic_response = ResendVerificationResponse(
        message="If this email requires verification, a verification email has been sent."
    )

    user_row = await op_store.get_user_by_email(body.email)

    if not user_row:
        return generic_response

    if user_row["email_verified"]:
        return generic_response

    verification_token, token_hash = new_link_token()
    await op_store.create_verification_token(
        token_hash=token_hash,
        user_id=user_row["id"],
        expires_at=datetime.now(UTC) + _VERIFICATION_LINK_LIFETIME,
    )

    # Send email in background so the request returns even if SMTP is slow
    if is_email_enabled():
        background_tasks.add_task(send_verification_email, user_row["email"], verification_token)

    logger.info(f"Verification email resent for user: {user_row['id']}")

    return generic_response


@router.post("/email/bind", response_model=BindEmailResponse)
async def bind_email(
    request: Request,
    body: BindEmailRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> BindEmailResponse:
    """Bind an email address to the signed-in account, or change it.

    The owner confirms first (``confirm_account_owner``), because the address
    becomes a way in: it signs in and it receives password resets. The new
    address is then always proven by a link sent to it, whatever the signup
    verification setting -- an address nobody proved must never be recorded as
    verified. The mail names the account that asked, so the address's owner
    can tell a request for someone else's account from their own, and its link
    adds nothing by being opened: the account that asked confirms it, signed in
    (:func:`confirm_email_bind`). The current address stays until then, and it
    is told when it is replaced. The link is limited per address, per client
    and per account (:mod:`serving.utils.mail_rate_limit`), so no account, nor
    several, can flood an inbox with it.

    An ``ADMIN_EMAILS`` address is refused unless the account is an
    administrator already (:func:`_binding_promotes`): it would promote the
    account on its next token, an account whose password the address's owner
    never chose. The refusal is the one an address another account holds gets.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")

    normalized_email = body.email.strip().lower()
    if is_email_domain_blocked(normalized_email):
        raise HTTPException(status_code=400, detail="This email domain is not allowed")

    user_id = current_user["user_id"]
    user_row = await op_store.get_user_by_id(user_id)
    if not user_row or user_row.get("status") != "active":
        raise HTTPException(
            status_code=403, detail="Account is not active. Please contact support."
        )
    if await organizations.signs_in_through_sso_only(op_store, user_row):
        # A member's address is what keeps it in its organization's domains.
        raise HTTPException(status_code=403, detail=organizations.MEMBER_EMAIL_DETAIL)

    if (user_row.get("email") or "").strip().lower() == normalized_email and user_row.get(
        "email_verified"
    ):
        return BindEmailResponse(
            message="This email address is already bound to your account.",
            email=normalized_email,
            email_verified=True,
        )

    if not is_email_enabled():
        raise HTTPException(status_code=503, detail="Email verification is currently unavailable.")

    # Before anything about the address is revealed: whether it is taken is
    # not something a stolen session should be able to ask.
    await confirm_account_owner(
        request,
        op_store,
        user_row,
        password=body.password,
        phone_code=body.phone_code,
        purpose="bind_email",
        sid=current_user.get("sid"),
    )
    # Counted once the owner has confirmed, so a session without the password
    # cannot use up an address's window and hold back its owner's own bind,
    # and before the lookup, so a refusal does not say whether it is taken.
    await _refuse_mail_flood(request, "bind_email", normalized_email, account=user_id)

    existing_user = await op_store.get_user_by_email(normalized_email)
    if (existing_user and existing_user["id"] != user_id) or _binding_promotes(
        user_row, normalized_email
    ):
        raise HTTPException(status_code=409, detail=_BIND_REFUSED)

    verification_token, token_hash = new_link_token()
    expires_at = datetime.now(UTC) + timedelta(hours=24)
    await op_store.delete_user_verification_tokens(user_id)
    await op_store.create_verification_token(
        token_hash=token_hash,
        user_id=user_id,
        expires_at=expires_at,
        pending_email=normalized_email,
    )
    background_tasks.add_task(
        send_bind_email_verification,
        normalized_email,
        verification_token,
        account_email=user_row.get("email"),
        account_login_name=user_row.get("login_name"),
        account_phone=user_row.get("phone") if user_row.get("phone_verified") else None,
    )
    await log_admin_action(
        op_store,
        action="request_bind_email",
        details={"email": normalized_email},
        actor=user_audit_actor(request, current_user),
        target=AuditTarget.user(user_id),
    )
    return BindEmailResponse(
        message="We sent a link to this address. Open it where you are signed in to this "
        "account to add the address.",
        email=normalized_email,
        email_verified=False,
    )
